from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from hooze.api import admin, ingest, internal, operator, portal, webchat, webhooks
from hooze.api.deps import Container, build_container
from hooze.kernel.db import close_client
from hooze.kernel.locks import close_redis
from hooze.settings import get_settings


async def check_models(c: Container) -> dict:
    """Run once in the background at start-up (audit HZ-038). Every failing model is logged as an ERROR, which alerts the operator."""
    try:
        res = await c.llm.probe(at=c.clock().isoformat())
    except Exception as e:                                           # the check itself must never take the app down
        await c.events.warn("LLM_MODEL_CHECK_CRASHED", error=str(e)[:200])
        return {}
    for r in res.get("results") or []:
        if not r["ok"]:
            await c.events.error("LLM_MODEL_CHECK_FAILED", provider=r["provider"], model=r.get("model"), error=r.get("error"))
        if r.get("embedding_ok") is False:
            await c.events.error("LLM_MODEL_CHECK_FAILED", provider=r["provider"], model=r.get("embedding_model"), kind="embedding",
                                 error=r.get("embedding_error"))
    if res.get("ok"):
        await c.events.info("LLM_MODEL_CHECK_OK", models=[r.get("model") for r in res["results"]])
    return res


def create_app(container: Optional[Container] = None) -> FastAPI:
    """Pass a container in tests; in production it is built on startup from settings."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = get_settings()
        if s.is_production:
            s.assert_production_ready()        # fail at boot with a clear message, not on first request
        app.state.container = await build_container(s)
        c = app.state.container
        task = asyncio.create_task(c.maintenance.loop()) if (s.maintenance_enabled and c.maintenance) else None
        probe = asyncio.create_task(check_models(c)) if (getattr(s, "llm_startup_check", True) and hasattr(c.llm, "probe")) else None
        if not c.alerts.sinks:
            await c.events.warn("ALERTS_NOT_CONFIGURED", note="set ALERT_WHATSAPP_NUMBERS and/or ALERT_EMAIL_TO + RESEND_API_KEY")
        try:
            yield
        finally:
            for t in (task, probe):
                if t:
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)
            for w in (c.writers or []):          # don't lose the last second of logs on a normal restart
                try:
                    await w.flush()
                except Exception:
                    pass
            await close_redis()                  # then release the shared HTTP connections (audit HZ-031/032)
            await close_client()

    app = FastAPI(title="Hooze Platform", version="0.1.0", lifespan=None if container else lifespan, docs_url=None if get_settings().is_production else "/docs")
    if container:
        app.state.container = container
    # An ALLOW-LIST, never "*" (audit M12). This was only a comment: CORS_ALLOWED_ORIGINS=* used to switch the wildcard on. Now it is dropped.
    origins = [o for o in (o.strip().rstrip("/") for o in (container.settings if container else get_settings()).cors_allowed_origins.split(",")) if o and o != "*"]

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/v1/") and "cache-control" not in h:
            h["Cache-Control"] = "no-store"          # customer conversations, phone numbers and orders must never sit in a proxy or browser cache
        return response

    if origins:     # Only the dashboard's own origin(s) may call the API from a browser.
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], max_age=600,
                           allow_headers=["x-api-key", "authorization", "content-type", "ngrok-skip-browser-warning"])
    # operator BEFORE admin: literal paths beat `{action}`. ingest = the website listings feed (server-to-server: no browser origin needs it).
    for r in (webhooks.router, webchat.router, portal.router, ingest.router, operator.router, admin.router, internal.router):
        app.include_router(r)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        """For an EXTERNAL uptime monitor (the app cannot alert you that it is down): 200 only if the database answers and the queue is sane."""
        c = app.state.container
        try:
            await c.pdb.table("tenants").select("id").limit(1).execute()
            q = await c.inbox.counts() if c.inbox else {}
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok", "queue": q}

    return app