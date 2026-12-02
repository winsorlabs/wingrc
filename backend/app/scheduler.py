"""Postgres-backed job scheduler -- D.3's second infrastructure
prerequisite (after outbound email; see email_service.py). D.3 (daily
Liongard sync + onboarding approval workflow) needs both before it can be
built; neither is built here.

**Architecture, and why.** This deployment has already suffered real
event-loop starvation: at concurrency 50 the single uvicorn worker froze
entirely and needed a manual restart (see config.py's db-pool comment for
the threadpool math that incident is measured against). A scheduled job
that blocks in-process, in that same worker, would take the API down with
it -- that is the single strongest constraint here, and it's empirical,
not theoretical. So scheduled work runs in a genuinely separate process:
a dedicated `worker` container (docker-compose.yml), running the exact
same image as `backend` with a different command (`wingrc worker`,
cli.py). It cannot starve the API's event loop because it isn't in it.

Coordination is a Postgres job table plus session-level advisory locks
(`pg_try_advisory_lock`) -- not a broker (Celery/RQ/Arq). This deployment
is self-hosted by MSPs via plain Docker Compose; Postgres is already
there and already the coordination point for everything else (RLS,
`SET LOCAL app.current_org`, the SPRS-recompute row lock). Adding Redis
or another broker so a background job can run is a real adoption cost
for an open-source self-hosted tool that a Postgres-only design avoids
entirely. In-process APScheduler was considered and rejected outright --
it reintroduces exactly the starvation risk this design exists to avoid.
Host cron calling `wingrc jobs-run-due` was also considered; it's not
rejected, it's *supported* -- see below.

**Two call paths, one function.** `run_due_jobs()` is the entire
scheduling decision (what's due, and running it exactly once) and is the
only thing that decides that. `wingrc worker` (cli.py) calls it in a
sleep loop for operators who want the extra container; `wingrc
jobs-run-due` calls it once and exits, for operators who'd rather point
host cron at `docker compose exec backend wingrc jobs-run-due` and skip
the extra container entirely. Both are the same code path -- there is
exactly one definition of "due" and "ran," never a second, cron-flavored
implementation that could drift from the container's. An operator who
runs neither loses scheduled work only -- the API has no dependency on
this module at request time, so it stays fully functional; the admin
"Scheduled Jobs" panel (routers/scheduled_jobs.py) then honestly shows
every registered job as never having run, rather than silently pretending
otherwise.

**No double-runs.** `pg_try_advisory_lock(key)` is a session-level lock:
it's tied to the physical Postgres backend connection, not to any
application-level "job" concept, and Postgres releases it unconditionally
the moment that connection terminates -- including an ungraceful one
(the backend process dying, the container being killed). That's exactly
the crash-recovery property needed, for free, provided the lock is held
on a connection this module fully controls the lifetime of. It is:
`_lock_engine()` below builds a dedicated engine with `poolclass=NullPool`
just for this, so "acquire, run, release, close" is one real TCP
connection open-to-close, never a pooled connection that could be
recycled for something else while a lock is still logically (but not
physically) attached to it. Two worker containers -- or a worker
restarting mid-job -- calling `pg_try_advisory_lock` on the same key can
never both succeed.

**Crash recovery.** If a job is killed mid-run, its advisory lock is
released automatically as above -- so the *next* attempt at that job is
never blocked. But the `job_run` row that attempt left behind is stuck at
status='running' with no finished_at, forever, unless something notices.
Rather than a separate periodic sweep or a heartbeat/expiry timestamp,
this reconciles per-job at the moment the *next* run acquires that same
job's lock (`_reconcile_orphan`): holding the lock is proof nobody else is
running this job right now, so any row still marked 'running' for it must
be an orphan from a run that never reached its own finally block --
reconciled to 'failed' with an explanatory error before the fresh run's
own row is inserted. This is a lazy, per-job startup sweep, not a
timestamp-expiry guess about how long is "too long."

**Overlap policy: skip, don't queue.** If a job is still running when its
next tick comes due, `pg_try_advisory_lock` simply fails for that tick and
the caller moves on (`outcome: "skipped_running_elsewhere"`) -- no
retry-in-place, no pile-up. For every job registered as of this writing,
skipping a tick has no consequence beyond a slightly later effective
run: `expire_stale_invites` just sweeps a little later,
`sprs_annual_reminder`'s own idempotency (migration 0044 -- keyed to the
submission, not the tick) means a skipped daily due-check simply gets
picked up on the very next one, and `review_cycle_open`/`review_cycle_
sweep`/`liongard_daily_sync` are all per-org due-checks re-evaluated fresh
on the next tick regardless -- never a lost or duplicated reminder/sync. A
future job where a skipped tick is NOT harmless should say so explicitly
when it's added.

**Timezone: UTC, fixed intervals, no local-time schedules -- yet.**
`JobSpec.interval` is a plain `timedelta` measured against `job_run.
created_at` (a `timestamptz`, always UTC internally). There is
deliberately no "run at 3am local" / cron-expression concept in this
slice: `sprs_annual_reminder`'s interval is `timedelta(hours=24)` (a
JobSpec-level "check daily"), not "fire on the anniversary" -- the actual
12-month business cadence lives in migration 0044's SQL as a due-check
condition evaluated on every daily tick, which is a fine substitute for
"fire once a year, on the day" for a reminder (a day's slop either side
of the true anniversary is immaterial) but would NOT be for something
needing an exact local calendar date. **D.3's daily Liongard sync landed
(migration 0056) without needing true cron scheduling after all** -- "a
daily due-check, evaluated fresh every tick" turned out to be exactly the
right shape for it too (`liongard_daily_sync`'s own interval is
`timedelta(hours=24)`, same as every other job here), not the exact-
local-calendar-date case this section originally anticipated it might be.
No registered job needs true cron scheduling as of this writing, and
getting that right (storing an IANA zone name, not a raw UTC offset, so
DST doesn't silently walk the run time) remains real design work with no
job to justify it yet.

**RLS.** `job_run` itself is deployment-wide, like
`integration_connection`/`deployment_settings` -- no org_id, no RLS (see
models.py:JobRun). The harder question is what a job's own *body* may do.
The rule: a job that needs to act across every org in one operation goes
through a purpose-built `SECURITY DEFINER` function, exactly like
`auth.msp_role_users()`/`auth.all_users_directory()` -- see
`auth.expire_stale_invites()` (migration 0042) and
`auth.orgs_due_for_sprs_reminder()`/`auth.mark_sprs_reminder_sent()`/
`auth.msp_staff_emails()` (migration 0044) for this codebase's running
set of examples. A future job that needs *per-org* scoped work (D.3's Liongard
sync, most likely) must instead loop over orgs and issue `SET LOCAL
app.current_org = ...` before each org's portion, exactly like a request
handler does -- never a blanket bypass, and never `BYPASSRLS` granted to
any role for this. Nothing in this module grants broader database access
than a CLI command already has today (both connect via the same
`db.py:SessionLocal`, as `WINGRC_DATABASE_URL`'s role: wingrc_app, by
compose's default since 2026-11-23 and on live since 2026-09-29; this
said "the owner role" until then) -- this design is what keeps that
true as new jobs are added, not a new privilege boundary being introduced
alongside them.
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import struct
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from . import document_reviews, email_service, liongard_sync, review_cycles, tls_expiry
from .audit import log_event
from .config import get_settings
from .connectors import liongard as liongard_connector
from .db import SessionLocal
from .models import (
    DocumentReviewNotification,
    JobRun,
    LiongardSyncNotification,
    ReviewCycle,
    ReviewCycleReviewer,
)
from .rls import set_current_org
from .storage import get_storage_client

logger = logging.getLogger(__name__)

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


@dataclass(frozen=True)
class JobSpec:
    name: str
    interval: timedelta
    # Takes a live Session (already inside this run's own transaction) and
    # returns a small JSON-serializable summary for job_run.result. Must
    # raise on failure rather than return a falsy/error value -- that's
    # what run_due_jobs() catches to record a failed run.
    run: Callable[[Session], dict]


def _expire_stale_invites(session: Session) -> dict:
    """The proof job: sweep invite_token_hash/invite_expires_at for any
    user row whose token has already expired. See migration 0042's own
    docstring for why this is hygiene, not a security fix (an expired
    token is already unredeemable), and why it goes through a
    SECURITY DEFINER function rather than a plain cross-org UPDATE here.
    """
    count = session.execute(text("SELECT auth.expire_stale_invites()")).scalar_one()
    session.commit()
    return {"expired_count": count}


_SPRS_REMINDER_SUBJECT = "An annual SPRS submission is coming due"
_SPRS_REMINDER_BODY = (
    "An annual SPRS submission is coming due for one or more organizations "
    "you manage in WinGRC.\n\n"
    "Sign in to WinGRC to review: {link}\n"
)


def _sprs_annual_reminder(session: Session) -> dict:
    """The first scheduler job with actual product meaning (expire_stale_
    invites above is a hygiene proof). Checks daily whether any org's
    current SPRS submission has passed its 12-month anniversary with no
    reminder sent yet for that submission -- see migration 0044's
    auth.orgs_due_for_sprs_reminder() for the due-check and idempotency
    query itself, and models.py:SprsReminderLog for why idempotency is
    keyed to the submission, not the org (a new submission resets the
    clock automatically).

    Clock starts at the ATTESTED SUBMISSION DATE ONLY -- an org with no
    sprs_submission row has no clock, full stop; this function never
    substitutes an onboarding date, an assessment start date, or any
    other proxy. That's enforced by construction: the SECURITY DEFINER
    query only ever considers orgs that have a submission at all.

    Content rule (email_service.py's own docstring, restated because this
    is the first call site added since it was written): the email names
    no org, no score, no due date -- the exact same body regardless of
    how many orgs are due, or which ones. If two or ten orgs are all due
    on the same day, this still sends exactly one email per recipient,
    not one per org -- multiplying by org count would be exactly the
    "cries wolf" pattern this slice's own cadence decision (a single
    12-month reminder, not a 60/30/7-day ramp) is trying to avoid.

    Recipients default to MSP staff only (every active msp_admin/
    msp_engineer, deployment-wide, via auth.msp_staff_emails() --
    consultant_admin excluded, matching auth.msp_role_users()'s existing
    role set). Whether a customer contact at the client org should ever
    receive this is an open product question Jarrod has not decided --
    see docs/roadmap.md's entry for this slice. Do not widen this without
    that decision.

    Never raises on a send failure (matching email_service.send()'s own
    contract) -- an unconfigured or failing SMTP setup must not crash the
    job or the daily due-check; it just means no reminder gets marked
    sent, so the same orgs are retried on tomorrow's tick. A due org's
    reminder is marked sent only if at least one recipient email actually
    went out; if every recipient send fails, nothing is marked and every
    due org is retried tomorrow.
    """
    due = session.execute(
        text("SELECT org_id, submission_id FROM auth.orgs_due_for_sprs_reminder()")
    ).all()
    if not due:
        return {"orgs_due": 0, "recipients_emailed": 0, "email_sent": False}

    recipients = [
        r[0] for r in session.execute(text("SELECT email FROM auth.msp_staff_emails()")).all()
    ]
    if not recipients:
        return {"orgs_due": len(due), "recipients_emailed": 0, "email_sent": False}

    public_url = (get_settings().public_url or "").strip()
    link = public_url.rstrip("/") if public_url else "the WinGRC application"
    body = _SPRS_REMINDER_BODY.format(link=link)

    sent_count = 0
    for email in recipients:
        result = email_service.send(
            session, to=email, subject=_SPRS_REMINDER_SUBJECT, body=body,
            template="sprs_annual_reminder",
        )
        if result.sent:
            sent_count += 1

    if sent_count == 0:
        return {"orgs_due": len(due), "recipients_emailed": 0, "email_sent": False}

    for org_id, submission_id in due:
        session.execute(
            text("SELECT auth.mark_sprs_reminder_sent(:org_id, :submission_id)"),
            {"org_id": org_id, "submission_id": submission_id},
        )
    session.commit()
    return {"orgs_due": len(due), "recipients_emailed": sent_count, "email_sent": True}


_REVIEW_REQUEST_SUBJECT = "Review needed: authorized users & devices"
_REVIEW_REQUEST_BODY = (
    "A periodic review of authorized users and devices is awaiting your "
    "review in WinGRC.\n\nSign in to review: {link}\n"
)
_REVIEW_REMINDER_SUBJECT = "Reminder: review needed in WinGRC"
_REVIEW_REMINDER_BODY = (
    "This is a reminder that a periodic review is still awaiting your "
    "attention in WinGRC.\n\nSign in to review: {link}\n"
)


def _review_link_or_error() -> tuple[str | None, str | None]:
    """Returns (link, None) if a real sign-in link can be built, or
    (None, error) if it can't -- mirrors routers/users.py's
    _try_send_token_email, which already refuses to send an invite with
    no real link rather than substituting a placeholder.

    Before the wl-util-1 fix, the review-cycle jobs did NOT apply this
    same gate: a missing WINGRC_PUBLIC_URL silently produced a body like
    "sign in to review: the WinGRC application" and the send still went
    ahead (and, if SMTP happened to be configured, would have reported
    success) -- a link-less "notification" isn't actionable and must not
    count as one. This is one of the two independent ways delivery can
    fail here; the other is email_service.send() itself (no SMTP
    credential, or the provider rejecting the message) -- both now flow
    through the same _notify_reviewer path below so a fix for one can't
    accidentally leave the other still producing a false record.
    """
    public_url = (get_settings().public_url or "").strip()
    if not public_url:
        return None, "Email link cannot be built: WINGRC_PUBLIC_URL is not configured."
    return public_url.rstrip("/"), None


def _notify_reviewer(
    session: Session, reviewer: ReviewCycleReviewer, *,
    subject: str, body_template: str, template: str,
) -> bool:
    """Attempts one notification (initial request or reminder) to one
    reviewer, and persists the outcome via
    review_cycles.record_notification_result regardless of which of the
    two failure modes it hits. Returns whether it actually sent.
    """
    link, link_error = _review_link_or_error()
    if link is None:
        review_cycles.record_notification_result(
            session, reviewer=reviewer, sent=False, error=link_error
        )
        return False
    result = email_service.send(
        session, to=reviewer.reviewer_email, subject=subject,
        body=body_template.format(link=link), template=template,
    )
    review_cycles.record_notification_result(
        session, reviewer=reviewer, sent=result.sent, error=result.error
    )
    return result.sent


def _review_cycle_open(session: Session) -> dict:
    """Opens a due review cycle for every org whose cadence has elapsed
    (auth.orgs_due_for_review_cycle_open(), migration 0046) and emails
    every snapshotted reviewer -- MSP AND client side both, per the
    design task's explicit recipient decision (unlike
    sprs_annual_reminder, which is MSP-only: the client's acknowledgement
    IS the artifact this feature produces, so they must be in the loop).
    The email itself carries no list, no item detail -- see
    email_service.py's content rule and review_cycles.py's own docstring.

    Opens the cycle even when notification is known to be undeliverable
    (no SMTP configured, no WINGRC_PUBLIC_URL) rather than skipping it --
    see review_cycles.py's module docstring for the reasoning: a
    deployment that silently never opens a due cycle gives its operator
    no signal anything is wrong, where a visibly 'not_notified'/
    'closed_undeliverable' record (once due) is something they can act
    on -- configure email, or review and attest manually.
    """
    due = session.execute(
        text("SELECT org_id, cadence_months FROM auth.orgs_due_for_review_cycle_open()")
    ).all()
    if not due:
        return {"cycles_opened": 0}

    opened = 0
    for org_id, _cadence in due:
        # Via rls.set_current_org: this loop commits per iteration, and the
        # recorded value is what rls.py's after_begin hook re-applies to the
        # next transaction, so the org tracks the loop rather than being lost
        # at the first commit.
        set_current_org(session, org_id)
        cycle, reviewers = review_cycles.open_cycle(session, org_id=org_id, opened_by="scheduler")
        log_event(
            session, org_id=org_id, action="review_cycle.open", entity_type="review_cycle",
            entity_id=cycle.id,
            after_value={"reviewer_count": len(reviewers), "due_at": cycle.due_at.isoformat()},
            context={"via": "scheduler"}, actor="system", actor_type="system",
        )
        for r in reviewers:
            _notify_reviewer(
                session, r, subject=_REVIEW_REQUEST_SUBJECT, body_template=_REVIEW_REQUEST_BODY,
                template="review_cycle_request",
            )
        session.commit()
        opened += 1
    return {"cycles_opened": opened}


def _review_cycle_sweep(session: Session) -> dict:
    """Daily sweep of every 'open' cycle: retries the initial
    notification for any reviewer never yet successfully notified, sends
    due reminders to reviewers who were (idempotent per reviewer per
    reminder number, review_cycle_reminder_log), and force-closes any
    cycle whose due_at has passed -- as 'closed_unattested' if at least
    one reviewer was ever reached, or 'closed_undeliverable' if none was
    (review_cycles.close_cycle decides which; see its own docstring). A
    cycle that reaches full attestation before its due_at is closed
    immediately by review_cycles.attest() itself, not by this job -- this
    job only ever sees cycles still open because at least one reviewer
    hasn't responded yet.

    The retry-every-tick behavior for never-notified reviewers applies to
    EVERY open cycle this sweep sees, not just ones opened this tick --
    this is what closes the gap for a cycle that opened while
    undeliverable and later becomes reachable (e.g. an operator finally
    configures SMTP): the very next sweep, before or up to the due date,
    notices notified_at is still NULL and tries again, with no separate
    "catch up an old cycle" path needed.
    """
    open_cycles = session.execute(
        text("SELECT cycle_id, org_id FROM auth.review_cycles_due_for_sweep()")
    ).all()
    if not open_cycles:
        return {"reminders_sent": 0, "notifications_sent": 0, "cycles_closed": 0}

    storage = get_storage_client()
    now = datetime.now(UTC)
    reminders_sent = 0
    notifications_sent = 0
    cycles_closed = 0

    for cycle_id, org_id in open_cycles:
        # Via rls.set_current_org: this loop commits per iteration, and the
        # recorded value is what rls.py's after_begin hook re-applies to the
        # next transaction, so the org tracks the loop rather than being lost
        # at the first commit.
        set_current_org(session, org_id)
        cycle = session.get(ReviewCycle, cycle_id)
        reviewers = list(
            session.scalars(
                select(ReviewCycleReviewer).where(ReviewCycleReviewer.cycle_id == cycle_id)
            )
        )

        if now >= cycle.due_at:
            review_cycles.close_cycle(session, storage, cycle=cycle, status="closed_unattested")
            log_event(
                session, org_id=org_id, action=f"review_cycle.{cycle.status}",
                entity_type="review_cycle", entity_id=cycle_id,
                after_value={
                    "no_response": sum(1 for r in reviewers if r.status == "no_response"),
                    "not_notified": sum(1 for r in reviewers if r.status == "not_notified"),
                },
                context={"via": "scheduler"}, actor="system", actor_type="system",
            )
            session.commit()
            cycles_closed += 1
            continue

        for r in reviewers:
            if r.notified_at is None:
                # Never yet reached -- retry the *initial* notification on
                # every tick until it succeeds, independent of the day-7/
                # day-14 reminder schedule below (which only makes sense
                # once someone has actually been told once).
                if _notify_reviewer(
                    session, r, subject=_REVIEW_REQUEST_SUBJECT,
                    body_template=_REVIEW_REQUEST_BODY, template="review_cycle_request",
                ):
                    notifications_sent += 1
                continue

            already = {
                row[0]
                for row in session.execute(
                    text(
                        "SELECT reminder_number FROM review_cycle_reminder_log "
                        "WHERE reviewer_id = :rid"
                    ),
                    {"rid": r.id},
                ).all()
            }
            # Catch up on every reminder due by now in this one tick, not
            # just the next in sequence -- a reviewer 15 days overdue with
            # zero prior reminders is due for both #1 and #2 right now, and
            # due_reminder_number only ever reports one number per call.
            while True:
                number = review_cycles.due_reminder_number(r, now=now, already_sent=already)
                if number is None:
                    break
                sent = _notify_reviewer(
                    session, r, subject=_REVIEW_REMINDER_SUBJECT,
                    body_template=_REVIEW_REMINDER_BODY, template="review_cycle_reminder",
                )
                if not sent:
                    break
                review_cycles.record_reminder_sent(
                    session, cycle_id=cycle_id, reviewer_id=r.id, reminder_number=number
                )
                already.add(number)
                reminders_sent += 1
        session.commit()

    return {
        "reminders_sent": reminders_sent,
        "notifications_sent": notifications_sent,
        "cycles_closed": cycles_closed,
    }


_LIONGARD_DIGEST_SUBJECT = "New assets/users awaiting approval in WinGRC"
_LIONGARD_DIGEST_BODY = (
    "New assets or users have been discovered and are awaiting your approval "
    "in WinGRC.\n\nSign in to review: {link}\n"
)


def _liongard_daily_sync(session: Session) -> dict:
    """D.3 second half: per-org loop over every org with a live Liongard
    Environment mapping (auth.orgs_with_liongard_mapping(), migration
    0056 -- org_liongard_environment is RLS-protected, so this cross-org
    discovery step needs the same SECURITY DEFINER mechanism as
    auth.orgs_due_for_review_cycle_open()). For each: pull + reconcile +
    persist (liongard_sync.py:pull_and_reconcile/persist_sync_result),
    then a digest notification -- one email per org per recipient, never
    one per device (§3's notification-volume concern), naming no org,
    count, or item detail (email_service.py's own content rule: "something
    needs your attention, sign in to WinGRC" plus a link, nothing
    CUI-adjacent) -- to every contact holding security_officer or it_admin.

    **Never writes scope_entity.** persist_sync_result() only ever writes
    liongard_sync_result/liongard_sync_result_change rows -- this is the
    hard constraint this module's own docstring says every job must honor
    ("a scheduled job may produce a dry-run for review, never apply one
    unattended"). scope_entity is touched for the first time only by an
    authenticated human via liongard_sync.py:approve_change/reject_change.

    A per-org pull failure (LiongardAPIError -- credential revoked,
    Environment deleted in Liongard, network blip) is caught and counted,
    never lets one org's failure stop the rest of the sweep -- matching
    _run_one's own "one job failing never stops the others" discipline,
    applied here at the per-org granularity this job actually has.

    job_run_id is left unset on the persisted sync results this writes --
    JobRun and this job's own output cross-reference by time/org, not a
    shared key, same as JobRun's own docstring already establishes for
    audit_log (JobSpec.run's signature takes only a Session, not this
    run's own id).

    No org_id-keyed idempotency guard beyond the scheduler's own 24h
    due-check: a sync that finds nothing new is cheap (persist_sync_result
    writes a 'no_changes' result and returns), and a sync that finds the
    same still-pending devices it found yesterday correctly supersedes
    yesterday's result rather than leaving two pending reviews open for
    the same device -- see LiongardSyncResult's own docstring.
    """
    mappings = session.execute(
        text(
            "SELECT org_id, liongard_environment_id, liongard_environment_name "
            "FROM auth.orgs_with_liongard_mapping()"
        )
    ).all()
    orgs_synced = 0
    orgs_with_new = 0
    orgs_with_no_contact = 0
    notifications_sent = 0
    errors = 0

    for org_id, _env_id, _env_name in mappings:
        set_current_org(session, org_id)
        try:
            pull = liongard_sync.pull_and_reconcile(session, org_id)
        except (liongard_sync.LiongardSyncError, liongard_connector.LiongardAPIError) as e:
            # pull_and_reconcile performs no writes at all (credential/
            # mapping reads, the external HTTP pull, a read-only reconcile)
            # -- nothing to roll back here, and a session.rollback() would
            # be actively harmful: it ends the current transaction, which
            # in production costs nothing (SessionLocal() is fresh per
            # scheduler run) but is exactly the kind of broad side effect
            # a per-org failure handler should not reach for when it isn't
            # needed.
            logger.warning("Liongard daily sync failed: org=%s error=%s", org_id, e)
            errors += 1
            continue

        result = liongard_sync.persist_sync_result(session, org_id=org_id, pull=pull)
        session.commit()
        orgs_synced += 1

        if result.status != "pending_review":
            continue
        orgs_with_new += 1

        candidates = liongard_sync.notify_candidates_for_org(session, org_id)
        if not candidates:
            result.warnings = [
                *(result.warnings or []),
                "No contact holds security_officer or it_admin for this org -- "
                "no notification sent.",
            ]
            session.commit()
            orgs_with_no_contact += 1
            continue

        link, link_error = _review_link_or_error()
        for cand in candidates:
            notification = LiongardSyncNotification(
                sync_result_id=result.id, org_id=org_id, contact_id=cand.contact_id,
                recipient_name=cand.name, recipient_email=cand.email,
            )
            session.add(notification)
            session.flush()
            if link is None:
                liongard_sync.record_notification_result(
                    session, notification=notification, sent=False, error=link_error
                )
                continue
            body = _LIONGARD_DIGEST_BODY.format(link=link)
            r = email_service.send(
                session, to=cand.email, subject=_LIONGARD_DIGEST_SUBJECT, body=body,
                template="liongard_sync_digest",
            )
            liongard_sync.record_notification_result(
                session, notification=notification, sent=r.sent, error=r.error
            )
            if r.sent:
                notifications_sent += 1
        session.commit()

    return {
        "orgs_synced": orgs_synced,
        "orgs_with_new": orgs_with_new,
        "orgs_with_no_contact": orgs_with_no_contact,
        "notifications_sent": notifications_sent,
        "errors": errors,
    }


_DOC_REVIEW_DIGEST_SUBJECT = "Documents are due for review in WinGRC"
_DOC_REVIEW_DIGEST_BODY = (
    "One or more documents are due for review and re-approval in WinGRC.\n\n"
    "Sign in to review: {link}\n"
)


def _document_review_digest(session: Session) -> dict:
    """N.3: surface documents due for re-approval and notify. Per-org loop
    over every org that has any document
    (auth.orgs_with_documents(), migration 0062 -- `document` is
    RLS-protected, so cross-org discovery needs the same SECURITY DEFINER
    mechanism auth.orgs_with_liongard_mapping() uses).

    **Changes no document state. At all.** It writes only
    document_review_notification rows. It does not create versions, does not
    touch DocumentVersion.status, does not expire or unpublish anything, does
    not create or archive Evidence or EvidenceStateLink rows, and does not
    touch control_state or any SPRS score. An overdue document stays exactly
    as it was, still approved, with its evidence still attached -- "overdue"
    is a derived verdict a person acts on, not a state a clock writes. This
    is the same refusal that governs the whole codebase: a scheduled job may
    surface something for review, never apply one unattended (see this
    module's own docstring and _liongard_daily_sync's).

    The due set itself is computed by document_reviews.py in Python, not in
    SQL, so the digest counts exactly what the API reports as needing
    attention -- one implementation of "overdue", not two that can drift.

    **A digest, not one email per document.** One email per recipient per
    org per run, naming no document, count, or org -- email_service.py's
    content rule is "something needs your attention, sign in to WinGRC"
    plus a link, because mail leaves the deployment's trust boundary. The
    count is recorded server-side on the notification row instead. An MSP
    with forty tenants and a dozen policies each would otherwise generate
    hundreds of messages per sweep, which is how a notification channel
    gets ignored -- the same argument D.3 applied to asset approvals.

    **"Nobody holds that role" is reported, never swallowed.** Counted as
    orgs_with_no_contact and logged, exactly as _liongard_daily_sync does;
    that specific bug -- a notification silently dropped because no contact
    held the role -- has been fixed twice in this codebase, so it is handled
    explicitly rather than treated as "nothing to do". Recipients are each
    due document's own named approver plus every contact holding
    security_officer or it_admin, so a deleted or never-set approver still
    does not mean nobody hears about it.
    """
    org_rows = session.execute(text("SELECT org_id FROM auth.orgs_with_documents()")).all()
    now = datetime.now(UTC)

    orgs_checked = 0
    orgs_with_due = 0
    orgs_with_no_contact = 0
    documents_due = 0
    notifications_sent = 0
    errors = 0

    for (org_id,) in org_rows:
        set_current_org(session, org_id)
        orgs_checked += 1

        due = document_reviews.documents_needing_attention(
            session, org_id=org_id, now=now
        )
        if not due:
            continue
        orgs_with_due += 1
        documents_due += len(due)

        candidates = document_reviews.notify_candidates_for_org(
            session, org_id=org_id, due=due
        )
        if not candidates:
            logger.warning(
                "Document review digest: no recipient for org=%s (%d document(s) due) -- "
                "no contact holds security_officer or it_admin and no due document has a "
                "named approver on record",
                org_id,
                len(due),
            )
            orgs_with_no_contact += 1
            continue

        link, link_error = _review_link_or_error()
        for cand in candidates:
            notification = DocumentReviewNotification(
                org_id=org_id,
                contact_id=cand.contact_id,
                recipient_name=cand.name,
                recipient_email=cand.email,
                document_count=len(due),
            )
            session.add(notification)
            session.flush()
            if link is None:
                document_reviews.record_notification_result(
                    session, notification=notification, sent=False, error=link_error
                )
                continue
            r = email_service.send(
                session,
                to=cand.email,
                subject=_DOC_REVIEW_DIGEST_SUBJECT,
                body=_DOC_REVIEW_DIGEST_BODY.format(link=link),
                template="document_review_digest",
            )
            document_reviews.record_notification_result(
                session, notification=notification, sent=r.sent, error=r.error
            )
            if r.sent:
                notifications_sent += 1
            else:
                errors += 1
        session.commit()

    return {
        "orgs_checked": orgs_checked,
        "orgs_with_due": orgs_with_due,
        "orgs_with_no_contact": orgs_with_no_contact,
        "documents_due": documents_due,
        "notifications_sent": notifications_sent,
        "errors": errors,
    }


def _tls_expiry_check(session: Session) -> dict:
    """Read the certificate nginx serves for each public hostname and
    record when it expires (tls_expiry.py). Records only: the verdict --
    inside 30 days, expired, unreadable, or no recent reading -- is derived
    when someone looks (GET /admin/scheduled-jobs/tls-expiry), and shown to
    msp_admin as a banner. No email: this deployment has no mail relay,
    and the renewal it prompts is a person's job on the host anyway."""
    return tls_expiry.check_now(get_settings())


def _baseline_generate_expire(session: Session) -> dict:
    """The lifetimes of a generate's stored inputs and unapplied result
    (generate_jobs.py's module docstring): a queued job no worker took in
    an hour fails, a failed job's inputs go after 3 days and an unapplied
    result after 7, and a closed job whose inputs failed to delete is
    tried again. Hourly, so each limit is kept to within an hour."""
    from . import generate_jobs

    return generate_jobs.expire(session)


JOB_REGISTRY: dict[str, JobSpec] = {
    spec.name: spec
    for spec in (
        JobSpec(
            name="expire_stale_invites",
            interval=timedelta(hours=1),
            run=_expire_stale_invites,
        ),
        JobSpec(
            name="review_cycle_open",
            # Opening is a cadence check (a due-check against each org's
            # own review_cadence_months, in months), so daily is plenty
            # granular -- see module docstring's Timezone section for why
            # a daily due-check substitutes for "fire on the exact
            # anniversary" here.
            interval=timedelta(hours=24),
            run=_review_cycle_open,
        ),
        JobSpec(
            name="review_cycle_sweep",
            interval=timedelta(hours=24),
            run=_review_cycle_sweep,
        ),
        JobSpec(
            name="sprs_annual_reminder",
            # Fixed UTC intervals are the only schedule type this
            # scheduler supports today (see module docstring's Timezone
            # section) -- fine for a yearly business cadence, but that
            # means "check daily whether anything is due," not "fire on
            # the anniversary." The 12-month business rule itself lives
            # in migration 0044's SQL, not here.
            interval=timedelta(hours=24),
            run=_sprs_annual_reminder,
        ),
        JobSpec(
            name="liongard_daily_sync",
            # "Daily" per D.3's own spec -- a fixed 24h due-check is
            # exactly the timezone-agnostic shape this scheduler already
            # supports (module docstring's Timezone section); no exact
            # local-calendar-date requirement here the way a true cron
            # schedule would need.
            interval=timedelta(hours=24),
            run=_liongard_daily_sync,
        ),
        JobSpec(
            name="document_review_digest",
            # Daily, same shape as every other cadence check here: a
            # per-document cadence measured in months (Document.
            # cadence_months) needs "check daily whether anything is due,"
            # not "fire on the anniversary" -- see the module docstring's
            # Timezone section for why a fixed 24h interval is the only
            # schedule type this scheduler supports and why that is fine
            # for a business cadence in months.
            interval=timedelta(hours=24),
            run=_document_review_digest,
        ),
        JobSpec(
            name="tls_expiry_check",
            # Every 6 hours, not daily, so a renewal clears the banner the
            # same morning; tls_expiry.STALE_AFTER is measured against it.
            interval=timedelta(hours=6),
            run=_tls_expiry_check,
        ),
        JobSpec(
            name="baseline_generate_expire",
            interval=timedelta(hours=1),
            run=_baseline_generate_expire,
        ),
    )
}


def _lock_key(job_name: str) -> int:
    """Deterministic signed-64-bit key for pg_try_advisory_lock(bigint),
    derived in Python rather than via a Postgres hash function -- stable
    across Postgres versions/collations, and testable without a database.
    """
    digest = hashlib.sha256(job_name.encode()).digest()[:8]
    return struct.unpack(">q", digest)[0]


def _lock_engine():
    """A fresh, dedicated engine per call -- deliberately NOT the shared
    pooled engine db.py:engine uses, and deliberately not cached at module
    level either (so a test that points WINGRC_DATABASE_URL at a different
    database between runs is never handed a stale connection to the wrong
    one). See this module's own docstring on why the advisory lock's
    connection lifetime must be fully controlled here (NullPool: every
    checkout is a brand-new physical connection, every close is a real
    disconnect, so Postgres always releases the lock, including on an
    ungraceful process kill). Jobs run at most a few times an hour, so
    building an Engine per call costs nothing that matters."""
    return create_engine(get_settings().database_url, poolclass=NullPool, future=True)


def last_run_for(session: Session, job_name: str) -> JobRun | None:
    return session.scalars(
        select(JobRun)
        .where(JobRun.job_name == job_name)
        .order_by(JobRun.created_at.desc())
        .limit(1)
    ).first()


def _is_due(session: Session, spec: JobSpec, now: datetime) -> bool:
    last = last_run_for(session, spec.name)
    if last is None:
        return True
    reference = last.finished_at or last.started_at
    return now - reference >= spec.interval


def _reconcile_orphan(session: Session, job_name: str) -> None:
    """Called only while this process holds job_name's advisory lock --
    that's proof nothing else can be running it right now, so any row
    still marked 'running' for it is left over from a run that was killed
    before reaching its own finally block. See module docstring's "Crash
    recovery" section."""
    session.execute(
        update(JobRun)
        .where(JobRun.job_name == job_name, JobRun.status == "running")
        .values(
            status="failed",
            finished_at=datetime.now(UTC),
            error="Orphaned: worker process terminated without completing this run "
            "(detected when the next run acquired the job's lock).",
        )
    )
    session.commit()


def _run_one(spec: JobSpec, scheduled_for: datetime) -> dict:
    """Try to acquire spec's advisory lock and, if acquired, run it end to
    end: reconcile any orphan, insert the 'running' row, execute the job
    body, and record success or failure. Never raises -- a job's own
    exception is caught here and recorded, not propagated, so one job
    failing can never stop run_due_jobs() from trying the rest.
    """
    key = _lock_key(spec.name)
    lock_engine = _lock_engine()
    lock_conn = lock_engine.connect()
    got = False
    try:
        got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
        if not got:
            return {"job": spec.name, "outcome": "skipped_running_elsewhere"}

        session = SessionLocal()
        run_id = uuid.uuid4()
        try:
            _reconcile_orphan(session, spec.name)

            started_at = datetime.now(UTC)
            session.add(
                JobRun(
                    id=run_id,
                    job_name=spec.name,
                    scheduled_for=scheduled_for,
                    started_at=started_at,
                    status="running",
                    worker_id=WORKER_ID,
                )
            )
            session.commit()

            try:
                result = spec.run(session)
            except Exception as e:  # noqa: BLE001 -- recorded, never re-raised
                session.rollback()
                session.execute(
                    update(JobRun)
                    .where(JobRun.id == run_id)
                    .values(status="failed", finished_at=datetime.now(UTC), error=str(e))
                )
                session.commit()
                logger.warning("Job failed: name=%s error=%s", spec.name, e)
                return {"job": spec.name, "outcome": "failed", "error": str(e)}

            session.execute(
                update(JobRun)
                .where(JobRun.id == run_id)
                .values(status="succeeded", finished_at=datetime.now(UTC), result=result)
            )
            session.commit()
            logger.info("Job succeeded: name=%s result=%s", spec.name, result)
            return {"job": spec.name, "outcome": "succeeded", "result": result}
        finally:
            session.close()
    finally:
        try:
            if got:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        finally:
            lock_conn.close()
            lock_engine.dispose()


def run_due_jobs() -> list[dict]:
    """The scheduling decision, in full: for every registered job, check
    whether it's due and, if so, try to run it (which may still yield
    "skipped_running_elsewhere" if another worker beat this one to the
    lock). Returns one outcome dict per registered job, for CLI/log
    output. Called by `wingrc worker`'s loop and `wingrc jobs-run-due`'s
    one-shot command -- see module docstring; there is no other entry
    point that decides "due."
    """
    now = datetime.now(UTC)
    outcomes: list[dict] = []
    for spec in JOB_REGISTRY.values():
        session = SessionLocal()
        try:
            due = _is_due(session, spec, now)
        finally:
            session.close()

        if not due:
            outcomes.append({"job": spec.name, "outcome": "not_due"})
            continue

        outcomes.append(_run_one(spec, now))
    return outcomes
