"""Ephemeral PostgreSQL 16 + pgvector + /api/embed test server helper for offline evaluation scripts."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading

from app.cli import ensure_pg_runtime_role
from app.embeddings import tokens
from app.postgres import engine


def _find_pg_bin(name: str) -> str:
    found = shutil.which(name) or (str(Path("/opt/homebrew/bin") / name) if (Path("/opt/homebrew/bin") / name).exists() else None)
    if not found:
        raise FileNotFoundError(f"PostgreSQL binary not found: {name}")
    return found


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _deterministic_embed(text: str, dimension: int = 768) -> list[float]:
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
class EvalEnv:
    migrator_url: str
    runtime_url: str
    ollama_url: str


@contextmanager
def pg_eval_env(*, live_ollama: bool = False):
    server = None
    if not live_ollama:
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                if self.path != "/api/embed":
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                texts = json.loads(raw.decode("utf-8")).get("input", [])
                body = json.dumps({"embeddings": [_deterministic_embed(str(t), 768) for t in texts]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        ollama_url = f"http://127.0.0.1:{server.server_port}"
    else:
        ollama_url = os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434")

    with TemporaryDirectory() as tmp:
        pgdata = str(Path(tmp) / "pgdata")
        port = _free_port()
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([_find_pg_bin("initdb"), "-D", pgdata, "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([_find_pg_bin("pg_ctl"), "-D", pgdata, "-o", f"-p {port} -k {tmp}", "-l", str(Path(tmp) / "pg.log"), "start"], check=True, stdout=subprocess.DEVNULL, env=env)
        try:
            subprocess.run([_find_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa_eval"], check=True, stdout=subprocess.DEVNULL)
            migrator_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/qa_eval"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url}, stdout=subprocess.DEVNULL)
            runtime_pw = secrets.token_urlsafe(16)
            ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/qa_eval"
            prev_ollama = os.environ.get("QA_OLLAMA_URL")
            os.environ["QA_OLLAMA_URL"] = ollama_url
            try:
                yield EvalEnv(migrator_url=migrator_url, runtime_url=runtime_url, ollama_url=ollama_url)
            finally:
                if prev_ollama is None:
                    os.environ.pop("QA_OLLAMA_URL", None)
                else:
                    os.environ["QA_OLLAMA_URL"] = prev_ollama
        finally:
            engine.cache_clear()
            subprocess.run([_find_pg_bin("pg_ctl"), "-D", pgdata, "stop", "-m", "immediate"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if server is not None:
                server.shutdown()
                server.server_close()
