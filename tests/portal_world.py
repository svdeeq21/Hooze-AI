"""A Lagos real-estate agency on the listings inventory, for the portal + conversational-intelligence tests and the demo server."""
from __future__ import annotations

from hooze.config_engine.presets import REAL_ESTATE_INVENTORY, REAL_ESTATE_SLOTS
from hooze.config_engine.schema import (BookingCfg, BusinessConfig, Communication, FAQ, Handoff, Identity, Integrations, Restrictions,
                                        SalesProcess)
from hooze.portal.auth import hash_password
from tests.conftest import STAFF

# Demo/test credentials only (in-memory worlds). Never used against a real database.
PASSWORDS = {"owner": "Owner-pass-2026", "admin": "Admin-pass-2026", "agent": "Agent-pass-2026", "viewer": "Viewer-pass-2026"}
EMAILS = {r: f"{r}@lagoshomes.test" for r in PASSWORDS}


def lagos_config(**over) -> BusinessConfig:
    bc = BusinessConfig(
        identity=Identity(name="Lagos Homes & Co", industry="real estate", website="https://lagoshomes.example", facts={"Office": "12 Admiralty Way, Lekki Phase 1"}),
        faqs=[FAQ(question="Do you charge an agency fee?", answer="Yes — 10% of the first year's rent for rentals, paid at signing.")],
        qualification_slots=[s.model_copy() for s in REAL_ESTATE_SLOTS], stuck_after_user_messages=10,
        sales_process=SalesProcess(goal="consult_and_book"), booking=BookingCfg(enabled=True, subject_label="inspection"),
        handoff=Handoff(contact_name="Tola", staff_phones=[STAFF]), restrictions=Restrictions(never_say=["guaranteed returns"]),
        communication=Communication(greeting="Welcome to Lagos Homes & Co! 🏡 Are you looking to rent or buy, and in which area?"),
        integrations=Integrations(channel_connected=True), inventory=REAL_ESTATE_INVENTORY.model_copy(deep=True))
    for k, v in over.items():
        setattr(bc, k, v)
    return bc


def _l(ref, title, category, item_type, price_naira, location, bedrooms, *, period=None, city="Lagos", features=(), status="available", **attrs):
    return {"ref": ref, "title": title, "category": category, "item_type": item_type, "price_minor": price_naira * 100, "price_period": period,
            "location": location, "city": city, "status": status, "features": list(features), "description": f"{title}. Well finished, good access road.",
            "attributes": {"bedrooms": bedrooms, **attrs}, "media": [{"type": "image", "url": f"https://cdn.test/{ref.lower()}-1.jpg"}],
            "internal_notes": f"Landlord: Mr X, 0803 000 0000. Commission 10%. ({ref})"}


LISTINGS = [
    _l("LK-301", "3-Bed Flat, Admiralty Road", "rent", "flat", 4_500_000, "Lekki Phase 1", 3, period="year", features=["pool", "gym"], parking="2 cars", payment_plan="Yearly only", commission="10%"),
    _l("LK-302", "2-Bed Flat, Ikate", "rent", "flat", 3_200_000, "Ikate", 2, period="year", parking="1 car"),
    _l("AJ-310", "3-Bed Terrace, Abraham Adesanya", "rent", "terrace", 3_800_000, "Ajah", 3, period="year", features=["security"], parking="3 cars", payment_plan="Quarterly accepted"),
    _l("AJ-311", "4-Bed Semi-Detached Duplex, Sangotedo", "rent", "semi-detached", 4_900_000, "Ajah", 4, period="year", features=["bq"]),
    _l("LK-901", "4-Bed Detached Duplex, Lekki Phase 1", "sale", "detached", 250_000_000, "Lekki Phase 1", 4, features=["pool", "bq"], payment_plan="12 months, 40% deposit", title_document="Governor's consent"),
    _l("IK-501", "3-Bed Penthouse, Bourdillon", "rent", "penthouse", 15_000_000, "Ikoyi", 3, period="year", features=["pool", "elevator", "power"]),
    _l("LK-303", "3-Bed Flat, Chevron Drive", "rent", "flat", 5_400_000, "Chevron", 3, period="year", features=["gym"], status="reserved"),
    _l("YB-201", "2-Bed Flat, Alagomeji", "rent", "flat", 2_200_000, "Yaba", 2, period="year"),
]


async def seed_portal(w, *, listings: bool = True, users: bool = True) -> dict:
    """Listings, one user per role, and agency settings for world `w`. Returns {"users": {role: row}, "listings": {ref: row}}."""
    db = w.tdb
    out: dict = {"users": {}, "listings": {}}
    if listings:
        for l in LISTINGS:
            row = (await db.table("listings").insert(dict(l)).execute()).data[0]
            out["listings"][row["ref"]] = row
    if users:
        for role, pw in PASSWORDS.items():
            row = (await db.table("agency_users").insert({"email": EMAILS[role].replace("lagoshomes", w.tenant["slug"]) if w.tenant["slug"] != "lagos-homes" else EMAILS[role],
                                                          "name": role.title() + " Person", "role": role, "password_hash": hash_password(pw), "is_active": True,
                                                          "is_available": True, "failed_logins": 0, "onboarding": {}, "notification_prefs": {}}).execute()).data[0]
            out["users"][role] = row
        await db.table("agency_settings").insert({"inspection_hours": {"default": ["09:00", "17:00"], "6": None}, "slot_minutes": 60, "holidays": [{"date": "2026-12-25", "label": "Christmas"}],
                                                   "closure": None, "escalation": {"name": "Tola", "phone": STAFF}, "auto_assign": False}).execute()
    return out
