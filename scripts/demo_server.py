"""Run the REAL API on seeded, in-memory demo data. No Supabase, Evolution, Paystack or LLM keys needed.

    python -m scripts.demo_server          # http://127.0.0.1:8000   operator key: demo-key

It also seeds "Lagos Homes & Co", a real-estate agency on live listings with one portal account per role (owner / admin / agent /
viewer; the e-mails and passwords are printed at start-up: in-memory demo accounts only) and a few real conversations that produced
leads, an inspection request, a confirmed inspection and a hand-off.

Purpose: click through the dashboard (and develop it) safely. Everything resets when you stop it. Sends go to a recording fake, so
"reply as human" / "mark ready" appear in the history but nothing is sent anywhere. NEVER point production traffic at this.
"""
import asyncio
import os
import re

import uvicorn

from hooze.api.app import create_app
from hooze.api.deps import Container
from hooze.media.storage import MemoryMediaStorage
from hooze.alerts import AlertManager, Sink
from hooze.runtime.inbox import Inbox
from hooze.runtime.maintenance import Maintenance
from hooze.security import Vault
from hooze.settings import Settings
from hooze.runtime.models import Action, Interpretation
from tests.conftest import food_config, make_world, realestate_config
from tests.portal_world import EMAILS, PASSWORDS, lagos_config, seed_portal
from tests.fakes import Clock, FakeDB
from tests.test_api import HybridFactory
from tests.test_capabilities import _request
from tests.test_ordering import _pending

class ConsoleSink(Sink):
    """Demo alert destination: prints instead of messaging anyone."""
    name = "console"
    def describe(self): return "Console (demo)"
    async def send(self, title, body): print(f"\n  [ALERT] {body}\n", flush=True)


DEMO_KEY = os.environ.get("DEMO_KEY", "demo-key")
PORT = int(os.environ.get("DEMO_PORT", "8000"))


def _ref(system: str, title: str) -> str:
    m = re.search(r"\[(L\d+)\] " + re.escape(title), system)
    return m.group(1) if m else ""


async def seed_agency(w) -> None:
    """Portal demo data produced by the REAL pipeline (scripted model): leads, a request, a confirmed inspection, a hand-off."""
    w.seed = await seed_portal(w)

    async def turn(phone: str, name: str, text: str, *script) -> None:
        w.clock.advance(seconds=50)
        w.llm.script[:] = list(script)
        await w.send(text, phone, name=name)
        w.llm.script.clear()                       # never let an unused scripted answer leak into another customer's turn

    say = lambda reply, *actions: Interpretation(reply=reply, actions=[Action(function=f, args=a) for f, a in actions])
    chidi, amaka, tunde = "2348031110001", "2348031110002", "2348031110003"
    await turn(chidi, "Chidi Okafor", "Hi, I want to rent a 3 bedroom flat in Lekki, my budget is 5m",
               say("I have two good options: 3-Bed Flat, Admiralty Road in Lekki Phase 1 (₦4.5m a year), and 3-Bed Terrace, Abraham Adesanya in Ajah "
                   "(₦3.8m a year: close to Lekki rather than in it, and a terrace rather than a flat). Would you like to see either?"))
    await turn(chidi, "Chidi Okafor", "Show me the first one",
               lambda s, p: say("Here it is!", ("share_listing", {"ref": _ref(s, "3-Bed Flat, Admiralty Road")})))
    await turn(chidi, "Chidi Okafor", "Nice. Can I inspect it on Saturday at 11am?", say("", ("request_booking", {"preferred_time": "Saturday 11am"})))

    await turn(amaka, "Amaka Eze", "Good afternoon. I'm looking to buy a 4 bedroom duplex in Lekki Phase 1, budget around 300 million",
               say("Good afternoon Amaka! The 4-Bed Detached Duplex, Lekki Phase 1 is listed at ₦250m with Governor's consent. Shall I send the details?"))
    await turn(amaka, "Amaka Eze", "I'd rather speak to a person about payment plans please")       # the hand-off gate: no model call

    await turn(tunde, "Tunde Bello", "Hello, I need a 2 bedroom flat for rent in Yaba under 3m",
               say("The 2-Bed Flat, Alagomeji in Yaba is ₦2.2m a year and available now. Would you like to see it?"))
    await turn(tunde, "Tunde Bello", "Yes please, Friday afternoon works", say("", ("request_booking", {"subject": "2-Bed Flat, Alagomeji", "preferred_time": "Friday 3pm"})))
    booking = [b for b in w.db.rows("bookings") if b["tenant_id"] == w.tid and b["subject"] == "2-Bed Flat, Alagomeji"][0]
    agent = w.seed["users"]["agent"]["id"]
    await w.cap("booking").schedule(booking["id"], "2026-09-26T10:00:00+01:00", 60, agent, "Keys with the caretaker", reschedule=False, check_hours=True)
    await turn("2348031110004", "Bisi", "Hello")


async def build() -> Container:
    clock, db = Clock(), FakeDB(Clock())
    db.clock = clock
    re_w = await make_world(realestate_config(), tenant_name="praise-dynasty", db=db, clock=clock)
    food_w = await make_world(food_config(), tenant_name="spud-box", db=db, clock=clock)
    agency_w = await make_world(lagos_config(), tenant_name="lagos-homes", db=db, clock=clock)
    await seed_agency(agency_w)
    await _request(re_w)                      # a pending inspection booking
    await _pending(food_w)                    # an order awaiting payment
    ref = db.rows("payments")[0]["reference"]
    await food_w.cap("ordering").confirm_payment(ref, {"status": "success", "amount_minor": 9_000_00})   # ...which then gets paid
    for sev, ev, tid, msg in [("WARNING", "LLM_PROVIDER_FAILED", re_w.tid, "gemini 503"), ("INFO", "TURN_COMPLETED", re_w.tid, ""),
                              ("ERROR", "PAYMENT_UNKNOWN_REFERENCE", food_w.tid, "ref not found")]:
        await re_w.pdb.table("events").insert({"severity": sev, "event": ev, "tenant_id": tid, "metadata": {"note": msg}}).execute()

    # a message the queue gave up on, so the dashboard's Retry button has something to show (its payload is a non-message event, so a retry completes)
    await re_w.pdb.table("inbound_events").insert({"tenant_id": re_w.tid, "channel_id": re_w.channel["id"], "provider_message_id": "DEMO-FAILED", "payload": {"event": "connection.update"},
                                                   "status": "failed", "attempts": 5, "last_error": "boom: database timeout", "finished_at": clock().isoformat()}).execute()

    async def payments_for(tid): return food_w.payments
    settings = Settings(_env_file=None, app_env="development", platform_admin_key=DEMO_KEY, internal_cron_secret="demo-cron", public_base_url=f"http://127.0.0.1:{PORT}",
                        cors_allowed_origins="http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173")
    adapters = HybridFactory(re_w.adapter)
    inbox = Inbox(re_w.pdb, re_w.pipeline, adapters, re_w.events, settings, clock)
    alerts = AlertManager([ConsoleSink()], clock, inline=True)
    alerts.bus = re_w.events
    return Container(settings=settings, pdb=re_w.pdb, llm=re_w.llm, events=re_w.events, adapters=adapters, configs=re_w.configs, pipeline=re_w.pipeline,
                     vault=Vault(Vault.generate_key()), payments_for=payments_for, clock=clock, inbox=inbox, alerts=alerts, maintenance=Maintenance(inbox, re_w.pdb, adapters, re_w.events, settings, clock, configs=re_w.configs),
                     media=MemoryMediaStorage(base=f"http://127.0.0.1:{PORT}/demo-media"))      # demo only: served from memory by the route in make_app()


async def make_app():
    """The demo app. Its in-memory storage hands out links, so this serves those bytes back; otherwise an uploaded photo's link is dead."""
    import hmac
    from fastapi import Header, HTTPException, Response
    container = await build()
    app = create_app(container)

    @app.post("/demo/reset")
    async def demo_reset(x_api_key: str = Header("")):
        """Put the demo back exactly as it started (fresh seeded data, fresh clock). The UI tests call this before each test file, so what one
        file changes can never decide whether the next one passes (audit HZ-036). Demo server only: it does not exist in the real API."""
        if not hmac.compare_digest(x_api_key.encode(), DEMO_KEY.encode()):
            raise HTTPException(401, "operator key required")
        fresh = await build()
        for k, v in vars(fresh).items():             # every route reads the container per request, so swapping its parts resets them all
            setattr(container, k, v)
        return {"reset": True}

    @app.get("/demo-media/{path:path}")
    async def demo_media(path: str):
        stored = container.media.files.get(path)
        if stored is None:
            raise HTTPException(404, "not found")
        data, content_type = stored
        return Response(content=data, media_type=content_type, headers={"cache-control": "no-store"})

    @app.get("/demo-media-private/{path:path}")
    async def demo_media_private(path: str, exp: str = "", sig: str = ""):
        stored = container.media.open_signed(path, exp, sig)          # a team-only document: only through a valid, unexpired signed link
        if stored is None:
            raise HTTPException(403, "This link has expired. Open the document again from the portal.")
        data, content_type = stored
        return Response(content=data, media_type=content_type, headers={"cache-control": "no-store"})
    return app


async def main():
    app = await make_app()
    print(f"\n  DEMO API  http://127.0.0.1:{PORT}   operator key: {DEMO_KEY}", flush=True)
    print("  Agency portal demo accounts (in-memory, Lagos Homes & Co):", flush=True)
    for role, pw in PASSWORDS.items():
        print(f"    {role:<7} {EMAILS[role]:<28} {pw}", flush=True)
    print(flush=True)
    await uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")).serve()


if __name__ == "__main__":
    asyncio.run(main())
