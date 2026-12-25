"""Open jobs that are gone or stale move to Expired (#653).

The collector calls :func:`expire_jobs` once per run, after its deliveries, on the
connection's context, the way it delivers: a scheduled job reaches no dispatchable
operation, so this is service code, not an operation. One call moves at most
``limit`` jobs, oldest first, so a long backlog clears over a few runs. Each move is
an ordinary transition into the Job search preset's ``expired`` stage, with a note
saying why: it is revision-checked, cancels a pending follow-up like any close,
writes the transition event, and a reopen undoes it.

Three reasons, checked in this order:

``closed``
    A detail read answered the posting closed (Review or Qualified).
``refused``
    Detail reads were refused on :data:`REFUSED_DAYS` separate UTC days, each in a
    run where other reads succeeded, so the posting is most likely private or
    deleted (Review or Qualified).
``aged``
    Still in Review ``leads.jobfeed.expire_after_days`` days after it was posted, or
    after it arrived when no posting date is known. Saved jobs are exempt: they are
    checked live instead.

Never moved, for any reason (:func:`~rheo_leads.jobfeed.checks.exempt`): an invited
job, a job marked applied, a job with a proposal, a pending follow-up or a handoff,
and a job a person reopened from Expired. A job whose preset version has no move to
the stage is not picked.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from rheo_contracts import SafetyClass, StaleRecord, WorkspaceContext
from rheo_core.audit.records import insert_audit_record
from rheo_core.operations.refusals import OperationRefused
from rheo_core.refs.resolver import UnitOfWork
from rheo_core.settings import resolve
from rheo_core.settings.storage_source import TransactionBoundOverrideSource
from sqlalchemy import exists, or_, select

from rheo_leads import pipeline_common as h
from rheo_leads import pipeline_contracts as c
from rheo_leads import pipeline_service as s
from rheo_leads.jobfeed.checks import (
    CHECK_STAGES,
    EXPIRED_STAGE,
    POSTED_ON,
    POSTING_ID,
    SAVED,
    exempt,
    field_value,
    flag_set,
)
from rheo_leads.references import ref
from rheo_leads.storage import jobfeed as j
from rheo_leads.storage import pipeline as p

AGE_KEY: Final = "leads.jobfeed.expire_after_days"
REFUSED_DAYS: Final = 3
DEFAULT_LIMIT: Final = 400
AUDIT_NAME: Final = "leads.jobfeed.expired"
"""The audit operation name of one job the collector moved to Expired."""
CHECKPOINT_EVERY: Final = 25
_EMPTY_REQUEST_DIGEST: Final = hashlib.sha256(b"{}").digest()

Reason = Literal["closed", "refused", "aged"]


@dataclass(frozen=True)
class ExpireResult:
    closed: int = 0
    refused: int = 0
    aged: int = 0
    skipped: int = 0
    """Chosen but not moved: changed meanwhile, or no move to the stage."""


def _open(stages: tuple[str, ...]) -> list[Any]:
    """Open Job search opportunities in ``stages`` whose pinned preset version can
    move to the stage, and not exempt."""
    o, move = p.opportunity, p.preset_transition
    return [
        o.c.preset_id == h.JOBSEARCH_PRESET_ID,
        o.c.stage_id.in_(stages),
        o.c.disposition_outcome.is_(None),
        exists().where(
            move.c.preset_id == o.c.preset_id,
            move.c.version == o.c.preset_version,
            move.c.from_stage_id == o.c.stage_id,
            move.c.to_stage_id == EXPIRED_STAGE,
        ),
        ~exempt(),
    ]


def _posting_flag(condition: Any) -> Any:
    """Some connection's row for the opportunity's posting meets ``condition``."""
    posting, state = j.jobfeed_posting, p.opportunity_field_state
    return (
        exists()
        .where(
            state.c.opportunity_id == p.opportunity.c.id,
            state.c.target == POSTING_ID,
            state.c.value_kind == "value",
            state.c.orphaned.is_(False),
            posting.c.posting_id == state.c.value_text,
            condition,
        )
        .correlate(p.opportunity)
    )


def _chosen(uow: UnitOfWork, conditions: list[Any], limit: int) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    o = p.opportunity
    return [
        dict(row)
        for row in uow.connection.execute(
            select(
                o.c.id, o.c.revision, o.c.created_at, field_value(POSTED_ON).label("on")
            )
            .where(*conditions)
            .order_by(o.c.created_at, o.c.id)
            .limit(limit)
        ).mappings()
    ]


def _note(reason: Reason, row: dict[str, Any], days: int) -> str:
    if reason == "closed":
        return "Expired: the job site shows this job closed."
    if reason == "refused":
        return (
            f"Expired: the job site refused this job's details on {REFUSED_DAYS} "
            "separate days, so it is most likely private or deleted."
        )
    arrived = row["created_at"].astimezone(UTC).date().isoformat()
    if row["on"]:
        return (
            f"Expired: posted {row['on']} and in Leads since {arrived}, both more "
            f"than {days} days ago."
        )
    return f"Expired: in Leads since {arrived}, more than {days} days ago."


def _age_days(ctx: WorkspaceContext, uow: UnitOfWork) -> int:
    settings = resolve(
        workspace_id=ctx.workspace_id,
        source=TransactionBoundOverrideSource(uow, workspace_id=ctx.workspace_id),
    )
    return settings.get_int(AGE_KEY)


def aged(now: datetime, days: int) -> list[Any]:
    """Posted and arrived more than ``days`` days before ``now``'s UTC day, so a job
    that arrives already old (pasted, or found late) still gets ``days`` days."""
    cutoff = now.astimezone(UTC).date() - timedelta(days=days)
    posted = field_value(POSTED_ON)
    return [
        or_(posted.is_(None), posted < cutoff.isoformat()),
        p.opportunity.c.created_at
        < datetime.combine(cutoff, datetime.min.time(), tzinfo=UTC),
    ]


def expire_jobs(
    ctx: WorkspaceContext,
    uow: UnitOfWork,
    *,
    now: datetime,
    limit: int = DEFAULT_LIMIT,
    checkpoint: Callable[[], None] = lambda: None,
) -> ExpireResult:
    """Move up to ``limit`` jobs, on the caller's transaction (module docstring).
    ``checkpoint`` is called every few moves, to keep the caller's lease."""
    h.lock(uow)
    days = _age_days(ctx, uow)
    posting = j.jobfeed_posting
    o = p.opportunity
    plans: list[tuple[Reason, list[Any]]] = [
        (
            "closed",
            [*_open(CHECK_STAGES), _posting_flag(posting.c.closed_at.isnot(None))],
        ),
        (
            "refused",
            [
                *_open(CHECK_STAGES),
                _posting_flag(posting.c.refused_days >= REFUSED_DAYS),
            ],
        ),
    ]
    if days > 0:
        plans.append(
            ("aged", [*_open(("review",)), ~flag_set(SAVED), *aged(now, days)])
        )
    counts: dict[str, int] = {"closed": 0, "refused": 0, "aged": 0, "skipped": 0}
    done: set[Any] = set()
    for reason, conditions in plans:
        if done:
            conditions = [*conditions, o.c.id.not_in(sorted(done))]
        for row in _chosen(uow, conditions, limit - len(done)):
            done.add(row["id"])
            moved = _move(ctx, uow, row, _note(reason, row, days), now)
            counts[reason if moved else "skipped"] += 1
            if len(done) % CHECKPOINT_EVERY == 0:
                checkpoint()
    return ExpireResult(**counts)


def _move(
    ctx: WorkspaceContext,
    uow: UnitOfWork,
    row: dict[str, Any],
    note: str,
    now: datetime,
) -> bool:
    """One ordinary transition into the stage and its audit row, in a savepoint so
    a refused one costs that job only."""
    model = c.TransitionInput.model_validate(
        {
            "ref": ref("opportunity", row["id"]),
            "revision": row["revision"],
            "to_stage_id": EXPIRED_STAGE,
            "note": note,
        }
    )
    try:
        with uow.connection.begin_nested():
            s.transition(ctx, uow, model)
            insert_audit_record(
                uow.connection,
                occurred_at=now,
                actor_kind=ctx.actor.kind.value,
                actor_id=ctx.actor.id,
                entry=ctx.entry.value,
                operation_name=AUDIT_NAME,
                safety_class=SafetyClass.MUTATE.value,
                operation_id=None,
                subject_ref=ref("opportunity", row["id"]),
                request_digest=_EMPTY_REQUEST_DIGEST,
                outcome="succeeded",
            )
    except (OperationRefused, StaleRecord):
        return False
    return True
