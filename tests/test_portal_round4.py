"""Fourth round: photos and videos uploaded from the portal, the inspections calendar, new listings that match open leads, the reply-time
alert for taken-over chats, the Excel import, and reconnecting WhatsApp from the portal. All through the real ASGI stack."""
import io
import zipfile
from datetime import timedelta

import pytest
from PIL import Image

from hooze.media.cleanup import live_references
from hooze.media.storage import MemoryMediaStorage
from tests.conftest import CUSTOMER, make_world
from tests.portal_world import EMAILS, PASSWORDS, lagos_config, seed_portal
from tests.test_api import client, container
from tests.test_media import jpeg


@pytest.fixture
async def agency():
    w = await make_world(lagos_config(), tenant_name="lagos-homes")
    w.seed = await seed_portal(w)
    return w


async def login(c, role):
    r = await c.post("/v1/portal/auth/login", json={"email": EMAILS[role], "password": PASSWORDS[role]})
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['token']}"}


def with_media(w):
    c = container(w)
    c.media = MemoryMediaStorage(base="https://media.test/public", clock=lambda: w.clock().timestamp())
    return c


# ── photos and videos ──────────────────────────────────────────────────
async def test_photos_upload_cleaned_and_resized_then_saved_on_the_listing(agency):
    w = agency
    c = with_media(w)
    lid = w.seed["listings"]["LK-901"]["id"]
    async with client(c) as http:
        admin, agent, viewer = await login(http, "admin"), await login(http, "agent"), await login(http, "viewer")
        url = "/v1/portal/listings/media"
        photo = jpeg(4000, 3000, exif=True)
        assert (await http.post(url, files={"file": ("a.jpg", photo, "image/jpeg")}, headers=agent)).status_code == 403
        assert (await http.post(url, files={"file": ("a.jpg", photo, "image/jpeg")}, headers=viewer)).status_code == 403
        r = await http.post(url, files={"file": ("IMG_0001.jpg", photo, "image/jpeg")}, headers=admin)
        assert r.status_code == 200, r.text
        up = r.json()
        assert up["type"] == "image" and up["url"].startswith(f"https://media.test/public/{w.tid}/") and up["url"].endswith(".jpg")
        data, ctype = c.media.files[up["url"].split("/public/")[1]]
        img = Image.open(io.BytesIO(data))
        assert ctype == "image/jpeg" and max(img.size) <= c.settings.media_image_max_px
        assert b"SecretPhoneMaker" not in data                                   # camera / location metadata removed
        video = await http.post(url, files={"file": ("tour.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, "video/mp4")}, headers=admin)
        assert video.status_code == 200 and video.json()["type"] == "video"
        pdf = await http.post(url, files={"file": ("deed.pdf", b"%PDF-1.4 deed", "application/pdf")}, headers=admin)
        assert pdf.status_code == 422 and "Team documents" in pdf.json()["detail"]
        heic = await http.post(url, files={"file": ("x.heic", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64, "image/heic")}, headers=admin)
        assert heic.status_code == 422 and "JPG" in heic.json()["detail"]
        # saved on the listing, in the order chosen; the clean-up now sees both files as in use
        media = [{"type": "video", "url": video.json()["url"]}, {"type": "image", "url": up["url"]}]
        saved = await http.patch(f"/v1/portal/listings/{lid}", json={"media": media}, headers=admin)
        assert saved.status_code == 200 and [m["url"] for m in saved.json()["media"]] == [m["url"] for m in media]
        refs = await live_references(w.tdb)
        assert up["url"].split("/public/")[1] in refs and video.json()["url"].split("/public/")[1] in refs
    c.media = None
    async with client(c) as http:
        r = await http.post("/v1/portal/listings/media", files={"file": ("a.jpg", jpeg(40, 30), "image/jpeg")}, headers=await login(http, "admin"))
        assert r.status_code == 503


# ── inspections calendar ───────────────────────────────────────────────
async def test_calendar_shows_dated_inspections_and_waiting_requests_in_range_only(agency):
    w = agency
    c = container(w)
    now = w.clock()
    contact = (await w.tdb.table("contacts").insert({"phone": "2348011112222", "display_name": "Ada"}).execute()).data[0]
    conv = (await w.tdb.table("conversations").insert({"contact_id": contact["id"], "status": "active", "state": "browsing"}).execute()).data[0]
    lid = w.seed["listings"]["LK-301"]["id"]
    def booking(status, **kw):
        return {"contact_id": contact["id"], "conversation_id": conv["id"], "subject": "Viewing", "listing_id": lid, "status": status, **kw}
    at = lambda d, h=10: (now + timedelta(days=d)).replace(hour=h, minute=0, second=0, microsecond=0).isoformat()
    rows = [booking("confirmed", scheduled_at=at(2)), booking("completed", scheduled_at=at(-3)), booking("no_show", scheduled_at=at(-1)),
            booking("pending", suggested_at=at(4), preferred_text="Friday morning"), booking("pending", preferred_text="whenever"),   # no date: not on a calendar
            booking("cancelled", scheduled_at=at(5)), booking("confirmed", scheduled_at=at(80))]
    for r in rows:
        await w.tdb.table("bookings").insert(r).execute()
    start, end = (now - timedelta(days=10)).isoformat(), (now + timedelta(days=30)).isoformat()
    async with client(c) as http:
        agent = await login(http, "agent")
        r = await http.get("/v1/portal/inspections/calendar", params={"start": start, "end": end}, headers=agent)
        assert r.status_code == 200, r.text
        got = r.json()
        assert [i["status"] for i in got["items"]] == ["completed", "no_show", "confirmed", "pending"]     # in date order; cancelled and undated left off
        assert got["items"][3]["preferred_text"] == "Friday morning" and got["items"][0]["listing"]["title"] and got["truncated"] is False
        assert all(i["contact"]["phone"] == "2348011112222" for i in got["items"])
        mine = (await http.get("/v1/portal/inspections/calendar", params={"start": start, "end": end, "mine": "true"}, headers=agent)).json()
        assert mine["items"] == []                                                                         # nothing assigned to this agent
        too_long = await http.get("/v1/portal/inspections/calendar", params={"start": start, "end": (now + timedelta(days=60)).isoformat()}, headers=agent)
        assert too_long.status_code == 422
        assert (await http.get("/v1/portal/inspections/calendar", params={"start": "soon", "end": end}, headers=agent)).status_code == 422
        assert (await http.get("/v1/portal/inspections/calendar", params={"start": end, "end": start}, headers=agent)).status_code == 422


# ── new listings that match open leads ─────────────────────────────────
def flat(ref, title, price_naira, location="Yaba", beds=3, category="rent", status="available"):
    return {"ref": ref, "title": title, "category": category, "item_type": "flat", "price_minor": price_naira * 100, "price_period": "year" if category == "rent" else None,
            "location": location, "city": "Lagos", "status": status, "attributes": {"bedrooms": beds}, "features": [], "media": []}


async def test_a_new_listing_that_fits_an_open_lead_tells_the_team_once_and_never_messages_the_customer(agency):
    w = agency
    w.llm.say("Let me check what we have in Yaba.")
    await w.send("Hi, I want to rent a 3 bedroom flat in Yaba, budget 3m", name="Bisi")
    lead = w.db.rows("leads")[0]
    sent_before = len(w.adapter.texts(CUSTOMER))
    async with client(container(w)) as http:
        admin = await login(http, "admin")
        notes = lambda: [n for n in w.db.rows("notifications") if n["kind"] == "listing_match"]
        # a sale, a 2-bed and one over budget don't fit: nobody is bothered
        for l in (flat("YB-S1", "3-Bed Flat for sale, Yaba", 60_000_000, category="sale"), flat("YB-2B", "2-Bed Flat, Sabo", 2_500_000, beds=2),
                  flat("YB-X", "3-Bed Flat, Onike", 4_000_000)):
            assert (await http.post("/v1/portal/listings", json=l, headers=admin)).status_code == 200
        assert notes() == []
        # this one fits exactly
        r = await http.post("/v1/portal/listings", json=flat("YB-301", "3-Bed Flat, Herbert Macaulay Way", 2_800_000), headers=admin)
        lid = r.json()["id"]
        [n] = notes()
        assert n["title"] == "A new property matches what Bisi asked for" and "3-Bed Flat, Herbert Macaulay Way (YB-301, ₦2.8m)" in n["body"]
        assert n["link"] == f"/leads/{lead['id']}" and n["user_id"] is None                 # nobody owns the lead yet: the whole team
        ev = [e for e in w.db.rows("lead_events") if e["kind"] == "listing_match"]
        assert len(ev) == 1 and ev[0]["data"]["listing_id"] == lid and ev[0]["lead_id"] == lead["id"]
        # edited again, or marked away and back: still only once for this lead and listing
        assert (await http.patch(f"/v1/portal/listings/{lid}", json={"price_minor": 2_700_000_00}, headers=admin)).status_code == 200
        assert (await http.post(f"/v1/portal/listings/{lid}/status", json={"status": "reserved"}, headers=admin)).status_code == 200
        assert (await http.post(f"/v1/portal/listings/{lid}/status", json={"status": "available"}, headers=admin)).status_code == 200
        assert len(notes()) == 1
        # one that comes back on the market fits: told; the lead's own agent is the one told once the lead has an owner
        agent_id = w.seed["users"]["agent"]["id"]
        assert (await http.patch(f"/v1/portal/leads/{lead['id']}", json={"assigned_user_id": agent_id}, headers=admin)).status_code == 200
        r = await http.post("/v1/portal/listings", json=flat("YB-302", "3-Bed Flat, Akoka", 2_900_000, status="reserved"), headers=admin)
        assert len(notes()) == 1
        assert (await http.post(f"/v1/portal/listings/{r.json()['id']}/status", json={"status": "available"}, headers=admin)).status_code == 200
        assert len(notes()) == 2 and notes()[-1]["user_id"] == agent_id
        # an import with a fitting row tells them too
        assert (await http.post("/v1/portal/listings/bulk", json={"items": [flat("YB-303", "3-Bed Flat, Jibowu", 3_000_000)]}, headers=admin)).status_code == 200
        assert len(notes()) == 3 and "YB-303" in notes()[-1]["body"]
        # a lead that is won or lost is not chased
        assert (await http.patch(f"/v1/portal/leads/{lead['id']}", json={"stage": "lost"}, headers=admin)).status_code == 200
        assert (await http.post("/v1/portal/listings", json=flat("YB-304", "3-Bed Flat, Alagomeji", 2_600_000), headers=admin)).status_code == 200
        assert len(notes()) == 3
    assert len(w.adapter.texts(CUSTOMER)) == sent_before                                    # the customer was never messaged by this


async def test_a_listing_from_the_website_that_fits_an_open_lead_tells_the_team_too(agency):
    from tests.test_listings_feed import item, new_key
    w = agency
    w.llm.say("Let me check.")
    await w.send("Good afternoon, I want to buy a 5 bedroom semi-detached duplex in Lekki, up to 200m", name="Kunle")
    async with client(container(w)) as http:
        key = await new_key(http)
        assert (await http.post("/v1/ingest/listings?dry_run=true", json={"listings": [item()]}, headers=key)).status_code == 200
        assert [n for n in w.db.rows("notifications") if n["kind"] == "listing_match"] == []          # a test run changes nothing
        assert (await http.post("/v1/ingest/listings", json={"listings": [item()]}, headers=key)).status_code == 200
    [n] = [n for n in w.db.rows("notifications") if n["kind"] == "listing_match"]
    assert "Kunle" in n["title"] and "5 Bedroom Smart Home with Cinema" in n["body"]
    assert [e["data"]["source"] for e in w.db.rows("lead_events") if e["kind"] == "listing_match"] == ["website"]


# ── reply-time target for taken-over chats ─────────────────────────────
async def test_a_customer_waiting_past_the_reply_target_gets_the_team_reminded_once_per_wait(agency):
    from hooze.portal.reply_watch import check_waiting
    from tests.conftest import STAFF
    w = agency
    c = container(w)
    c.maintenance.configs = w.configs
    w.llm.say("ok")
    await w.send("I want to rent in Lekki", name="Femi")
    w.clock.advance(seconds=30)
    await w.send("I want to speak to a human please")
    conv = w.db.rows("conversations")[0]
    assert conv["status"] == "handoff"
    tick = lambda: check_waiting(w.pdb, c.adapters, w.events, w.clock(), configs=w.configs)
    overdue = lambda: [n for n in w.db.rows("notifications") if n["kind"] == "reply_overdue"]
    staff_before = len(w.adapter.texts(STAFF))
    w.clock.advance(minutes=20)
    assert (await tick())["alerted"] == 0 and overdue() == []                # inside the default 30 minutes
    w.clock.advance(minutes=15)
    assert (await tick())["alerted"] == 1
    [n] = overdue()
    assert n["title"] == "Femi has waited 35 minutes for a reply" and n["link"] == f"/conversations?c={conv['id']}"
    staff = w.adapter.texts(STAFF)[staff_before:]
    assert len(staff) == 1 and "Femi" in staff[0] and f"RESUME {CUSTOMER}" in staff[0]
    w.clock.advance(minutes=30)
    assert (await tick())["alerted"] == 0 and len(overdue()) == 1           # once per wait
    # the team answers from the portal: no longer waiting
    async with client(c) as http:
        admin = await login(http, "admin")
        assert (await http.post(f"/v1/portal/conversations/{conv['id']}/send", json={"text": "Hi Femi, Tola here. How can I help?"}, headers=admin)).status_code == 200
        w.clock.advance(minutes=40)
        assert (await tick())["alerted"] == 0
        # the customer writes again and nobody answers: a new wait, a new reminder
        await w.send("Hello? Are you there?")
        w.clock.advance(minutes=31)
        assert (await tick())["alerted"] == 1 and len(overdue()) == 2
        # the agency turns it off, or sets it to an hour
        s = await http.get("/v1/portal/settings", headers=admin)
        assert s.json()["reply_target_minutes"] == 30
        assert (await http.put("/v1/portal/settings", json={"reply_target_minutes": 3}, headers=admin)).status_code == 422
        assert (await http.put("/v1/portal/settings", json={"reply_target_minutes": 0}, headers=admin)).status_code == 200
        await w.send("Still waiting")
        w.clock.advance(hours=3)
        assert (await tick())["alerted"] == 0
        assert (await http.get("/v1/portal/settings", headers=admin)).json()["reply_target_minutes"] == 0
    # the customer was never messaged by any of this
    assert not any("waited" in t for t in w.adapter.texts(CUSTOMER))
    # a day-old wait is left to the hand-back rule and the lead list
    out = await check_waiting(w.pdb, c.adapters, w.events, w.clock() + timedelta(days=2), configs=w.configs)
    assert out == {"waiting": 0, "alerted": 0}


async def test_the_maintenance_loop_runs_the_reply_check(agency):
    w = agency
    c = container(w)
    c.maintenance.configs = w.configs
    w.llm.say("ok")
    await w.send("I want to rent in Lekki")
    w.clock.advance(seconds=30)
    await w.send("I want to speak to a human please")
    w.clock.advance(minutes=45)
    out = await c.maintenance.run_once()
    assert out["replies"] == {"waiting": 1, "alerted": 1}


# ── Excel import ───────────────────────────────────────────────────────
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'


def workbook(sheets: dict[str, str], shared: list[str], extra: dict | None = None) -> bytes:
    """A minimal .xlsx as Excel writes it: workbook + relationships + shared strings + one XML part per sheet."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("xl/workbook.xml", f'<?xml version="1.0"?><workbook {NS}><sheets>'
                   + "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(sheets, 1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="x" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1)) + "</Relationships>")
        if "xl/sharedStrings.xml" not in (extra or {}):
            z.writestr("xl/sharedStrings.xml", f'<?xml version="1.0"?><sst {NS}>' + "".join(f"<si><t>{s}</t></si>" for s in shared) + "</sst>")
        for i, body in enumerate(sheets.values(), 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", f'<?xml version="1.0"?><worksheet {NS}><sheetData>{body}</sheetData></worksheet>')
        for k, v in (extra or {}).items():
            z.writestr(k, v)
    return buf.getvalue()


def test_an_excel_workbook_reads_as_rows_with_its_numbers_text_and_gaps():
    from hooze.portal.xlsx import read_xlsx
    shared = ["Reference", "Property", "Price (NGN)", "Area", "Beds", "LK-301", "3-Bed Flat, Admiralty Road", "Lekki Phase 1", "Ikate"]
    s1 = ('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c><c r="E1" t="s"><v>4</v></c></row>'
          '<row r="2"><c r="A2" t="s"><v>5</v></c><c r="B2" t="s"><v>6</v></c><c r="C2"><v>4500000</v></c><c r="D2" t="s"><v>7</v></c><c r="E2"><v>3</v></c></row>'
          '<row r="3"/>'                                                                                     # a blank line is skipped
          '<row r="4"><c r="A4" t="inlineStr"><is><t>LK-302</t></is></c><c r="B4" t="inlineStr"><is><r><t>2-Bed </t></r><r><t>Flat</t></r></is></c>'
          '<c r="C4"><f>SUM(1,2)</f><v>3200000.0</v></c><c r="E4"><v>2</v></c><c r="D4" t="e"><v>#N/A</v></c></row>')   # a gap and an error cell
    s2 = '<row r="1"><c r="A1" t="b"><v>1</v></c><c r="C1"><v>2.5</v></c></row>'
    sheets = read_xlsx(workbook({"Listings": s1, "Notes": s2, "Empty": ""}, shared))
    assert [s["name"] for s in sheets] == ["Listings", "Notes"]                                           # empty sheets left out
    assert sheets[0]["rows"] == [["Reference", "Property", "Price (NGN)", "Area", "Beds"],
                                 ["LK-301", "3-Bed Flat, Admiralty Road", "4500000", "Lekki Phase 1", "3"],
                                 ["LK-302", "2-Bed Flat", "3200000", "", "2"]]
    assert sheets[1]["rows"] == [["TRUE", "", "2.5"]] and sheets[0]["truncated"] is False


def test_unsafe_or_wrong_files_are_refused_with_a_clear_reason():
    from hooze.portal.xlsx import MAX_ROWS, XlsxError, read_xlsx
    with pytest.raises(XlsxError, match="old Excel file"):
        read_xlsx(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100)
    with pytest.raises(XlsxError, match="isn't an Excel workbook"):
        read_xlsx(b"ref,title\nA,B\n")
    with pytest.raises(XlsxError, match="damaged"):
        read_xlsx(b"PK\x03\x04garbage")
    bomb = '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]><sst><si><t>&lol2;</t></si></sst>'
    with pytest.raises(XlsxError, match="DOCTYPE"):
        read_xlsx(workbook({"S": '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'}, [], {"xl/sharedStrings.xml": bomb}))
    # a zip that claims a huge part is refused before anything is unpacked
    big = io.BytesIO()
    with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/worksheets/sheet1.xml", b"\x00" * (130 * 1024 * 1024))                         # compresses to almost nothing
    with pytest.raises(XlsxError, match="too large"):
        read_xlsx(big.getvalue())
    # rows stop at the import limit
    many = "".join(f'<row r="{i}"><c r="A{i}"><v>{i}</v></c></row>' for i in range(1, MAX_ROWS + 50))
    [s] = read_xlsx(workbook({"S": many}, []))
    assert len(s["rows"]) == MAX_ROWS and s["truncated"] is True


async def test_the_portal_reads_a_workbook_for_managers_only(agency):
    w = agency
    xlsx = workbook({"Listings": '<row r="1"><c r="A1" t="inlineStr"><is><t>title</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>Flat</t></is></c></row>'}, [])
    async with client(container(w)) as http:
        admin, agent = await login(http, "admin"), await login(http, "agent")
        url = "/v1/portal/listings/import/xlsx"
        assert (await http.post(url, files={"file": ("stock.xlsx", xlsx, "application/octet-stream")}, headers=agent)).status_code == 403
        r = await http.post(url, files={"file": ("stock.xlsx", xlsx, "application/octet-stream")}, headers=admin)
        assert r.status_code == 200 and r.json()["sheets"][0]["rows"] == [["title"], ["Flat"]]
        bad = await http.post(url, files={"file": ("stock.xls", b"\xd0\xcf\x11\xe0" + b"\x00" * 64, "application/vnd.ms-excel")}, headers=admin)
        assert bad.status_code == 422 and ".xlsx" in bad.json()["detail"]
    assert w.db.rows("listings", tenant_id=w.tid, title="Flat") == []                                   # reading saves nothing


# ── WhatsApp reconnect from the portal ─────────────────────────────────
async def test_the_agency_sees_its_whatsapp_link_and_can_relink_it_without_seeing_any_secret(agency):
    w = agency
    other = await make_world(lagos_config(), tenant_name="someone-else", db=w.db)
    async with client(container(w)) as http:
        admin, agent = await login(http, "admin"), await login(http, "agent")
        assert (await http.get("/v1/portal/whatsapp", headers=agent)).status_code == 403
        r = await http.get("/v1/portal/whatsapp", headers=admin)
        assert r.status_code == 200
        [num] = r.json()["numbers"]
        assert num["connection"] == "connected" and num["label"] == "Your WhatsApp number"
        raw = r.text.lower()
        assert not any(x in raw for x in ("base_url", "credentials", "secret", "instance", "apikey"))
        async def gone(): return "DISCONNECTED"
        w.adapter.connection_status = gone
        assert (await http.get("/v1/portal/whatsapp", headers=admin)).json()["numbers"][0]["connection"] == "disconnected"
        cid = num["id"]
        assert (await http.post(f"/v1/portal/whatsapp/{cid}/reconnect", headers=agent)).status_code == 403
        qr = await http.post(f"/v1/portal/whatsapp/{cid}/reconnect", headers=admin)
        assert qr.status_code == 200 and qr.json() == {"connected": False, "qr_base64": "data:image/png;base64,AAAA", "pairing_code": "ABCD-1234"}
        assert (await http.get(f"/v1/portal/whatsapp/{cid}/qr", headers=admin)).json()["qr_base64"]
        audit = (await http.get("/v1/portal/audit", headers=admin)).json()["items"]
        assert any(a["action"] == "whatsapp.reconnect_started" for a in audit)
        # another agency's number is not reachable from here
        theirs = w.db.rows("channels", tenant_id=other.tid)[0]["id"]
        assert (await http.post(f"/v1/portal/whatsapp/{theirs}/reconnect", headers=admin)).status_code == 404
        assert (await http.get(f"/v1/portal/whatsapp/{theirs}/qr", headers=admin)).status_code == 404
        async def broken(): raise RuntimeError("Evolution connect 500: boom at http://10.0.0.5:8080 apikey=xyz")
        w.adapter.fetch_qr = broken
        bad = await http.get(f"/v1/portal/whatsapp/{cid}/qr", headers=admin)
        assert bad.status_code == 502 and "10.0.0.5" not in bad.text and "apikey" not in bad.text
