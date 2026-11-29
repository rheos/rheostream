"""The collector's record of whether tracked jobs are still open (#653).

Three reads and one write, each on the caller's unit: what today's runs already
read (:func:`reads_today`), which postings to check next
(:func:`check_candidates`), and the outcome of a run's checks
(:func:`record_checks`). The rows are the connection's ``jobfeed_posting`` rows,
so a posting this connection never delivered is never checked.
"""

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Final
from uuid import UUID

from rheo_core.refs.resolver import UnitOfWork
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import aliased

from rheo_leads.pipeline_common import JOBSEARCH_PRESET_ID
from rheo_leads.storage import jobfeed as j
from rheo_leads.storage import pipeline as p

CHECK_AGAIN_AFTER: Final = timedelta(hours=20)
"""A posting checked more recently than this is not checked again: once a day."""
CHECK_STAGES: Final = ("review", "qualified")
"""The open stages a job can expire from."""
POSTING_ID: Final = "ext.jobsearch.posting_id"
SAVED: Final = "ext.jobsearch.saved"
POSTED_ON: Final = "ext.jobsearch.posted_on"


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
    (older ones expire by age, without a read). ``window_days`` 0 puts no age bound
    on them. ``skip`` holds postings this run already read or saw listed.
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
                posted.c.value_text >= cutoff.isoformat(),
                and_(
                    posted.c.value_text.is_(None),
                    o.c.created_at
                    >= datetime.combine(cutoff, datetime.min.time(), tzinfo=UTC),
                ),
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
) -> None:
    """What a run learned, on the caller's transaction. Every answer stamps
    ``checked_at``. An open or closed one clears the refusal count, and a closed one
    also stamps ``closed_at``; a refusal counts once per UTC day. Rows the
    connection does not hold are left alone."""
    posting = j.jobfeed_posting
    mine = posting.c.connection_id == connection_id
    opened_ids, closed_ids = sorted(set(opened)), sorted(set(closed))
    refused_ids = sorted(set(refused) - set(opened_ids) - set(closed_ids))
    if opened_ids:
        uow.connection.execute(
            update(posting)
            .where(mine, posting.c.posting_id.in_(opened_ids))
            .values(checked_at=now, refused_days=0, refused_on=None)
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
