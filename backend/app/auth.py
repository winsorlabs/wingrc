"""Authentication: session management, password hashing, FastAPI dependencies.

Credential resolution order in get_current_user:
  1. wingrc_session cookie (human sessions)
  2. Authorization: Bearer wingrc_<token> header (API tokens)

Session and state cookies are HttpOnly + SameSite=Lax. Secure is meant to
follow WINGRC_ENVIRONMENT: the four set/clear cookie helpers below read
settings.environment == "production".
Until the compose-hardening slice, docker-compose.yml pinned the variable to
"development" where no .env could reach it, so compose deployments, live
included, issued every cookie without Secure (docs/roadmap.md, "The compose
file ships default credentials").

State cookies (wingrc_auth_flow, wingrc_mfa_pending, wingrc_mfa_setup) are signed
with HMAC-SHA256 using WINGRC_AUTH_FLOW_SECRET, which has no default and is
refused when short or the old public default (auth_flow_secret()). They carry
a short-lived payload (5 min) for the OIDC code exchange and the in-progress
MFA verification step respectively.

Password hashing: PBKDF2-HMAC-SHA256 with 600,000 iterations (NIST SP 800-63B /
SP 800-132). bcrypt/argon2/scrypt are not FIPS-140-validated; stdlib hashlib is.

Account lockout: exponential backoff — 5 failures triggers 15min * 2^lockout_count
(capped at 8h). After 3 lockout events requires_admin_reset is set.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.request
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from . import breached_passwords
from .audit import set_current_actor
from .config import get_settings
from .db import get_session
from .rls import set_current_org

logger = logging.getLogger(__name__)

_HASH_ALGO = "sha256"
_PBKDF2_ITERS = 600_000
_LOCKOUT_THRESHOLD = 5
_LOCKOUT_BASE_MINUTES = 15
_LOCKOUT_MAX_HOURS = 8
_LOCKOUT_RESET_COUNT = 3
_BACKUP_CODE_COUNT = 10
_PASSWORD_MIN_LEN = 15
_PASSWORD_MAX_LEN = 128
_STATE_COOKIE_TTL = 300  # 5 minutes
_TOKEN_PREFIX = "wingrc_"

# Single ranking definition shared by API token minting (routers/users.py,
# a token cannot be minted above the issuer's/target's own rank) and token
# resolution below (a token cannot outlive the demotion of the user behind
# it — see _resolve_api_token). Renumbered for consultant_admin (migration
# 0034), slotted above msp_engineer/below msp_admin: only min()/comparison
# expressions consume this map (verified before renumbering — no persisted
# integer depends on the old values), so this is a pure code-level change,
# no data migration needed. Rank alone does NOT imply route access — which
# roles can reach which endpoints is an explicit per-route allowlist (see
# routers/integrations.py, routers/objectives.py, routers/audit_log.py,
# routers/users.py, routers/orgs.py for the consultant_admin
# can/cannot classification), never inferred from where a role sits here.
_ROLE_RANK = {
    "msp_admin": 5,
    "consultant_admin": 4,
    "msp_engineer": 3,
    "customer_poc": 2,
    "c3pao_assessor": 1,
}


# ---------------------------------------------------------------------------
# Resolved identity (works for both session and API token auth)
# ---------------------------------------------------------------------------

@dataclass
class CurrentUser:
    id: Any  # uuid.UUID
    org_id: Any  # uuid.UUID
    email: str
    display_name: str
    role: str
    is_active: bool
    login_method: str
    mfa_enrolled: bool


def actor_type_for(current_user: CurrentUser) -> str:
    """API tokens can carry any role including msp_admin, so a token-driven
    call is not the same thing as a human at the keyboard — actor_type must
    reflect that rather than hardcoding "user" regardless of login_method.

    login_method here is the underlying account's own type (see
    User.login_method's CHECK constraint: 'sso'/'local'/'api'), not which
    mechanism authenticated *this* request — a human account can still
    authenticate via a personal Bearer token (routers/users.py's
    create_api_token) while remaining actor_type="user"; only a dedicated
    login_method='api' service-account user is actor_type="api".
    """
    return "api" if current_user.login_method == "api" else "user"


# ---------------------------------------------------------------------------
# Password hashing (PBKDF2-HMAC-SHA256, FIPS-140 compatible)
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(32)
    h = hashlib.pbkdf2_hmac(_HASH_ALGO, password.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"{_PBKDF2_ITERS}${salt.hex()}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        iters_str, salt_hex, hash_hex = stored.split("$")
        iters = int(iters_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    candidate = hashlib.pbkdf2_hmac(_HASH_ALGO, password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(candidate, expected)


def validate_password_policy(password: str) -> list[str]:
    errors: list[str] = []
    if len(password) < _PASSWORD_MIN_LEN:
        errors.append(f"Password must be at least {_PASSWORD_MIN_LEN} characters.")
    if len(password) > _PASSWORD_MAX_LEN:
        errors.append(f"Password must not exceed {_PASSWORD_MAX_LEN} characters.")
    return errors


COMMON_PASSWORDS_PATH = breached_passwords.PATH


def common_password_list_problem() -> str | None:
    """Why the bundled breached-password list is not checking fully, or None.

    Until 2026-11-27 the list did not exist, and until 2026-11-20 its
    absence read as an empty set with nothing logged, so the local check
    passed every password. Only the HIBP call checked, and it fails open, so
    a deployment that cannot reach HIBP (air-gapped, GCC High) had no
    breached-password check (docs/roadmap.md, "The bundled breached-password
    list does not exist"). Logged at startup and reported by /health.

    `missing`, `empty` and `stale` check nothing. `incomplete` is a file
    whose keys do not match the count its header says `build` wrote
    (`breached_passwords.damage`): truncated, half-written or damaged. Its
    keys are still asked, since a key read is a key `build` wrote and a
    wrong refusal is the safe direction, but the list is weaker than it
    claims, and says so.

    The whole file is read once per path and kept, so /health costs a
    dict lookup after the first call (at startup, main.py's).
    """
    if not get_settings().pwned_passwords_check:
        return None
    return _common_passwords()[1]


def _load_common_passwords(path: str) -> tuple[frozenset[str], str | None]:
    """The keys to ask and the problem, if any; a problem is logged."""
    hibp_only = (
        "so only the HIBP lookup checks for breached passwords, and it passes "
        "every password when HIBP cannot be reached"
    )
    keys: frozenset[str] = frozenset()
    try:
        header, keys = breached_passwords.read(path)
    except FileNotFoundError:
        problem = f"missing: {path} does not exist, {hibp_only}"
    else:
        if not keys:
            problem = f"empty: {path} holds no keys, {hibp_only}"
        elif header.get("key_version") != str(breached_passwords.KEY_VERSION):
            problem = (
                f"stale: {path} has key_version {header.get('key_version')!r}, "
                f"this build reads {breached_passwords.KEY_VERSION}, {hibp_only}"
            )
            keys = frozenset()
        elif (damage := breached_passwords.damage(header, keys)) is not None:
            problem = (
                f"incomplete: {path} is not the file its header describes ({damage}), "
                f"so it refuses fewer breached passwords than it should; rebuild it "
                f"and compare (python -m app.breached_passwords --check)"
            )
        else:
            problem = None
    if problem is not None:
        logger.error("breached-password list %s", problem)
    return keys, problem


_COMMON_PASSWORDS: dict[str, tuple[frozenset[str], str | None]] = {}


def _common_passwords() -> tuple[frozenset[str], str | None]:
    path = COMMON_PASSWORDS_PATH
    if path not in _COMMON_PASSWORDS:
        _COMMON_PASSWORDS[path] = _load_common_passwords(path)
    return _COMMON_PASSWORDS[path]


def check_pwned_password(password: str) -> bool:
    """True if the password appears in known breach lists.

    Checks the bundled list first (app/breached_passwords.py: instant, no
    network, and the only check where HIBP cannot be reached), then queries
    the Pwned Passwords k-anonymity API. Only the first 5 hex chars of the
    SHA-1 hash are sent — the password itself is never transmitted.

    Returns False on API timeout or network error (fail open, log warning).
    SHA-1 is used here purely for the HIBP lookup protocol, not for security;
    usedforsecurity=False satisfies FIPS-mode validation.
    """
    settings = get_settings()
    if not settings.pwned_passwords_check:
        return False

    if breached_passwords.breached_key(password) in _common_passwords()[0]:
        return True

    try:
        sha1 = hashlib.sha1(password.encode("utf-8"), usedforsecurity=False).hexdigest().upper()
        prefix, suffix = sha1[:5], sha1[5:]
        url = f"https://api.pwnedpasswords.com/range/{prefix}"
        req = urllib.request.Request(url, headers={"Add-Padding": "true"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            body = resp.read().decode()
        for line in body.splitlines():
            if ":" in line:
                h, _ = line.split(":", 1)
                if h.upper() == suffix:
                    return True
    except Exception:
        pass  # API unreachable: fail open
    return False


# ---------------------------------------------------------------------------
# Password history / reuse (I.5)
# ---------------------------------------------------------------------------

def check_password_reuse(
    db: Session, user_id: uuid.UUID, password: str, generations: int
) -> bool:
    """True if `password` matches any of the user's last `generations` hashes.

    Runs up to `generations` PBKDF2 verifications at 600k iterations each —
    real CPU time (see hash_password). Belongs only on the set/reset path,
    never on login.

    Orders by seq, not created_at — see PasswordHistory.seq / migration 0020.
    """
    from .models import PasswordHistory

    hashes = db.execute(
        select(PasswordHistory.password_hash)
        .where(PasswordHistory.user_id == user_id)
        .order_by(PasswordHistory.seq.desc())
        .limit(generations)
    ).scalars().all()
    return any(verify_password(password, h) for h in hashes)


def record_password(db: Session, user_id: uuid.UUID, password_hash: str) -> None:
    """Insert a password_history row, then trim beyond the configured
    generation count (config.py: password_history_generations).

    Orders by seq, not created_at — see PasswordHistory.seq / migration 0020.
    """
    from .models import PasswordHistory

    settings = get_settings()
    db.add(PasswordHistory(user_id=user_id, password_hash=password_hash))
    db.flush()

    stale_ids = db.execute(
        select(PasswordHistory.id)
        .where(PasswordHistory.user_id == user_id)
        .order_by(PasswordHistory.seq.desc())
        .offset(settings.password_history_generations)
    ).scalars().all()
    if stale_ids:
        db.execute(delete(PasswordHistory).where(PasswordHistory.id.in_(stale_ids)))


# ---------------------------------------------------------------------------
# Lockout helpers
# ---------------------------------------------------------------------------

def _lockout_duration_minutes(lockout_count: int) -> int:
    minutes = _LOCKOUT_BASE_MINUTES * (2 ** (lockout_count - 1))
    return min(minutes, _LOCKOUT_MAX_HOURS * 60)


def apply_failed_login(db: Session, user: Any) -> None:
    """Increment failure counter; set lockout if threshold reached."""
    user.failed_login_count += 1
    if user.failed_login_count >= _LOCKOUT_THRESHOLD:
        user.lockout_count += 1
        user.failed_login_count = 0
        minutes = _lockout_duration_minutes(user.lockout_count)
        user.locked_until = datetime.now(UTC) + timedelta(minutes=minutes)
        if user.lockout_count >= _LOCKOUT_RESET_COUNT:
            user.requires_admin_reset = True


def clear_failed_login(user: Any) -> None:
    user.failed_login_count = 0
    user.locked_until = None


# ---------------------------------------------------------------------------
# Login rate limit by source IP (distinct from per-account lockout above)
# ---------------------------------------------------------------------------
#
# apply_failed_login gates one account after repeated failures against it.
# That alone permits spraying one attempt each across many accounts from a
# single source — no individual account ever reaches its own threshold.
# This gates the source address instead, independent of which account(s)
# it targets.
#
# In-memory fixed-window counter: this deployment runs a single uvicorn
# process per instance (see backend/Dockerfile — no --workers), so there is
# no cross-process state to reconcile. Resets on process restart, an
# accepted tradeoff for this control (see docs/PLAN-auth-rbac-completion.md
# I.6) rather than adding a DB table or an external store for it.

_LOGIN_RATE_LIMIT = 20  # attempts
_LOGIN_RATE_WINDOW_SECONDS = 900  # 15 minutes

_login_attempts: dict[str, tuple[float, int]] = {}


def get_client_ip(request: Request) -> str:
    """Resolve the real client address behind the nginx reverse proxy.

    deploy/nginx/nginx.conf sets X-Real-IP from its own $remote_addr,
    overwriting any client-supplied value — not spoofable through nginx.
    request.client.host alone would resolve to nginx's own address in the
    deployed topology, since uvicorn isn't run with --proxy-headers. Falls
    back to request.client.host for direct-connection dev/tests, where
    there is no proxy in front to set the header at all.
    """
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip
    return request.client.host if request.client else "unknown"


def check_login_rate_limit(ip: str) -> None:
    """Raise 429 once an IP exceeds _LOGIN_RATE_LIMIT attempts within the window."""
    now = time.monotonic()
    window_start, count = _login_attempts.get(ip, (now, 0))
    if now - window_start > _LOGIN_RATE_WINDOW_SECONDS:
        window_start, count = now, 0
    count += 1
    _login_attempts[ip] = (window_start, count)
    if count > _LOGIN_RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts from this address. Try again later.",
        )


# ---------------------------------------------------------------------------
# State cookie signing (HMAC-SHA256)
# ---------------------------------------------------------------------------

# The default auth_flow_secret had until 2026-11-17. It is in a public repo,
# so a deployment still configured with it is refused by name, not accepted.
PUBLIC_DEFAULT_AUTH_FLOW_SECRET = "dev-auth-flow-secret-change-in-production"
MIN_AUTH_FLOW_SECRET_LENGTH = 32


class AuthFlowSecretError(RuntimeError):
    """WINGRC_AUTH_FLOW_SECRET is unset, too short, or the public default."""


def auth_flow_secret() -> bytes:
    """The state-cookie HMAC key, or AuthFlowSecretError.

    Fails closed: signing refuses (the request errors) and verifying rejects
    every cookie, so no state cookie is ever made or accepted under a
    missing or public key (tests/test_auth_flow_secret.py)."""
    secret = get_settings().auth_flow_secret
    if not secret:
        problem = "is not set"
    elif secret == PUBLIC_DEFAULT_AUTH_FLOW_SECRET:
        problem = "is the public default from the repo"
    elif len(secret) < MIN_AUTH_FLOW_SECRET_LENGTH:
        problem = f"is shorter than {MIN_AUTH_FLOW_SECRET_LENGTH} characters"
    else:
        return secret.encode()
    raise AuthFlowSecretError(
        f"WINGRC_AUTH_FLOW_SECRET {problem}. Set it in .env "
        "(docs/deployment.md, step 1); sign-in is refused until it is."
    )


def sign_state_cookie(payload: dict[str, Any]) -> str:
    """Encode payload as URL-safe base64 + HMAC-SHA256 signature."""
    secret = auth_flow_secret()
    msg = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    b64 = base64.urlsafe_b64encode(msg).rstrip(b"=").decode()
    return f"{b64}.{sig}"


def verify_state_cookie(value: str) -> dict[str, Any] | None:
    try:
        b64, sig = value.rsplit(".", 1)
        padding = 4 - len(b64) % 4
        msg = base64.urlsafe_b64decode(b64 + "=" * padding)
        secret = auth_flow_secret()
        expected = hmac.new(secret, msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(msg)
        # Check TTL
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def make_state_payload(extra: dict[str, Any]) -> dict[str, Any]:
    return {**extra, "exp": int(time.time()) + _STATE_COOKIE_TTL}


# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------

def _token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_secret(prefix: str = "") -> tuple[str, str]:
    """Generate a random secret and its hash. Returns (raw, hash).

    The raw value is what gets shown to the caller once and is never stored;
    only the hash is persisted. Shared by every call site that mints a
    bearer-style secret (session cookie, invite token, API token) so they
    stay byte-for-byte consistent instead of each reimplementing
    token_urlsafe(32) + hashing.
    """
    raw = prefix + secrets.token_urlsafe(32)
    return raw, _token_hash(raw)


def create_session(db: Session, user: Any) -> tuple[Any, str]:
    """Create a UserSession row. Returns (session_row, raw_token).

    The raw token must be set as the wingrc_session cookie; it is never stored.
    """
    from .models import UserSession
    settings = get_settings()
    raw, token_hash = generate_secret()
    now = datetime.now(UTC)

    if settings.max_sessions_per_user > 0:
        _enforce_session_cap(db, user.id, settings.max_sessions_per_user, now)

    session_row = UserSession(
        user_id=user.id,
        org_id=user.home_org_id,
        token_hash=token_hash,
        created_at=now,
        expires_at=now + timedelta(hours=settings.session_expiry_hours),
    )
    db.add(session_row)
    return session_row, raw


def _enforce_session_cap(db: Session, user_id: uuid.UUID, cap: int, now: datetime) -> None:
    """Revoke the oldest active sessions for `user_id` beyond `cap`.

    Accounts for the session about to be created by this same call: the
    session under construction isn't added/flushed yet (SessionLocal has
    autoflush=False), so it can't appear in this SELECT regardless — the
    +1 below reserves its slot in the cap rather than relying on that.
    Self-healing if the cap is lowered after sessions already exceed it:
    each new login trims down toward the new cap rather than requiring a
    one-time cleanup.
    """
    from .models import UserSession

    existing = db.execute(
        select(UserSession)
        .where(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        .order_by(UserSession.created_at.asc())
    ).scalars().all()

    excess = len(existing) + 1 - cap
    if excess <= 0:
        return
    for stale in existing[:excess]:
        stale.revoked_at = now


def revoke_user_sessions(db: Session, user_id: uuid.UUID) -> None:
    """Revoke every live session for a user (does not commit).

    Shared by every write path that sets a user inactive (routers/users.py:
    deactivate_user, patch_user's is_active=False case, reset_user_mfa) so
    they revoke identically instead of each re-implementing the query.
    tests/test_offboarding.py fails on a function there that sets
    is_active False without calling this.
    """
    db.execute(
        text(
            "UPDATE user_session SET revoked_at = :now"
            " WHERE user_id = :uid AND revoked_at IS NULL"
        ),
        {"now": datetime.now(UTC), "uid": user_id},
    )


def set_session_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        "wingrc_session",
        raw_token,
        httponly=True,
        samesite="lax",
        path="/api",
        max_age=settings.session_expiry_hours * 3600,
        secure=(settings.environment == "production"),
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.set_cookie(
        "wingrc_session",
        "",
        httponly=True,
        samesite="lax",
        path="/api",
        max_age=0,
        secure=(settings.environment == "production"),
    )


def set_state_cookie(response: Response, name: str, payload: dict[str, Any]) -> None:
    settings = get_settings()
    response.set_cookie(
        name,
        sign_state_cookie(payload),
        httponly=True,
        samesite="lax",
        path="/api/auth",
        max_age=_STATE_COOKIE_TTL,
        secure=(settings.environment == "production"),
    )


def clear_state_cookie(response: Response, name: str) -> None:
    settings = get_settings()
    response.set_cookie(
        name, "", httponly=True, samesite="lax",
        path="/api/auth", max_age=0,
        secure=(settings.environment == "production"),
    )


# ---------------------------------------------------------------------------
# FastAPI auth dependencies
# ---------------------------------------------------------------------------

def _get_current_user_sync(request: Request, db: Session) -> CurrentUser:
    """The actual blocking work: session/API-token resolution against
    Postgres (auth.resolve_session/auth.resolve_api_token, an activity-
    heartbeat UPDATE + commit, a User lookup, an org_membership role
    lookup — several real round trips). Split out so get_current_user can
    run it in the threadpool via run_in_threadpool while still stamping
    the audit-actor ContextVar directly in the request's own asyncio task
    — see get_current_user's docstring for why both properties are needed
    at once and why they don't conflict.
    """
    raw_session = request.cookies.get("wingrc_session")
    if raw_session:
        return _resolve_session(db, raw_session)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return _resolve_api_token(db, auth_header[7:])
    raise HTTPException(status_code=401, detail="Not authenticated")


async def get_current_user(
    request: Request,
    db: Session = Depends(get_session),
) -> CurrentUser:
    """Resolve wingrc_session cookie or Bearer token. Raises 401 if absent/invalid.

    Every protected route depends on this function, directly or
    transitively via require_org_access/require_write/require_role, so
    stamping the audit actor ContextVar here (rather than in each of those
    wrapper dependencies) covers every authenticated request exactly once
    — FastAPI caches a dependency's result per request, so this body only
    actually runs once even when multiple dependencies in the same request
    depend on it. See audit.py's module docstring for the full rationale.

    async, not sync `def`, and that is load-bearing, not stylistic: every
    other dependency and every endpoint in this codebase is a sync `def`
    (held by tests/test_route_concurrency.py since 2026-11-19; until then
    thirteen endpoints were not, and blocked the event loop),
    which FastAPI dispatches via anyio's threadpool — each such dispatch
    runs in its OWN copy of the current context, and a ContextVar.set()
    made inside one dispatch never propagates back out to sibling
    dispatches (proven the hard way: set_current_actor() called from here
    as a sync function left every log_event() call in the endpoint's own,
    separately-dispatched thread still seeing "system", even though this
    function's own return value/CurrentUser was correctly resolved).
    _current_ip avoids this because it's set in main.py's `async def`
    middleware, which runs directly in the request's own task, before any
    threadpool dispatch happens — every subsequent sync dispatch (every
    dependency, then the endpoint) copies its context from that
    already-mutated ambient context. Making this function `async def`
    puts it in the same position: FastAPI awaits it directly in the
    request's task instead of thread-dispatching it, so set_current_actor()
    here mutates the same ambient context every later sync dispatch copies
    from.

    The actual credential resolution (_get_current_user_sync) still runs
    in the threadpool via run_in_threadpool, not inline here — measured
    2026-09-09 against the running stack (real uvicorn + Postgres,
    concurrent load via a stdlib ThreadPoolExecutor client, see
    docs/roadmap.md's Done entry for the full numbers): with that blocking
    work running directly on the event loop (the shape this function had
    right after the audit-actor fix), 50 concurrent authenticated requests
    didn't just get slow, they starved the event loop entirely — even the
    unauthenticated /health check stopped responding, and the container's
    own Docker healthcheck failed, requiring a manual restart to recover.
    The same 50-concurrent load against a plain sync `def` version (which
    FastAPI threadpool-dispatches) degraded gracefully instead: worse
    latency (p95 ~455ms vs. single-digit ms), but zero failures and no
    server-wide impact. `run_in_threadpool` gets that same graceful
    degradation back while keeping set_current_actor() in this function's
    own body, which — per the paragraph above — is what actually needs to
    run directly in the request's task, not the DB calls themselves.
    """
    user = await run_in_threadpool(_get_current_user_sync, request, db)
    set_current_actor(str(user.id), actor_type_for(user))
    return user


def _role_for_membership(
    db: Session, user_id: uuid.UUID, org_id: uuid.UUID, *, fallback: str
) -> str:
    """Look up the caller's role for (user_id, org_id) from org_membership.

    Callers must already have app.current_org set to org_id — this is
    then an ordinary, RLS-respecting same-org read, not a bypass. See
    require_org_access's docstring for why setting the GUC to exactly the
    org being asked about is the correct, narrowest context, not a
    broader one being opened up.

    Falls back to `fallback` (the legacy User.role column) if no
    membership row exists. This should never actually fire once every
    user-creation path provisions a membership at creation time (see
    org_membership.py, and the create_api_user fix at 41886f1) — logged
    loudly rather than silently, so a missing-membership bug doesn't
    masquerade as ordinary auth. Remove this fallback at M.9, once
    User.role itself is dropped and there's no longer a value to fall
    back to.
    """
    from .models import OrgMembership

    role = db.execute(
        select(OrgMembership.role).where(
            OrgMembership.user_id == user_id, OrgMembership.org_id == org_id
        )
    ).scalar_one_or_none()
    if role is not None:
        return role
    logger.warning(
        "No org_membership row for user_id=%s org_id=%s -- falling back to "
        "User.role (%s). This should not happen once every user-creation "
        "path provisions membership; see org_membership.py.",
        user_id, org_id, fallback,
    )
    return fallback


def _resolve_session(db: Session, raw: str) -> CurrentUser:
    from .models import User
    h = _token_hash(raw)
    settings = get_settings()

    row = db.execute(
        text("SELECT user_id, org_id, expires_at FROM auth.resolve_session(:h, :idle)"),
        {"h": h, "idle": settings.session_idle_minutes * 60},
    ).first()

    if row is None:
        raise HTTPException(status_code=401, detail="Session expired or invalid")

    # Set app.current_org for all subsequent RLS-gated queries in this request
    set_current_org(db, row.org_id)

    # Throttled activity heartbeat: only write when the stored value is more
    # than 60s stale, so a live session doesn't take a write on every single
    # request — bounds idle-check accuracy to ±60s, immaterial against a
    # 15-minute window. token_hash is unique-indexed, so it identifies the
    # session row without auth.resolve_session needing to also return its id.
    db.execute(
        text(
            "UPDATE user_session SET last_activity_at = now()"
            " WHERE token_hash = :h AND last_activity_at < now() - interval '60 seconds'"
        ),
        {"h": h},
    )

    # Commit immediately so the heartbeat survives session.close() even on a
    # pure GET request, which never calls commit() on its own — without
    # this, idle tracking would silently never advance for read-only
    # activity. This is not hypothetical: c3pao_assessor (I.2) is
    # permanently read-only, so every request that role makes is a GET —
    # under the bare UPDATE, an actively-reviewing assessor would
    # deterministically hit the idle timeout regardless of engagement.
    # SET LOCAL is transaction-scoped and this commit ends that
    # transaction. The manual re-issue that used to sit directly after this
    # commit is gone: rls.py's after_begin hook re-applies the recorded org
    # when the next transaction begins. These two call sites are where that
    # pattern was first written by hand; the hook generalises it so the next
    # author does not have to know to repeat it.
    db.commit()

    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated")

    # Default org/role: the user's home org and their membership there.
    # This is only the default — require_org_access overwrites both once
    # a specific request's path org_id is known (ADR 0009 M.4). Safe to
    # read under ordinary RLS: app.current_org is already set to
    # user.home_org_id, above.
    role = _role_for_membership(db, user.id, user.home_org_id, fallback=user.role)

    return CurrentUser(
        id=user.id,
        org_id=user.home_org_id,
        email=user.email,
        display_name=user.display_name,
        role=role,
        is_active=user.is_active,
        login_method=user.login_method,
        mfa_enrolled=user.mfa_enrolled,
    )


def _resolve_api_token(db: Session, raw: str) -> CurrentUser:
    from .models import User
    h = _token_hash(raw)
    now = datetime.now(UTC)

    row = db.execute(
        text(
            "SELECT id, org_id, user_id, role, expires_at, revoked_at"
            " FROM auth.resolve_api_token(:h)"
        ),
        {"h": h},
    ).first()

    if row is None:
        raise HTTPException(status_code=401, detail="Invalid API token")

    if row.revoked_at is not None:
        raise HTTPException(status_code=401, detail="API token revoked")

    if row.expires_at is not None and row.expires_at.replace(tzinfo=UTC) < now:
        raise HTTPException(status_code=401, detail="API token expired")

    # Set current_org then update last_used_at (RLS now satisfied).
    # Throttled the same way as _resolve_session's activity heartbeat: only
    # write when the stored value is more than 60s stale (or still NULL, its
    # pre-first-use state), so a hot token doesn't take a write on every
    # single request. Nothing here reads last_used_at to gate access — unlike
    # user_session.last_activity_at there is no idle timeout keyed off this
    # column — so a coarser value carries none of that risk, only less write
    # amplification.
    set_current_org(db, row.org_id)
    db.execute(
        text(
            "UPDATE api_token SET last_used_at = :now WHERE id = :id"
            " AND (last_used_at IS NULL OR last_used_at < :now - interval '60 seconds')"
        ),
        {"now": now, "id": row.id},
    )

    # Commit immediately so this survives session.close() even on a pure
    # GET request, which never calls commit() on its own — without this,
    # last_used_at would silently never advance for read-only Bearer-token
    # traffic (a read-only integration, or any token minted at
    # c3pao_assessor). Same fix shape as _resolve_session's activity
    # heartbeat: SET LOCAL is transaction-scoped and this commit ends that
    # transaction. The manual re-issue that used to sit directly after this
    # commit is gone: rls.py's after_begin hook re-applies the recorded org
    # when the next transaction begins. These two call sites are where that
    # pattern was first written by hand; the hook generalises it so the next
    # author does not have to know to repeat it.
    db.commit()

    user = db.get(User, row.user_id)
    if user is None:
        # api_token.user_id cascades on delete, so a token whose user is
        # invisible here was issued in an org other than that user's home
        # org: the `user` RLS policy only shows a row inside its home org.
        # This used to say "Account deactivated", which sent people to a
        # user record with nothing wrong with it.
        raise HTTPException(
            status_code=403,
            detail=(
                "This API token was issued in an organization other than its user's "
                "home organization, so it cannot authenticate. Revoke it and issue a "
                "new one from the user's home organization."
            ),
        )
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated")

    # Clamp to whichever is lower: the role frozen on the token at mint time,
    # or the user's current role IN THIS TOKEN'S OWN ORG (row.org_id, not
    # necessarily the user's home org — a token is minted for one specific
    # org and self-issuing into a non-home org is possible once M.4 lands,
    # since access is membership-based, not home-org equality). A demotion
    # after mint — including a demotion that's specific to this one org,
    # leaving the user's role elsewhere untouched — must not leave the
    # token running at its old (now-excessive) privilege; a promotion must
    # not retroactively escalate a token minted at a lower role. Safe to
    # read under ordinary RLS: app.current_org is already set to
    # row.org_id, above.
    current_role = _role_for_membership(db, user.id, row.org_id, fallback=user.role)
    effective_role = min(row.role, current_role, key=lambda r: _ROLE_RANK[r])

    return CurrentUser(
        id=user.id,
        org_id=row.org_id,
        email=user.email,
        display_name=user.display_name,
        role=effective_role,
        is_active=user.is_active,
        login_method=user.login_method,
        mfa_enrolled=user.mfa_enrolled,
    )


def require_org_access(*roles: str):
    """FastAPI dependency factory: confirms the authenticated user has an
    org_membership row for the org_id path parameter (403 if not), and
    optionally that membership's role (403 if roles are given and it
    isn't among them). Returns a CurrentUser copy with org_id/role
    overwritten to this org's membership — the caller's identity stays
    the same, but which org/role they're acting as becomes whatever the
    URL actually targets, not whatever get_current_user defaulted to
    (ADR 0009 M.4).

    Usage:  Depends(require_org_access())                   # org-scope only
            Depends(require_org_access("msp_admin"))         # + role gate

    Sets app.current_org to org_id *before* reading org_membership. This
    is not a bypass: org_id is exactly the one org this check is about,
    so scoping the read to it is the correct, narrowest-possible RLS
    context, not a broader one being opened up. Contrast with M.2/M.5's
    SECURITY DEFINER functions (migration 0025), which exist for reads
    that must see *every* org in one query — no single app.current_org
    value can serve those; this one only ever needs exactly one, and the
    URL already tells us which.

    Uses set_config(..., true) (the parameterized equivalent of
    SET LOCAL) rather than the f-string-embedded SET LOCAL used
    elsewhere in this module (_resolve_session/_resolve_api_token, and
    tests/conftest.py's _authed) — SET/SET LOCAL itself doesn't accept
    bind parameters, which is why those call sites embed org_id via
    f-string instead (safe there only because it's already a uuid.UUID
    by that point, per their own comments). set_config is available and
    parameterizable, so new code should prefer it; the older call sites
    aren't being touched here since that's a separate, non-M.4 cleanup.
    """
    def _check(
        org_id: uuid.UUID,
        db: Session = Depends(get_session),
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        from .models import OrgMembership

        set_current_org(db, org_id)
        membership = db.execute(
            select(OrgMembership).where(
                OrgMembership.user_id == current_user.id, OrgMembership.org_id == org_id
            )
        ).scalar_one_or_none()
        if membership is None:
            raise HTTPException(status_code=403, detail="Cross-org access denied")
        if roles and membership.role not in roles:
            raise HTTPException(
                status_code=403,
                detail=f"Requires one of: {', '.join(roles)}",
            )
        return replace(current_user, org_id=org_id, role=membership.role)
    return _check


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# consultant_admin (migration 0034) is deliberately NOT a member — it
# writes compliance data (scope, assessments, evidence, RACI, ...), it's
# only restricted from identity/security-administration routes, which is
# an allowlist question (see _ROLE_RANK's comment above), not a
# read/write one. c3pao_assessor stays the only permanently read-only
# role, unchanged by this addition.
_READ_ONLY_ROLES = frozenset({"c3pao_assessor"})


def require_write():
    """Rejects read-only roles (c3pao_assessor) on any non-idempotent method.

    Applied at router level so new mutating routes inherit the gate by
    default rather than by remembering to add it (see
    docs/PLAN-auth-rbac-completion.md, I.2).
    """
    def _check(
        request: Request,
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if request.method in _READ_METHODS:
            return current_user
        if current_user.role in _READ_ONLY_ROLES:
            raise HTTPException(
                status_code=403,
                detail="Read-only role cannot modify data",
            )
        return current_user
    return _check


def require_role(*roles: str):
    """FastAPI dependency factory for role-only gates — no org_id check.

    For routes with no target org in their own path to compare against
    (e.g. GET/POST /orgs, which list/create across orgs rather than acting
    on one), so require_org_access() doesn't apply. Prefer
    require_org_access() for any route that does have an org_id path
    parameter — this exists specifically for the routes that don't.

    Usage:  Depends(require_role("msp_admin"))
    """
    def _check(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=403,
                detail=f"Requires one of: {', '.join(roles)}",
            )
        return current_user
    return _check
