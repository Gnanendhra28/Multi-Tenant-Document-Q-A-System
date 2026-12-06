from collections import defaultdict, deque
import os
from functools import lru_cache
import threading
import time

from fastapi import HTTPException
from redis import Redis, RedisError
from app.events import timer

_AUTH_WINDOW_LOCK = threading.Lock()
_AUTH_WINDOWS: dict[str, deque[float]] = defaultdict(deque)


_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def client_ip_digest(request) -> str:
    """Derive rate-limit key from peer IP, trusting X-Forwarded-For only from loopback or configured proxies."""
    from app.db import digest

    peer = request.client.host if getattr(request, "client", None) else ""
    trusted_env = {h.strip() for h in os.getenv("QA_TRUSTED_PROXIES", "").split(",") if h.strip()}
    forwarded = request.headers.get("x-forwarded-for", "") if (peer in _LOOPBACK_PEERS or peer in trusted_env or not peer) else ""
    ip = forwarded.split(",")[0].strip() if forwarded else (peer or "unknown")
    return digest(ip or "unknown")


def reset_auth_rate_limits() -> None:
    with _AUTH_WINDOW_LOCK:
        _AUTH_WINDOWS.clear()


@lru_cache
def client():
    url = os.getenv("QA_REDIS_URL")
    return Redis.from_url(url,socket_timeout=1,socket_connect_timeout=1,decode_responses=True) if url else None


def close_redis_client() -> None:
    """Close cached Redis client and disconnect its connection pool cleanly."""
    try:
        if client.cache_info().currsize > 0:
            store = client()
            if store is not None:
                try:
                    store.close()
                finally:
                    pool = getattr(store, "connection_pool", None)
                    if pool is not None:
                        pool.disconnect()
    except Exception:
        pass
    finally:
        client.cache_clear()


def limit_auth(scope: str, key: str, *, max_attempts: int | None = None, window_seconds: int = 60) -> None:
    """Enforce brute-force throttling on login, invite redemption, and tenant-key exchange."""
    limit_val = max_attempts if max_attempts is not None else max(1, int(os.getenv("QA_AUTH_RATE_LIMIT", "20")))
    store = client()
    bucket = f"qa:authlimit:{scope}:{key}"
    if store is not None:
        script = """
        local n = redis.call('INCR',KEYS[1])
        if n == 1 then redis.call('EXPIRE',KEYS[1],tonumber(ARGV[1])) end
        return n
        """
        try:
            with timer("redis_auth_limit"):
                if store.eval(script, 1, bucket, str(window_seconds)) > limit_val:
                    raise HTTPException(429, "Too many authentication attempts. Try again later.", headers={"Retry-After": str(window_seconds)})
            return
        except RedisError:
            raise HTTPException(503, "Rate limiter unavailable") from None

    now = time.monotonic()
    cutoff = now - window_seconds
    with _AUTH_WINDOW_LOCK:
        if len(_AUTH_WINDOWS) > 4096:
            stale = [k for k, dq in _AUTH_WINDOWS.items() if not dq or dq[-1] < cutoff]
            for k in stale:
                del _AUTH_WINDOWS[k]
        dq = _AUTH_WINDOWS[bucket]
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit_val:
            raise HTTPException(429, "Too many authentication attempts. Try again later.", headers={"Retry-After": str(window_seconds)})
        dq.append(now)


def limit(tenant, actor):
    store = client()
    if store is None:
        return
    script = """
    local n = redis.call('INCR',KEYS[1])
    if n == 1 then redis.call('EXPIRE',KEYS[1],60) end
    return n
    """
    try:
        with timer("redis_limit"):
            for key in (f"qa:limit:{tenant}:all", f"qa:limit:{tenant}:{actor}:user"):
                if store.eval(script,1,key) > int(os.getenv("QA_RATE_LIMIT","600")):
                    raise HTTPException(429,"Rate limit exceeded",headers={"Retry-After":"60"})
    except RedisError:
        raise HTTPException(503,"Rate limiter unavailable") from None


def usage(path, tenant):
    """Cache aggregate counts only. Monotonic corpus_version + document/index counts version the key."""
    from app.db import connect, get_corpus_version
    import json
    store = client()
    with connect(path, tenant_id=tenant) as db:
        corpus_ver = get_corpus_version(db, tenant)
        docs, indexes = db.execute("""SELECT (SELECT count(*) FROM documents WHERE tenant_id=?),
                                    (SELECT count(*) FROM ingestion WHERE tenant_id=?)""",(tenant,tenant)).fetchone()
        key = f"qa:usage:{tenant}:{corpus_ver}:{docs}:{indexes}"
        try:
            cached = store.get(key) if store else None
            if cached:
                return json.loads(cached)
        except RedisError:
            pass
        chunks = db.execute("SELECT count(*) FROM passages WHERE tenant_id=?",(tenant,)).fetchone()[0]
    result = {"documents":docs,"indexed":indexes,"passages":chunks}
    if store:
        try:
            store.setex(key,int(os.getenv("QA_CACHE_TTL","60")),json.dumps(result))
        except RedisError:
            pass
    return result
