"""The scheduled job feed collection, ``leads.jobfeed_collect``.

The ticker enqueues the job for a workspace whose collector is connected and whose
job search capability is on. The handler runs inside the worker's one transaction
and keeps it inert until the run ends: every read and write before then is a short
unit of its own, opened with the scheduled-job context, that commits at once, and
no network call happens while one is open. Only a write that ends the run goes on
the worker's transaction, and only through :func:`_end`, which first checks under
the lifecycle lock that the connection is still the one this run claimed (an owner
may revoke or reconnect while the run waits on the network); otherwise the run
writes nothing at all.

The steps: read the connection and decide whether to run; claim the run; refresh
the access token once, as the stored client, with a forced lease extension before
the call. A rotated refresh token is switched by compare-and-set before the old file
is discarded; a lost compare-and-set (a revoke or reconnect won) revokes the freshly
minted token and discards its file. A compare-and-set that fails is retried once;
if that fails too, the minted token is kept on disk, never revoked, and the run ends
``refresh_token_unsaved`` (:func:`_rotate`). A rotated token whose file could not be
written leaves the stored one presumed dead, so that is terminal. A terminal answer
makes the connection need a reconnect; a rejected client is also cleared, and the
worker never registers one.

Then the MCP session: ``initialize``, the ``initialized`` notification and
``list_accounts``, each between a forced and an ordinary checkpoint. With the
deployment setting ``leads.jobfeed.list_tools`` on, a best-effort ``tools/list``
comes before ``list_accounts`` and its pattern-checked names go to one INFO line
(:data:`TOOLS_LOG`); whatever happens to it, the run goes on as if it had not been
asked. The fresh
account choices are stored before any decision; the account is selected without
any fallback (:func:`select_organization`), else ``account_selection_required``
ends the run with no ``find_jobs`` call. An MCP 401 or 403 is terminal, the stored
client kept; any other failure is transient and nothing is retried.

Then collection on the open session: one page of the account's pending
invitations, best effort, each invited job a discovery posting flagged ``invited``;
the owner's saved jobs, best effort and paged (:data:`~rheo_leads.jobfeed.collect.
SAVED_PAGES`), each flagged ``saved``: one the collector has not delivered before
is a discovery posting, read and delivered whatever its competition, and one
already delivered only refreshes (so a run does not re-read every saved job); then
one or two pages of jobs saved and then removed, flagged not saved, refresh only;
the searches, paced and capped at 80 raw rows, with the capability re-read in a
short unit between pages (read off, the run stops and writes nothing more); the
overlapping sightings merged into one per posting, invited jobs first; the detail
reads, where a failed or omitted read downgrades its sighting. An invited job is
delivered whatever its competition and even without its detail. When every search
page call failed and no invitation or saved job was listed, the run ends as an
upstream failure with the backoff; a failed listing, a later failure, a failed or
omitted detail or a deadline cut leaves the run complete and partial, a failed
listing recorded under the ``invitations:<code>`` or ``saved:<code>`` reason.

Last, the deliveries and the report on the worker's transaction, committed with the
job's ``succeeded`` row: a forced lease extension, the lifecycle lock and the
connection row locked, then nothing at all unless the connection is still the one
the run claimed. Each delivery has its own savepoint below the lock, so a refused
one costs that row only. The report records the nine counts and the completed
check's time, resets the backoff, and sets ``collection_partial`` or clears the
collector's codes.

Expected failures never raise. Anything unexpected is logged by its type name and
raised as the fixed ``internal_error``, with no chained exception.
"""

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from rheo_contracts import WorkspaceContext
from rheo_core.boundary.context import Refusal
from rheo_core.boundary.factories import (
    context_for_connection,
    context_for_scheduled_job,
)
from rheo_core.connectors import oauth
from rheo_core.connectors.mcp_client import McpSession
from rheo_core.connectors.oauth import (
    AccessToken,
    ClientAuth,
    ClientAuthMethod,
    OAuthFailure,
)
from rheo_core.refs.resolver import UnitOfWork
from rheo_core.settings import resolve
from rheo_core.settings.storage_source import TransactionBoundOverrideSource
from rheo_core.storage.backend import HandlerUnitOfWork
from rheo_core.storage.routing import open_unit_of_work
from rheo_core.work.cancellation import CancellationToken, JobCancelled, JobLeaseLost

from rheo_leads.intake.accept import health_write
from rheo_leads.jobfeed import dependencies
from rheo_leads.jobfeed.checks import check_candidates, reads_today, record_checks
from rheo_leads.jobfeed.collect import (
    INVITATIONS_MORE,
    SAVED_MORE,
    SEARCHES_FAILED,
    UNSAVED_PAGES,
    Sighting,
    collect_invitations,
    collect_presets,
    collect_saved,
    invitation_reason,
    merge_sightings,
    read_details,
    read_failure_reason,
    saved_reason,
)
from rheo_leads.jobfeed.delivery import deliver, parse_digests
from rheo_leads.jobfeed.expire import AGE_KEY, expire_jobs
from rheo_leads.jobfeed.liveness import SweepResult, sweep, sweep_budget
from rheo_leads.jobfeed.normalize import NormalizedPosting
from rheo_leads.jobfeed.presets import (
    DEFAULT_PRESETS,
    Preset,
    PresetInvalid,
    configured_presets,
)
from rheo_leads.jobfeed.state import SCHEDULE_NAME as SCHEDULE_NAME
from rheo_leads.jobfeed.state import (
    JobfeedConnection,
    RunReport,
    claim_run,
    claimed_connection,
    clear_rejected_client,
    current_token,
    read_connection,
    read_postings,
    record_run,
    replace_account_choices,
    store_selection,
    switch_token,
    write_success,
    write_terminal,
    write_transient,
)
from rheo_leads.jobfeed.upstream import (
    TOOL_PREFIX,
    Account,
    RunCut,
    ToolListing,
    Upstream,
    UpstreamFailure,
    read_only_policy,
)
from rheo_leads.pipeline_common import jobsearch_enabled

_log = logging.getLogger(__name__)

COLLECT_JOB_KIND: Final = "leads.jobfeed_collect"
COLLECT_MAX_ATTEMPTS: Final = 8
"""The retry budget, on the precedent of the other scheduled sweeps."""
RUN_DEADLINE_SECONDS: Final = 420.0
"""The whole run's budget on the monotonic clock, started at the claim."""
RESOURCE_URL_KEY: Final = "leads.jobfeed.resource_url"
JOB_HOSTS_KEY: Final = "leads.jobfeed.job_hosts"
TOOL_PREFIX_KEY: Final = "leads.jobfeed.tool_prefix"
PRESETS_KEY: Final = "leads.jobfeed.presets"
LIST_TOOLS_KEY: Final = "leads.jobfeed.list_tools"
ALLOWANCE_KEY: Final = "leads.jobfeed.daily_read_allowance"
RESERVE_KEY: Final = "leads.jobfeed.reads_reserved_per_run"
REFUSAL_MARGIN: Final = 25
"""Refusals within this many reads of the day's allowance are not counted against
a posting: the account may be at its daily limit."""
EXPIRE_LIMIT: Final = 400
"""The most jobs one run moves to Expired, so a backlog clears over a few runs."""
CHECKS_LOG: Final = (
    "leads_jobfeed_checks budget=%d reads=%d open=%d closed=%d refused=%d "
    "unknown=%d listed=%d"
)
EXPIRE_LOG: Final = "leads_jobfeed_expired closed=%d refused=%d aged=%d skipped=%d"
EXPIRE_FAILED_LOG: Final = "leads_jobfeed_expire_failed %s"
EXPIRE_FAILED: Final = "expire:failed"
"""The run-history reason when the expiry step failed and was rolled back."""
TOOLS_LOG: Final = "jobfeed_tools outcome=%s pages=%d count=%d skipped=%d tools=%s"
INTERNAL_ERROR: Final = "internal_error"
INTERNAL_ERROR_LOG: Final = "jobfeed_internal_error %s"

ENDPOINT_MISCONFIGURED: Final = "endpoint_misconfigured"
PRESETS_INVALID: Final = "presets_invalid"
TOKEN_REFRESH_FAILED: Final = "token_refresh_failed"
UPSTREAM_RATE_LIMITED: Final = "upstream_rate_limited"
UPSTREAM_UNAVAILABLE: Final = "upstream_unavailable"
ACCOUNT_SELECTION_REQUIRED: Final = "account_selection_required"
COLLECTION_PARTIAL: Final = "collection_partial"
REFRESH_TOKEN_UNSAVED: Final = "refresh_token_unsaved"
TOKEN_SWITCH_FAILED_LOG: Final = "jobfeed_token_switch_failed %s"


class CollectPayload(BaseModel):
    """What the ticker enqueues: the workspace it visited, and nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: UUID


class JobfeedFailure(Exception):
    """An unexpected failure of the run, carrying a fixed code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code

    def __repr__(self) -> str:
        return self.code


@dataclass(frozen=True)
class Terminal:
    """Authorization is lost; ``client_rejected`` also clears the stored client."""

    client_rejected: bool = False


@dataclass(frozen=True)
class Transient:
    """A failed run that waits out the backoff before the next one."""

    code: str
    retry_after: int | None = None


Outcome = Terminal | Transient


@dataclass(frozen=True)
class Collected:
    """What collection hands to the final write step: one merged sighting per
    posting, and the report's counts that collection decides."""

    sightings: tuple[Sighting, ...]
    fetched: int
    """Raw rows, valid or not, before the merge."""
    pages: int
    detail_reads: int
    errors: int
    """Invalid rows plus downgraded sightings."""
    partial: bool
    """A page or detail failed, a detail was omitted, or the deadline cut the run."""
    read_failures: Mapping[str, int] = field(default_factory=dict)
    """Why the downgraded detail reads failed, as fixed codes and counts."""
    opened: frozenset[str] = frozenset()
    """Postings known open this run: listed by a search, or read open (#653)."""
    closed: frozenset[str] = frozenset()
    """Postings a detail read answered closed."""
    refused: frozenset[str] = frozenset()
    """Postings whose check read was refused after another read succeeded."""
    attempted: frozenset[str] = frozenset()
    """Postings a check read that answered nothing usable."""


@dataclass
class _Run:
    """One run's facts. ``generation`` is what every run-ending write is guarded
    on: the one read at the start, the claimed one, then the rotated one."""

    job_ctx: WorkspaceContext
    conn_ctx: WorkspaceContext
    connection: JobfeedConnection
    client: ClientAuth | None
    generation: int
    deadline: float = 0.0
    tool_prefix: str = ""
    list_tools: bool = False
    presets: tuple[Preset, ...] = DEFAULT_PRESETS

    def auth(self) -> ClientAuth:
        """The stored client; a run reaches a request only with one."""
        if self.client is None:
            raise TypeError("the run has no stored client")
        return self.client


def select_organization(accounts: Sequence[Account], stored: str | None) -> str | None:
    """The organization the run collects as, or ``None`` when the owner must pick.

    A stored organization is used only when it is listed exactly once and that
    entry is a TALENT account; with none stored, the only TALENT entry is used.
    Nothing ever falls back to another account.
    """
    if stored is not None:
        listed = [a for a in accounts if a.organization_id == stored]
        return stored if len(listed) == 1 and listed[0].is_talent else None
    talent = [a.organization_id for a in accounts if a.is_talent]
    return talent[0] if len(talent) == 1 else None


def collect_phase(
    upstream: Upstream, run: _Run, organization_id: str
) -> Collected | Outcome | None:
    """Collection as ``organization_id`` on the open session (module docstring).

    Returns what to deliver; the backoff outcome when no page call succeeded and
    one failed; ``None`` when the capability was read off between pages, and the
    run then writes nothing more. A refused credential raises.
    """
    deps = dependencies()
    job_hosts = resolve().get_list(JOB_HOSTS_KEY)
    invites = collect_invitations(upstream, organization_id, job_hosts, clock=deps.now)
    saved = collect_saved(upstream, organization_id, job_hosts, clock=deps.now)
    unsaved = collect_saved(
        upstream,
        organization_id,
        job_hosts,
        clock=deps.now,
        followed=False,
        pages=UNSAVED_PAGES,
    )
    collected = collect_presets(
        upstream,
        run.presets,
        organization_id,
        job_hosts,
        clock=deps.now,
        capability_on=lambda: _capability_on(run.job_ctx),
    )
    if collected.capability_lost:
        return None
    failures = collected.upstream_failures
    saved_rows = _known_refresh_only(run, saved.rows)
    # Only an invitation or a saved job new this run keeps a run whose every search
    # failed going without a backoff; saved jobs already tracked only refresh, and
    # nearly every run lists some.
    fresh = invites.rows or any(row.saved_discovery for row in saved_rows)
    if collected.pages_ok == 0 and failures and not fresh:
        limited = [f for f in failures if f.code == "rate_limited"]
        return _stopped(limited[0] if limited else failures[0])
    # Invited and saved rows first: merged, they keep their place, so they are read
    # first.
    merged = merge_sightings(
        [
            *invites.rows,
            *saved_rows,
            *unsaved.rows,
            *collected.rows,
        ]
    )
    details = read_details(
        upstream,
        merged,
        organization_id,
        job_hosts,
        deadline=run.deadline,
        known=_described_before(run, [s.posting.posting_id for s in merged]),
    )
    reasons = dict(details.reasons)
    if invites.failure is not None:
        reasons[invitation_reason(invites.failure)] = 1
    if invites.more:
        reasons[INVITATIONS_MORE] = 1
    listings = (saved, unsaved)
    for listing in listings:
        if listing.failure is not None:
            key = saved_reason(listing.failure)
            reasons[key] = reasons.get(key, 0) + 1
    if saved.more:
        reasons[SAVED_MORE] = 1
    listed = frozenset(row.posting_id for row in collected.rows)
    states = details.states
    checked = _check(
        upstream,
        run,
        organization_id,
        spent=details.detail_reads,
        skip=listed | frozenset(states),
        read_ok_before=bool(states),
    )
    if checked.stop is not None:
        reasons[checked.stop] = reasons.get(checked.stop, 0) + 1
    if collected.pages_ok == 0 and collected.search_failures:
        # Every search failed (a failed call, or a page that failed its checks),
        # and only the invitations or new saved jobs kept the run going, or no
        # call failed outright: the failure is kept in the history, though without
        # a backoff.
        code = read_failure_reason(failures[0]) if failures else "protocol"
        reasons[f"{SEARCHES_FAILED}:{code}"] = collected.search_failures
    return Collected(
        sightings=details.sightings,
        # Search and invitation rows; the saved-jobs listings, which list mostly
        # the same tracked jobs every run, are not counted.
        fetched=len(collected.rows)
        + collected.invalid_rows
        + len(invites.rows)
        + invites.invalid_rows,
        # Search pages only; the invitations and saved-jobs listings are not.
        pages=collected.pages_used,
        detail_reads=details.detail_reads + checked.reads,
        errors=collected.invalid_rows
        + details.failures
        + invites.invalid_rows
        + (invites.failure is not None)
        + sum(
            listing.invalid_rows + (listing.failure is not None) for listing in listings
        ),
        partial=bool(
            collected.search_failures
            or collected.cut
            or details.failures
            or details.cut
            or invites.failure
            or invites.cut
            or any(listing.failure or listing.cut for listing in listings)
        ),
        read_failures=reasons,
        opened=listed
        | checked.open
        | frozenset(k for k, v in states.items() if v == "open"),
        closed=checked.closed
        | frozenset(k for k, v in states.items() if v == "closed"),
        refused=checked.refused,
        attempted=checked.attempted,
    )


def _check(
    upstream: Upstream,
    run: _Run,
    organization_id: str,
    *,
    spent: int,
    skip: frozenset[str],
    read_ok_before: bool,
) -> SweepResult:
    """The run's check reads on the spare allowance (#653): the budget and the
    candidates come from one short unit, then the reads, with no unit open."""
    deps = dependencies()
    now = deps.now()
    deployment = resolve()
    allowance = deployment.get_int(ALLOWANCE_KEY)
    if allowance <= 0:
        return SweepResult()
    with open_unit_of_work(run.job_ctx) as short:
        spent_today = reads_today(short, now) + spent
        budget = sweep_budget(
            allowance=allowance,
            spent_today=spent_today,
            reserved_per_run=deployment.get_int(RESERVE_KEY),
            now=now,
        )
        candidates = check_candidates(
            short,
            connection_id=run.connection.connection_id,
            now=now,
            window_days=_workspace_int(run.job_ctx, short, AGE_KEY),
            limit=budget,
            skip=skip,
        )
        short.commit()
    result = sweep(
        upstream,
        candidates,
        organization_id,
        budget=budget,
        deadline=run.deadline,
        read_ok_before=read_ok_before,
        countable=allowance - REFUSAL_MARGIN - spent_today,
    )
    _log.info(
        CHECKS_LOG,
        budget,
        result.reads,
        len(result.open),
        len(result.closed),
        len(result.refused),
        result.unknown,
        len(skip),
    )
    return result


def _workspace_int(ctx: WorkspaceContext, uow: UnitOfWork, key: str) -> int:
    settings = resolve(
        workspace_id=ctx.workspace_id,
        source=TransactionBoundOverrideSource(uow, workspace_id=ctx.workspace_id),
    )
    return settings.get_int(key)


def _known_refresh_only(
    run: _Run, postings: Sequence[NormalizedPosting]
) -> list[NormalizedPosting]:
    """``rows`` with every posting whose description this connection already
    delivered made refresh-only (:func:`_described_before`): a saved job is read in
    detail until its description is stored, and refreshed after that. One tracked
    without a description (its read failed, or it came from a refresh) stays a
    saved discovery, so it is read, or described from its listing, next time."""
    if not postings:
        return []
    described = _described_before(run, [posting.posting_id for posting in postings])
    return [
        replace(posting, purpose="refresh_only", saved_discovery=False)
        if posting.posting_id in described
        else posting
        for posting in postings
    ]


def _presets_text(ctx: WorkspaceContext, uow: UnitOfWork) -> str:
    """The workspace's ``leads.jobfeed.presets`` value, empty when unset."""
    settings = resolve(
        workspace_id=ctx.workspace_id,
        source=TransactionBoundOverrideSource(uow, workspace_id=ctx.workspace_id),
    )
    return settings.get_str(PRESETS_KEY)


def _described_before(run: _Run, posting_ids: Sequence[str]) -> frozenset[str]:
    """The postings whose description this connection already delivered, read in a
    short unit of its own. They are not read again (#377): the job service allows
    each account only so many detail reads a day, and re-reading the same
    postings every run spent it by mid-morning."""
    with open_unit_of_work(run.job_ctx) as short:
        stored = read_postings(
            short,
            connection_id=run.connection.connection_id,
            posting_ids=posting_ids,
        )
        short.commit()
    return frozenset(
        posting_id
        for posting_id, row in stored.items()
        if "description" in parse_digests(row.field_digests)
    )


def _capability_on(ctx: WorkspaceContext) -> bool:
    """The capability, re-read in a short unit of its own that ends at once."""
    with open_unit_of_work(ctx) as short:
        enabled = jobsearch_enabled(ctx, short)
        short.commit()
    return enabled


def session_phase(
    uow: HandlerUnitOfWork,
    token: CancellationToken,
    run: _Run,
    access: AccessToken,
) -> None:
    """The MCP session after a successful refresh: the set-up calls, the stored
    account choices, the selection, collection, then the deliveries and the
    report once the session is closed."""
    deps = dependencies()
    session = McpSession(
        run.connection.resource_url,
        access,
        read_only_policy(run.tool_prefix),
        deadline=run.deadline,
        transport=deps.transport,
        resolver=deps.resolver,
        monotonic=deps.clock,
    )
    selection: str | Transient | None = None
    collected: Collected | Outcome | None = None
    stopped: UpstreamFailure | RunCut | None = None
    try:
        with Upstream(
            session,
            token,
            deadline=run.deadline,
            monotonic=deps.clock,
            sleep=deps.sleep,
            tool_prefix=run.tool_prefix,
        ) as upstream:
            if run.list_tools:
                _log_tools(upstream.list_tools())
            selection = _select(run, upstream.list_accounts())
            if isinstance(selection, str):
                collected = collect_phase(upstream, run, selection)
    except (UpstreamFailure, RunCut) as error:
        stopped = error
    # Every write happens outside the except block, so nothing upstream is
    # chained to it.
    if stopped is not None:
        _end(uow, run, _stopped(stopped), backoff=not isinstance(stopped, RunCut))
    elif isinstance(selection, Transient):
        # Not a failure to back off from: the owner's choice makes the next run
        # due at the end of this claim's window.
        _end(uow, run, selection, backoff=False)
    elif isinstance(collected, Collected):
        _deliver_and_report(uow, token, run, collected)
    elif collected is not None:
        _end(uow, run, collected)


def _log_tools(listing: ToolListing) -> None:
    """One INFO line naming what a listing saw; every value passed a pattern."""
    tools = [
        {
            "name": tool.name,
            "actions": list(tool.actions),
            "args": list(tool.arguments),
            "read_only": tool.read_only,
        }
        for tool in listing.tools
    ]
    _log.info(
        TOOLS_LOG,
        listing.outcome,
        listing.pages,
        len(tools),
        listing.skipped,
        json.dumps(tools, separators=(",", ":")),
    )


def _deliver_and_report(
    uow: HandlerUnitOfWork, token: CancellationToken, run: _Run, collected: Collected
) -> None:
    """The deliveries and the report, the run's first statements on the worker's
    transaction (module docstring). The lifecycle lock is taken before the first
    savepoint, so rolling one back never releases it."""
    deps = dependencies()
    token.checkpoint(force=True)
    current = claimed_connection(
        uow, connection_id=run.connection.connection_id, generation=run.generation
    )
    if current is None:
        return
    delivered = deliver(
        uow,
        run.conn_ctx,
        connection_id=current.connection_id,
        pipeline_id=current.pipeline_id,
        sightings=collected.sightings,
        now=deps.now(),
        checkpoint=token.checkpoint,
    )
    record_checks(
        uow,
        connection_id=current.connection_id,
        now=deps.now(),
        opened=collected.opened,
        closed=collected.closed,
        refused=collected.refused,
        attempted=collected.attempted,
    )
    expired = _expire(uow, token, run)
    report = RunReport(
        fetched=collected.fetched,
        imported=delivered.imported,
        skipped_dup=delivered.skipped_dup,
        refreshed=delivered.refreshed,
        filtered=delivered.filtered,
        skipped_untracked=delivered.skipped_untracked,
        errors=collected.errors + delivered.errors,
        detail_reads=collected.detail_reads,
        pages=collected.pages,
    )
    partial = collected.partial or delivered.partial
    now = deps.now()
    write_success(uow, current, now=now, report=report, partial=partial)
    record_run(
        uow,
        now=now,
        outcome="partial" if partial else "completed",
        report=report,
        read_failures=collected.read_failures
        if expired
        else {**collected.read_failures, EXPIRE_FAILED: 1},
    )


def _expire(uow: HandlerUnitOfWork, token: CancellationToken, run: _Run) -> bool:
    """Move gone and stale jobs to Expired (#653) on the run's transaction, as the
    connection, after its deliveries. Each move has its own savepoint, and so does
    the whole step: an unexpected failure here is logged and costs this step only,
    never the run's deliveries, checks or history row, whose reasons then carry
    :data:`EXPIRE_FAILED`. Returns whether the step ran."""
    try:
        with uow.connection.begin_nested():
            result = expire_jobs(
                run.conn_ctx,
                uow,
                now=dependencies().now(),
                limit=EXPIRE_LIMIT,
                checkpoint=lambda: token.checkpoint(force=True),
            )
    except (JobCancelled, JobLeaseLost):
        raise
    except Exception as error:
        _log.warning(EXPIRE_FAILED_LOG, type(error).__name__)
        return False
    _log.info(EXPIRE_LOG, result.closed, result.refused, result.aged, result.skipped)
    return True


def _select(run: _Run, accounts: Sequence[Account]) -> str | Transient | None:
    """Store the fresh choices, then decide: the organization to collect as, the
    ``account_selection_required`` outcome when the owner must pick one, or
    ``None`` when the connection moved on (an owner revoked, reconnected or
    selected meanwhile) and the run writes nothing.

    The choices are stored before any decision, so the owner can pick from them.
    No network call happens while either unit is open.
    """
    deps = dependencies()
    connection_id = run.connection.connection_id
    current = replace_account_choices(
        run.job_ctx,
        connection_id=connection_id,
        generation=run.generation,
        choices=[(a.organization_id, a.label) for a in accounts],
        now=deps.now(),
    )
    if current is None:
        return None
    selected = select_organization(accounts, current.organization_id)
    if selected is None:
        return Transient(ACCOUNT_SELECTION_REQUIRED)
    if current.organization_id is None and not store_selection(
        run.job_ctx,
        connection_id=connection_id,
        generation=run.generation,
        organization_id=selected,
        now=deps.now(),
    ):
        return None
    return selected


def _stopped(stopped: UpstreamFailure | RunCut) -> Outcome:
    """The outcome of an upstream call that failed, or of a run cut short."""
    if isinstance(stopped, RunCut):
        return Transient(COLLECTION_PARTIAL)
    if stopped.terminal:
        return Terminal()
    if stopped.code == "rate_limited":
        return Transient(UPSTREAM_RATE_LIMITED, retry_after=stopped.retry_after)
    if stopped.code == ENDPOINT_MISCONFIGURED:
        return Transient(ENDPOINT_MISCONFIGURED)
    return Transient(UPSTREAM_UNAVAILABLE)


def collect_job(
    uow: HandlerUnitOfWork, payload: BaseModel, token: CancellationToken
) -> None:
    """Run the collector once (module docstring). Never raises for an expected
    failure; cancellation and a lost lease pass through untouched."""
    unexpected: str | None = None
    try:
        _collect(uow, payload, token)
    except (JobCancelled, JobLeaseLost):
        raise
    except Exception as error:
        unexpected = type(error).__name__
    if unexpected is not None:
        # Raised after the except block has ended, so nothing is chained to it.
        _log.warning(INTERNAL_ERROR_LOG, unexpected)
        raise JobfeedFailure(INTERNAL_ERROR)


def _client(connection: JobfeedConnection) -> ClientAuth | None:
    """The stored client as the token request authenticates, or ``None`` when the
    connection stores none. The column's CHECK constraint admits only the three
    methods the OAuth client supports, which rejects any other before sending."""
    if connection.client_id is None or connection.client_auth_method is None:
        return None
    return ClientAuth(
        client_id=connection.client_id,
        auth_method=cast(ClientAuthMethod, connection.client_auth_method),
        client_secret_ref=connection.client_secret_ref,
        secret_expires_at=connection.client_secret_expires_at,
    )


def _collect(
    uow: HandlerUnitOfWork, payload: BaseModel, token: CancellationToken
) -> None:
    if not isinstance(payload, CollectPayload):
        raise TypeError("unexpected payload")
    deps = dependencies()
    now = deps.now()
    job_ctx = context_for_scheduled_job(payload.workspace_id)
    if isinstance(job_ctx, Refusal):
        return
    # Step 1: one short read; no lock.
    with open_unit_of_work(job_ctx) as short:
        connection = read_connection(short.connection)
        enabled = jobsearch_enabled(job_ctx, short)
        presets_text = _presets_text(job_ctx, short)
        short.commit()
    if connection is None:
        return
    conn_ctx = context_for_connection(
        payload.workspace_id, connection.connection_id, "leads", "poll"
    )
    if isinstance(conn_ctx, Refusal):
        return
    if not enabled or connection.authorization_state != "connected":
        return
    run = _Run(
        job_ctx=job_ctx,
        conn_ctx=conn_ctx,
        connection=connection,
        client=_client(connection),
        generation=connection.credential_generation,
    )
    if connection.token_ref is None or run.client is None:
        # Connected but unable to authenticate (a cleared client whose terminal
        # write never landed): make it terminal, so it does not stay connected.
        _end(uow, run, Terminal())
        return
    if connection.not_before is not None and now < connection.not_before:
        return
    settings = resolve()
    resource_url = settings.get_str(RESOURCE_URL_KEY)
    if not resource_url or not settings.get_list(JOB_HOSTS_KEY):
        return
    tool_prefix = settings.get_str(TOOL_PREFIX_KEY)
    if resource_url != connection.resource_url or not TOOL_PREFIX.fullmatch(
        tool_prefix
    ):
        _end(uow, run, Transient(ENDPOINT_MISCONFIGURED), backoff=False)
        return
    run.tool_prefix = tool_prefix
    run.list_tools = settings.get_bool(LIST_TOOLS_KEY)
    try:
        run.presets = configured_presets(presets_text)
    except PresetInvalid:
        # The owner's list breaks a bound: no request, no backoff, visible on health
        # and in the run history until the setting is fixed.
        _end(uow, run, Transient(PRESETS_INVALID), backoff=False)
        return
    # Step 2: the claim.
    claimed = claim_run(
        job_ctx,
        connection_id=connection.connection_id,
        generation=connection.credential_generation,
        now=now,
    )
    if claimed is None:
        return
    run.generation = claimed.generation
    run.deadline = deps.clock() + RUN_DEADLINE_SECONDS
    # Step 3: the one refresh.
    access = _refresh(uow, token, run, claimed.token_ref)
    if access is None:
        return
    # Step 4 on: the session, the account, collection, deliveries and the report.
    session_phase(uow, token, run, access)


def _failed(failure: OAuthFailure) -> Outcome:
    if failure.terminal:
        return Terminal(client_rejected=failure.code == "client_rejected")
    if failure.code == "secret_write_failed":
        # A refresh raises it only after the provider rotated: the stored token
        # was spent on this refresh and is presumed dead, and the new one is lost.
        return Terminal()
    if failure.code == ENDPOINT_MISCONFIGURED:
        return Transient(ENDPOINT_MISCONFIGURED)
    if failure.code == "rate_limited":
        return Transient(UPSTREAM_RATE_LIMITED, retry_after=failure.retry_after)
    return Transient(TOKEN_REFRESH_FAILED)


def _refresh(
    uow: HandlerUnitOfWork, token: CancellationToken, run: _Run, current: str
) -> AccessToken | None:
    """The one refresh, never retried. Returns the access token when the run goes
    on; ``None`` when the run has already ended."""
    deps = dependencies()
    connection = run.connection
    failure: OAuthFailure | None = None
    access: AccessToken | None = None
    rotated: str | None = None
    token.checkpoint(force=True)
    try:
        access, rotated = oauth.refresh(
            connection.token_endpoint,
            refresh_ref=current,
            resource=connection.resource_url,
            client=run.auth(),
            workspace_id=run.job_ctx.workspace_id,
            connection_id=connection.connection_id,
            resolver=deps.resolver,
            clock=deps.clock,
            transport=deps.transport,
            now=deps.now(),
        )
    except OAuthFailure as error:
        failure = error
    # A cancelled or lost job still finishes what the refresh started: a rotated
    # token is switched to, or revoked and discarded, before the stop propagates.
    stopped = _checkpoint(token)
    if failure is not None:
        _reraise(stopped)
        _end(uow, run, _failed(failure))
        return None
    if access is None:  # refresh either returns a token or raises
        if rotated is not None:
            oauth.discard(rotated)
        raise TypeError("refresh returned no access token")
    goes_on = rotated is None or _rotate(uow, token, run, current, rotated)
    _reraise(stopped)
    return access if goes_on else None


def _checkpoint(token: CancellationToken, *, force: bool = False) -> Exception | None:
    """Checkpoint, returning what it raised instead of raising it, so the caller
    can finish a cleanup first and then raise it with :func:`_reraise`."""
    try:
        token.checkpoint(force=force)
    except Exception as error:
        return error
    return None


def _reraise(*raised: Exception | None) -> None:
    """Raise the first captured exception, outside any except block."""
    for error in raised:
        if error is not None:
            raise error


def _rotate(
    uow: HandlerUnitOfWork, token: CancellationToken, run: _Run, old: str, new: str
) -> bool:
    """Switch to the rotated reference; whether the run goes on.

    Won: the old file goes only after the switch committed, and the run's guard
    moves to the new generation. Lost: the minted token is referenced by nothing,
    so it is revoked once and its file discarded; the run ends writing nothing.
    A checkpoint that raises on the way stops neither the revocation nor the
    discard; it is raised once both are done.

    Failed: the switch raised, and its commit may or may not have applied. What
    the row references, re-read in a fresh unit, decides. The new file: the switch
    took, and the run goes on as won. The old file at the run's generation: nothing
    moved, so the switch is tried once more in a fresh unit, and its answer counts
    as the first one's would have. Anything else (a revoke or reconnect won): the
    minted token is revoked and its file discarded, the old file is discarded only
    when the row no longer references it, and the failure is raised.

    Stranded: the retry raised too, or the re-read did. A provider that rotates on
    use has already spent the old token, so revoking the new one could leave the
    connection holding nothing that works. The minted file is kept and nothing is
    revoked or discarded; the run ends ``refresh_token_unsaved`` through
    :func:`_end`, whose guard writes nothing if the switch did take after all.
    """
    deps = dependencies()
    connection_id = run.connection.connection_id

    def switch() -> bool:
        return switch_token(
            run.job_ctx,
            connection_id=connection_id,
            old_ref=old,
            new_ref=new,
            generation=run.generation,
            now=deps.now(),
        )

    def won() -> bool:
        oauth.discard(old)
        run.generation += 1
        return True

    try:
        switched = switch()
    except Exception as error:
        failure = error
    else:
        if switched:
            return won()
        _reraise(*_retire_minted(token, run, new))
        return False
    try:
        current = current_token(run.job_ctx, connection_id=connection_id)
    except Exception:
        return _stranded(uow, run, failure)
    if current is not None and current[0] == new:
        oauth.discard(old)
        run.generation = current[1]
        return True
    if current == (old, run.generation):
        try:
            switched = switch()
        except Exception:
            return _stranded(uow, run, failure)
        if switched:
            return won()
        _reraise(*_retire_minted(token, run, new))
        return False
    stops = _retire_minted(token, run, new)
    if current is None or current[0] != old:
        oauth.discard(old)
    _reraise(failure, *stops)
    return False


def _stranded(uow: HandlerUnitOfWork, run: _Run, failure: Exception) -> bool:
    """End a run whose rotated token could not be switched to, keeping its file."""
    _log.warning(TOKEN_SWITCH_FAILED_LOG, type(failure).__name__)
    _end(uow, run, Transient(REFRESH_TOKEN_UNSAVED))
    return False


def _retire_minted(
    token: CancellationToken, run: _Run, new: str
) -> tuple[Exception | None, ...]:
    """Revoke a minted token nothing references, once, then discard its file:
    a forced checkpoint before the call and the ordinary one after it. Neither
    a raising checkpoint nor a failed revocation skips the discard; what they
    raised is returned for the caller to raise afterwards."""
    deps = dependencies()
    connection = run.connection
    before_call = _checkpoint(token, force=True)
    failed: Exception | None = None
    try:
        oauth.revoke(
            connection.revocation_endpoint,
            refresh_ref=new,
            client=run.auth(),
            workspace_id=run.job_ctx.workspace_id,
            connection_id=connection.connection_id,
            resolver=deps.resolver,
            clock=deps.clock,
            transport=deps.transport,
            now=deps.now(),
        )
    except Exception as error:  # revoke never raises; the discard runs regardless
        failed = error
    after_call = _checkpoint(token)
    oauth.discard(new)
    return (before_call, failed, after_call)


def _end(
    uow: HandlerUnitOfWork, run: _Run, outcome: Outcome, *, backoff: bool = True
) -> None:
    """A run-ending failure write, on the worker's transaction (module docstring).

    ``backoff`` false records a transient code alone, with no backoff: the
    configuration check before the claim.
    """
    deps = dependencies()
    connection_id = run.connection.connection_id
    if isinstance(outcome, Terminal) and outcome.client_rejected:
        # Cleared first, in a unit of its own, then the files after its commit;
        # a connection that has moved on is left alone and the run writes nothing.
        retired = clear_rejected_client(
            run.job_ctx,
            connection_id=connection_id,
            client_id=run.auth().client_id,
            generation=run.generation,
            now=deps.now(),
        )
        if retired is None:
            return
        for reference in retired:
            if reference is not None:
                oauth.discard(reference)
    current = claimed_connection(
        uow, connection_id=connection_id, generation=run.generation
    )
    if current is None:
        return
    now = deps.now()
    record_run(
        uow,
        now=now,
        outcome="stopped",
        stop_code=(
            "authorization_required" if isinstance(outcome, Terminal) else outcome.code
        ),
    )
    if isinstance(outcome, Terminal):
        write_terminal(uow, current, run.conn_ctx, now=now)
    elif backoff:
        write_transient(
            uow,
            current,
            code=outcome.code,
            now=now,
            retry_after=outcome.retry_after,
        )
    else:
        health_write(uow, current.connection_id, error=outcome.code)
