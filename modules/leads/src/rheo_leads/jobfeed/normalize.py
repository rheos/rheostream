"""Turn job feed rows into the flat values the job feed mapping accepts.

Pure functions only. ``normalize_row`` validates one feed row and returns ``None``
when it fails, so a caller counts it and moves on; one bad row never aborts a batch.
Every value is normalized here to exactly what the Job search preset's field kinds
accept (decimals as canonical strings, integers, ``"true"``/``"false"``, ISO dates),
so the installed mapping copies them through untransformed.

Unknown stays unknown: a value the row does not carry is ``None`` and is left out of
the body, never written as zero or guessed. A feed row never supplies a description:
only a successful detail read does (``apply_detail``).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Final, Literal
from urllib.parse import urlsplit

from rheo_leads.jobfeed.presets import Purpose
from rheo_leads.jobfeed.stated_price import StatedPrice, stated_price
from rheo_leads.participant_text import unwrapped

JobType = Literal["fixed", "hourly"]

# Proposal-count bands to the stored upper bound. "50+" has no upper bound, so it is
# stored as 51: over the discovery cap and flagged not exact.
BANDS: Mapping[str, int] = MappingProxyType(
    {
        "Fewer than 5": 4,
        "5 to 10": 10,
        "10 to 15": 15,
        "15 to 20": 20,
        "20 to 50": 50,
        "50+": 51,
    }
)

# A posting id is "~02" and ASCII digits, nothing else. It is the first segment of a
# delivery's event id, whose separator is ".", so it must never contain a dot.
POSTING_ID_PATTERN = re.compile(r"~02[0-9]+")
EVENT_ID_SEPARATOR = "."
# The token is taken loosely here and checked against POSTING_ID_PATTERN afterwards.
_JOB_PATH = re.compile(r"/jobs/(?:[^/]+_)?(?P<token>~02[^/_]*)/?")
_FEED_ID = re.compile(r"[0-9A-Za-z_~-]{1,64}")
_AMOUNT = re.compile(r"\$([0-9,]+(?:\.[0-9]+)?)")
_PAYMENT = {"VERIFIED": True, "NOT_VERIFIED": False}

# The keys ``to_body`` can emit. The installed mapping reads exactly these (``platform``
# is a mapping constant); ``observed_at`` feeds the identity row.
BODY_KEYS: tuple[str, ...] = (
    "title",
    "description",
    "posting_url",
    "posting_id",
    "job_type",
    "budget_min",
    "budget_max",
    "proposal_count",
    "proposal_count_exact",
    "proposal_observed_at",
    "posted_on",
    "client_payment_verified",
    "client_spend",
    "client_rating",
    "client_reviews",
    "client_hire_rate",
    "applied",
    "invited",
    "saved",
    "stated_price_min",
    "stated_price_max",
    "stated_price_unit",
    "observed_at",
)
# The fields whose change makes a sighting worth delivering. Both observation times
# are stamped at response time, so neither is ever a change. The stated price is
# read from the description, which is compared already, so it is not listed: a
# job stored before it existed is not delivered again only to gain one.
COMPARABLE_FIELDS: tuple[str, ...] = (
    "title",
    "description",
    "posting_url",
    "job_type",
    "budget_min",
    "budget_max",
    "proposal_count",
    "proposal_count_exact",
    "posted_on",
    "client_payment_verified",
    "client_spend",
    "client_rating",
    "client_reviews",
    "client_hire_rate",
    "applied",
    "invited",
    "saved",
)


def parse_number(value: object) -> Decimal | None:
    """A number from ``$``/comma-formatted text or a plain number; ``None`` for
    ``None``, booleans, unparseable or non-finite input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _flag(value: bool) -> str:
    # The boolean field kind accepts only these two strings. A Python bool would be
    # rendered "True" by the mapping and silently dropped as invalid evidence.
    return "true" if value else "false"


def _count(value: object) -> int | None:
    """A non-negative whole number, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    number = parse_number(value)
    if number is None or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


def _posted_on(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC)
    return parsed.date()


def _budget(value: object) -> tuple[Decimal | None, Decimal | None]:
    """``$`` amounts: one is both ends, two or more are first and last. "Up to"
    leaves no minimum and a "+" leaves no maximum."""
    if not isinstance(value, str):
        return None, None
    amounts = _AMOUNT.findall(value)
    low = parse_number(amounts[0]) if amounts else None
    high = parse_number(amounts[-1]) if len(amounts) > 1 else low
    if "+" in value:
        high = None
    if value.strip().lower().startswith("up to"):
        low = None
    return low, high


def _job_type(value: object) -> JobType | None:
    # The preset enum is fixed|hourly; anything else is left out, never "unknown".
    if value == "fixed":
        return "fixed"
    if value == "hourly":
        return "hourly"
    return None


def posting_id_valid(value: str) -> bool:
    """True only for "~02" and digits; such an id can never hold the separator."""
    return (
        POSTING_ID_PATTERN.fullmatch(value) is not None
        and EVENT_ID_SEPARATOR not in value
    )


@dataclass(frozen=True)
class NormalizedPosting:
    posting_id: str
    title: str
    posting_url: str
    description: str | None
    job_type: JobType | None
    budget_min: Decimal | None
    budget_max: Decimal | None
    proposal_count: int | None
    # True for an exact count, False for a band's upper bound, None with no count.
    proposal_count_exact: bool | None
    proposal_observed_at: datetime | None
    posted_on: date | None
    client_payment_verified: bool | None
    client_spend: Decimal | None
    client_rating: Decimal | None
    client_reviews: int | None
    client_hire_rate: Decimal | None
    # Whether the owner applied; ``None`` when the sighting does not say (an
    # invitation row), which is left out of the body rather than sent as false.
    applied: bool | None
    observed_at: datetime
    purpose: Purpose
    # Index of the originating default search, for tie-breaks between sightings.
    search_ordinal: int
    # The raw band text when the row carried a known band, so "50+" is recognisable.
    count_band_label: str | None
    # The feed row's own ``id``, which a detail read sends. Never delivered, never
    # compared: ``to_body`` lists its keys explicitly and leaves it out.
    feed_id: str | None = None
    # The client invited the account to this job. Delivered only when true: a
    # sighting that is not an invitation says nothing either way.
    invited: bool = False
    # The owner saved (bookmarked) this job: true from the saved-jobs listing,
    # false from its list of jobs saved and then removed, ``None`` from every other
    # sighting, which says nothing either way and is left out of the body.
    saved: bool | None = None
    # A saved job the collector has not delivered before: read and delivered
    # whatever its competition. Never delivered, never compared. A saved job
    # already delivered, or one that only appears in a search, is not one.
    saved_discovery: bool = False
    # The full description the saved-jobs listing carried (unwrapped, #392). Never
    # delivered, never compared: a saved job not delivered before falls back to it
    # only when its detail read was made and failed (:func:`from_listing`), so a
    # saved job that can't be read is still delivered once and never read again.
    listed_description: str | None = None
    # A price the description states, read only while the feed gives no budget
    # (#503). Kept apart from ``budget_*``, which only the feed fills, so an hourly
    # rate, a project total and a per-item price stay distinguishable.
    stated: StatedPrice | None = None

    def to_body(self) -> dict[str, str | int | None]:
        """The flat delivery body: unknown values are left out, never zero. The
        stated price is the one exception: once the description has been read,
        each of its keys is sent, as an explicit null when there is none, so a
        price the text no longer states is cleared, not kept."""
        values: dict[str, str | int | None] = {
            "title": self.title,
            "description": self.description,
            "posting_url": self.posting_url,
            "posting_id": self.posting_id,
            "job_type": self.job_type,
            "budget_min": _optional_decimal(self.budget_min),
            "budget_max": _optional_decimal(self.budget_max),
            "proposal_count": self.proposal_count,
            "proposal_count_exact": _optional_flag(self.proposal_count_exact),
            "proposal_observed_at": _optional_time(self.proposal_observed_at),
            "posted_on": None if self.posted_on is None else self.posted_on.isoformat(),
            "client_payment_verified": _optional_flag(self.client_payment_verified),
            "client_spend": _optional_decimal(self.client_spend),
            "client_rating": _optional_decimal(self.client_rating),
            "client_reviews": self.client_reviews,
            "client_hire_rate": _optional_decimal(self.client_hire_rate),
            "applied": _optional_flag(self.applied),
            "invited": _flag(True) if self.invited else None,
            "saved": _optional_flag(self.saved),
            **stated_body(self.stated),
            "observed_at": self.observed_at.isoformat(),
        }
        return without_unknowns(values, read=self.description is not None)

    def comparable_fields(self) -> dict[str, str]:
        """Canonical text per comparable field that carries a value."""
        body = self.to_body()
        return {
            key: str(body[key])
            for key in COMPARABLE_FIELDS
            if body.get(key) is not None
        }


STATED_KEYS: tuple[str, ...] = (
    "stated_price_min",
    "stated_price_max",
    "stated_price_unit",
)


def without_unknowns(
    values: Mapping[str, str | int | None], *, read: bool
) -> dict[str, str | int | None]:
    """``values`` without its unknowns. When the description was ``read``, the
    stated-price keys stay even as nulls: there the absence of a price is known."""
    return {
        key: value
        for key, value in values.items()
        if value is not None or (read and key in STATED_KEYS)
    }


def stated_body(stated: StatedPrice | None) -> dict[str, str | None]:
    """The stated price's three body values; all ``None`` when there is none."""
    if stated is None:
        return {
            "stated_price_min": None,
            "stated_price_max": None,
            "stated_price_unit": None,
        }
    return {
        "stated_price_min": _decimal_text(stated.low),
        "stated_price_max": _optional_decimal(stated.high),
        "stated_price_unit": stated.unit,
    }


def text_price(
    description: str | None, budget_min: Decimal | None, budget_max: Decimal | None
) -> StatedPrice | None:
    """The price ``description`` states, read only when there is no budget."""
    if budget_min is not None or budget_max is not None:
        return None
    return stated_price(description)


def _optional_decimal(value: Decimal | None) -> str | None:
    return None if value is None else _decimal_text(value)


def _optional_flag(value: bool | None) -> str | None:
    return None if value is None else _flag(value)


def _optional_time(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _feed_id(value: object) -> str | None:
    """The row's own id when it is a short plain token, else unknown. It goes back
    upstream as an argument, so anything else is not sent."""
    if type(value) is not str or _FEED_ID.fullmatch(value) is None:
        return None
    return value


def _canonical_url(url: object, job_hosts: Sequence[str]) -> tuple[str, str] | None:
    """The canonical posting URL on the first configured host, and its posting id."""
    if not isinstance(url, str) or not job_hosts:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in job_hosts:
        return None
    match = _JOB_PATH.fullmatch(parts.path)
    if match is None or not posting_id_valid(match.group("token")):
        return None
    return f"https://{job_hosts[0]}{parts.path.rstrip('/')}", match.group("token")


def normalize_row(
    row: object,
    job_hosts: Sequence[str],
    *,
    observed_at: datetime,
    purpose: Purpose,
    search_ordinal: int,
) -> NormalizedPosting | None:
    """Validate and normalize one feed row, or ``None`` when it fails validation."""
    if isinstance(job_hosts, str):
        raise TypeError("job_hosts must be a sequence of host names")
    if observed_at.tzinfo is None:
        raise ValueError("observed_at must carry a time zone")
    if not isinstance(row, Mapping):
        return None
    located = _canonical_url(row.get("url"), job_hosts)
    title = row.get("title")
    if located is None or not isinstance(title, str) or not title.strip():
        return None
    count = row.get("proposal_count")
    if count is not None and (
        isinstance(count, bool) or not isinstance(count, int) or count < 0
    ):
        return None
    tier = row.get("proposals_tier")
    band = tier if isinstance(tier, str) and tier in BANDS else None
    exact: bool | None = None
    if count is not None:
        exact = True
    elif band is not None:
        count, exact = BANDS[band], False
    low, high = _budget(row.get("budget"))
    published = row.get("published_date")
    client = row.get("client")
    client = client if isinstance(client, Mapping) else {}
    verification = client.get("verification_status")
    url, posting_id = located
    return NormalizedPosting(
        posting_id=posting_id,
        title=title,
        posting_url=url,
        description=None,
        job_type=_job_type(row.get("job_type")),
        budget_min=low,
        budget_max=high,
        proposal_count=count,
        proposal_count_exact=exact,
        proposal_observed_at=observed_at if count is not None else None,
        posted_on=_posted_on(published if published else row.get("created_date")),
        client_payment_verified=(
            _PAYMENT.get(verification) if isinstance(verification, str) else None
        ),
        client_spend=parse_number(client.get("total_spent")),
        client_rating=parse_number(client.get("rating")),
        # Missing reviews stay unknown: they never imply a new client.
        client_reviews=_count(client.get("total_reviews")),
        # The hire rate comes only from a detail read's client record.
        client_hire_rate=None,
        applied=row.get("applied") is True,
        observed_at=observed_at,
        purpose=purpose,
        search_ordinal=search_ordinal,
        count_band_label=band,
        feed_id=_feed_id(row.get("id")),
    )


def normalize_invitation(
    row: object,
    job_hosts: Sequence[str],
    *,
    observed_at: datetime,
    search_ordinal: int,
) -> NormalizedPosting | None:
    """One invitation row's job as an invited discovery posting, or ``None`` when
    it fails validation.

    The row names its job by ``jobPosting``: the posting URL (whose path carries the
    posting id; the query is dropped), the title, and the numeric id a detail read
    sends. Nothing else of the row is kept: the client's names and the invitation
    letter are never read. An invitation carries no budget, count or client facts;
    the detail read supplies what it can, and the rest stays unknown.
    """
    if isinstance(job_hosts, str):
        raise TypeError("job_hosts must be a sequence of host names")
    if observed_at.tzinfo is None:
        raise ValueError("observed_at must carry a time zone")
    job = _mapping(_mapping(row).get("jobPosting"))
    located = _canonical_url(job.get("url"), job_hosts)
    title = _mapping(job.get("content")).get("title")
    if located is None or not isinstance(title, str) or not title.strip():
        return None
    url, posting_id = located
    return NormalizedPosting(
        posting_id=posting_id,
        title=title,
        posting_url=url,
        description=None,
        job_type=None,
        budget_min=None,
        budget_max=None,
        proposal_count=None,
        proposal_count_exact=None,
        proposal_observed_at=None,
        posted_on=None,
        client_payment_verified=None,
        client_spend=None,
        client_rating=None,
        client_reviews=None,
        client_hire_rate=None,
        applied=None,
        observed_at=observed_at,
        purpose="discover",
        search_ordinal=search_ordinal,
        count_band_label=None,
        feed_id=_feed_id(job.get("id")),
        invited=True,
    )


def normalize_saved(
    row: object,
    job_hosts: Sequence[str],
    *,
    observed_at: datetime,
    search_ordinal: int,
    saved: bool,
) -> NormalizedPosting | None:
    """One saved-jobs row as a posting flagged ``saved``, or ``None`` when it fails
    validation.

    A row is read like a search row (its URL, title, id and whatever competition,
    budget and client facts it carries), or, when it nests its job under
    ``jobPosting`` or ``job``, like an invitation's job. ``applied`` stays unknown
    unless the row says so, so a listing never clears it. A currently saved job is
    a discovery posting; one saved and then removed (``saved`` false) only
    refreshes a posting already tracked.
    """
    if isinstance(job_hosts, str):
        raise TypeError("job_hosts must be a sequence of host names")
    if observed_at.tzinfo is None:
        raise ValueError("observed_at must carry a time zone")
    entry = _mapping(row)
    nested = _mapping(entry.get("jobPosting") or entry.get("job"))
    source = nested if nested else entry
    title = source.get("title")
    if not isinstance(title, str):
        title = _mapping(source.get("content")).get("title")
    flat = {**source, "title": title}
    posting = normalize_row(
        flat,
        job_hosts,
        observed_at=observed_at,
        purpose="discover" if saved else "refresh_only",
        search_ordinal=search_ordinal,
    )
    if posting is None:
        return None
    applied = source.get("applied")
    listed = _mapping(source.get("content")).get("description")
    listed = unwrapped(listed) if saved and isinstance(listed, str) else ""
    return replace(
        posting,
        applied=applied if isinstance(applied, bool) else None,
        saved=saved,
        saved_discovery=saved,
        listed_description=listed or None,
    )


def from_listing(posting: NormalizedPosting) -> NormalizedPosting | None:
    """A saved job described from its listing's own description, or ``None`` when
    it is not a saved discovery or the listing carried none."""
    listed = posting.listed_description
    if not posting.saved_discovery or not listed:
        return None
    return replace(
        posting,
        description=listed,
        stated=text_price(listed, posting.budget_min, posting.budget_max),
    )


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _kept[T](fresh: T | None, current: T | None) -> T | None:
    return current if fresh is None else fresh


def apply_detail(
    posting: NormalizedPosting, detail_row: object, job_hosts: Sequence[str]
) -> NormalizedPosting:
    """A copy carrying the full description and the live client record from a
    successful detail read; any other detail returns ``posting`` unchanged.

    A detail value overrides the feed's, and a value the detail lacks keeps what the
    posting already holds, so re-applying the first read to a duplicate sighting (or
    a later, thinner read) never restores a stale feed metric. A detail carries no
    proposal count, so the count is never touched. The detail is matched to the
    posting by id at the call site; ``job_hosts`` is accepted for call symmetry with
    ``normalize_row`` and is not consulted.
    """
    if not isinstance(detail_row, Mapping) or detail_row.get("status") != "ok":
        return posting
    content = _mapping(
        _mapping(_mapping(detail_row.get("data")).get("marketplaceJobPosting")).get(
            "content"
        )
    )
    description = content.get("description")
    if not isinstance(description, str) or not unwrapped(description):
        return posting
    # Stored without the provider's wrapper tag (#392).
    description = unwrapped(description)
    record = _mapping(detail_row.get("client_record"))
    hire_percent = parse_number(record.get("hire_rate_percent"))
    return replace(
        posting,
        description=description,
        stated=text_price(description, posting.budget_min, posting.budget_max),
        client_spend=_kept(
            parse_number(record.get("spend_total")), posting.client_spend
        ),
        client_reviews=_kept(
            _count(record.get("feedback_count")), posting.client_reviews
        ),
        client_rating=_kept(
            parse_number(record.get("feedback_score")), posting.client_rating
        ),
        client_hire_rate=_kept(
            None if hire_percent is None else hire_percent / 100,
            posting.client_hire_rate,
        ),
    )


CLOSED_STATUS: Final = "CLOSED"
"""The provider's ``workFlowState.status`` for a closed posting (seen Nov 28 2026)."""
PostingState = Literal["open", "closed"]


def posting_state(detail: object) -> PostingState | None:
    """The posting's state in a successful detail read, else ``None``."""
    if not isinstance(detail, Mapping) or detail.get("status") != "ok":
        return None
    data = detail.get("data")
    posting = data.get("marketplaceJobPosting") if isinstance(data, Mapping) else None
    flow = posting.get("workFlowState") if isinstance(posting, Mapping) else None
    status = flow.get("status") if isinstance(flow, Mapping) else None
    if not isinstance(status, str) or not status:
        return None
    return "closed" if status == CLOSED_STATUS else "open"
