import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.db import connect, create_tenant, digest, migrate
from app.embeddings import OllamaEncoder, embed_batches
from app.extraction import PipelineError
from app.ingestion import Ingestion
from app.main import create_app
from app.retrieval import PgVectorIndex, Retrieval, bm25
from app.settings import Settings
from test_extraction import sample_pdf


@pytest.fixture
def platform(pg_db):
    import secrets
    import time
    migrate(pg_db.migrator_url)
    keys, tenants = [], []
    for name in ("Acme", "Brook"):
        create_tenant(pg_db.migrator_url, name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(pg_db.migrator_url) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
            db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
            tenants.append(tid)
            keys.append(tok)
    return pg_db.url, keys, tenants


def test_api_isolation(platform):
    path, keys, _ = platform
    a, b = [{"Authorization": "Bearer " + key} for key in keys]
    api = create_app(path, settings=Settings(max_bytes=2048))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            async def upload(headers, name, data, mime):
                return await c.post("/v1/uploads", headers=headers | {"X-Filename": name, "Content-Type": mime},
                                    content=data)
            pdf = sample_pdf()
            saved = await upload(a, "two.pdf", pdf, "application/pdf")
            assert saved.status_code == 201 and saved.json()["chunks"] == 2
            doc = saved.json()["document_id"]
            prefix = "/v1/documents/" + doc
            assert (await upload(a, "copy.pdf", pdf, "application/pdf")).status_code == 409
            assert (await upload({}, "two.pdf", pdf, "application/pdf")).status_code == 401
            assert (await upload(b, "x.txt", b"secret pay rate", "text/plain")).status_code == 201
            assert (await upload(b, "x.txt", b" ", "text/plain")).status_code == 422
            assert (await upload(b, "x.txt", b"x"*2049, "text/plain")).status_code == 413
            assert (await upload(b, "x.exe", b"x", "text/plain")).status_code == 415
            assert (await c.get(prefix, headers=a)).json()["text"] == "First\fSecond"
            meta = (await c.get(prefix + "/metadata", headers=a)).json()
            assert meta["metadata"]["title"] == "Handbook"
            assert meta["page_count"] == 2
            for suffix in ("", "/metadata", "/status"):
                foreign = await c.get(prefix + suffix, headers=b)
                absent = await c.get("/v1/documents/" + str(uuid4()) + suffix, headers=b)
                assert foreign.status_code == absent.status_code == 404
                assert foreign.json() == absent.json()
            assert (await c.post(prefix + "/index", headers=b)).status_code == 404
            assert doc not in [d["id"] for d in (await c.get("/v1/documents", headers=b)).json()]
            for method in ("bm25", "hybrid", "dense"):
                res = await c.post("/v1/search", headers=a, json={"query": "Second", "method": method})
                assert res.status_code == 200 and res.headers["x-request-id"]
                hits = res.json()
                assert hits[0]["page"] == 2 and all(h["document_id"] == doc for h in hits)
                other = await c.post("/v1/search", headers=b, json={"query": "secret", "method": method})
                assert all(h["document_id"] != doc for h in other.json())
            assert (await upload(b, "same.pdf", pdf, "application/pdf")).status_code == 201
            for bad in ({"query": " "}, {"query": "x", "tenant_id": "other"},
                        {"query": "x", "k": 10, "candidates": 1}):
                assert (await c.post("/v1/search", headers=a, json=bad)).status_code == 422

    asyncio.run(run())


def test_alembic_migration_and_index_existing(pg_db):
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "original")
    with connect(pg_db.migrator_url) as db:
        tenant = db.execute("SELECT id FROM tenants WHERE name=?", ("original",)).fetchone()[0]
    doc = str(uuid4())
    with connect(pg_db.url, tenant_id=tenant) as db:
        db.execute("INSERT INTO documents(id,tenant_id,title) VALUES (?,?,?)", (doc, tenant, "Handbook"))
        db.execute("INSERT INTO chunks(tenant_id,document_id,position,content) VALUES (?,?,0,?)", (tenant, doc, "vacation policy"))
    migrate(pg_db.migrator_url)
    s = Settings()
    index = PgVectorIndex(s.dimension)
    provider = OllamaEncoder(s)
    ingest = Ingestion(pg_db.url, provider, s, index)
    assert ingest.metadata(tenant, doc)["status"] == "unindexed"
    ingest.index_existing(tenant, doc)
    search = Retrieval(pg_db.url, provider, s, index)
    assert search.search(tenant, "holiday", "dense")[0]["document_id"] == doc


def test_storage_scope(platform):
    path, _, (a, b) = platform
    s = Settings()
    index = PgVectorIndex(s.dimension)
    provider = OllamaEncoder(s)
    ing = Ingestion(path, provider, s, index)
    ing.upload(a, "public.txt", "text/plain", b"salary policy")
    with connect(path, tenant_id=a) as db:
        original = bm25(db, a, "salary", 5)
    ing.upload(b, "private.txt", "text/plain", b"salary salary classified")
    with connect(path, tenant_id=a) as db:
        assert bm25(db, a, "classified", 5) == []
        assert bm25(db, a, "salary", 5) == original
        vector, = embed_batches(provider, s, ["classified"])
        assert {pid for pid, _ in index.dense(db, a, provider.identity, vector, 20)} == {original[0][0]}
    with connect(path, tenant_id=b) as db:
        foreign_id = bm25(db, b, "classified", 5)[0][0]
    with connect(path, tenant_id=a) as db:
        with pytest.raises(psycopg.IntegrityError):
            db.execute("INSERT INTO postings VALUES (?, 'foreign', ?, 1)", (a, foreign_id))


def test_partial_failure_rolls_back(platform):
    path, _, (tenant, _) = platform
    s = Settings(chunk_size=32, overlap=0, batch_size=1)
    class Partial:
        identity = f"mock:test:{s.dimension}"
        calls = 0
        def embed(self, texts):
            self.calls += 1
            return [[1.0] * s.dimension] if self.calls == 1 else []
    class BrokenIndex(PgVectorIndex):
        def write(self, db, tenant, doc, passages, vectors):
            super().write(db, tenant, doc, passages, vectors)
            raise RuntimeError("interrupted")
    for provider, index, error in [(Partial(), PgVectorIndex(s.dimension), PipelineError),
                                   (OllamaEncoder(s), BrokenIndex(s.dimension), RuntimeError)]:
        with pytest.raises(error):
            Ingestion(path, provider, s, index).upload(tenant, "x.txt", "text/plain", b"text " * 30)
        with connect(path, tenant_id=tenant) as db:
            for table in ("documents", "chunks", "ingestion", "passages", "postings"):
                assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_duplicate_race(platform):
    path, _, (tenant, _) = platform
    s = Settings()
    ing = Ingestion(path, OllamaEncoder(s), s, PgVectorIndex(s.dimension))
    def upload(i):
        try:
            ing.upload(tenant, f"{i}.txt", "text/plain", b"same")
            return 201
        except PipelineError as exc:
            return exc.status
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(upload, range(2))) == [201, 409]


def test_streamed_body_limit_and_private_logs(platform, caplog):
    path, keys, _ = platform
    caplog.set_level("INFO", logger="uvicorn.error.phase2")
    api = create_app(path, settings=Settings(max_bytes=16))
    headers = {"Authorization": "Bearer " + keys[0], "X-Filename": "private-name.txt",
               "Content-Type": "text/plain"}
    async def pieces():
        yield b"0123456789"
        yield b"0123456789"
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            assert (await c.post("/v1/uploads", headers=headers, content=pieces())).status_code == 413
            res = await c.post("/v1/uploads", headers=headers, content=b"private contents")
            assert res.status_code == 201
            assert res.headers["x-request-id"] in caplog.text
    asyncio.run(run())
    assert keys[0] not in caplog.text and "private contents" not in caplog.text
    assert "private-name.txt" not in caplog.text
