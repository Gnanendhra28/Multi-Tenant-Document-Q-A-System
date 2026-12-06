"""Strict typed LLM output validation with bounded formatting repair."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.events import event
from app.telemetry import metrics


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    answer: str
    evidence_chunk_ids: list[str] = Field(default_factory=list)
    insufficient_evidence: bool = False
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    abstention_reason: str | None = Field(default=None, max_length=200)
    cited_claims: list[str] | None = None


@dataclass
class StructuredValidationResult:
    valid: bool
    output: AnswerRequest | None = None
    repaired: bool = False
    error: str | None = None


_CODE_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.I)


class StructuredOutputValidator:
    """Validates raw LLM outputs against typed contracts and request-scoped evidence IDs."""

    @staticmethod
    def _strip_fence(raw: str) -> tuple[str, bool]:
        match = _CODE_FENCE.match(raw)
        if match:
            return match.group(1), True
        return raw, False

    def validate_raw(
        self,
        raw: str | dict,
        *,
        allowed_chunk_ids: set[str] | None = None,
        require_non_empty_answer: bool = True,
        allow_fence_repair: bool = True,
    ) -> StructuredValidationResult:
        repaired = False
        try:
            if isinstance(raw, str):
                text = raw
                if allow_fence_repair:
                    text, repaired = self._strip_fence(raw)
                payload = json.loads(text)
            elif isinstance(raw, dict):
                payload = raw
            else:
                raise TypeError("Output must be JSON string or object")

            parsed = AnswerRequest.model_validate(payload)
            if require_non_empty_answer and not parsed.insufficient_evidence and not parsed.answer.strip():
                raise ValueError("Non-abstaining answer cannot be empty")
            if allowed_chunk_ids is not None and parsed.evidence_chunk_ids:
                if len(set(parsed.evidence_chunk_ids)) != len(parsed.evidence_chunk_ids):
                    raise ValueError("Duplicate evidence_chunk_ids in model output")
                if any(cid not in allowed_chunk_ids for cid in parsed.evidence_chunk_ids):
                    raise ValueError("Model referenced unverified evidence_chunk_id")
            if parsed.insufficient_evidence and parsed.evidence_chunk_ids:
                # Abstaining answers must not assert active citations unless explicitly cleared.
                parsed = parsed.model_copy(update={"evidence_chunk_ids": []})

            event("llm_validation", valid=True, repaired=repaired)
            return StructuredValidationResult(valid=True, output=parsed, repaired=repaired)
        except (ValueError, TypeError, json.JSONDecodeError, ValidationError) as exc:
            metrics.inc("llm_validation_failures")
            err_msg = str(exc) if isinstance(exc, ValueError) else "Structured output validation failed"
            event("llm_validation", valid=False, repaired=repaired, error=err_msg[:120])
            return StructuredValidationResult(valid=False, repaired=repaired, error=err_msg)
