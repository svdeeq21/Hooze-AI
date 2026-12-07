"""Shared HTTP clients (audit HZ-031, HZ-032):
* Redis (Upstash REST): ONE client for every command, and a busy lock is polled with a growing, jittered pause (150 ms → 1 s),
  not every 150 ms (up to 133 commands per wait);
* Supabase: built once even when several callers ask at the same moment, and its connections are closed on shutdown.
Nothing here talks to a real service: Redis is a fake transport and the Supabase factory is replaced."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hooze.kernel import db as dbmod
from hooze.kernel import locks
from hooze.kernel.locks import distributed_lock


@pytest.fixture
def redis(monkeypatch):
    """A fake Upstash: `state["free_at"]` is when the other holder lets go (None = never)."""
    clock = {"t": 0.0}
    state = {"free_at": None, "down": False, "calls": [], "clients": 0, "sleeps": []}

    def handler(req: httpx.Request) -> httpx.Response:
        if state["down"]:
            raise httpx.ConnectError("unreachable")
        cmd = json.loads(req.content)
        state["calls"].append(cmd[0])
        if cmd[0] == "SET":
            free = state["free_at"] is not None and clock["t"] >= state["free_at"]
            return httpx.Response(200, json={"result": "OK" if free else None})
        return httpx.Response(200, json={"result": 1})

    real = httpx.AsyncClient

    class Counting(real):
        def __init__(self, *a, **kw):
            state["clients"] += 1
            super().__init__(*a, **kw)

    async def fake_sleep(d):
        state["sleeps"].append(d)
        clock["t"] += d

    monkeypatch.setattr(locks, "_redis_cfg", lambda: ("https://redis.test", "token"))
    monkeypatch.setattr(locks, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(locks.httpx, "AsyncClient", Counting)
    monkeypatch.setattr(locks, "_http", None)
    monkeypatch.setattr(locks, "_now", lambda: clock["t"])
    monkeypatch.setattr(locks, "_sleep", fake_sleep)
    yield state


async def test_a_lock_someone_else_holds_for_the_full_wait_costs_a_few_dozen_commands_not_133(redis):
    async with distributed_lock("t:+2348011111111", max_wait_seconds=20):
        pass                                                                   # timed out: proceeds (fail-open by design)
    sets, sleeps = redis["calls"].count("SET"), redis["sleeps"]
    assert sets <= 35, sets                                                    # it was up to 133
    assert 0.11 <= sleeps[0] <= 0.15 and max(sleeps) <= 1.0                   # starts at ~150 ms, never more than 1 s
    assert len({round(s, 4) for s in sleeps}) > 3                              # jittered, so waiters don't poll in step
    assert abs(sum(sleeps) - 20) < 1e-6                                        # and never sleeps past the deadline
    assert "EVAL" not in redis["calls"]                                        # it never held the lock, so it doesn't release it
    assert redis["clients"] == 1                                               # one client for all of it
    await locks.close_redis()


async def test_a_lock_freed_after_two_seconds_is_taken_and_released_on_the_same_client(redis):
    redis["free_at"] = 2.0
    async with distributed_lock("t:+2348022222222") as lk:
        assert lk._via_redis
    assert redis["calls"].count("SET") <= 9 and redis["calls"][-1] == "EVAL"
    async with distributed_lock("t:+2348033333333"):                          # a second turn: still the same client
        pass
    assert redis["clients"] == 1
    await locks.close_redis()
    assert locks._http is None
    async with distributed_lock("t:+2348044444444"):                          # after a close, a fresh one is made when needed
        pass
    assert redis["clients"] == 2
    await locks.close_redis()


async def test_redis_unreachable_still_fails_open_at_once(redis):
    redis["down"] = True
    async with distributed_lock("t:+2348055555555") as lk:
        assert not lk._via_redis
    assert redis["sleeps"] == []
    await locks.close_redis()


async def test_the_supabase_client_is_built_once_under_concurrency_and_closed_on_shutdown(monkeypatch):
    import supabase
    import hooze.settings
    built, closed = [], []

    class Part:
        def __init__(self, name): self.name = name
        async def aclose(self): closed.append(self.name)

    async def fake_create(url, key):
        await asyncio.sleep(0.01)                                              # slow enough that callers overlap
        c = SimpleNamespace(url=url, _postgrest=Part("postgrest"), _storage=Part("storage"))
        built.append(c)
        return c

    monkeypatch.setattr(supabase, "create_async_client", fake_create)
    monkeypatch.setattr(hooze.settings, "get_settings", lambda: SimpleNamespace(supabase_url="https://db.test", supabase_service_role_key="k"))
    monkeypatch.setattr(dbmod, "_client", None)
    monkeypatch.setattr(dbmod, "_client_lock", None)
    got = await asyncio.gather(*[dbmod.get_client() for _ in range(8)])
    assert len(built) == 1 and all(g is built[0] for g in got)
    await dbmod.close_client()
    assert closed == ["postgrest", "storage"] and dbmod._client is None
    await dbmod.close_client()                                                 # closing twice is harmless
    assert closed == ["postgrest", "storage"]
