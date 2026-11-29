"""Whether tracked jobs are still open on the provider (#653).

No database access; the run handler hands in the candidates and the budget, and
writes what comes back.

A ``find_jobs get`` answers the posting's state under
``data.marketplaceJobPosting.workFlowState.status``; a closed job says ``CLOSED``
(seen live on Nov 28 2026). Only that exact value counts as closed; a status that is
present and anything else counts as open; no status at all counts as neither.

The provider allows each account only so many detail reads per UTC day, and the
discovery reads come first. :func:`sweep_budget` is what a run may spend on
checks: the daily allowance, less what today's runs already read, less a reserve
for each run still to come before the day resets at 00:00 UTC.

A refused read is not proof that a job is gone: the provider's per-account throttle
answers with the same refusal, and after several in a row it cools down every
detail read for a minute. So the sweep stops at the first refusal. The refused
posting is reported only when another read in the same run had already succeeded,
which shows the account was not throttled at that moment; the caller counts such
refusals on separate days before acting on them.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from rheo_leads.jobfeed.collect import read_failure_reason
from rheo_leads.jobfeed.normalize import posting_state
from rheo_leads.jobfeed.upstream import RunCut, Upstream, UpstreamFailure

RUN_INTERVAL: Final = timedelta(hours=2)
"""The collector's schedule interval, for the runs left in a UTC day."""
SWEEP_STOP_PREFIX: Final = "check"
"""The run-history reason prefix for the refusal or failure that stopped a sweep."""
SWEEP_READS: Final = "check:reads"
"""The run-history count of the sweep's own detail reads."""
SWEEP_CLOSED: Final = "check:closed"
"""The run-history count of checked jobs the provider answered closed."""
REFUSAL_CODES: Final = frozenset({"PERMISSION", "NOT_FOUND"})
"""Tool error codes that may mean the posting is private or gone. Anything else
(``UPSTREAM``, the ``JOB_BROWSE_COOLDOWN``) says nothing about the posting."""


def runs_left_today(now: datetime) -> int:
    """The collector runs still to come in ``now``'s UTC day, this one excluded."""
    current = now.astimezone(UTC)
    reset = (current + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(0, int((reset - current) / RUN_INTERVAL))


def sweep_budget(
    *, allowance: int, spent_today: int, reserved_per_run: int, now: datetime
) -> int:
    """How many check reads this run may make; never negative."""
    if allowance <= 0:
        return 0
    reserve = reserved_per_run * runs_left_today(now)
    return max(0, allowance - spent_today - reserve)


@dataclass(frozen=True)
class SweepResult:
    reads: int = 0
    open: frozenset[str] = frozenset()
    closed: frozenset[str] = frozenset()
    refused: frozenset[str] = frozenset()
    """Postings refused after another read in the run succeeded."""
    attempted: frozenset[str] = frozenset()
    """Postings read with nothing learned: no state, or a refusal that cannot
    count. The caller stamps them checked so they wait their turn again."""
    unknown: int = 0
    """Successful reads that carried no state."""
    stop: str | None = None
    """Why the sweep stopped early: a failure's reason code, or ``None``."""
    cut: bool = False


def sweep(
    upstream: Upstream,
    candidates: Sequence[str],
    org_uid: str,
    *,
    budget: int,
    deadline: float,
    read_ok_before: bool,
    countable: int | None = None,
) -> SweepResult:
    """One ``get`` per candidate posting id, at most ``budget``, in order.

    ``read_ok_before`` says whether a detail read earlier in this run succeeded.
    A terminal failure (a refused credential) is raised; any other failure stops
    the sweep. A refusal counts against its posting only once some read in the run
    had succeeded, and only within the first ``countable`` reads (``None``: all),
    since a refusal near the daily allowance is more likely the allowance itself.
    """
    opened: set[str] = set()
    closed: set[str] = set()
    refused: set[str] = set()
    attempted: set[str] = set()
    reads = unknown = 0
    succeeded = read_ok_before
    for posting_id in candidates[: max(0, budget)]:
        try:
            detail = upstream.find_jobs(
                "get", org_uid, {"id": posting_id}, deadline=deadline
            )
        except RunCut:
            return SweepResult(
                reads,
                frozenset(opened),
                frozenset(closed),
                frozenset(refused),
                frozenset(attempted),
                unknown,
                cut=True,
            )
        except UpstreamFailure as failure:
            reads += 1
            if failure.terminal:
                raise
            if (
                failure.code == "tool_error"
                and failure.tool_code in REFUSAL_CODES
                and succeeded
                and (countable is None or reads <= countable)
            ):
                refused.add(posting_id)
            else:
                attempted.add(posting_id)
            return SweepResult(
                reads,
                frozenset(opened),
                frozenset(closed),
                frozenset(refused),
                frozenset(attempted),
                unknown,
                f"{SWEEP_STOP_PREFIX}:{read_failure_reason(failure)}",
            )
        reads += 1
        state = posting_state(detail)
        if state is None:
            unknown += 1
            attempted.add(posting_id)
            continue
        succeeded = True
        (closed if state == "closed" else opened).add(posting_id)
    return SweepResult(
        reads,
        frozenset(opened),
        frozenset(closed),
        frozenset(refused),
        frozenset(attempted),
        unknown,
    )
