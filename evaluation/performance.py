"""Local API benchmark. Use only a disposable database; each run creates a tenant."""
import argparse
import asyncio
from collections import defaultdict
import json
import math
import os
from time import perf_counter
from uuid import uuid4

import httpx

from app.auth import digest
from app.db import connect, create_tenant, database_path
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.jobs import process_one
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings
from evaluation._pg_eval import pg_eval_env


async def run(runtime_url, documents, concurrency, *, migrator_url=None, ollama_url=None):
    admin_url = migrator_url or runtime_url
    create_tenant(admin_url, str(uuid4()))
    token = f"bench-{uuid4()}"
    with connect(admin_url) as db:
        tenant_id = db.execute("SELECT id FROM tenants ORDER BY name DESC LIMIT 1").fetchone()[0]
        acct_id = str(uuid4())
        db.execute(
            "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password) VALUES (?,?,?,?,?,?,0)",
            (acct_id, tenant_id, f"bench-{uuid4().hex[:8]}", "unused", "company_admin", "active"),
        )
        db.execute(
            "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?,?,?,?)",
            (digest(token), tenant_id, acct_id, int(perf_counter()) + 1_800_000_000),
        )
    headers = {"Authorization": "Bearer " + token}
    settings = Settings(ollama_url=ollama_url) if ollama_url else Settings()
    ingestion = Ingestion(runtime_url, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    timings = defaultdict(list)
    errors = 0
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime_url)), base_url="http://test", headers=headers) as api:
        async def call(stage,method,url,**kwargs):
            nonlocal errors
            async with gate:
                t = perf_counter()
                result = await api.request(method,url,**kwargs)
                timings[stage].append((perf_counter()-t)*1000)
                errors += int(result.status_code >= 400)
        start = perf_counter()
        await asyncio.gather(*(call("enqueue","POST","/v1/jobs",headers={"X-Filename":f"policy-{i}.txt","content-type":"text/plain"},
                                    content=(f"Policy {i} allows {i+1} leave days. "*100).encode()) for i in range(documents)))
        t = perf_counter()
        count = 0
        while process_one(runtime_url, ingestion):
            count += 1
        worker_rate = count/(perf_counter()-t)
        for stage,method,url,kwargs in [
            ("health","GET","/health",{}),("usage","GET","/v1/usage",{}),
            ("search","POST","/v1/search",{"json":{"query":"leave days"}}),
            ("ask","POST","/v1/ask",{"json":{"question":"How many leave days?"}})]:
            await asyncio.gather(*(call(stage,method,url,**kwargs) for _ in range(documents)))
        elapsed = perf_counter()-start
    n = sum(map(len,timings.values()))
    def percentiles(values):
        values = sorted(values)
        return {f"p{q}_ms":round(values[math.ceil(q/100*len(values))-1],2) for q in (50,95)}
    return {"documents":documents,"concurrency":concurrency,"requests":n,"error_rate":errors/n,
            "requests_per_second_including_worker":round(n/elapsed,2),"worker_jobs_per_second":round(worker_rate,2),
            "latency":{stage:percentiles(values) for stage,values in timings.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--configured-db",action="store_true",help="Use the configured disposable DB, drain its queue")
    parser.add_argument("--documents",type=int,default=24)
    parser.add_argument("--concurrency",type=int,default=4)
    args = parser.parse_args()
    if min(args.documents,args.concurrency)<1:
        parser.error("Positive workload sizes required")
    if args.configured_db:
        migrator_url = os.getenv("QA_MIGRATOR_DATABASE_URL") or database_path()
        print(json.dumps(asyncio.run(run(database_path(), args.documents, args.concurrency, migrator_url=migrator_url)), indent=2))
    else:
        with pg_eval_env() as env:
            print(json.dumps(asyncio.run(run(env.runtime_url, args.documents, args.concurrency, migrator_url=env.migrator_url, ollama_url=env.ollama_url)), indent=2))
