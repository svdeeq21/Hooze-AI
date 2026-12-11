"""Industry presets: ready-made `inventory` (and qualification) settings a new client starts from.

A preset is DATA. Hooze Real Estate is the primary configuration of Hooze Core, and it lives here — not in the pipeline,
the matching engine or the database. A school, clinic or car dealer is another entry in PRESETS, with no code change.
"""
from __future__ import annotations
from hooze.config_engine.schema import Inventory, InventoryAttribute, Slot

REAL_ESTATE_INVENTORY = Inventory(
    source="listings",
    noun="property",
    categories={"rent": ["rent", "rental", "renting", "to let", "lease", "annual rent", "yearly rent"],
                "sale": ["buy", "buying", "purchase", "for sale", "sale", "outright purchase"],
                "shortlet": ["shortlet", "short let", "short-let", "short stay", "airbnb", "per night", "nightly"]},
    item_types={"flat": ["flat", "apartment", "apartments", "flats"], "duplex": ["duplex", "duplexes"], "terrace": ["terrace", "terraced"],
                "detached": ["detached", "fully detached", "standalone"], "semi-detached": ["semi-detached", "semi detached"],
                "bungalow": ["bungalow"], "penthouse": ["penthouse"], "maisonette": ["maisonette"], "townhouse": ["townhouse", "town house"], "studio": ["studio", "self contain", "self-contain", "selfcon"],
                "mini-flat": ["mini flat", "mini-flat", "miniflat"], "land": ["land", "plot", "plots", "acre", "sqm plot"],
                "office": ["office", "office space"], "shop": ["shop", "retail space"]},
    attributes=[
        InventoryAttribute(name="bedrooms", label="Bedrooms", type="number", match="min", tolerance=1, words=["bed", "beds", "bedroom", "bedrooms", "br", "bdr", "bedroomed"], keys=["no of bedrooms", "number of bedrooms"]),
        InventoryAttribute(name="bathrooms", label="Bathrooms", type="number", match="min", tolerance=1, words=["bath", "baths", "bathroom", "bathrooms"], keys=["no of bathrooms", "number of bathrooms"]),
        InventoryAttribute(name="size_sqm", label="Size (sqm)", type="number", match="min", words=["sqm", "square metres", "square meters", "m2"], keys=["plot size", "land size", "size", "plot area", "land area"]),
        InventoryAttribute(name="parking", label="Parking", type="text", words=["parking", "car park", "garage", "park cars"], keys=["parking spaces", "car parks"]),
        InventoryAttribute(name="payment_plan", label="Payment plan", type="text", words=["payment plan", "instalment", "instalments", "installment", "installments", "spread payment", "pay small small"], keys=["payment terms", "instalment plan", "installment plan"]),
        InventoryAttribute(name="furnishing", label="Furnishing", type="enum", values=["furnished", "semi-furnished", "unfurnished"],
                           aliases={"furnished": ["fully furnished"], "semi-furnished": ["semi furnished", "partly furnished"]}, words=["furnished", "furnishing", "unfurnished"]),
        InventoryAttribute(name="title_document", label="Title", type="text", words=["c of o", "cofo", "governor's consent", "title", "deed", "allocation"], keys=["title documents", "title document", "documents", "document", "title documentation"]),
        InventoryAttribute(name="service_charge", label="Service charge", type="text", words=["service charge"]),
        InventoryAttribute(name="commission", label="Commission", type="text", public=False),
        InventoryAttribute(name="landlord_contact", label="Landlord contact", type="text", public=False),
    ],
    features={"pool": ["pool", "swimming pool"], "gym": ["gym", "fitness"], "bq": ["bq", "boys quarters", "boys' quarters", "staff quarters"],
              "security": ["24/7 security", "security", "gated", "gated estate"], "power": ["24 hour power", "24/7 power", "constant light", "inverter", "solar"],
              "elevator": ["lift", "elevator"], "garden": ["garden", "lawn"], "waterfront": ["waterfront", "water front", "ocean view", "lagoon view"]},
    nearby={"lekki": ["ajah", "ikate", "chevron", "osapa", "agungi", "jakande", "lekki phase 1", "victoria island", "ikoyi"],
            "lekki phase 1": ["ikate", "osapa", "agungi", "victoria island", "ikoyi", "lekki"],
            "ajah": ["lekki", "sangotedo", "abraham adesanya", "badore", "thomas estate"], "ikoyi": ["victoria island", "lekki phase 1", "banana island", "obalende"],
            "victoria island": ["ikoyi", "lekki phase 1", "oniru"], "yaba": ["surulere", "ebute metta", "akoka"], "ikeja": ["gra ikeja", "maryland", "ogba", "omole", "magodo"],
            "maitama": ["asokoro", "wuse 2", "katampe", "jabi"], "asokoro": ["maitama", "guzape"], "wuse 2": ["maitama", "jabi", "utako"], "jabi": ["utako", "wuse 2", "life camp"],
            "gwarinpa": ["life camp", "jahi", "kado"], "katampe": ["maitama", "jahi", "mabushi"], "guzape": ["asokoro", "apo"]},
    price_tolerance=0.15,
    type_families={"land": ["land"], "homes": ["flat", "duplex", "terrace", "detached", "semi-detached", "bungalow", "penthouse", "maisonette", "townhouse", "studio", "mini-flat"],
                   "commercial": ["office", "shop"]},
)

REAL_ESTATE_SLOTS = [
    Slot(name="budget", label="Budget", type="money", ask="their rough budget"),
    Slot(name="location", label="Preferred area", type="text"),
    Slot(name="purpose", label="Buying or renting", type="enum", values=["rent", "buy"], aliases={"rent": ["rent", "rental", "lease", "to let"], "buy": ["buy", "purchase", "sale"]}),
]

PRESETS = {
    "real_estate": {"inventory": REAL_ESTATE_INVENTORY, "qualification_slots": REAL_ESTATE_SLOTS, "booking_label": "inspection"},
}


def default_type_families(item_types) -> dict[str, list[str]]:
    """Families for an inventory saved before `type_families` existed (or saved without them): those of the preset its item types came from
    (most of its types are that preset's), limited to the types it has. An inventory from no preset gets none: any type may stand in for
    another, as before."""
    keys = {str(k) for k in (item_types or {})}
    for p in PRESETS.values():
        fam = p["inventory"].type_families
        known = {t for ts in fam.values() for t in ts}
        if fam and keys and len(keys & known) >= max(2, 0.6 * len(keys)):
            return {f: [t for t in ts if t in keys] for f, ts in fam.items() if any(t in keys for t in ts)}
    return {}
