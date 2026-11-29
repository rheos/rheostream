"""The collector's record of whether tracked jobs are still open (#653).

Three reads and one write, each on the caller's unit: what today's runs already
read (:func:`reads_today`), which postings to check next
(:func:`check_candidates`), and the outcome of a run's checks
(:func:`record_checks`). The rows are the connection's ``jobfeed_posting`` rows,
so a posting this connection never delivered is never checked.
"""

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from rheo_core.refs.resolver import UnitOfWork
from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.orm import aliased

from rheo_leads.pipeline_common import JOBSEARCH_PRESET_ID
from rheo_leads.storage import jobfeed as j
from rheo_leads.storage import pipeline as p
from rheo_leads.storage import proposals

CHECK_AGAIN_AFTER: Final = timedelta(hours=20)
"""A posting checked more recently than this is not checked again: once a day."""
CHECK_STAGES: Final = ("review", "qualified")
"""The open stages a job can expire from."""
POSTING_ID: Final = "ext.jobsearch.posting_id"
SAVED: Final = "ext.jobsearch.saved"
POSTED_ON: Final = "ext.jobsearch.posted_on"
INVITED: Final = "ext.jobsearch.invited"
APPLIED: Final = "ext.jobsearch.applied"
EXPIRED_STAGE: Final = "expired"


def utc_day(now: datetime) -> date:
    return now.astimezone(UTC).date()


def reads_today(uow: UnitOfWork, now: datetime) -> int:
    """The detail reads every run recorded since 00:00 UTC, when the provider's
    daily allowance resets."""
    start = datetime.combine(utc_day(now), datetime.min.time(), tzinfo=UTC)
    run = j.jobfeed_run
    total = uow.connection.execute(
        select(func.coalesce(func.sum(run.c.detail_reads), 0)).where(
            run.c.finished_at >= start
        )
    ).scalar_one()
    return int(total)


def field_value(target: str) -> Any:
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


def flag_set(target: str) -> Any:
    """The boolean field is set true. A missing field is NULL, and NOT (NULL OR
    false) would drop the row, so it reads as false."""
    return func.coalesce(field_value(target), "") == "true"


def exempt() -> Any:
    """Never moved by any rule: invited, applied (on the job site or through a
    proposal here), with a pending follow-up, handed off, or expired before and then
    reopened by a person (an expiry always leaves a note on the stage)."""
    o = p.opportunity
    followup, note = p.followup_reminder, p.opportunity_note
    return or_(
        flag_set(INVITED),
        flag_set(APPLIED),
        exists().where(proposals.job_proposal.c.opportunity_id == o.c.id),
        exists().where(
            followup.c.opportunity_id == o.c.id, followup.c.state == "pending"
        ),
        exists().where(p.handoff.c.opportunity_id == o.c.id),
        exists().where(
            note.c.opportunity_id == o.c.id, note.c.stage_id == EXPIRED_STAGE
        ),
    )


def _field(target: str):  # type: ignore[no-untyped-def]
    state = aliased(p.opportunity_field_state)
    return state, and_(
        state.c.target == target,
        state.c.value_kind == "value",
        state.c.orphaned.is_(False),
    )


def check_candidates(
    uow: UnitOfWork,
    *,
    connection_id: UUID,
    now: datetime,
    window_days: int,
    limit: int,
    skip: Iterable[str] = (),
) -> list[str]:
    """Up to ``limit`` posting ids to check, longest unchecked first; among those
    checked as long ago, the never-refused first, then saved jobs.

    A candidate is an open Job search opportunity in Review or Qualified whose
    posting this connection delivered, not seen closed, not checked in the last
    :data:`CHECK_AGAIN_AFTER`, and either saved or posted within ``window_days``
    (older ones expire by age, without a read), or in Qualified, which never ages
    out. Exempt jobs (:func:`exempt`) are left out: no rule would move them.
    ``window_days`` 0 puts no age bound on them. ``skip`` holds postings this run
    already read or saw listed.
    """
    if limit <= 0:
        return []
    o, posting = p.opportunity, j.jobfeed_posting
    ident, ident_on = _field(POSTING_ID)
    saved, saved_on = _field(SAVED)
    posted, posted_on = _field(POSTED_ON)
    is_saved = saved.c.value_text == "true"
    conditions = [
        o.c.preset_id == JOBSEARCH_PRESET_ID,
        o.c.stage_id.in_(CHECK_STAGES),
        o.c.disposition_outcome.is_(None),
        # A job no rule would move is not worth a read.
        ~exempt(),
        posting.c.closed_at.is_(None),
        or_(
            posting.c.checked_at.is_(None),
            posting.c.checked_at < now - CHECK_AGAIN_AFTER,
        ),
    ]
    if window_days > 0:
        cutoff = utc_day(now) - timedelta(days=window_days)
        # Dates are stored as ISO text, so they compare as text.
        conditions.append(
            or_(
                is_saved,
                # Qualified never ages out, so only a check can find it closed.
                o.c.stage_id == "qualified",
                # Not aged yet: posted or arrived within the window (see
                # expire.aged, which needs both past it).
                posted.c.value_text >= cutoff.isoformat(),
                o.c.created_at
                >= datetime.combine(cutoff, datetime.min.time(), tzinfo=UTC),
            )
        )
    skipped = sorted(set(skip))
    if skipped:
        conditions.append(posting.c.posting_id.not_in(skipped))
    query = (
        select(posting.c.posting_id)
        .select_from(o)
        .join(ident, and_(ident.c.opportunity_id == o.c.id, ident_on))
        .join(
            posting,
            and_(
                posting.c.connection_id == connection_id,
                posting.c.posting_id == ident.c.value_text,
            ),
        )
        .outerjoin(saved, and_(saved.c.opportunity_id == o.c.id, saved_on))
        .outerjoin(posted, and_(posted.c.opportunity_id == o.c.id, posted_on))
        .where(*conditions)
        .group_by(posting.c.posting_id, posting.c.checked_at, posting.c.refused_days)
        .order_by(
            posting.c.checked_at.asc().nulls_first(),
            posting.c.refused_days,
            func.bool_or(is_saved).desc().nulls_last(),
            posting.c.posting_id,
        )
        .limit(limit)
    )
    return list(uow.connection.execute(query).scalars())


def record_checks(
    uow: UnitOfWork,
    *,
    connection_id: UUID,
    now: datetime,
    opened: Iterable[str] = (),
    closed: Iterable[str] = (),
    refused: Iterable[str] = (),
    attempted: Iterable[str] = (),
) -> None:
    """What a run learned, on the caller's transaction. Every answer stamps
    ``checked_at``. An open one clears the refusal count and ``closed_at`` (a
    reposted or reopened job); a closed one stamps ``closed_at``; a refusal counts
    once per UTC day. ``attempted`` are reads that said nothing (no state, or a
    refusal that cannot count): they are only stamped, so they go to the back of the
    line. Rows the connection does not hold are left alone."""
    posting = j.jobfeed_posting
    mine = posting.c.connection_id == connection_id
    opened_ids, closed_ids = sorted(set(opened)), sorted(set(closed))
    refused_ids = sorted(set(refused) - set(opened_ids) - set(closed_ids))
    if opened_ids:
        uow.connection.execute(
            update(posting)
            .where(mine, posting.c.posting_id.in_(opened_ids))
            .values(checked_at=now, closed_at=None, refused_days=0, refused_on=None)
        )
    if closed_ids:
        uow.connection.execute(
            update(posting)
            .where(mine, posting.c.posting_id.in_(closed_ids))
            .values(
                checked_at=now,
                closed_at=func.coalesce(posting.c.closed_at, now),
                refused_days=0,
                refused_on=None,
            )
        )
    attempted_ids = sorted(
        set(attempted) - set(opened_ids) - set(closed_ids) - set(refused_ids)
    )
    if attempted_ids:
        uow.connection.execute(
            update(posting)
            .where(mine, posting.c.posting_id.in_(attempted_ids))
            .values(checked_at=now)
        )
    if refused_ids:
        today = utc_day(now)
        uow.connection.execute(
            update(posting)
            .where(mine, posting.c.posting_id.in_(refused_ids))
            .values(
                # Checked, though with no answer: it goes to the back of the line,
                # behind postings checked as long ago that were never refused.
                checked_at=now,
                refused_days=case(
                    (
                        posting.c.refused_on.is_distinct_from(today),
                        posting.c.refused_days + 1,
                    ),
                    else_=posting.c.refused_days,
                ),
                refused_on=today,
            )
        )
