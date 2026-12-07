"""Distributed lock + shared cache (Upstash Redis REST, in-process fallback).

Extracted from: pd + savoury `distributed_state.py` (they were byte-identical
except the key prefix — the clearest example of fork drift in the two repos).
Kept: fail-OPEN on Redis outage (a silent bot is worse than a rare double
process; DB unique constraints on provider_message_id are the real backstop).
Changed: keys are namespaced by the caller with the tenant id, so one tenant's
lock/cache can never collide with another's.
"""
from __future__ import annotations
import asyncio, random, time, uuid
from typing import Any, Optional
import httpx

from hooze.settings import get_settings

_local_locks: dict[str, list] = {}          # key -> [Lock, users]; an entry exists only while someone holds or waits for it
_local_cache: dict[str, tuple[float, str]] = {}


def _redis_cfg() -> tuple[str, str] | None:
    s = get_settings()
    return (s.upstash_redis_rest_url.rstrip("/"), s.upstash_redis_rest_token) if s.upstash_redis_rest_url and s.upstash_redis_rest_token else None


# One HTTPS client for every Redis command (audit HZ-031: a new client per command meant a new TLS handshake each time, and a
# contended lock wait polled up to 133 times). A client belongs to the event loop that made it, so a new loop gets a new one.
_http: Optional[httpx.AsyncClient] = None
_http_loop: Any = None
_transport: Optional[httpx.AsyncBaseTransport] = None   # tests plug a fake in here
_now = time.monotonic
_sleep = asyncio.sleep
POLL_FIRST_S, POLL_MAX_S = 0.15, 1.0                    # contended lock wait: 150 ms, growing to 1 s, with jitter


def _client() -> httpx.AsyncClient:
    global _http, _http_loop
    loop = asyncio.get_running_loop()
    if _http is None or _http.is_closed or _http_loop is not loop:
        _http, _http_loop = httpx.AsyncClient(timeout=5.0, transport=_transport, limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)), loop
    return _http


async def close_redis() -> None:
    """On shutdown: close the shared client's connections."""
    global _http
    c, _http = _http, None
    if c is not None:
        try:
            await c.aclose()
        except Exception:
            pass


async def _redis(*args):
    cfg = _redis_cfg()
    r = await _client().post(cfg[0], headers={"Authorization": f"Bearer {cfg[1]}"}, json=list(args))
    r.raise_for_status()
    return r.json().get("result")


def _next_wait(prev: float) -> float:
    """The next pause while someone else holds the lock: grows by ~1.6x up to 1 s, jittered so waiters don't poll in step."""
    base = min(POLL_MAX_S, max(POLL_FIRST_S, prev * 1.6))
    return base * random.uniform(0.75, 1.0)


class distributed_lock:
    def __init__(self, key: str, ttl_seconds: float = 60.0, max_wait_seconds: float = 20.0):
        self.key, self.ttl_ms, self.max_wait = f"hooze:lock:{key}", int(ttl_seconds * 1000), max_wait_seconds
        self.token, self._via_redis, self._local = uuid.uuid4().hex, False, None

    async def __aenter__(self):
        if _redis_cfg() is None:
            entry = _local_locks.setdefault(self.key, [asyncio.Lock(), 0])
            entry[1] += 1                                   # count waiters BEFORE awaiting so the entry cannot be dropped under them
            self._local = entry
            try:
                await entry[0].acquire()
            except BaseException:                           # cancelled while waiting: give the slot back and clean up
                self._release_entry()
                raise
            return self
        deadline, wait = _now() + self.max_wait, 0.0
        while _now() < deadline:
            try:
                if await _redis("SET", self.key, self.token, "NX", "PX", str(self.ttl_ms)) == "OK":
                    self._via_redis = True
                    return self
            except Exception:
                return self  # fail open
            wait = _next_wait(wait)
            await _sleep(min(wait, max(0.0, deadline - _now())))
        return self  # timeout: proceed; DB constraints backstop

    def _release_entry(self) -> None:
        entry = self._local
        entry[1] -= 1
        if entry[1] <= 0 and _local_locks.get(self.key) is entry:
            del _local_locks[self.key]                      # nobody holds or awaits it: forget it (it used to live forever, one per tenant:phone)

    async def __aexit__(self, *exc):
        if self._local is not None:
            self._local[0].release()
            self._release_entry()
        elif self._via_redis:
            try:
                await _redis("EVAL", "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", "1", self.key, self.token)
            except Exception:
                pass


_local_held: set[str] = set()


class try_lock:
    """NON-blocking mutual exclusion for jobs that must not overlap (the cron tick). `acquired` is False if another run holds it.

    Unlike `distributed_lock` this never waits and never "times out and proceeds": for a nudge/expiry sweep, running twice
    is the failure we are preventing (2026-08-13: one lead got ~20 follow-ups). Redis-unreachable still fails OPEN, consistent
    with the rest of the platform (a silent bot is worse), and every send path has its own reserve-before-send guard too.
    """
    def __init__(self, key: str, ttl_seconds: float = 600.0):
        self.key, self.ttl_ms, self.token = f"hooze:lock:{key}", int(ttl_seconds * 1000), uuid.uuid4().hex
        self.acquired, self._mode = False, None

    async def __aenter__(self):
        if _redis_cfg() is None:
            if self.key not in _local_held:
                _local_held.add(self.key)
                self.acquired, self._mode = True, "local"
            return self
        try:
            ok = await _redis("SET", self.key, self.token, "NX", "PX", str(self.ttl_ms)) == "OK"
        except Exception:
            self.acquired = True                          # fail open
            return self
        self.acquired, self._mode = ok, ("redis" if ok else None)
        return self

    async def __aexit__(self, *exc):
        if self._mode == "local":
            _local_held.discard(self.key)
        elif self._mode == "redis":
            try:
                await _redis("EVAL", "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", "1", self.key, self.token)
            except Exception:
                pass


async def cache_get(key: str) -> Optional[str]:
    k = f"hooze:cache:{key}"
    if _redis_cfg() is None:
        hit = _local_cache.get(k)
        if not hit or time.time() > hit[0]:
            _local_cache.pop(k, None)
            return None
        return hit[1]
    try:
        return await _redis("GET", k)
    except Exception:
        return None


async def cache_set(key: str, value: str, ttl_seconds: float) -> None:
    k = f"hooze:cache:{key}"
    if _redis_cfg() is None:
        _local_cache[k] = (time.time() + ttl_seconds, value)
        return
    try:
        await _redis("SET", k, value, "EX", str(int(ttl_seconds)))
    except Exception:
        pass


async def cache_delete(key: str) -> None:
    k = f"hooze:cache:{key}"
    if _redis_cfg() is None:
        _local_cache.pop(k, None)
        return
    try:
        await _redis("DEL", k)
    except Exception:
        pass
