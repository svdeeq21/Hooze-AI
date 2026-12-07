"""Agency staff authentication: passwords, sessions, one-time invite/reset links.

Rules (all enforced here, server-side):
  * Passwords are hashed with scrypt (stdlib, no new dependency) with a per-user salt. Plaintext is never stored or logged.
  * Sessions are opaque random bearer tokens. Only their sha256 is stored, so a database leak does not leak live sessions.
    A session expires after SESSION_IDLE of inactivity and SESSION_MAX in total, and is revoked on logout / password change.
  * Invite and reset links are one-time: the token is stored hashed and consumed by ONE atomic database update
    (`consume_auth_token`), so a link clicked twice — or by two people at once — works once.
  * Five wrong passwords lock the account for 15 minutes. The error never says whether the e-mail exists.
  * A user of a SUSPENDED agency cannot sign in, and their existing sessions stop working.
"""
from __future__ import annotations
import base64, hashlib, hmac, re, secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from hooze.kernel.db import first
from hooze.security import sha256_hex

ROLES = ("owner", "admin", "agent", "viewer")
SESSION_IDLE = timedelta(hours=12)
SESSION_MAX = timedelta(days=7)
INVITE_TTL = timedelta(days=7)
RESET_TTL = timedelta(hours=2)
MAX_FAILED = 5
LOCK_FOR = timedelta(minutes=15)
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[a-z]{2,}$", re.I)


class AuthError(Exception):
    """A sign-in/token failure. `status` is the HTTP status the API answers with; the message is safe to show."""
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


def normalize_email(email: str) -> str:
    e = (email or "").strip().lower()
    if not EMAIL_RE.match(e):
        raise AuthError("Enter a valid e-mail address.", 422)
    return e


def password_problem(pw: str) -> Optional[str]:
    """None if acceptable. Length beats composition rules (NIST 800-63B); reject the obvious."""
    if len(pw or "") < 10:
        return "Use at least 10 characters."
    if len(pw) > 200:
        return "That password is too long."
    if pw.lower() in {"password123", "1234567890", "qwertyuiop", "hoozeagency", "password12"} or len(set(pw)) < 4:
        return "That password is too easy to guess."
    return None


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, **_SCRYPT)
    return "scrypt$%d$%d$%d$%s$%s" % (_SCRYPT["n"], _SCRYPT["r"], _SCRYPT["p"], base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


_DUMMY = None


def verify_password(pw: str, stored: Optional[str]) -> bool:
    """Constant-time. With no stored hash it still does the same work, so response time does not reveal whether an account exists."""
    global _DUMMY
    if not stored:
        _DUMMY = _DUMMY or hash_password("not-a-real-password")
        stored, ok_if_match = _DUMMY, False
    else:
        ok_if_match = True
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt((pw or "").encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(base64.b64decode(dk)))
        return ok_if_match and hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def public_user(u: dict) -> dict:
    """The fields the browser may see. Never the password hash, lock counters or tokens."""
    return {k: u.get(k) for k in ("id", "tenant_id", "email", "name", "phone", "role", "is_active", "is_available", "last_login_at",
                                  "onboarding", "notification_prefs", "created_at")} | {"invited": not u.get("password_hash")}


@dataclass
class SessionInfo:
    user: dict
    tenant: dict
    session_id: str


class PortalAuth:
    def __init__(self, pdb, clock):
        self.pdb, self.clock = pdb, clock

    def _iso(self, dt: datetime) -> str:
        return dt.isoformat()

    async def _tenant(self, tenant_id: str) -> Optional[dict]:
        return first(await self.pdb.table("tenants").select("*").eq("id", tenant_id).limit(1).execute())

    # ── sign in / out ─────────────────────────────────────────────
    async def login(self, email: str, password: str, user_agent: str = "") -> tuple[str, SessionInfo]:
        generic = AuthError("That e-mail and password don't match an account.")
        try:
            email = normalize_email(email)
        except AuthError:
            verify_password(password, None)
            raise generic
        user = first(await self.pdb.table("agency_users").select("*").eq("email", email).limit(1).execute())
        now = self.clock()
        if user and user.get("locked_until") and datetime.fromisoformat(user["locked_until"]) > now:
            verify_password(password, None)
            raise AuthError("Too many attempts. Try again in a few minutes, or reset your password.", 429)
        if not verify_password(password, (user or {}).get("password_hash")):
            if user:
                n = int(user.get("failed_logins") or 0) + 1
                patch = {"failed_logins": n} | ({"locked_until": self._iso(now + LOCK_FOR), "failed_logins": 0} if n >= MAX_FAILED else {})
                await self.pdb.table("agency_users").update(patch).eq("id", user["id"]).execute()
            raise generic
        if not user.get("is_active"):
            raise AuthError("This account has been deactivated. Ask your agency owner to restore access.", 403)
        tenant = await self._tenant(user["tenant_id"])
        if not tenant or tenant.get("status") == "suspended":
            raise AuthError("This agency's account is suspended. Contact Hooze support.", 403)
        await self.pdb.table("agency_users").update({"failed_logins": 0, "locked_until": None, "last_login_at": self._iso(now)}).eq("id", user["id"]).execute()
        token = new_token()
        row = (await self.pdb.table("user_sessions").insert({"tenant_id": user["tenant_id"], "user_id": user["id"], "token_hash": sha256_hex(token),
                                                             "expires_at": self._iso(now + SESSION_IDLE), "last_seen_at": self._iso(now),
                                                             "user_agent": (user_agent or "")[:200]}).execute()).data[0]
        user["last_login_at"] = self._iso(now)
        return token, SessionInfo(user=user, tenant=tenant, session_id=row["id"])

    async def resolve(self, token: str) -> SessionInfo:
        """Bearer token -> live session. Slides the idle expiry forward (at most once a minute, capped at SESSION_MAX)."""
        if not token or len(token) > 200:
            raise AuthError("Please sign in.")
        s = first(await self.pdb.table("user_sessions").select("*").eq("token_hash", sha256_hex(token)).limit(1).execute())
        now = self.clock()
        if not s or s.get("revoked_at") or datetime.fromisoformat(s["expires_at"]) <= now:
            raise AuthError("Your session has ended. Please sign in again.")
        user = first(await self.pdb.table("agency_users").select("*").eq("id", s["user_id"]).eq("tenant_id", s["tenant_id"]).limit(1).execute())
        if not user or not user.get("is_active"):
            raise AuthError("This account has been deactivated.", 403)
        tenant = await self._tenant(user["tenant_id"])
        if not tenant or tenant.get("status") == "suspended":
            raise AuthError("This agency's account is suspended. Contact Hooze support.", 403)
        last = datetime.fromisoformat(s.get("last_seen_at") or s["created_at"])
        if now - last > timedelta(minutes=1):
            cap = datetime.fromisoformat(s["created_at"]) + SESSION_MAX
            await self.pdb.table("user_sessions").update({"last_seen_at": self._iso(now), "expires_at": self._iso(min(now + SESSION_IDLE, cap))}).eq("id", s["id"]).execute()
        return SessionInfo(user=user, tenant=tenant, session_id=s["id"])

    async def logout(self, session_id: str) -> None:
        await self.pdb.table("user_sessions").update({"revoked_at": self._iso(self.clock())}).eq("id", session_id).execute()

    async def revoke_all(self, user_id: str, except_session: Optional[str] = None) -> None:
        rows = (await self.pdb.table("user_sessions").select("id, revoked_at").eq("user_id", user_id).execute()).data or []
        for r in rows:
            if not r.get("revoked_at") and r["id"] != except_session:
                await self.pdb.table("user_sessions").update({"revoked_at": self._iso(self.clock())}).eq("id", r["id"]).execute()

    # ── invites / resets ──────────────────────────────────────────
    async def issue_token(self, user: dict, purpose: str, created_by: str) -> str:
        """A fresh one-time link token. Earlier unused tokens of the same purpose stop working (only the newest link is valid)."""
        now = self.clock()
        old = (await self.pdb.table("auth_tokens").select("id, used_at").eq("user_id", user["id"]).eq("purpose", purpose).execute()).data or []
        for r in old:
            if not r.get("used_at"):
                await self.pdb.table("auth_tokens").update({"used_at": self._iso(now)}).eq("id", r["id"]).execute()
        token = new_token()
        await self.pdb.table("auth_tokens").insert({"tenant_id": user["tenant_id"], "user_id": user["id"], "purpose": purpose, "token_hash": sha256_hex(token),
                                                    "expires_at": self._iso(now + (INVITE_TTL if purpose == "invite" else RESET_TTL)), "created_by": created_by[:80]}).execute()
        return token

    async def redeem(self, token: str, purpose: str, password: str, name: Optional[str] = None) -> dict:
        problem = password_problem(password)
        if problem:
            raise AuthError(problem, 422)
        if not token or len(token) > 200:
            raise AuthError("This link is invalid or has expired. Ask for a new one.", 400)
        row = first(await self.pdb.rpc("consume_auth_token", {"p_token_hash": sha256_hex(token), "p_purpose": purpose}).execute())
        if not row:
            raise AuthError("This link is invalid, was already used, or has expired. Ask for a new one.", 400)
        patch = {"password_hash": hash_password(password), "failed_logins": 0, "locked_until": None}
        if name and name.strip():
            patch["name"] = name.strip()[:120]
        await self.pdb.table("agency_users").update(patch).eq("id", row["user_id"]).eq("tenant_id", row["tenant_id"]).execute()
        await self.revoke_all(row["user_id"])                # a reset ends every session that might belong to whoever knew the old password
        return first(await self.pdb.table("agency_users").select("*").eq("id", row["user_id"]).limit(1).execute()) or {}

    async def change_password(self, user: dict, current: str, new: str, session_id: str) -> None:
        if not verify_password(current, user.get("password_hash")):
            raise AuthError("Your current password is not correct.", 403)
        problem = password_problem(new)
        if problem:
            raise AuthError(problem, 422)
        await self.pdb.table("agency_users").update({"password_hash": hash_password(new)}).eq("id", user["id"]).execute()
        await self.revoke_all(user["id"], except_session=session_id)
