"""Local API benchmark. Use only a disposable database; each run creates a tenant."""
import argparse
import asyncio
from collections import defaultdict
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import httpx

from app.db import create_tenant, database_path, migrate
from app.embeddings import LocalEncoder
from app.ingestion import Ingestion
from app.jobs import process_one
from app.main import create_app
from app.retrieval import SQLiteIndex
from app.settings import Settings


async def run(path, documents, concurrency):
    migrate(path)
    token = create_tenant(path,str(uuid4()))
    headers = {"Authorization":"Bearer "+token}
    settings = Settings()
    ingestion = Ingestion(path,LocalEncoder(settings),settings,SQLiteIndex())
    timings = defaultdict(list)
    errors = 0
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(path)),base_url="http://test",headers=headers) as api:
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
        while process_one(path,ingestion):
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
    with TemporaryDirectory() as root:
        path = database_path() if args.configured_db else Path(root)/"bench.db"
        print(json.dumps(asyncio.run(run(path,args.documents,args.concurrency)),indent=2))
