"""WinGRC API.

Scope-graph endpoints (read, manual CRUD, workbook import/export) live in
routers/scope.py (G.5). This file wires up the FastAPI app, middleware, and
router registration, plus the two endpoints with no dedicated router of
their own: /health and /catalog/views (read-only catalog metadata, not
scoped to any one org).
"""

from __future__ import annotations

import logging
import os
import secrets
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import deployment_checks, snapshots
from . import health as component_health
from .audit import set_current_ip
from .auth import CurrentUser, common_password_list_problem, get_client_ip, get_current_user
from .catalog import ALL_VIEWS
from .config import get_settings
from .db import get_session
from .routers import (
    admin_products,
    admin_users,
    assessments,
    audit_log,
    bundle,
    contacts,
    dashboard,
    document_evidence,
    documents,
    environment,
    evidence,
    frameworks,
    integrations,
    liongard_sync,
    list_definitions,
    list_evidence,
    objectives,
    orgs,
    raci,
    review_cycles,
    scheduled_jobs,
    scope,
    sprs_submissions,
    ssp_imports,
)
from .routers import auth as auth_router
from .routers import users as users_router
from .upload_limits import BodyLimitMiddleware

settings = get_settings()
# redirect_slashes=False (2026-12-07): a path with the wrong trailing slash
# is a 404, not a redirect. The redirect was built from the request the
# backend saw, behind nginx: it dropped the scheme to http and dropped
# /api, so the browser was sent somewhere wrong and said only "Failed to
# fetch" (docs/roadmap.md, "Product Baselines failed to fetch on live for
# four days"). A 404 names the mistake; tests/test_route_probe.py holds it.
app = FastAPI(title=settings.app_name, version="0.1.0", redirect_slashes=False)
# Added before CORS so CORS wraps its refusals too (the last added is outermost).
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _stamp_audit_ip(request: Request, call_next):
    """Make the resolved client IP available to audit.log_event() for the
    duration of this request, without threading it through every call site
    (see audit.py's module docstring for why). Runs before routing, so it
    covers every endpoint including the ones with no Request in their own
    signature.
    """
    set_current_ip(get_client_ip(request))
    return await call_next(request)


logger = logging.getLogger("wingrc.errors")

# Reads the breached-password list once, at startup; a problem is logged there.
common_password_list_problem()

UNHANDLED_DETAIL = (
    "Something went wrong on the server and the request may not have completed. "
    "Try again; if it happens again, give your administrator this reference: {ref}."
)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    """An error nothing handled answers with a reference a person can quote,
    not a bare "Internal Server Error", and keeps the exception in the log.

    Registered for `Exception`, which Starlette routes only from its
    ServerErrorMiddleware, so a raised HTTPException ("Account
    deactivated", "Invalid credentials", "Invalid or expired invite
    token") never reaches it and keeps its own status and detail
    (tests/test_unhandled_errors.py). Starlette re-raises after this
    response, so the server logs the traceback as before; this line ties
    the reference to it. Added 2026-11-20, after /auth/set-password's 500
    (docs/roadmap.md, "No invite could be redeemed on live").
    """
    ref = secrets.token_hex(4)
    logger.error(
        "unhandled error ref=%s %s %s", ref, request.method, request.url.path, exc_info=exc
    )
    return JSONResponse(status_code=500, content={"detail": UNHANDLED_DETAIL.format(ref=ref)})


app.include_router(auth_router.router)
app.include_router(frameworks.router)
app.include_router(orgs.router)
app.include_router(contacts.router)
app.include_router(scope.router)
app.include_router(assessments.router)
app.include_router(evidence.router)
app.include_router(bundle.router)
app.include_router(users_router.router)
app.include_router(audit_log.router)
app.include_router(dashboard.router)
app.include_router(environment.router)
app.include_router(raci.router)
app.include_router(integrations.router)
app.include_router(objectives.router)
app.include_router(admin_products.router)
app.include_router(admin_users.router)
app.include_router(scheduled_jobs.router)
app.include_router(sprs_submissions.router)
app.include_router(review_cycles.router)
app.include_router(liongard_sync.router)
app.include_router(documents.router)
app.include_router(list_definitions.router)
app.include_router(list_evidence.router)
app.include_router(document_evidence.router)
app.include_router(ssp_imports.router)


@lru_cache(maxsize=1)
def _expected_migration_head() -> str | None:
    """The revision this image's code expects, read once from the script
    directory. Fixed for the life of the process, so it is cached rather
    than re-scanned on every healthcheck.

    Returns None if the script directory cannot be read, which makes the
    head comparison skip rather than report unhealthy -- a packaging
    problem should not look like a database problem.
    """
    try:
        from alembic.config import Config as AlembicConfig
        from alembic.script import ScriptDirectory

        ini = Path(__file__).resolve().parents[1] / "alembic.ini"
        return ScriptDirectory.from_config(AlembicConfig(str(ini))).get_current_head()
    except Exception:  # noqa: BLE001 -- see docstring; never fail the check here
        return None


@app.get("/health")
def health(request: Request, response: Response, db: Session = Depends(get_session)) -> dict:
    """Liveness AND readiness, because this is the instrument a deploy is
    judged by and it used to prove nothing.

    It previously returned a static dict. That mattered: an
    `alembic upgrade head` that ran, logged success, exited 0 and rolled
    back left a completely empty database, and `docker compose ps` reported
    the backend healthy throughout. Nothing here touched a table, so
    nothing noticed. See docs/roadmap.md's RLS-track entries for the
    incident.

    Two checks, both deliberately cheap enough to run every 30 seconds:

    1. **`SELECT 1` as the application's own role.** Proves the connection
       authenticates and the database answers. This is the check that
       matters for the `wingrc_app` cutover -- a bad password or a revoked
       grant shows up here rather than as a wall of 500s.
    2. **`alembic_version` matches the head this image ships.** This is the
       one that would have caught the rollback incident directly. It reads
       one row from a one-row table and compares it to a cached string.

    On (2) being a readiness condition rather than a warning: a deploy IS
    unhealthy while the schema does not match the code, and saying so is
    the point. There is no window where that costs anything in this
    deployment shape -- the backend's own command is `start.sh`, which
    runs `alembic upgrade head` before uvicorn, so uvicorn never starts
    until migrations finish, and the worker has healthchecks disabled. (That
    stopped being true while live bind-mounted a git checkout under
    `--reload`: a `git pull` swapped the code with no restart and no
    migration. Removed 2026-10-08; see docker-compose.yml.) A
    multi-replica rollout would see a genuine window, and being marked
    unhealthy during it is still the correct answer.

    `alembic_version` carries no RLS policy and is readable by
    `wingrc_app`, so this works identically before and after the cutover.

    **Which code is running is reported per component** (`health.py`):
    `components` holds the backend's, nginx's and the worker's commits,
    and `status` is `ok` only when all three are known and equal. It used
    to be one `build` field, the backend's, which during a split deploy
    said `ok` with one commit in it. That was this endpoint's second time
    stating more than it checked, after the static dict above. A split
    reads `split` and an unreported component reads `incomplete`, each
    with a `detail` naming every component's commit. Both stay HTTP 200:
    the status code is this backend's readiness, which the container's
    healthcheck acts on by restarting it, and a restart fixes neither. The
    container's healthcheck calls `backend:8000` directly, so it always
    sees `incomplete` (no nginx). A deploy is judged through nginx
    (deploy/deploy.sh).

    **`database_role` says whether the database keeps tenants apart**
    (`app_role.row_level_security`), read from this connection: its role,
    whether it is a superuser, has BYPASSRLS, or owns tables whose
    policies therefore skip it. Reported, never a readiness condition, like
    the breached-password list: a restart changes none of it, and
    deploy.sh prints this body. Until 2026-11-23 nothing said which role a
    deployment served as; live's cutover was visible only when a policy
    raised (docs/roadmap.md, "A fresh install runs the app as a
    superuser").

    **`storage_account` says what the app's object-storage account may
    do** (`storage_access.account_reading`): the actions MinIO says it is
    granted, whether it administers the store, anything granted beyond
    the app's three object actions on its bucket, and `access`: `scoped`,
    or `unscoped: ...` naming why. Reported, never a readiness condition,
    for the same reasons, and read at most every five minutes. Until
    2026-11-23 the app reached MinIO as root and nothing said so
    (docs/roadmap.md, "The app reaches MinIO as root").

    **`storage` says whether storage works, as the app's own account**
    (`deployment_checks.storage_probe`, 2026-11-25). It is the one
    deployment reading that changes `status`: a failure sets it to
    `error`, so `deploy/health-gate.sh` refuses the deploy. The HTTP code
    stays 200, because a restart fixes nothing about unreachable storage
    and would take down a backend still serving everything else.
    `warnings` lists which readings are wrong and fixable, the list
    msp_admin's banner shows.

    **So a 200 can carry `status: error`, and every consumer must parse
    the body and read the top-level `status`, never match its text or
    trust the code.** The deploy gate grepped for `"status":"ok"` until
    2026-11-06, and a nested `status` in the snapshots block passed every
    deploy (`tests/test_health_gate.py`). The same holds for any uptime
    monitor pointed here later: one that checks only for a 200 reports a
    deployment with no storage as up.
    """
    observed = {
        "backend": [os.environ.get("WINGRC_BUILD_SHA", component_health.UNKNOWN)],
        "nginx": [h] if (h := request.headers.get(component_health.NGINX_BUILD_HEADER)) else [],
        "worker": [],
    }
    why_unknown = {
        "backend": "image built without WINGRC_BUILD_SHA",
        "nginx": (
            "nginx image built without WINGRC_BUILD_SHA"
            if observed["nginx"]
            else "this request did not come through nginx"
        ),
        "worker": (
            "no database connection is named as a worker: none is running, "
            "or it predates the naming"
        ),
    }
    # The newest local snapshot's age (snapshots.status). Reported, never a
    # readiness condition: a restart does not take a snapshot, and deploys
    # wait on `status`.
    detail: dict = {
        "status": "ok",
        "app": settings.app_name,
        "version": "0.1.0",
        "snapshots": snapshots.status(
            Path(settings.snapshot_dir), settings.snapshot_max_age_hours, datetime.now(UTC)
        ),
    }

    def _components() -> dict:
        return {
            c: component_health.render_component(observed[c]) for c in component_health.COMPONENTS
        }

    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 -- surfaced to the caller below
        response.status_code = 503
        return {
            **detail,
            "status": "error",
            "components": _components(),
            "database": f"unreachable: {type(exc).__name__}",
        }

    db.execute(text(component_health.CLEAR_SNAPSHOT_SQL))
    observed["worker"] = component_health.worker_builds(
        list(db.execute(text(component_health.WORKER_BUILDS_SQL)).scalars().all())
    )
    if observed["worker"]:
        why_unknown["worker"] = "worker image built without WINGRC_BUILD_SHA"
    detail["components"] = _components()

    expected = _expected_migration_head()
    if expected is not None:
        applied = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
        detail["migration"] = applied
        if applied != expected:
            response.status_code = 503
            return {
                **detail,
                "status": "error",
                "migration_expected": expected,
                "database": "schema does not match this build",
            }

    detail["database"] = "ok"
    # deployment_checks.py decides which of these are wrong; the banner and
    # deploy.sh read the same list.
    found = deployment_checks.readings(db)
    detail.update(found)
    detail["warnings"] = deployment_checks.warnings(**found)
    status, why = component_health.deployment_verdict(observed, why_unknown)
    if deployment_checks.storage_failed(found["storage"]):
        status = "error"
    detail["status"] = status
    if why is not None:
        detail["detail"] = why
    return detail


@app.get("/catalog/views")
def catalog_views(_auth: CurrentUser = Depends(get_current_user)) -> list[dict]:
    return [
        {
            "id": v.id,
            "title": v.title,
            "control_ids": list(v.control_ids),
            "entity_type": v.entity_type.value,
            "columns": [d for _, d in v.columns],
        }
        for v in ALL_VIEWS
    ]
