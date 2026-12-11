"""BusinessConfig: the structured description of ONE business, produced by onboarding.

This is the "Business Configuration Engine" input. Onboarding (dashboard form, AI interview, uploaded
documents — any mix) only ever has to produce this object; nothing downstream cares HOW it was collected.
Note what is NOT here: the industry does not select code paths. `sales_process.goal` does
("order" | "consult_and_book"), which is why a dental clinic and a real-estate agency can share one pack.
"""
from __future__ import annotations
from typing import Literal, Optional
from pydantic import BaseModel, Field


class OptionChoice(BaseModel):
    name: str
    price_minor: int = 0

class OptionGroup(BaseModel):
    name: str
    selection: Literal["single", "multiple"] = "single"
    required: bool = False
    max_included: Optional[int] = None
    options: list[OptionChoice] = Field(default_factory=list)

class Offering(BaseModel):
    name: str
    description: str = ""
    price_minor: Optional[int] = None
    price_note: str = ""                                   # e.g. "from", "on request"
    category: str = ""
    url: str = ""
    media: list[str] = Field(default_factory=list)
    details: dict[str, str] = Field(default_factory=dict)  # free-form facts shown on the card (location, size, title, ...)
    option_groups: list[OptionGroup] = Field(default_factory=list)
    # Digital products: the download link (or PDF) sent AUTOMATICALLY once payment is verified. Never shown before payment.
    delivery_url: str = ""

class FAQ(BaseModel):
    question: str
    answer: str

class Slot(BaseModel):
    name: str
    label: str = ""
    type: Literal["text", "number", "money", "enum", "bool"] = "text"
    values: list[str] = Field(default_factory=list)
    aliases: dict[str, list[str]] = Field(default_factory=dict)   # canonical value -> other words customers use
    required: bool = True
    ask: str = ""

class Identity(BaseModel):
    name: str = ""
    industry: str = ""            # descriptive only — never selects behaviour
    description: str = ""
    website: str = ""
    address: str = ""
    languages: list[str] = Field(default_factory=lambda: ["English"])
    timezone: str = "Africa/Lagos"
    currency: str = "NGN"
    facts: dict[str, str] = Field(default_factory=dict)   # official links / handles / emails the bot may quote

class SalesProcess(BaseModel):
    goal: Optional[Literal["order", "consult_and_book"]] = None
    notes: str = ""

class BookingCfg(BaseModel):
    enabled: bool = False
    subject_label: str = "appointment"

class Handoff(BaseModel):
    contact_name: str = ""
    staff_phones: list[str] = Field(default_factory=list)
    human_request_patterns: list[str] = Field(default_factory=list)

class Communication(BaseModel):
    tone: str = "warm, brief and professional"
    greeting: str = ""
    rules: list[str] = Field(default_factory=list)
    # How much the assistant does on its own:
    #   full_auto   - answers every message (the default)
    #   after_hours - answers only OUTSIDE `hours`; during opening hours your team answers on the phone as usual
    #   assist      - writes every reply as a draft that a person approves (or edits) in the dashboard before it is sent
    mode: Literal["full_auto", "after_hours", "assist"] = "full_auto"

class Restrictions(BaseModel):
    never_say: list[str] = Field(default_factory=list)
    prohibited_claims: list[str] = Field(default_factory=list)

class Integrations(BaseModel):
    payments: Optional[str] = None            # "paystack"
    payments_connected: bool = False
    channel_connected: bool = False

class InventoryAttribute(BaseModel):
    """One thing customers filter on (bedrooms, parking, engine size, class size ...). Pure data: no attribute is special in code."""
    name: str                                               # key in listings.attributes
    label: str = ""
    type: Literal["number", "text", "enum", "bool"] = "text"
    values: list[str] = Field(default_factory=list)         # enum values
    aliases: dict[str, list[str]] = Field(default_factory=dict)   # canonical value -> words customers use
    words: list[str] = Field(default_factory=list)          # words that name this attribute in a message ("bed", "bedroom", "br")
    match: Literal["min", "max", "exact"] = "exact"         # number: "min" = the listing must have AT LEAST what they ask
    tolerance: float = 0                                    # number: how far off still counts as a CLOSE alternative
    public: bool = True                                     # shown to customers; False = staff-only, never on a card or in the prompt
    keys: list[str] = Field(default_factory=list)           # detail names that carry it in configured offerings ("plot size", "title documents")

class Inventory(BaseModel):
    """Where the things the business offers live, and how customers describe them.
    source="config": the offerings list above (small catalogues). source="listings": the listings table managed in the agency portal
    (thousands of items, live availability, structured matching)."""
    source: Literal["config", "listings"] = "config"
    noun: str = "listing"                                   # what one item is called to customers: property, car, course
    categories: dict[str, list[str]] = Field(default_factory=dict)   # canonical -> words: {"rent": ["rent", "rental", "lease"]}
    item_types: dict[str, list[str]] = Field(default_factory=dict)   # canonical -> words: {"flat": ["flat", "apartment"]}
    attributes: list[InventoryAttribute] = Field(default_factory=list)
    features: dict[str, list[str]] = Field(default_factory=dict)     # canonical -> words: {"pool": ["pool", "swimming pool"]}
    nearby: dict[str, list[str]] = Field(default_factory=dict)       # area -> areas customers often accept instead
    # family -> item types: {"land": ["land"], "homes": ["flat", "duplex"], "commercial": ["shop"]}. A record of another FAMILY is never offered
    # as a close alternative (a house is not "close" to a plot of land); other types in the same family can be. Empty = no families.
    type_families: dict[str, list[str]] = Field(default_factory=dict)
    price_tolerance: float = 0.15                           # up to 15% over budget is offered as a CLOSE alternative, never as a match
    # source="config" only: search the offerings with the same structured matching as live listings (rent/sale, area, budget, size as hard
    # filters; honest close options). None = automatic: on when most offerings are the kind of thing a preset describes (properties).
    match_offerings: Optional[bool] = None

class BusinessConfig(BaseModel):
    identity: Identity = Field(default_factory=Identity)
    offerings: list[Offering] = Field(default_factory=list)
    faqs: list[FAQ] = Field(default_factory=list)
    qualification_slots: list[Slot] = Field(default_factory=list)
    stuck_after_user_messages: int = 14
    sales_process: SalesProcess = Field(default_factory=SalesProcess)
    booking: BookingCfg = Field(default_factory=BookingCfg)
    hours: dict[str, Optional[list[str]]] = Field(default_factory=dict)   # {"default": ["09:00","18:00"], "6": null}
    handoff: Handoff = Field(default_factory=Handoff)
    communication: Communication = Field(default_factory=Communication)
    restrictions: Restrictions = Field(default_factory=Restrictions)
    integrations: Integrations = Field(default_factory=Integrations)
    inventory: Inventory = Field(default_factory=Inventory)
