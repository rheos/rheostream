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

Never moved, for any reason: an invited job, a job with a proposal, and a job with
a pending follow-up. A job on an older preset version without the stage is skipped.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from rheo_contracts import StaleRecord, WorkspaceContext
from rheo_core.operations.refusals import OperationRefused
from rheo_core.refs.resolver import UnitOfWork
from rheo_core.settings import resolve
from rheo_core.settings.storage_source import TransactionBoundOverrideSource
from sqlalchemy import and_, exists, func, or_, select

from rheo_leads import pipeline_common as h
from rheo_leads import pipeline_contracts as c
from rheo_leads import pipeline_service as s
from rheo_leads.jobfeed.checks import CHECK_STAGES, POSTED_ON, POSTING_ID, SAVED
from rheo_leads.references import ref
from rheo_leads.storage import jobfeed as j
from rheo_leads.storage import pipeline as p
from rheo_leads.storage import proposals

EXPIRED_STAGE: Final = "expired"
AGE_KEY: Final = "leads.jobfeed.expire_after_days"
REFUSED_DAYS: Final = 3
INVITED: Final = "ext.jobsearch.invited"
DEFAULT_LIMIT: Final = 400

Reason = Literal["closed", "refused", "aged"]


@dataclass(frozen=True)
class ExpireResult:
    closed: int = 0
    refused: int = 0
    aged: int = 0
    skipped: int = 0
    """Chosen but not moved: changed meanwhile, or no move to the stage."""


def _value(target: str) -> Any:
    state = p.opportunity_field_state
    return (
        select(state.c.value_text)
        .where(
            state.c.opportunity_id == p.opportunity.c.id,
            state.c.target == target,
            state.c.value_kind == "value",
            state.c.orphaned.is_(False),
        )
        .scalar_subquery()
    )


def _exempt() -> Any:
    """Invited, with a proposal, or with a pending follow-up."""
    o = p.opportunity
    followup = p.followup_reminder
    # coalesce: a missing flag is NULL, and NOT (NULL OR false) would drop the row.
    return or_(
        func.coalesce(_value(INVITED), "") == "true",
        exists().where(proposals.job_proposal.c.opportunity_id == o.c.id),
        exists().where(
            followup.c.opportunity_id == o.c.id, followup.c.state == "pending"
        ),
    )


def _open(stages: tuple[str, ...]) -> list[Any]:
    o = p.opportunity
    return [
        o.c.preset_id == h.JOBSEARCH_PRESET_ID,
        o.c.stage_id.in_(stages),
        o.c.disposition_outcome.is_(None),
        ~_exempt(),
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
            select(o.c.id, o.c.revision, o.c.created_at, _value(POSTED_ON).label("on"))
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
    posted = row["on"] or row["created_at"].astimezone(UTC).date().isoformat()
    return f"Expired: posted {posted}, more than {days} days ago."


def _age_days(ctx: WorkspaceContext, uow: UnitOfWork) -> int:
    settings = resolve(
        workspace_id=ctx.workspace_id,
        source=TransactionBoundOverrideSource(uow, workspace_id=ctx.workspace_id),
    )
    return settings.get_int(AGE_KEY)


def expire_jobs(
    ctx: WorkspaceContext, uow: UnitOfWork, *, limit: int = DEFAULT_LIMIT
) -> ExpireResult:
    """Move up to ``limit`` jobs, on the caller's transaction (module docstring)."""
    h.lock(uow)
    now = h.now()
    today = now.astimezone(UTC).date()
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
        cutoff = today - timedelta(days=days)
        posted = _value(POSTED_ON)
        plans.append(
            (
                "aged",
                [
                    *_open(("review",)),
                    func.coalesce(_value(SAVED), "") != "true",
                    or_(
                        posted < cutoff.isoformat(),
                        and_(
                            posted.is_(None),
                            o.c.created_at
                            < datetime.combine(cutoff, datetime.min.time(), tzinfo=UTC),
                        ),
                    ),
                ],
            )
        )
    counts: dict[str, int] = {"closed": 0, "refused": 0, "aged": 0, "skipped": 0}
    left = limit
    done: set[Any] = set()
    for reason, conditions in plans:
        if done:
            conditions = [*conditions, o.c.id.not_in(sorted(done))]
        for row in _chosen(uow, conditions, left):
            done.add(row["id"])
            moved = _move(ctx, uow, row, _note(reason, row, days))
            counts[reason if moved else "skipped"] += 1
        left = limit - len(done)
    return ExpireResult(**counts)


def _move(
    ctx: WorkspaceContext, uow: UnitOfWork, row: dict[str, Any], note: str
) -> bool:
    """One ordinary transition into the stage, in a savepoint so a refused one
    costs that job only."""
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
    except (OperationRefused, StaleRecord):
        return False
    return True
