import os
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, model_validator

CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD = 0.45


class Settings(BaseModel):
    env: Literal["development", "test", "production"] = "development"
    chunk_size: int = Field(default=1000, ge=32, le=8000)
    overlap: int = Field(default=120, ge=0)
    max_bytes: int = Field(default=4_194_304, ge=1, le=32_000_000)
    max_chars: int = Field(default=500_000, ge=1, le=2_000_000)
    provider: Literal["ollama"] = "ollama"
    model: str = "nomic-embed-text"
    dimension: int = Field(default=768, ge=8, le=4096)
    batch_size: int = Field(default=32, ge=1, le=256)
    timeout: float = Field(default=20.0, gt=0, le=120)
    retries: int = Field(default=2, ge=0, le=4)
    ollama_url: str = Field(default_factory=lambda: os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434"))
    vector_backend: Literal["pgvector"] = "pgvector"
    contextual_retrieval: bool = False
    rerank_model: str | None = None
    rerank_backend: Literal["auto", "hf", "lexical"] = "auto"
    rerank_timeout: float = Field(default=15.0, gt=0, le=120)
    confidence_threshold: float = Field(default=0.0, ge=0.0, le=1.0)
    typo_tolerance: bool = True
    typo_confidence_threshold: float = Field(default=0.78, ge=0.5, le=1.0)

    @model_validator(mode="after")
    def check_stride(self):
        if self.overlap > self.chunk_size // 2:
            raise ValueError("overlap must be at most half the chunk size")
        return self

    @classmethod
    def environment(cls):
        return cls.model_validate(
            {key: os.environ["QA_" + key.upper()] for key in cls.model_fields if "QA_" + key.upper() in os.environ}
        )


def _is_weak_secret(val: str | None, *, min_len: int = 12) -> bool:
    if not val:
        return True
    s = val.strip()
    low = s.casefold()
    if len(s) < min_len:
        return True
    placeholders = ("change_me", "changeme", "password", "secret", "example", "sk-test", "dummy", "default")
    return any(p in low for p in placeholders) or low in {"postgres", "qa", "test", "root", "admin"}


def validate_runtime_environment(settings: Settings | None = None) -> Settings:
    """Validate strict infrastructure and security settings when QA_ENV=production."""
    eff = settings or Settings.environment()
    if eff.env != "production":
        return eff

    errors: list[str] = []
    db_url = os.getenv("QA_DATABASE_URL", "").strip()
    if not db_url.startswith("postgresql+psycopg://"):
        errors.append("QA_DATABASE_URL must use postgresql+psycopg:// in production")
    else:
        parsed_db = urlparse(db_url)
        db_user = (os.getenv("QA_DB_USER") or parsed_db.username or "").strip()
        if not db_user or db_user in {"postgres", "root", "superuser"}:
            errors.append("Production PostgreSQL must use a restricted non-superuser runtime role (QA_DB_USER / DSN user)")
        if _is_weak_secret(parsed_db.password, min_len=12):
            errors.append("Production PostgreSQL DSN requires a strong non-placeholder password (>= 12 chars)")

    redis_url = os.getenv("QA_REDIS_URL", "").strip()
    if not (redis_url.startswith("redis://") or redis_url.startswith("rediss://")):
        errors.append("QA_REDIS_URL must be configured (redis:// or rediss://) in production")
    else:
        parsed_redis = urlparse(redis_url)
        if parsed_redis.password is not None and _is_weak_secret(parsed_redis.password, min_len=8):
            errors.append("Production QA_REDIS_URL password must not be weak or placeholder")

    if os.getenv("QA_COOKIE_SECURE", "").strip().lower() not in {"1", "true"}:
        errors.append("QA_COOKIE_SECURE=1 is required in production")

    if not os.getenv("QA_TRUSTED_HOSTS", "").strip():
        errors.append("QA_TRUSTED_HOSTS must be explicitly configured in production")

    if not os.getenv("QA_TRUSTED_PROXIES", "").strip():
        errors.append("QA_TRUSTED_PROXIES must be explicitly configured in production")

    tls_flag = os.getenv("QA_TLS_TERMINATED", "").strip().lower() in {"1", "true"}
    cors_origins = [o.strip() for o in os.getenv("QA_CORS_ORIGINS", "").split(",") if o.strip()]
    if "*" in cors_origins:
        errors.append("Wildcard CORS origin '*' is not permitted in production")
    has_https_cors = bool(cors_origins) and all(o.startswith("https://") for o in cors_origins)
    if not (tls_flag or has_https_cors):
        errors.append("TLS termination must be confirmed via QA_TLS_TERMINATED=1 or https:// QA_CORS_ORIGINS in production")

    llm_provider = os.getenv("QA_LLM_PROVIDER", "mock").strip().casefold()
    if llm_provider == "mock":
        errors.append("QA_LLM_PROVIDER=mock is not permitted in production")
    elif llm_provider == "openai" and _is_weak_secret(os.getenv("OPENAI_API_KEY"), min_len=12):
        errors.append("OPENAI_API_KEY must be configured with a non-placeholder key in production")

    if eff.vector_backend != "pgvector":
        errors.append("QA_VECTOR_BACKEND=pgvector is required in production")

    if eff.confidence_threshold <= 0.0:
        errors.append(
            f"QA_CONFIDENCE_THRESHOLD must be > 0.0 in production (calibrated recommended value: {CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD})"
        )

    if errors:
        raise ValueError("Invalid production configuration: " + "; ".join(errors))
    return eff
