"""Collection: the invitations, the saved jobs, the search pages, the merge of
overlapping sightings, the detail reads.

No database access. Every collaborator arrives as an argument: the run's
:class:`~rheo_leads.jobfeed.upstream.Upstream`, the wall clock that stamps each page's
rows, and the capability re-read the run handler performs between pages.

:func:`collect_invitations` lists the account's pending invitations first, one page,
best effort. :func:`collect_saved` pages through the jobs the owner saved (and,
separately, the ones saved and then removed), best effort and bounded by
:data:`SAVED_PAGES`. :func:`collect_presets` is the one place the run's raw search
row count is bounded (:data:`ROW_CAP`). Together they are the only producers of
the rows that detail reads and delivery receive. A failed call or page stops its
own search (or listing) and counts one failure; the rest still run. A terminal
upstream failure (a refused credential) is raised, because every later call would
be refused too.
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final

from rheo_leads.job_attachments import Attachment
from rheo_leads.jobfeed.normalize import (
    NormalizedPosting,
    apply_detail,
    from_listing,
    normalize_invitation,
    normalize_row,
    normalize_saved,
)
from rheo_leads.jobfeed.presets import DISCOVERY_CAP, MAX_LIMIT, Preset
from rheo_leads.jobfeed.upstream import RunCut, Upstream, UpstreamFailure

ROW_CAP: Final = 80
INVITATIONS_LIMIT: Final = 10
"""The most invitations one run lists: the provider's page size. The search row
cap does not count them."""
INVITATIONS_FAILED: Final = "invitations"
"""The run-history reason prefix for a failed invitations listing."""
INVITATIONS_MORE: Final = "invitations:more"
"""The run-history reason for a listing that had more than one page."""
SAVED_LIMIT: Final = 10
"""The saved-jobs page size: the provider's maximum."""
SAVED_PAGES: Final = 10
"""The most saved-jobs pages one run reads, so at most 100 saved jobs a run; the
search row cap does not count them. A page is one listing call, not a detail
read."""
UNSAVED_PAGES: Final = 2
"""The most pages of jobs saved and then removed one run reads."""
SAVED_FAILED: Final = "saved"
"""The run-history reason prefix for a failed saved-jobs listing."""
SAVED_MORE: Final = "saved:more"
"""The run-history reason for saved jobs left past :data:`SAVED_PAGES`."""
SAVED_LIST_KEYS: Final = ("personSavedJobs",)
"""Where a saved-jobs page carries its rows, under ``data`` (as a live ``list``
answered on 2026-11-19) or at the top."""
SEARCHES_FAILED: Final = "searches"
"""The run-history reason prefix for searches that all failed in a run that still
delivered an invitation."""
MAX_DETAIL_READS: Final = 60
OVER_CAP_BAND: Final = "50+"


@dataclass(frozen=True)
class CollectResult:
    rows: tuple[NormalizedPosting, ...]
    """Valid rows in arrival order."""
    pages_used: int
    """Search pages requested (a call was made, whatever its outcome)."""
    search_failures: int
    invalid_rows: int
    cut: bool
    """The deadline stopped collection before every search finished."""
    capability_lost: bool
    upstream_failures: tuple[UpstreamFailure, ...] = ()
    """The failed calls among ``search_failures``, in order, for the run's health
    code and back-off."""
    pages_ok: int = 0
    """Pages that passed every page check."""


@dataclass(frozen=True)
class Sighting:
    posting: NormalizedPosting
    detail_ok: bool = False
    listed: bool = False
    """A saved job whose detail read failed, described from its listing instead
    (:func:`~rheo_leads.jobfeed.normalize.from_listing`): delivered, but without
    the figures only a detail read supplies."""
    attachments: tuple[Attachment, ...] | None = None
    """The files the posting's detail read listed, with the text of those that
    were read (:mod:`rheo_leads.jobfeed.attachments`). ``None`` when no detail
    read looked at them in this run, which leaves what is stored alone; an empty
    tuple when a read listed none, which replaces it."""


@dataclass(frozen=True)
class DetailResult:
    sightings: tuple[Sighting, ...]
    detail_reads: int
    """``get`` calls made."""
    failures: int
    """Discovery postings downgraded because their read failed or was not made."""
    cut: bool
    reasons: Mapping[str, int] = field(default_factory=dict)
    known: int = 0
    """Postings not read because their description is already stored (#377)."""
    """Why each of the ``failures`` happened, as fixed codes and their counts
    (:func:`read_failure_reason`): the run history keeps these, content-free."""


# Why a discovery posting's detail read gave no description. Only these codes, an
# upstream code, or ``tool_error:<CODE>`` ever reach the run history.
NO_FEED_ID: Final = "no_feed_id"
NOT_READ_DEADLINE: Final = "not_read_deadline"
NOT_READ_CAP: Final = "not_read_cap"
NO_DESCRIPTION: Final = "no_description"


def read_failure_reason(failure: UpstreamFailure) -> str:
    """An upstream failure as a run-history reason: its fixed code, and for a
    tool error the tool's own code when it gave one."""
    if failure.code == "tool_error" and failure.tool_code:
        return f"tool_error:{failure.tool_code}"
    return failure.code


def _limit(params: Mapping[str, object]) -> int:
    limit = params.get("limit", MAX_LIMIT)
    return limit if type(limit) is int else MAX_LIMIT


def _page_jobs(
    document: Mapping[str, object], params: Mapping[str, object]
) -> list[object] | None:
    """The page's rows when it passes every check, else ``None``."""
    if document.get("status") != "ok":
        return None
    if document.get("filters_ignored") or document.get("filters_rejected"):
        return None
    mode = params.get("mode")
    if mode is not None and document.get("mode") != mode:
        return None
    jobs = document.get("jobs")
    if not isinstance(jobs, list) or len(jobs) > _limit(params):
        return None
    return jobs


def _continuation(
    document: Mapping[str, object], preset: Preset
) -> tuple[bool, object]:
    """Whether the page claims more, and the cursor it names for the next one."""
    if preset.action == "search":
        info = document.get("pageInfo")
        info = info if isinstance(info, Mapping) else {}
        return info.get("hasNextPage") is True, info.get("endCursor")
    return document.get("hasMore") is True, document.get("next_cursor")


def collect_presets(
    upstream: Upstream,
    presets: Sequence[Preset],
    org_uid: str,
    job_hosts: Sequence[str],
    *,
    clock: Callable[[], datetime],
    capability_on: Callable[[], bool],
) -> CollectResult:
    """Run each preset's pages in order (module docstring). ``search_ordinal`` on
    every row is its preset's index in ``presets``."""
    rows: list[NormalizedPosting] = []
    failures: list[UpstreamFailure] = []
    raw = pages = pages_ok = page_failures = invalid = 0
    terminal: UpstreamFailure | None = None

    def result(*, cut: bool = False, capability_lost: bool = False) -> CollectResult:
        return CollectResult(
            rows=tuple(rows),
            pages_used=pages,
            search_failures=page_failures + len(failures),
            invalid_rows=invalid,
            cut=cut,
            capability_lost=capability_lost,
            upstream_failures=tuple(failures),
            pages_ok=pages_ok,
        )

    for ordinal, preset in enumerate(presets):
        seen: set[str] = set()
        params: dict[str, object] = dict(preset.params)
        for page in range(preset.pages):
            if raw >= ROW_CAP:
                return result()
            if pages and not capability_on():
                return result(capability_lost=True)
            try:
                document = upstream.find_jobs(preset.action, org_uid, params)
            except RunCut:
                return result(cut=True)
            except UpstreamFailure as failure:
                pages += 1
                if failure.terminal:
                    terminal = failure
                else:
                    failures.append(failure)
                break
            pages += 1
            observed_at = clock()
            jobs = _page_jobs(document, params)
            if jobs is None:
                page_failures += 1
                break
            pages_ok += 1
            # The cap: the page that crosses it is truncated, and no page is
            # requested once it is reached.
            kept = jobs[: ROW_CAP - raw]
            raw += len(kept)
            for job in kept:
                posting = normalize_row(
                    job,
                    job_hosts,
                    observed_at=observed_at,
                    purpose=preset.purpose,
                    search_ordinal=ordinal,
                )
                if posting is None:
                    invalid += 1
                else:
                    rows.append(posting)
            more, cursor = _continuation(document, preset)
            if not more:
                break
            # A page that claims more must name a fresh cursor, even when no
            # further page will be requested.
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                page_failures += 1
                break
            if page + 1 >= preset.pages or raw >= ROW_CAP:
                break
            seen.add(cursor)
            params = {**params, "cursor": cursor}
        if terminal is not None:
            raise terminal
    return result()


@dataclass(frozen=True)
class InvitationResult:
    rows: tuple[NormalizedPosting, ...]
    """The invited jobs, valid rows only, in the listing's order."""
    invalid_rows: int
    failure: UpstreamFailure | None = None
    """The listing's failed call, when it failed; collection goes on without it."""
    cut: bool = False
    more: bool = False
    """The provider said more invitations wait past this page; they are read on a
    later run once earlier ones are answered."""


def invitation_reason(failure: UpstreamFailure) -> str:
    """A failed invitations listing as a run-history reason, content-free."""
    return f"{INVITATIONS_FAILED}:{read_failure_reason(failure)}"


def collect_invitations(
    upstream: Upstream,
    org_uid: str,
    job_hosts: Sequence[str],
    *,
    clock: Callable[[], datetime],
) -> InvitationResult:
    """The account's pending invitations, one page of at most
    :data:`INVITATIONS_LIMIT`, best effort: a failed call or page is returned as a
    failure and the run carries on to the searches. A terminal failure (a refused
    credential) is raised, because every later call would be refused too.

    Each row's job becomes an invited discovery posting
    (:func:`~rheo_leads.jobfeed.normalize.normalize_invitation`), so it is read in
    detail and delivered like a feed row. Its ``search_ordinal`` is -1, ahead of
    every search."""
    try:
        document = upstream.invitations(org_uid, {"limit": INVITATIONS_LIMIT})
    except RunCut:
        return InvitationResult(rows=(), invalid_rows=0, cut=True)
    except UpstreamFailure as failure:
        if failure.terminal:
            raise
        return InvitationResult(rows=(), invalid_rows=0, failure=failure)
    observed_at = clock()
    data = document.get("data")
    listed = data.get("invitations") if isinstance(data, Mapping) else None
    if (
        document.get("status") != "ok"
        or not isinstance(listed, list)
        or len(listed) > INVITATIONS_LIMIT
    ):
        return InvitationResult(
            rows=(), invalid_rows=0, failure=UpstreamFailure("protocol")
        )
    rows: list[NormalizedPosting] = []
    invalid = 0
    for entry in listed:
        posting = normalize_invitation(
            entry, job_hosts, observed_at=observed_at, search_ordinal=-1
        )
        if posting is None:
            invalid += 1
        else:
            rows.append(posting)
    return InvitationResult(
        rows=tuple(rows), invalid_rows=invalid, more=document.get("hasMore") is True
    )


@dataclass(frozen=True)
class SavedResult:
    rows: tuple[NormalizedPosting, ...]
    """The listed jobs, valid rows only, in the listing's order."""
    invalid_rows: int
    pages: int = 0
    """Pages requested (a call was made, whatever its outcome)."""
    failure: UpstreamFailure | None = None
    """The failed call or page, when one failed; the rows before it are kept and
    collection goes on."""
    cut: bool = False
    more: bool = False
    """The provider had more rows past the last page this run may read."""


def saved_reason(failure: UpstreamFailure) -> str:
    """A failed saved-jobs listing as a run-history reason, content-free."""
    return f"{SAVED_FAILED}:{read_failure_reason(failure)}"


def _saved_rows(document: Mapping[str, object]) -> list[object] | None:
    """A saved-jobs page's rows when it passes the checks, else ``None``.

    An empty listing leaves the key out (``{"data": {}, "hasMore": false}``, seen
    live 2026-11-19): with ``data`` present and nothing more to come it is a page
    of no rows, not a failure."""
    if document.get("status") != "ok":
        return None
    data = document.get("data")
    places = [data, document] if isinstance(data, Mapping) else [document]
    for place in places:
        for key in SAVED_LIST_KEYS:
            if key not in place:
                continue
            listed = place.get(key)
            if not isinstance(listed, list):
                return None
            return listed if len(listed) <= SAVED_LIMIT else None
    if isinstance(data, Mapping) and document.get("hasMore") is False:
        return []
    return None


def _saved_more(document: Mapping[str, object], count: int) -> bool:
    """Whether a page claims more: its ``hasMore`` when it gives one, else a full
    page."""
    data = document.get("data")
    for place in (document, data if isinstance(data, Mapping) else {}):
        flag = place.get("hasMore")
        if isinstance(flag, bool):
            return flag
    return count >= SAVED_LIMIT


def collect_saved(
    upstream: Upstream,
    org_uid: str,
    job_hosts: Sequence[str],
    *,
    clock: Callable[[], datetime],
    followed: bool = True,
    pages: int = SAVED_PAGES,
) -> SavedResult:
    """The owner's saved jobs (``followed``) or the jobs saved and then removed
    (not ``followed``), at most ``pages`` pages of :data:`SAVED_LIMIT` paged by
    offset, best effort: a failed call or page ends the listing as a failure, the
    rows already read kept, and the run carries on. A terminal failure (a refused
    credential) is raised, because every later call would be refused too.

    A saved job becomes a discovery posting flagged ``saved``, so one not yet
    tracked is read in detail and delivered whatever its competition; a removed one
    is flagged not saved and only refreshes a tracked posting
    (:func:`~rheo_leads.jobfeed.normalize.normalize_saved`). Their
    ``search_ordinal`` is -1, ahead of every search."""
    rows: list[NormalizedPosting] = []
    invalid = requested = 0
    for page in range(pages):
        params: dict[str, object] = {
            "limit": SAVED_LIMIT,
            "offset": page * SAVED_LIMIT,
            "followed": followed,
        }
        try:
            document = upstream.saved_jobs(org_uid, params)
        except RunCut:
            return SavedResult(tuple(rows), invalid, requested, cut=True)
        except UpstreamFailure as failure:
            if failure.terminal:
                raise
            return SavedResult(tuple(rows), invalid, requested + 1, failure=failure)
        requested += 1
        observed_at = clock()
        listed = _saved_rows(document)
        if listed is None:
            return SavedResult(
                tuple(rows), invalid, requested, failure=UpstreamFailure("protocol")
            )
        for entry in listed:
            posting = normalize_saved(
                entry,
                job_hosts,
                observed_at=observed_at,
                search_ordinal=-1,
                saved=followed,
            )
            if posting is None:
                invalid += 1
            else:
                rows.append(posting)
        if not listed or not _saved_more(document, len(listed)):
            return SavedResult(tuple(rows), invalid, requested)
    return SavedResult(tuple(rows), invalid, requested, more=True)


def _saved(group: Sequence[NormalizedPosting]) -> bool | None:
    """True if any row lists the job as saved, false if one lists it as removed,
    else unknown."""
    flags = [row.saved for row in group]
    if any(flag is True for flag in flags):
        return True
    return False if any(flag is False for flag in flags) else None


def _preference(posting: NormalizedPosting) -> tuple[datetime, int, int]:
    exactness = {True: 2, False: 1, None: 0}[posting.proposal_count_exact]
    return (posting.observed_at, exactness, -posting.search_ordinal)


def _applied(group: Sequence[NormalizedPosting]) -> bool | None:
    """True if any row says so, false if one says not, else unknown."""
    flags = [row.applied for row in group]
    if any(flags):
        return True
    return False if any(flag is False for flag in flags) else None


def merge_sightings(rows: Sequence[NormalizedPosting]) -> list[Sighting]:
    """One sighting per posting id, in first-seen order.

    The newest row (ties: an exact count over a band, then the earlier search, then
    the earlier row) supplies the competition fields, the observation time and every
    other feed field; ``applied`` and ``invited`` hold if any row says so (``applied``
    stays unknown when only invitations or saved jobs were seen), ``saved`` holds if
    any row lists the job as saved and is false if one lists it as removed; the
    purpose is discovery if any row came from a discovery search, an invitation or
    the saved-jobs listing of a job not yet tracked.
    """
    groups: dict[str, list[NormalizedPosting]] = {}
    for row in rows:
        groups.setdefault(row.posting_id, []).append(row)
    merged: list[Sighting] = []
    for group in groups.values():
        preferred = group[0]
        for row in group[1:]:
            if _preference(row) > _preference(preferred):
                preferred = row
        merged.append(
            Sighting(
                replace(
                    preferred,
                    applied=_applied(group),
                    invited=any(row.invited for row in group),
                    saved=_saved(group),
                    saved_discovery=any(row.saved_discovery for row in group),
                    listed_description=next(
                        (
                            row.listed_description
                            for row in group
                            if row.listed_description
                        ),
                        None,
                    ),
                    feed_id=preferred.feed_id
                    or next((row.feed_id for row in group if row.feed_id), None),
                    purpose=(
                        "discover"
                        if any(row.purpose == "discover" for row in group)
                        else "refresh_only"
                    ),
                )
            )
        )
    return merged


def _eligible(posting: NormalizedPosting) -> bool:
    """Whether a posting gets a detail read. An invited job always does: the
    client asked, so the discovery filters (applied, the proposal cap) do not
    apply. A saved job not delivered before does too: the owner saved it. One
    already delivered follows the ordinary rules, so it is read once."""
    return (
        posting.invited
        or posting.saved_discovery
        or (
            posting.purpose == "discover"
            and not posting.applied
            and posting.count_band_label != OVER_CAP_BAND
            and (
                posting.proposal_count is None
                or posting.proposal_count <= DISCOVERY_CAP
            )
        )
    )


def _described(
    posting: NormalizedPosting, detail: dict[str, object], job_hosts: Sequence[str]
) -> NormalizedPosting | None:
    """``posting`` with the detail applied, or ``None`` when it carries no full
    description (``apply_detail`` then returns the posting itself)."""
    applied = apply_detail(posting, detail, job_hosts)
    return None if applied is posting or applied.description is None else applied


def _downgraded(posting: NormalizedPosting) -> Sighting:
    # No description: the saved one is preserved downstream, and a feed snippet is
    # never one.
    return Sighting(replace(posting, purpose="refresh_only", description=None))


def _unread_known(sighting: Sighting) -> Sighting:
    """A posting not read again because its description is stored, without the
    client figures a detail read supplies (spend, rating, reviews, hire rate).
    The feed row's own versions of those differ from the detail's, so carrying
    them would make every known posting look changed and overwrite the stored
    detail figures each run; left out, the stored ones stand."""
    return Sighting(
        replace(
            sighting.posting,
            client_spend=None,
            client_rating=None,
            client_reviews=None,
            client_hire_rate=None,
        )
    )


def read_details(
    upstream: Upstream,
    sightings: Sequence[Sighting],
    org_uid: str,
    job_hosts: Sequence[str],
    *,
    deadline: float,
    max_reads: int = MAX_DETAIL_READS,
    known: frozenset[str] = frozenset(),
    attachments: Callable[[Mapping[str, object]], tuple[Attachment, ...]] | None = None,
) -> DetailResult:
    """One ``find_jobs get`` per unique eligible posting, at most ``max_reads``,
    none starting with the ``deadline`` too close. A ``get`` sends the feed row's
    own id; a posting whose row carried none gets no read. A discovery posting
    whose read failed or was not made is downgraded to refresh-only with no
    description and counts one failure; other sightings pass through unchanged.

    A posting in ``known`` already has its description stored, so it is not read
    again (#377): the job service allows each account only so many detail reads a
    day (about 400 since Nov 6 2026, reset at 00:00 UTC), and re-reading every
    posting every run spent them by mid-morning. It passes through as a refresh,
    its stored description kept, and the allowance goes on postings not seen
    before.

    ``attachments`` reads the files a successful detail read listed, once per
    posting, straight after that read (their download addresses expire within
    minutes). It makes no detail read, and whatever it returns rides on the
    posting's sighting; without it no attachment is looked at."""
    # Each posting id's one read: its detail document when it succeeded, else None.
    details: dict[str, dict[str, object] | None] = {}
    files: dict[str, tuple[Attachment, ...]] = {}
    updated: list[Sighting] = []
    reads = failures = 0
    reasons: Counter[str] = Counter()
    cut = False
    skipped_known = 0
    terminal: UpstreamFailure | None = None
    # Postings whose read was never made: no feed id, the cap or the deadline.
    unread: set[str] = set()
    for sighting in sightings:
        posting = sighting.posting
        key = posting.posting_id
        if key in known:
            # Known postings carry no feed client figures, read or not: the stored
            # detail figures stand even while a posting is over the cap, applied
            # to, or seen only by the refresh search, since nothing re-reads it.
            skipped_known += _eligible(posting)
            updated.append(_unread_known(sighting))
            continue
        if not _eligible(posting):
            updated.append(sighting)
            continue
        if key not in details:
            detail: dict[str, object] | None = None
            reason: str | None = None
            feed_id = posting.feed_id
            if feed_id is None:
                reason = NO_FEED_ID
            elif cut:
                reason = NOT_READ_DEADLINE
            elif reads >= max_reads:
                reason = NOT_READ_CAP
            else:
                try:
                    detail = upstream.find_jobs(
                        "get", org_uid, {"id": feed_id}, deadline=deadline
                    )
                except RunCut:
                    cut = True
                    reason = NOT_READ_DEADLINE
                except UpstreamFailure as failure:
                    reads += 1
                    reason = read_failure_reason(failure)
                    if failure.terminal:
                        terminal = failure
                else:
                    reads += 1
            if terminal is not None:
                raise terminal
            if detail is not None and _described(posting, detail, job_hosts) is None:
                detail = None
                reason = NO_DESCRIPTION
            details[key] = detail
            if detail is None:
                failures += 1
                reasons[reason or NO_DESCRIPTION] += 1
                if reason in (NO_FEED_ID, NOT_READ_DEADLINE, NOT_READ_CAP):
                    unread.add(key)
            elif attachments is not None:
                files[key] = attachments(detail)
        found = details[key]
        described = None if found is None else _described(posting, found, job_hosts)
        if described is not None:
            updated.append(
                Sighting(described, detail_ok=True, attachments=files.get(key))
            )
            continue
        # A saved job whose read was made and failed (refused, or no description)
        # falls back to its listing's description, so it is delivered once and not
        # read again every run. One left unread by the cap or the deadline waits for
        # the next run's read.
        listed = None if key in unread else from_listing(posting)
        updated.append(
            _downgraded(posting) if listed is None else Sighting(listed, listed=True)
        )
    return DetailResult(
        sightings=tuple(updated),
        detail_reads=reads,
        failures=failures,
        cut=cut,
        reasons=dict(reasons),
        known=skipped_known,
    )
