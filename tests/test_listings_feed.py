"""The website listings feed: an agency's web developer sends Hooze the agency's properties (POST /v1/ingest/listings) with a website key."""
from __future__ import annotations
import time

import httpx
import pytest

from hooze.api import ingest
from hooze.media.cleanup import live_references
from hooze.media.storage import MemoryMediaStorage
from hooze.portal import feed
from tests.conftest import food_config, make_world
from tests.fakes import FakeDB
from tests.portal_world import EMAILS, PASSWORDS, lagos_config, seed_portal
from tests.test_api import PLATFORM, client, container
from tests.test_media import jpeg

P = {"x-api-key": PLATFORM}
URL = "/v1/ingest/listings"


@pytest.fixture
async def agency():
    w = await make_world(lagos_config(), tenant_name="lagos-homes")
    w.seed = await seed_portal(w)
    return w


async def login(http, role="owner"):
    r = await http.post("/v1/portal/auth/login", json={"email": EMAILS[role], "password": PASSWORDS[role]})
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['token']}"}


async def new_key(http, role="owner", label="Agency website") -> dict:
    r = await http.post("/v1/portal/website-feed/keys", json={"label": label}, headers=await login(http, role))
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['key']}"}


def item(ref="WEB-1", **over) -> dict:
    return {"ref": ref, "updated_at": "2026-09-20T10:00:00Z", "title": "5 Bedroom Smart Home with Cinema, Lekki Phase 1",
            "description": "<p>Newly built.<br>Fitted kitchen.</p><script>alert(1)</script>", "category": "for sale", "type": "semi-detached duplex",
            "status": "available", "price": "185m", "location": "Lekki Phase 1", "city": "Lagos", "bedrooms": "5", "features": "swimming pool, BQ",
            "url": "https://lagoshomes.example/listings/1", **over}


def row(w, ref="WEB-1") -> dict:
    return w.db.rows("listings", tenant_id=w.tid, ref=ref)[0]


# ── keys ──────────────────────────────────────────────────────────────
async def test_a_key_is_made_by_a_manager_shown_once_and_only_its_hash_is_stored(agency):
    w = agency
    async with client(container(w)) as http:
        owner = await login(http)
        r = await http.post("/v1/portal/website-feed/keys", json={"label": "Main website"}, headers=owner)
        assert r.status_code == 200
        key = r.json()["key"]
        assert key.startswith("hzl_") and len(key) > 40 and "only once" in r.json()["note"]
        stored = w.db.rows("listing_feed_keys", tenant_id=w.tid)[0]
        assert stored["key_hash"] != key and key not in str(w.db.tables) and stored["hint"] == key[-4:]
        view = (await http.get("/v1/portal/website-feed", headers=owner)).json()
        assert view["available"] and view["keys"][0]["label"] == "Main website" and "key_hash" not in view["keys"][0] and key not in str(view)
        assert view["endpoint"] == "https://api.test/v1/ingest/listings"
        assert [a["action"] for a in w.db.rows("audit_log", tenant_id=w.tid)].count("website_feed.key_created") == 1
        for role in ("agent", "viewer"):                                  # agents and viewers can't make keys or see them
            h = await login(http, role)
            assert (await http.post("/v1/portal/website-feed/keys", json={"label": "x"}, headers=h)).status_code == 403
            assert (await http.get("/v1/portal/website-feed", headers=h)).status_code == 403
        for i in range(4):
            assert (await http.post("/v1/portal/website-feed/keys", json={"label": f"k{i}"}, headers=owner)).status_code == 200
        r = await http.post("/v1/portal/website-feed/keys", json={"label": "sixth"}, headers=owner)
        assert r.status_code == 409 and "Revoke" in r.json()["detail"]


async def test_a_revoked_key_stops_working_at_once(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        assert (await http.get("/v1/ingest/ping", headers=k)).status_code == 200
        kid = w.db.rows("listing_feed_keys", tenant_id=w.tid)[0]["id"]
        r = await http.delete(f"/v1/portal/website-feed/keys/{kid}", headers=await login(http))
        assert r.status_code == 200 and r.json()["item"]["revoked_at"]
        r = await http.get("/v1/ingest/ping", headers=k)
        assert r.status_code == 401 and "revoked" in r.json()["detail"]
        assert (await http.delete("/v1/portal/website-feed/keys/not-a-uuid", headers=await login(http))).status_code == 404


async def test_the_key_only_sends_listings_for_its_own_agency_and_opens_nothing_else(agency):
    w = agency
    other = await make_world(lagos_config(), tenant_name="other-homes", db=w.db, clock=w.clock)
    async with client(container(w)) as http:
        k = await new_key(http)
        raw = k["authorization"].split(" ", 1)[1]
        assert (await http.post(URL, json={"listings": [item()]}, headers=k)).status_code == 200
        assert w.db.rows("listings", ref="WEB-1")[0]["tenant_id"] == w.tid and not w.db.rows("listings", tenant_id=other.tid, ref="WEB-1")
        # not an API key, not a portal session
        assert (await http.get(f"/v1/tenants/{w.tid}/conversations", headers={"x-api-key": raw})).status_code == 401
        assert (await http.get("/v1/portal/me", headers=k)).status_code == 401
        assert (await http.get(f"/v1/tenants/{other.tid}/conversations", headers={"x-api-key": raw})).status_code == 401
        # no key / a wrong key
        assert (await http.post(URL, json={"listings": [item()]})).status_code == 401
        assert (await http.post(URL, json={"listings": [item()]}, headers={"authorization": "Bearer hzl_nope"})).status_code == 401
        assert (await http.post(URL, json={"listings": [item()]}, headers={"authorization": f"Bearer {PLATFORM}"})).status_code == 401
        # a suspended agency's key stops
        w.db.rows("tenants", id=w.tid)[0]["status"] = "suspended"
        assert (await http.get("/v1/ingest/ping", headers=k)).status_code == 403


# ── sending listings ──────────────────────────────────────────────────
async def test_a_website_listing_is_stored_cleanly_and_the_assistant_offers_it(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        r = await http.post(URL, json={"listings": [item(images=[])]}, headers=k)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] == 1 and body["results"][0]["result"] == "created" and body["ok"]
    l = row(w)
    assert l["source"] == "website" and l["category"] == "sale" and l["item_type"] == "semi-detached"
    assert l["attributes"] == {"bedrooms": 5, "type_detail": "semi-detached duplex"} and l["price_minor"] == 185_000_000 * 100
    assert l["description"] == "Newly built.\nFitted kitchen." and "alert" not in l["description"]   # HTML and scripts removed
    assert l["features"] == ["pool", "bq"] and l["status"] == "available" and l["location"] == "Lekki Phase 1"
    assert l["source_updated_at"].startswith("2026-09-20T10:00")
    # the title doesn't say "duplex": the type the website sent is what matches the customer's request
    w.llm.say("Let me check what we have.")
    await w.send("I want to buy a 5 bedroom duplex in Lekki Phase 1, budget 200m")
    s = w.llm.calls[-1]["system"].split("PROPERTY SEARCH", 1)[1].split("RULES:", 1)[0]
    assert "5 Bedroom Smart Home with Cinema, Lekki Phase 1" in s.split("MATCHES", 1)[1]


async def test_a_field_left_out_keeps_its_value_null_clears_it_and_a_repeat_is_unchanged(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        await http.post(URL, json={"listings": [item()]}, headers=k)
        r = await http.post(URL, json={"listings": [{"ref": "WEB-1", "updated_at": "2026-09-21T10:00:00Z", "price": None, "bathrooms": 6}]}, headers=k)
        res = r.json()["results"][0]
        assert res["result"] == "updated" and set(res["changed"]) == {"price_minor", "attributes"}
        l = row(w)
        assert l["price_minor"] is None and l["title"].startswith("5 Bedroom") and l["attributes"]["bedrooms"] == 5 and l["attributes"]["bathrooms"] == 6
        same = {"ref": "WEB-1", "updated_at": "2026-09-21T10:00:00Z", "price": None, "bathrooms": 6}
        assert (await http.post(URL, json={"listings": [same]}, headers=k)).json()["results"][0]["result"] == "unchanged"
        # an older copy arriving late never overwrites a newer one
        late = (await http.post(URL, json={"listings": [item(updated_at="2026-09-19T08:00:00Z", price=1)]}, headers=k)).json()
        assert late["skipped"] == 1 and "older" in late["results"][0]["reason"] and row(w)["price_minor"] is None
        # a bare list works too, and ids may be numbers
        r = await http.post(URL, json=[{"id": 77, "title": "Plot in Ibeju-Lekki", "category": "sale", "type": "land", "price": 25000000}], headers=k)
        assert r.status_code == 200 and row(w, "77")["item_type"] == "land"


async def test_bad_listings_fail_one_by_one_with_reasons_and_unknown_fields_are_named(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        r = await http.post(URL, json={"listings": [
            item("OK-1", bedroms=4, images=["http://lagoshomes.example/a.jpg"]),
            {"title": "no ref"},
            {"ref": "NEW-2", "category": "sale"},                          # no title
            item("BAD-3", category="swap"),
            item("BAD-4", price=True),
            item("BAD-5", status="maybe"),
            item("OK-1"),                                                  # twice in one request
        ]}, headers=k)
        assert r.status_code == 200
        b = r.json()
        assert b["created"] == 1 and b["failed"] == 6
        by = {x["index"]: x for x in b["results"]}
        assert "did you mean 'bedrooms'" in " ".join(by[0]["warnings"]) and any("https://" in x for x in by[0]["warnings"])
        assert "ref: required" in by[1]["errors"][0]
        assert any(e.startswith("title: required") for e in by[2]["errors"])
        assert any("not one of rent, sale, shortlet" in e for e in by[3]["errors"])
        assert any(e.startswith("price:") for e in by[4]["errors"])
        assert any(e.startswith("status:") for e in by[5]["errors"])
        assert "twice" in by[6]["errors"][0]
        assert row(w, "OK-1")["media"] == [] and not w.db.rows("listings", tenant_id=w.tid, ref="BAD-4")
        # every listing failing is a 422; broken JSON a 400; too many a 413 (and refused requests show in the agency's history)
        assert (await http.post(URL, json={"listings": [{"title": "x"}]}, headers=k)).status_code == 422
        assert (await http.post(URL, content=b"{nope", headers={**k, "content-type": "application/json"})).status_code == 400
        assert (await http.post(URL, json={"listings": []}, headers=k)).status_code == 400
        r = await http.post(URL, json={"listings": [{"ref": str(i)} for i in range(feed.MAX_ITEMS + 1)]}, headers=k)
        assert r.status_code == 413
        hist = (await http.get("/v1/portal/website-feed", headers=await login(http))).json()["deliveries"]
        assert [d["status_code"] for d in hist][:4] == [413, 400, 400, 422]


async def test_dry_run_checks_everything_and_saves_nothing(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        r = await http.post(URL + "?dry_run=true", json={"listings": [item(), item("WEB-2", category="swap")]}, headers=k)
        b = r.json()
        assert r.status_code == 200 and b["dry_run"] and b["created"] == 1 and b["failed"] == 1
        assert not w.db.rows("listings", tenant_id=w.tid, ref="WEB-1")


async def test_the_teams_sold_is_kept_until_the_website_changes_its_own_status(agency):
    w = agency
    async with client(container(w)) as http:
        k, owner = await new_key(http), await login(http)
        await http.post(URL, json={"listings": [item()]}, headers=k)
        lid = row(w)["id"]
        assert (await http.post(f"/v1/portal/listings/{lid}/status", json={"status": "sold"}, headers=owner)).status_code == 200
        # the nightly re-send still says "available", as it always did: the team's "sold" stands, and the developer is told why
        w.clock.advance(days=1)
        r = (await http.post(URL, json={"listings": [item(updated_at="2026-09-25T02:00:00Z", price="180m")]}, headers=k)).json()["results"][0]
        assert r["result"] == "updated" and row(w)["status"] == "sold" and row(w)["price_minor"] == 180_000_000 * 100
        assert any("kept 'sold'" in x for x in r["warnings"])
        # the website itself changes the status: the website is followed
        await http.post(URL, json={"listings": [item(updated_at="2026-09-26T02:00:00Z", status="under offer")]}, headers=k)
        assert row(w)["status"] == "reserved"
        await http.post(URL, json={"listings": [item(updated_at="2026-09-27T02:00:00Z", status="available")]}, headers=k)
        assert row(w)["status"] == "available"
        # a listing the team typed in Hooze and marked sold is not put back on offer by a website that sends the same ref as "available"
        lk = w.seed["listings"]["LK-303"]                                  # reserved in the portal
        r = (await http.post(URL, json={"listings": [{"ref": "LK-303", "status": "available"}]}, headers=k)).json()["results"][0]
        assert row(w, "LK-303")["status"] == "reserved" and "kept 'reserved'" in " ".join(r["warnings"])
        assert lk["title"] == row(w, "LK-303")["title"]


async def test_editing_a_website_listing_in_the_portal_does_not_duplicate_its_photos(agency):
    w = agency
    st = MemoryMediaStorage()
    c = container(w); c.media = st
    c.fetch_transport, c.fetch_resolver = _site(calls := []), _resolver
    async with client(c) as http:
        k, owner = await new_key(http), await login(http)
        await http.post(URL, json={"listings": [item(images=["https://site.test/img/a.jpg", "https://site.test/img/gone.jpg"])]}, headers=k)
        before = row(w)["media"]
        assert before[0]["source_url"] == "https://site.test/img/a.jpg" and before[1].get("failed")
        lid = row(w)["id"]
        # the edit form sends the photos back as plain links, plus a hand-added one
        r = await http.patch(f"/v1/portal/listings/{lid}", json={"title": "Smart Home, Lekki Phase 1", "media": [{"type": "image", "url": before[0]["url"]},
                                                                                                                   {"type": "image", "url": "https://cdn.test/extra.jpg"}]}, headers=owner)
        assert r.status_code == 200
        n = len(calls)
        r = (await http.post(URL, json={"listings": [item(updated_at="2026-09-22T10:00:00Z", images=["https://site.test/img/a.jpg", "https://site.test/img/gone.jpg"])]},
                             headers=k)).json()
        assert len(calls) == n                                             # nothing downloaded again
        media = row(w)["media"]
        assert [m.get("source_url") for m in media] == ["https://site.test/img/a.jpg", "https://site.test/img/gone.jpg", None]
        assert media[2]["url"] == "https://cdn.test/extra.jpg"               # the team's own photo is kept, after the website's


# ── photos ────────────────────────────────────────────────────────────
def _site(calls: list) -> httpx.MockTransport:
    img = jpeg(900, 600)

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.path == "/img/a.jpg":
            return httpx.Response(200, content=img, headers={"content-type": "image/jpeg"})
        if req.url.path == "/img/moved.jpg":
            return httpx.Response(302, headers={"location": "https://internal.test/secret.jpg"})
        if req.url.path == "/img/page.jpg":
            return httpx.Response(200, content=b"<html>not a photo</html>", headers={"content-type": "text/html"})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


async def _resolver(host: str) -> list[str]:
    return {"site.test": ["93.184.216.34"], "internal.test": ["10.0.0.5"]}[host]


async def test_photos_are_copied_into_hoozes_storage_and_unsafe_or_broken_links_are_refused(agency):
    w = agency
    st = MemoryMediaStorage()
    c = container(w); c.media = st
    calls: list = []
    c.fetch_transport, c.fetch_resolver = _site(calls), _resolver
    imgs = ["https://site.test/img/a.jpg", "https://site.test/img/moved.jpg", "https://site.test/img/gone.jpg", "https://site.test/img/page.jpg",
            "https://10.0.0.1/admin.jpg", "http://site.test/img/plain.jpg"]
    async with client(c) as http:
        k = await new_key(http)
        r = await http.post(URL, json={"listings": [item(images=imgs)]}, headers=k)
        assert r.json()["photos"]["copying_for"] == 1
        media = row(w)["media"]
        copied = media[0]
        assert copied["url"].startswith("https://media.test/public/" + w.tid + "/") and copied["source_url"] == imgs[0] and "pending" not in copied
        assert len(st.files) == 1
        fails = {m["source_url"]: m for m in media[1:]}
        assert set(fails) == set(imgs[1:5]) and all(m["failed"] and "url" not in m for m in fails.values())
        assert "private address" in fails[imgs[1]]["error"] and "private address" in fails[imgs[4]]["error"]
        assert "404" in fails[imgs[2]]["error"]
        assert not any("internal.test" in u or "10.0.0.1" in u for u in calls)        # the private address was never contacted
        hist = (await http.get("/v1/portal/website-feed", headers=await login(http))).json()["deliveries"][0]
        assert hist["photos"]["copied"] == 1 and len(hist["photos"]["failed"]) == 4
        # the same delivery again: nothing is downloaded twice, broken links included
        n = len(calls)
        again = (await http.post(URL, json={"listings": [item(images=imgs)]}, headers=k)).json()
        assert again["results"][0]["result"] == "unchanged" and len(calls) == n
        # what the developer can read back: photo states, no team-only details
        back = (await http.get(URL + "/WEB-1", headers=k)).json()
        assert [m["state"] for m in back["media"]] == ["copied", "failed", "failed", "failed", "failed"]
        assert "internal_notes" not in back and back["price"] == 185_000_000 and back["type"] == "semi-detached duplex"


async def test_a_photo_that_fails_for_a_while_is_tried_again_then_given_up(agency):
    w = agency
    st = MemoryMediaStorage()
    c = container(w); c.media = st
    c.fetch_resolver = _resolver
    c.fetch_transport = httpx.MockTransport(lambda req: httpx.Response(503))
    async with client(c) as http:
        k = await new_key(http)
        for day in range(1, 4):
            await http.post(URL, json={"listings": [item(updated_at=f"2026-09-2{day}T10:00:00Z", images=["https://site.test/img/a.jpg"])]}, headers=k)
            m = row(w)["media"][0]
            if day < 3:
                assert m["pending"] and m["tries"] == day and m["url"] == "https://site.test/img/a.jpg"   # meanwhile the website's own link is used
        assert m.get("failed") and "url" not in m and "503" in m["error"]


async def test_without_file_storage_the_websites_links_are_used_and_that_is_said(agency):
    w = agency
    async with client(container(w)) as http:                          # c.media is None
        k = await new_key(http)
        await http.post(URL, json={"listings": [item(images=["https://site.test/img/a.jpg"])]}, headers=k)
        assert row(w)["media"][0]["url"] == "https://site.test/img/a.jpg"
        hist = (await http.get("/v1/portal/website-feed", headers=await login(http))).json()["deliveries"][0]
        assert "storage" in hist["photos"]["note"]


# ── taking listings down ──────────────────────────────────────────────
async def test_delete_archives_and_sending_it_again_brings_it_back(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        await http.post(URL, json={"listings": [item()]}, headers=k)
        r = await http.delete(URL + "/WEB-1", headers=k)
        assert r.status_code == 200 and r.json()["result"] == "archived" and row(w)["status"] == "archived"
        assert (await http.delete(URL + "/NOPE", headers=k)).status_code == 404
        w.clock.advance(hours=1)
        r = (await http.post(URL, json={"listings": [{k2: v for k2, v in item().items() if k2 not in ("status", "updated_at")}]}, headers=k)).json()
        assert row(w)["status"] == "available" and "available again" in " ".join(r["results"][0]["warnings"])
        assert w.db.rows("listings", tenant_id=w.tid, ref="WEB-1")                   # nothing is ever deleted


async def test_the_complete_list_archives_only_website_listings_that_left_the_site(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        await http.post(URL, json={"listings": [item(f"W-{i}", title=f"Flat {i}") for i in range(30)]}, headers=k)
        done = "/v1/ingest/listings/complete"
        assert (await http.post(done, json={"refs": []}, headers=k)).status_code == 400            # an empty list would archive everything
        assert (await http.post(done, json={"listings": []}, headers=k)).status_code == 400
        # a short list (one page instead of all of them) is refused unless forced
        short = {"refs": [f"W-{i}" for i in range(5)]}
        dry = (await http.post(done + "?dry_run=true", json=short, headers=k)).json()
        assert dry["archived"] == 25 and "refused" in dry["warning"]
        r = await http.post(done, json=short, headers=k)
        assert r.status_code == 409 and "force=true" in r.json()["detail"]
        assert all(l["status"] == "available" for l in w.db.rows("listings", tenant_id=w.tid, source="website"))
        # a normal day: two listings left the site
        r = (await http.post(done, json={"refs": [f"W-{i}" for i in range(28)] + ["NEVER-SENT"]}, headers=k)).json()
        assert r["archived"] == 2 and sorted(r["archived_refs"]) == ["W-28", "W-29"] and r["not_in_hooze"] == ["NEVER-SENT"]
        assert row(w, "W-29")["status"] == "archived" and row(w, "W-1")["status"] == "available"
        # listings the team typed in Hooze are never touched
        assert all(row(w, ref)["status"] == l["status"] for ref, l in w.seed["listings"].items())
        # left out by mistake: the next delivery (same updated_at) brings it straight back
        await http.post(URL, json={"listings": [item("W-29", title="Flat 29")]}, headers=k)
        assert row(w, "W-29")["status"] == "available"
        # forced
        r = await http.post(done + "?force=true", json=short, headers=k)
        assert r.status_code == 200 and r.json()["archived"] == 24


# ── safe retries, limits, setup ───────────────────────────────────────
async def test_a_retry_with_the_same_idempotency_key_is_answered_from_the_first_result(agency):
    w = agency
    async with client(container(w)) as http:
        k = await new_key(http)
        h = {**k, "idempotency-key": "delivery-0001"}
        first = await http.post(URL, json={"listings": [item()]}, headers=h)
        again = await http.post(URL, json={"listings": [item()]}, headers=h)
        assert again.status_code == 200 and again.headers.get("idempotent-replayed") == "true" and again.json() == first.json()
        assert again.json()["results"][0]["result"] == "created"                  # the first answer, not "unchanged"
        r = await http.post(URL, json={"listings": [item(price="1m")]}, headers=h)
        assert r.status_code == 409 and "Idempotency-Key" in r.json()["detail"]
        assert row(w)["price_minor"] == 185_000_000 * 100


async def test_too_many_requests_get_429_with_retry_after(agency):
    w = agency
    c = container(w)
    async with client(c) as http:
        k = await new_key(http)
        kid = w.db.rows("listing_feed_keys", tenant_id=w.tid)[0]["id"]
        c.feed_rate[kid] = [time.monotonic()] * feed.RATE_PER_MINUTE
        r = await http.get("/v1/ingest/ping", headers=k)
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


async def test_ping_and_schema_tell_the_developer_what_this_agency_accepts(agency):
    w = agency
    async with client(container(w)) as http:
        generic = (await http.get("/v1/ingest/schema")).json()
        assert generic["properties"]["listings"]["maxItems"] == feed.MAX_ITEMS
        assert generic["properties"]["listings"]["items"]["properties"]["attributes"]["properties"] == {}     # no agency's details without its key
        k = await new_key(http)
        mine = (await http.get("/v1/ingest/schema", headers=k)).json()
        props = mine["properties"]["listings"]["items"]["properties"]
        assert "bedrooms" in props["attributes"]["properties"] and "rent, sale, shortlet" in props["category"]["description"]
        assert "team only" in props["attributes"]["properties"]["commission"]["title"]
        p = (await http.get("/v1/ingest/ping", headers=k)).json()
        assert p == {"ok": True, "agency": "Lagos Homes & Co", "key": "Agency website", "feed_version": 1, "ready": True}
        g = (await http.get("/v1/portal/website-feed/guide", headers=await login(http))).json()
        assert "Lagos Homes & Co" in g["markdown"] and "`bedrooms`" in g["markdown"] and "https://api.test/v1/ingest/listings" in g["markdown"]
        assert g["filename"] == "hooze-listings-feed-lagos-homes-co" and g["schema"]["properties"]["listings"]


async def test_hooze_can_set_up_the_feed_for_an_agency_with_the_platform_key(agency):
    w = agency
    async with client(container(w)) as http:
        base = f"/v1/platform/tenants/{w.tid}/website-feed"
        assert (await http.post(base + "/keys", json={"label": "x"})).status_code == 401
        r = await http.post(base + "/keys", json={"label": "Set up by Hooze"}, headers=P)
        assert r.status_code == 200 and r.json()["key"].startswith("hzl_")
        k = {"authorization": f"Bearer {r.json()['key']}"}
        assert (await http.post(URL, json={"listings": [item()]}, headers=k)).status_code == 200
        view = (await http.get(base, headers=P)).json()
        assert view["website_listings"] == 1 and view["deliveries"][0]["created"] == 1 and view["keys"][0]["created_by"] == "platform"
        assert "Lagos Homes" in (await http.get(base + "/guide", headers=P)).json()["markdown"]
        r = await http.delete(f"{base}/keys/{view['keys'][0]['id']}", headers=P)
        assert r.status_code == 200 and (await http.get("/v1/ingest/ping", headers=k)).status_code == 401
        assert (await http.get("/v1/platform/tenants/not-a-tenant/website-feed", headers=P)).status_code == 404


async def test_an_agency_without_listings_gets_a_clear_409(food_world):
    w = food_world
    async with client(container(w)) as http:
        r = await http.post(f"/v1/platform/tenants/{w.tid}/website-feed/keys", json={"label": "Shop"}, headers=P)
        k = {"authorization": f"Bearer {r.json()['key']}"}
        assert (await http.get("/v1/ingest/ping", headers=k)).json()["ready"] is False
        r = await http.post(URL, json={"listings": [item()]}, headers=k)
        assert r.status_code == 409 and "listings" in r.json()["detail"]


class No0014(FakeDB):
    def table(self, name):
        if name in ("listing_feed_keys", "listing_feed_log"):
            raise Exception(f'relation "public.{name}" does not exist (42P01)')
        return super().table(name)


async def test_before_migration_0014_the_feed_says_what_is_missing_and_nothing_else_breaks():
    from tests.conftest import Clock
    clock = Clock()
    w = await make_world(lagos_config(), tenant_name="lagos-homes", db=No0014(clock), clock=clock)
    w.seed = await seed_portal(w)
    async with client(container(w)) as http:
        owner = await login(http)
        v = (await http.get("/v1/portal/website-feed", headers=owner)).json()
        assert v["available"] is False and "0014" in v["message"]
        r = await http.post("/v1/portal/website-feed/keys", json={"label": "x"}, headers=owner)
        assert r.status_code == 503 and "0014" in r.json()["detail"]
        r = await http.post(URL, json={"listings": [item()]}, headers={"authorization": "Bearer hzl_whatever"})
        assert r.status_code == 503
        assert (await http.get("/v1/portal/listings", headers=owner)).status_code == 200      # the rest of the portal is untouched


# ── housekeeping ──────────────────────────────────────────────────────
async def test_photo_cleanup_protects_listing_photos_and_every_product_past_the_first_1000(agency):
    w = agency
    w.db.max_rows = 1000                                              # like a real Supabase project
    for i in range(1100):
        w.db.tables.setdefault("products", []).append({"id": f"p{i:05d}", "tenant_id": w.tid, "media": [{"url": f"https://m.test/{w.tid}/prod{i}.jpg"}]})
    await w.tdb.table("listings").insert({"ref": "PH-1", "title": "x", "media": [{"type": "image", "url": f"https://m.test/{w.tid}/listingphoto.jpg",
                                                                                  "source_url": "https://site.test/a.jpg"}]}).execute()
    blob = await live_references(w.tdb)
    assert "prod1099.jpg" in blob and "listingphoto.jpg" in blob
