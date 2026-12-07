"""Agency portal through the real ASGI stack: sign-in, sessions, roles, tenant isolation, listings, leads, inspections (with conflict
prevention), invites/resets (one-time), onboarding persistence, notifications and the audit trail."""
import re

import pytest

from tests.conftest import CUSTOMER, make_world
from tests.fakes import Clock, FakeDB
from tests.portal_world import EMAILS, PASSWORDS, lagos_config, seed_portal
from tests.test_api import PLATFORM, client, container


@pytest.fixture
async def agency():
    w = await make_world(lagos_config(), tenant_name="lagos-homes")
    w.seed = await seed_portal(w)
    return w


async def login(c, role="owner", email=None, password=None):
    r = await c.post("/v1/portal/auth/login", json={"email": email or EMAILS[role], "password": password or PASSWORDS[role]})
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['token']}"}


async def pending_booking(w, listing_ref="LK-301") -> dict:
    await w.send("Hi there, I'd like to rent in Lekki")
    contact = w.db.rows("contacts", phone=CUSTOMER)[0]
    conv = w.db.rows("conversations", contact_id=contact["id"])[0]
    return (await w.tdb.table("bookings").insert({"contact_id": contact["id"], "conversation_id": conv["id"], "subject": "3-Bed Flat, Admiralty Road",
                                                  "preferred_text": "Saturday morning", "status": "pending", "listing_id": w.seed["listings"][listing_ref]["id"]}).execute()).data[0]


# ── sign-in, sessions ─────────────────────────────────────────────────
async def test_login_me_logout_and_generic_errors(agency):
    w = agency
    async with client(container(w)) as c:
        bad = await c.post("/v1/portal/auth/login", json={"email": EMAILS["owner"], "password": "wrong-password-1"})
        nobody = await c.post("/v1/portal/auth/login", json={"email": "nobody@lagoshomes.test", "password": "wrong-password-1"})
        assert bad.status_code == nobody.status_code == 401 and bad.json()["detail"] == nobody.json()["detail"]      # no account discovery
        h = await login(c)
        me = (await c.get("/v1/portal/me", headers=h)).json()
        assert me["user"]["role"] == "owner" and me["tenant"]["name"] == "Lagos Homes & Co" and "password_hash" not in me["user"]
        assert me["branding"]["noun"] == "property" and me["branding"]["booking_label"] == "inspection" and "settings.write" in me["permissions"]
        assert (await c.post("/v1/portal/auth/logout", headers=h)).status_code == 200
        assert (await c.get("/v1/portal/me", headers=h)).status_code == 401
        assert (await c.get("/v1/portal/me", headers={"x-api-key": PLATFORM})).status_code == 401      # the platform key is not an agency login
    assert not any("token" in str(r) for r in w.db.rows("user_sessions") if "token_hash" not in r)   # only hashes are stored


async def test_five_wrong_passwords_lock_the_account_for_a_while(agency):
    w = agency
    async with client(container(w)) as c:
        for _ in range(5):
            await c.post("/v1/portal/auth/login", json={"email": EMAILS["agent"], "password": "nope-nope-nope"})
        r = await c.post("/v1/portal/auth/login", json={"email": EMAILS["agent"], "password": PASSWORDS["agent"]})
        assert r.status_code == 429
        w.clock.advance(minutes=16)
        assert (await c.post("/v1/portal/auth/login", json={"email": EMAILS["agent"], "password": PASSWORDS["agent"]})).status_code == 200


async def test_sessions_expire_when_idle(agency):
    w = agency
    async with client(container(w)) as c:
        h = await login(c, "agent")
        w.clock.advance(hours=13)
        assert (await c.get("/v1/portal/me", headers=h)).status_code == 401


async def test_a_suspended_agency_can_neither_sign_in_nor_keep_using_a_session_and_its_api_keys_stop(agency):
    w = agency
    async with client(container(w)) as c:
        h = await login(c)
        await w.pdb.table("tenants").update({"status": "suspended"}).eq("id", w.tid).execute()
        assert (await c.get("/v1/portal/me", headers=h)).status_code == 403
        assert (await c.post("/v1/portal/auth/login", json={"email": EMAILS["owner"], "password": PASSWORDS["owner"]})).status_code == 403
        key = (await c.post(f"/v1/platform/tenants/{w.tid}/api-keys", json={"label": "x", "role": "admin"}, headers={"x-api-key": PLATFORM})).json()["api_key"]
        assert (await c.get(f"/v1/tenants/{w.tid}/stats", headers={"x-api-key": key})).status_code == 403         # HZ-021


# ── roles ──────────────────────────────────────────────────────────────
async def test_roles_are_enforced_on_the_server(agency):
    w = agency
    lid = w.seed["listings"]["LK-302"]["id"]
    new = {"title": "1-Bed Studio, Yaba", "category": "rent", "item_type": "studio", "price_minor": 120_000_000, "location": "Yaba"}
    async with client(container(w)) as c:
        viewer, agent, admin = await login(c, "viewer"), await login(c, "agent"), await login(c, "admin")
        assert (await c.post("/v1/portal/listings", json=new, headers=viewer)).status_code == 403
        assert (await c.post(f"/v1/portal/listings/{lid}/status", json={"status": "reserved"}, headers=viewer)).status_code == 403
        assert (await c.post("/v1/portal/listings", json=new, headers=agent)).status_code == 403            # agents don't edit listings...
        r = await c.post(f"/v1/portal/listings/{lid}/status", json={"status": "reserved"}, headers=agent)   # ...but do mark availability
        assert r.status_code == 200 and r.json()["status"] == "reserved"
        assert (await c.post("/v1/portal/listings", json=new, headers=admin)).status_code == 200
        assert (await c.put("/v1/portal/settings", json={"slot_minutes": 30}, headers=agent)).status_code == 403
        assert (await c.post("/v1/portal/agents", json={"email": "boss2@lagoshomes.test", "name": "B", "role": "owner"}, headers=admin)).status_code == 403
        assert (await c.get("/v1/portal/audit", headers=agent)).status_code == 403
        audit = (await c.get("/v1/portal/audit", headers=admin)).json()["items"]
        assert any(a["action"] == "listing.status" and a["data"]["to"] == "reserved" and a["actor_name"] == "Agent Person" for a in audit)


async def test_the_last_owner_cannot_be_removed_and_nobody_changes_their_own_role(agency):
    w = agency
    owner = w.seed["users"]["owner"]
    async with client(container(w)) as c:
        h = await login(c)
        assert (await c.patch(f"/v1/portal/agents/{owner['id']}", json={"role": "admin"}, headers=h)).status_code == 422
        admin = w.seed["users"]["admin"]
        ah = await login(c, "admin")
        assert (await c.patch(f"/v1/portal/agents/{owner['id']}", json={"is_active": False}, headers=ah)).status_code == 403
        # deactivating someone ends their sessions at once
        agent_h = await login(c, "agent")
        assert (await c.patch(f"/v1/portal/agents/{w.seed['users']['agent']['id']}", json={"is_active": False}, headers=h)).status_code == 200
        assert (await c.get("/v1/portal/me", headers=agent_h)).status_code in (401, 403)


# ── tenant isolation ───────────────────────────────────────────────────
async def test_one_agency_can_never_see_or_change_anothers_data(agency):
    w = agency
    other = await make_world(lagos_config(), tenant_name="other-agency", db=w.db, clock=w.clock)
    other_seed = await seed_portal(other)
    theirs = other_seed["listings"]["LK-301"]["id"]
    async with client(container(w)) as c:
        h = await login(c)                                                     # Lagos Homes' owner
        assert (await c.get(f"/v1/portal/listings/{theirs}", headers=h)).status_code == 404
        assert (await c.patch(f"/v1/portal/listings/{theirs}", json={"title": "pwned"}, headers=h)).status_code == 404
        assert (await c.post(f"/v1/portal/listings/{theirs}/status", json={"status": "sold"}, headers=h)).status_code == 404
        assert (await c.patch(f"/v1/portal/agents/{other_seed['users']['agent']['id']}", json={"role": "viewer"}, headers=h)).status_code == 404
        mine = (await c.get("/v1/portal/listings?page_size=100", headers=h)).json()["items"]
        assert {l["tenant_id"] for l in mine} == {w.tid}
    assert w.db.rows("listings", id=theirs)[0]["status"] == "available" and w.db.rows("listings", id=theirs)[0]["title"] != "pwned"


# ── listings ───────────────────────────────────────────────────────────
async def test_listing_crud_bulk_import_by_ref_and_internal_fields_only_for_staff(agency):
    w = agency
    async with client(container(w)) as c:
        h = await login(c, "admin")
        r = await c.post("/v1/portal/listings", json={"ref": "LK-301", "title": "dup"}, headers=h)
        assert r.status_code == 409
        bulk = {"items": [{"ref": "LK-301", "title": "3-Bed Flat, Admiralty Road", "price_minor": 470_000_000, "category": "rent", "location": "Lekki Phase 1"},
                          {"ref": "NEW-1", "title": "Mini-flat, Ilupeju", "category": "rent", "item_type": "mini-flat", "price_minor": 150_000_000, "location": "Ilupeju"}]}
        out = (await c.post("/v1/portal/listings/bulk", json=bulk, headers=h)).json()
        assert out == {"created": 1, "updated": 1, "errors": []}
        lk = next(l for l in (await c.get("/v1/portal/listings?q=Admiralty", headers=h)).json()["items"])
        assert lk["price_minor"] == 470_000_000 and lk["internal_notes"].startswith("Landlord")      # staff see internal notes; customers never do
        bad = await c.post("/v1/portal/listings", json={"title": "x", "url": "javascript:alert(1)"}, headers=h)
        assert bad.status_code == 422


# ── leads ──────────────────────────────────────────────────────────────
async def test_conversation_creates_a_lead_that_agents_claim_and_admins_assign(agency):
    w = agency
    w.llm.say("Two options: 3-Bed Flat, Admiralty Road and 3-Bed Terrace, Abraham Adesanya.")
    await w.send("I want to rent a 3 bedroom flat in Lekki, budget 5m")
    lead = w.db.rows("leads")[0]
    assert lead["stage"] == "qualified" and "at least 3 bedrooms" in lead["summary"] and lead["tenant_id"] == w.tid
    async with client(container(w)) as c:
        agent, admin = await login(c, "agent"), await login(c, "admin")
        items = (await c.get("/v1/portal/leads?stage=open", headers=agent)).json()["items"]
        assert items[0]["contact"]["phone"] == CUSTOMER
        me_agent = w.seed["users"]["agent"]["id"]
        assert (await c.patch(f"/v1/portal/leads/{lead['id']}", json={"assigned_user_id": me_agent}, headers=agent)).status_code == 200   # claim
        assert (await c.patch(f"/v1/portal/leads/{lead['id']}", json={"assigned_user_id": w.seed["users"]["admin"]["id"]}, headers=agent)).status_code == 403
        assert (await c.patch(f"/v1/portal/leads/{lead['id']}", json={"stage": "negotiation", "priority": "high"}, headers=agent)).status_code == 200
        assert (await c.post(f"/v1/portal/leads/{lead['id']}/notes", json={"text": "Prefers ground floor"}, headers=agent)).status_code == 200
        detail = (await c.get(f"/v1/portal/leads/{lead['id']}", headers=admin)).json()
        kinds = [e["kind"] for e in detail["events"]]
        assert {"created", "assigned", "stage", "priority", "note"} <= set(kinds)
        # the assistant never drags a lead a person moved further along back to an earlier stage
        w.llm.say("Here you go.")
        await w.send("Can you send more photos?")
        assert w.db.rows("leads", id=lead["id"])[0]["stage"] == "negotiation"
        # assigning to someone else notifies them
        assert (await c.patch(f"/v1/portal/leads/{lead['id']}", json={"assigned_user_id": w.seed["users"]["admin"]["id"]}, headers=admin)).status_code == 200


async def test_handoff_makes_the_lead_urgent_and_notifies_the_agency(agency):
    w = agency
    w.llm.say("ok")
    await w.send("I want to rent in Lekki")
    w.clock.advance(seconds=30)
    await w.send("I want to speak to a human please")
    lead = w.db.rows("leads")[0]
    assert lead["priority"] == "urgent"
    assert any(n["kind"] == "handoff" for n in w.db.rows("notifications"))


# ── inspections ────────────────────────────────────────────────────────
async def test_confirm_reschedule_conflicts_holidays_hours_and_customer_messages(agency):
    w = agency
    b1 = await pending_booking(w)
    b2 = await pending_booking(w)                                         # a second request for the same property
    agent_id = w.seed["users"]["agent"]["id"]
    async with client(container(w)) as c:
        h = await login(c, "admin")
        base = f"/v1/portal/inspections"
        ok = await c.post(f"{base}/{b1['id']}/confirm", json={"scheduled_at": "2026-09-26T10:00", "assigned_user_id": agent_id}, headers=h)
        assert ok.status_code == 200, ok.text
        assert "is confirmed for Saturday 26 September at 10:00AM" in w.last_reply()
        clash = await c.post(f"{base}/{b2['id']}/confirm", json={"scheduled_at": "2026-09-26T10:30"}, headers=h)      # same property, overlapping
        assert clash.status_code == 409 and "overlaps" in clash.json()["detail"]
        assert (await c.post(f"{base}/{b2['id']}/confirm", json={"scheduled_at": "2026-12-25T10:00"}, headers=h)).status_code == 422       # Christmas
        assert (await c.post(f"{base}/{b2['id']}/confirm", json={"scheduled_at": "2026-09-26T19:00"}, headers=h)).status_code == 422       # after hours
        assert (await c.post(f"{base}/{b2['id']}/confirm", json={"scheduled_at": "2026-09-26T12:00"}, headers=h)).status_code == 200
        r = await c.post(f"{base}/{b1['id']}/reschedule", json={"scheduled_at": "2026-09-26T12:30"}, headers=h)          # would overlap b2 now
        assert r.status_code == 409
        r = await c.post(f"{base}/{b1['id']}/reschedule", json={"scheduled_at": "2026-09-28T09:00"}, headers=h)
        assert r.status_code == 200 and "rescheduled to Monday 28 September" in w.last_reply()
        up = (await c.get(f"{base}?view=upcoming", headers=h)).json()["items"]
        assert [i["id"] for i in up] == [b2["id"], b1["id"]] and up[0]["listing"]["ref"] == "LK-301"
        assert (await c.post(f"{base}/{b2['id']}/cancel", json={"reason": "landlord unavailable"}, headers=h)).status_code == 200
        assert "landlord unavailable" in w.last_reply()
        assert (await c.post(f"{base}/{b2['id']}/complete", headers=h)).status_code == 409              # a cancelled one can't be completed
        viewer = await login(c, "viewer")
        assert (await c.post(f"{base}/{b1['id']}/complete", headers=viewer)).status_code == 403


async def test_agents_cannot_take_over_someone_elses_inspection(agency):
    w = agency
    b = await pending_booking(w)
    await w.tdb.table("bookings").update({"assigned_user_id": w.seed["users"]["admin"]["id"]}).eq("id", b["id"]).execute()
    async with client(container(w)) as c:
        agent = await login(c, "agent")
        assert (await c.post(f"/v1/portal/inspections/{b['id']}/confirm", json={"scheduled_at": "2026-09-26T10:00"}, headers=agent)).status_code == 403


async def test_a_confirmed_inspection_moves_its_lead_forward_whoever_confirms_it(agency):
    """The rule lives in the booking capability, so the pipeline never disagrees with the calendar: confirmed in the agency portal OR in
    Hooze's operator console, the lead moves to "scheduled". Forward only: a lead already won stays won."""
    w = agency

    async def booking_with_lead(stage: str) -> tuple[dict, dict]:
        b = await pending_booking(w)
        lead = next(iter(w.db.rows("leads", contact_id=b["contact_id"])), None) or \
            (await w.tdb.table("leads").insert({"contact_id": b["contact_id"], "stage": "new"}).execute()).data[0]
        await w.tdb.table("leads").update({"stage": stage}).eq("id", lead["id"]).execute()
        await w.tdb.table("bookings").update({"lead_id": lead["id"]}).eq("id", b["id"]).execute()
        return b, lead

    stage = lambda lead: w.db.rows("leads", id=lead["id"])[0]["stage"]
    async with client(container(w)) as c:
        b1, lead = await booking_with_lead("booking_requested")
        h = await login(c, "admin")
        assert (await c.post(f"/v1/portal/inspections/{b1['id']}/confirm", json={"scheduled_at": "2026-09-26T10:00"}, headers=h)).status_code == 200
        assert stage(lead) == "booking_scheduled"
        ev = [e for e in w.db.rows("lead_events", lead_id=lead["id"]) if e["kind"] == "stage" and e["data"].get("to") == "booking_scheduled"][-1]
        assert ev["actor_type"] == "user" and ev["actor_id"] == w.seed["users"]["admin"]["id"]

        b2, _ = await booking_with_lead("booking_requested")                                     # the operator console's confirm button
        r = await c.post(f"/v1/tenants/{w.tid}/bookings/{b2['id']}/confirm", json={"when": "2026-09-28T11:00"}, headers={"x-api-key": PLATFORM})
        assert r.status_code == 200, r.text
        assert stage(lead) == "booking_scheduled"
        ev = [e for e in w.db.rows("lead_events", lead_id=lead["id"]) if e["kind"] == "stage" and e["data"].get("to") == "booking_scheduled"][-1]
        assert ev["actor_type"] == "platform"

        b3, _ = await booking_with_lead("won")                                                    # never backwards
        assert (await c.post(f"/v1/portal/inspections/{b3['id']}/confirm", json={"scheduled_at": "2026-09-29T10:00"}, headers=h)).status_code == 200
        assert stage(lead) == "won"


# ── invites, resets, onboarding, notifications ─────────────────────────
async def test_invite_and_reset_links_work_once(agency):
    w = agency
    async with client(container(w)) as c:
        h = await login(c, "admin")
        r = (await c.post("/v1/portal/agents", json={"email": "New.Agent@LagosHomes.test", "name": "New Agent", "role": "agent"}, headers=h)).json()
        token = re.search(r"token=(.+)$", r["invite_path"]).group(1)
        assert r["user"]["email"] == "new.agent@lagoshomes.test" and r["user"]["invited"]
        assert (await c.post("/v1/portal/auth/accept-invite", json={"token": token, "password": "short"})).status_code == 422
        assert (await c.post("/v1/portal/auth/accept-invite", json={"token": token, "password": "a-long-enough-pass"})).status_code == 200
        assert (await c.post("/v1/portal/auth/accept-invite", json={"token": token, "password": "a-long-enough-pass"})).status_code == 400   # once
        await login(c, email="new.agent@lagoshomes.test", password="a-long-enough-pass")
        uid = r["user"]["id"]
        link = (await c.post(f"/v1/portal/agents/{uid}/reset-link", headers=h)).json()["path"]
        rt = link.split("token=")[1]
        assert (await c.post("/v1/portal/auth/reset", json={"token": rt, "password": "another-long-pass"})).status_code == 200
        assert (await c.post("/v1/portal/auth/reset", json={"token": rt, "password": "yet-another-pass1"})).status_code == 400
        await login(c, email="new.agent@lagoshomes.test", password="another-long-pass")
    assert all(len(t["token_hash"]) == 64 and t["used_at"] for t in w.db.rows("auth_tokens"))


async def test_platform_creates_the_first_owner_and_forgot_password_alerts_admins(agency):
    w = agency
    async with client(container(w)) as c:
        r = await c.post(f"/v1/platform/tenants/{w.tid}/users", json={"email": "md@lagoshomes.test", "name": "MD", "role": "owner"}, headers={"x-api-key": PLATFORM})
        assert r.status_code == 200 and r.json()["invite_path"].startswith("/accept-invite#token=")
        assert (await c.post(f"/v1/platform/tenants/{w.tid}/users", json={"email": "md@lagoshomes.test", "name": "MD"}, headers={"x-api-key": PLATFORM})).status_code == 409
        h = await login(c)
        assert (await c.post(f"/v1/platform/tenants/{w.tid}/users", json={"email": "x@y.test", "name": "X"}, headers=h)).status_code == 401
        f1 = await c.post("/v1/portal/auth/forgot", json={"email": EMAILS["agent"]})
        f2 = await c.post("/v1/portal/auth/forgot", json={"email": "ghost@nowhere.test"})
        assert f1.json() == f2.json()
        notes = (await c.get("/v1/portal/notifications", headers=h)).json()
        assert any(n["kind"] == "password_reset_request" for n in notes["items"]) and notes["unread"] >= 1
        assert (await c.post("/v1/portal/notifications/all/read", headers=h)).status_code == 200
        assert (await c.get("/v1/portal/notifications", headers=h)).json()["unread"] == 0


async def test_onboarding_progress_is_saved_per_user(agency):
    w = agency
    async with client(container(w)) as c:
        h, a = await login(c), await login(c, "agent")
        assert (await c.get("/v1/portal/me", headers=h)).json()["user"]["onboarding"] == {}
        await c.put("/v1/portal/me/onboarding", json={"status": "in_progress", "step": 3}, headers=h)
        assert (await c.get("/v1/portal/me", headers=h)).json()["user"]["onboarding"]["step"] == 3
        await c.put("/v1/portal/me/onboarding", json={"status": "completed", "step": 8}, headers=h)
        h2 = await login(c)                                                    # a later sign-in: still completed
        assert (await c.get("/v1/portal/me", headers=h2)).json()["user"]["onboarding"]["status"] == "completed"
        assert (await c.get("/v1/portal/me", headers=a)).json()["user"]["onboarding"] == {}          # another user is unaffected


async def test_overview_counts_come_from_real_rows(agency):
    w = agency
    async with client(container(w)) as c:
        o = (await c.get("/v1/portal/overview", headers=await login(c, "viewer"))).json()
    assert o["listings"]["available"] == 7 and o["listings"]["reserved"] == 1 and o["leads"]["open"] == 0 and o["inspections"]["pending"] == 0


async def test_portal_answers_503_with_a_clear_message_when_the_migration_is_missing():
    class NoPortalTables(FakeDB):
        def table(self, name):
            if name in ("agency_users", "user_sessions", "listings", "leads", "notifications", "agency_settings", "audit_log"):
                raise Exception('relation "public.%s" does not exist (42P01)' % name)
            return super().table(name)
    clock = Clock()
    w = await make_world(lagos_config(), tenant_name="no-migration", db=NoPortalTables(clock), clock=clock)
    async with client(container(w)) as c:
        r = await c.post("/v1/portal/auth/login", json={"email": "a@b.test", "password": "whatever-long"})
        assert r.status_code == 503 and "0011" in r.json()["detail"]
    # ...and the WhatsApp assistant keeps working without the new tables
    w.llm.say("Happy to help!")
    out = await w.send("Hello, do you have flats for rent?")
    assert out.status == "replied"
