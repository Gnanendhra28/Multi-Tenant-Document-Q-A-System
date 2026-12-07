"""Shared PostgreSQL 16 + pgvector test cluster fixture and deterministic offline /api/embed server."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4

import pytest

from app.cli import ensure_pg_runtime_role
from app.embeddings import tokens
from app.postgres import engine


def find_pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    hb = Path("/opt/homebrew/bin") / name
    return str(hb) if hb.exists() else None


def pg_bin(name: str) -> str:
    resolved = find_pg_bin(name)
    if resolved is None:
        raise FileNotFoundError(f"Missing PostgreSQL binary: {name}")
    return resolved


HAS_PG_BINARIES = all(find_pg_bin(n) is not None for n in ("initdb", "pg_ctl", "createdb", "psql"))


def deterministic_test_vector(text: str, dimension: int = 768) -> list[float]:
    """Deterministic SHA-256 token projection into R^dimension for offline CI /api/embed test serving."""
    synonyms = {
        "remuneration": "salary",
        "wage": "salary",
        "wages": "salary",
        "pay": "salary",
        "compensation": "salary",
        "holidays": "holiday",
        "vacation": "holiday",
        "pto": "holiday",
        "leave": "holiday",
        "receipts": "receipt",
        "expenses": "receipt",
        "reimbursement": "receipt",
        "reimburse": "receipt",
        "laptop": "hardware",
        "computer": "hardware",
        "device": "hardware",
        "telework": "remote",
        "home": "remote",
        "hybrid": "remote",
        "physician": "doctor",
        "medical": "doctor",
        "healthcare": "doctor",
        "health": "doctor",
        "courses": "course",
        "training": "course",
        "learning": "course",
        "tuition": "course",
        "maternity": "parental",
        "paternity": "parental",
        "newborn": "parental",
    }
    terms = tokens(text)
    vec = [0.0] * dimension
    for word, freq in Counter(terms).items():
        canonical = synonyms.get(word, word)
        digest = hashlib.sha256(canonical.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:8], "big") % dimension
        sign = 1.0 if digest[8] & 1 else -1.0
        vec[idx] += (1.0 + math.log(freq)) * sign
    norm = math.hypot(*vec)
    if not math.isfinite(norm) or norm == 0.0:
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


@dataclass
class PgDatabasePair:
    name: str
    migrator_url: str
    url: str


class PgTestServer:
    def __init__(self, host: str, port: int, runtime_pw: str):
        self.host = host
        self.port = port
        self.runtime_pw = runtime_pw

    def new_db(self, prefix: str = "qa_t") -> PgDatabasePair:
        clean = re.sub(r"[^a-z0-9_]", "_", prefix.lower())[:20]
        db_name = f"{clean}_{uuid4().hex[:10]}"
        subprocess.run(
            [
                pg_bin("createdb"),
                "-h",
                self.host,
                "-p",
                str(self.port),
                "-U",
                "qa_migrator",
                "-T",
                "qa_template",
                db_name,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        return PgDatabasePair(
            name=db_name,
            migrator_url=f"postgresql+psycopg://qa_migrator@{self.host}:{self.port}/{db_name}",
            url=f"postgresql+psycopg://qa_app:{self.runtime_pw}@{self.host}:{self.port}/{db_name}",
        )

    def drop_db(self, db_name: str) -> None:
        engine.cache_clear()
        subprocess.run(
            [
                pg_bin("psql"),
                "-h",
                self.host,
                "-p",
                str(self.port),
                "-U",
                "qa_migrator",
                "-d",
                "postgres",
                "-c",
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db_name}' AND pid <> pg_backend_pid();",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [pg_bin("dropdb"), "--if-exists", "-h", self.host, "-p", str(self.port), "-U", "qa_migrator", db_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


@pytest.fixture(scope="session")
def pg_server():
    if not HAS_PG_BINARIES:
        pytest.skip("PostgreSQL 16 binaries not available")
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = Path(tmp) / "pgdata"
        port = 55444
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run(
            [pg_bin("initdb"), "-D", str(pgdata), "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"],
            check=True,
            stdout=subprocess.DEVNULL,
            env=env,
        )
        subprocess.run(
            [
                pg_bin("pg_ctl"),
                "-D",
                str(pgdata),
                "-o",
                f"-p {port} -k {tmp} -c max_connections=120",
                "-l",
                str(Path(tmp) / "pg.log"),
                "start",
            ],
            check=True,
            env=env,
        )
        try:
            subprocess.run([pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa_template"], check=True)
            template_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/qa_template"
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                check=True,
                env=os.environ | {"QA_DATABASE_URL": template_url},
            )
            runtime_pw = secrets.token_urlsafe(16)
            ensure_pg_runtime_role(template_url, "qa_app", runtime_pw)
            yield PgTestServer("127.0.0.1", port, runtime_pw)
        finally:
            engine.cache_clear()
            subprocess.run(
                [pg_bin("pg_ctl"), "-D", str(pgdata), "stop", "-m", "immediate"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


@pytest.fixture()
def pg_db(pg_server: PgTestServer):
    db_pair = pg_server.new_db("t")
    try:
        yield db_pair
    finally:
        pg_server.drop_db(db_pair.name)


@pytest.fixture(scope="session")
def mock_ollama_url():
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            if self.path != "/api/embed":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            texts = payload.get("input", [])
            embeddings = [deterministic_test_vector(str(t), 768) for t in texts]
            body = json.dumps({"embeddings": embeddings}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _default_offline_test_ollama(request, monkeypatch, mock_ollama_url):
    if request.node.get_closest_marker("live_llm"):
        return
    monkeypatch.setenv("QA_OLLAMA_URL", mock_ollama_url)
    monkeypatch.setenv("QA_PROVIDER", "ollama")
    monkeypatch.setenv("QA_MODEL", "nomic-embed-text")
    monkeypatch.setenv("QA_DIMENSION", "768")
    monkeypatch.setenv("QA_VECTOR_BACKEND", "pgvector")
