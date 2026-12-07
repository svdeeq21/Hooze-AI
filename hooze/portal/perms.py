"""Who may do what in the agency portal. ONE table, checked on the server for every request (the UI only hides buttons).

owner   — everything, including managing administrators and other owners.
admin   — runs the agency day to day: listings, leads, inspections, staff (except owners), settings.
agent   — works leads and inspections; can change a listing's availability; cannot edit listings, staff or settings.
           On leads and inspections an agent may change only those assigned to them, or unassigned ones (to claim them).
viewer  — read-only.
"""
from __future__ import annotations

ALL = {"owner", "admin", "agent", "viewer"}
STAFF = {"owner", "admin", "agent"}
MANAGERS = {"owner", "admin"}

PERMS: dict[str, set[str]] = {
    "read": ALL,
    "listings.write": MANAGERS,           # create / edit / import / archive
    "listings.status": STAFF,             # available / reserved / sold / ...
    "leads.write": STAFF,                 # stage, notes, follow-up (agents: own or unassigned only)
    "leads.assign": MANAGERS,             # assign to someone else
    "inspections.write": STAFF,           # confirm / reschedule / decline / complete (agents: own or unassigned only)
    "conversations.reply": STAFF,
    "conversations.control": STAFF,       # pause / resume the assistant
    "users.manage": MANAGERS,             # invite, change role, deactivate (admins cannot touch owners)
    "settings.write": MANAGERS,
    "audit.read": MANAGERS,
}


def can(role: str, perm: str) -> bool:
    return role in PERMS.get(perm, set())


def can_manage_user(actor_role: str, target_role: str, new_role: str | None = None) -> bool:
    """Admins manage agents, viewers and other admins; only an owner can create, change or remove an owner."""
    if actor_role == "owner":
        return True
    if actor_role == "admin":
        return target_role != "owner" and (new_role or target_role) != "owner"
    return False


def owns_or_unassigned(user: dict, row: dict, field: str = "assigned_user_id") -> bool:
    return user.get("role") in MANAGERS or row.get(field) in (None, "", user.get("id"))
