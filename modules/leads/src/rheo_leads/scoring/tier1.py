"""Tier 1: the deterministic client filters, before any model is asked.

The Upwork path of the job-triage filters this module ports: an established client
must have enough spend, a good rating and a working hire rate; a new client (no spend
and no reviews, both known) passes those three. Competition above the proposal cap
holds a job back either way.

**Payment is a condition, never a hold** (#660). Clients often verify their payment
method only once they hire, so an unverified or unknown payment method goes on to the
model and lands on the assessment as a line the owner confirms before applying.

**An unknown value never fails a clause.** A posting carries what its source showed,
and a missing spend, rating or hire rate is unavailable data, not a bad client. A
platform other than Upwork carries none of these fields, so it passes untouched.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final

from rheo_leads.job_attachments import Attachment
from rheo_leads.participant_text import unwrapped
from rheo_leads.scoring.profile import Tier1Policy

EXTENSION: Final = "ext.jobsearch."
UPWORK: Final = "upwork"


def _decimal(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _integer(value: str | None) -> int | None:
    number = _decimal(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _rating(value: str | None) -> Decimal | None:
    """A client rating; 0 is the feed's placeholder for no rating yet, so unknown."""
    rating = _decimal(value)
    return None if rating == 0 else rating


def _flag(value: str | None) -> bool | None:
    return {"true": True, "false": False}.get(value or "")


@dataclass(frozen=True)
class JobFacts:
    """What the filters and the scorer read about one job; ``None`` is unknown."""

    title: str
    description: str | None = None
    platform: str | None = None
    job_type: str | None = None
    budget_min: Decimal | None = None
    budget_max: Decimal | None = None
    proposal_count: int | None = None
    proposal_count_exact: bool | None = None
    payment_verified: bool | None = None
    client_spend: Decimal | None = None
    client_rating: Decimal | None = None
    client_reviews: int | None = None
    client_hire_rate: Decimal | None = None
    invited: bool = False
    """The client invited the owner to this job."""
    saved: bool = False
    """The owner saved (bookmarked) this job on the job platform."""
    attachments: tuple[Attachment, ...] = ()
    """The files the client attached to the posting, with the text of those that
    were read. Client-written, so untrusted like the description."""

    @classmethod
    def from_fields(
        cls,
        title: str,
        fields: Mapping[str, str],
        attachments: Sequence[Attachment] = (),
    ) -> "JobFacts":
        """From an opportunity's resolved field values, keyed by target, and its
        posting's attachments."""

        def ext(name: str) -> str | None:
            return fields.get(EXTENSION + name)

        # Without the feed's wrapper tag (#392), which rows stored before it was
        # dropped at collection still carry. The fingerprint reads the stored text,
        # so this never makes a scored job look changed.
        stored = fields.get("message")
        description = None if stored is None else unwrapped(stored)
        job_type = ext("job_type")
        reviews = _integer(ext("client_reviews"))
        hire_rate = _decimal(ext("client_hire_rate"))
        if hire_rate == 0 and reviews == 0:
            # An empty client record reports 0% for a client with no history,
            # which is no hire rate at all, not a client who never hires.
            hire_rate = None
        return cls(
            title=title,
            description=description if description and description.strip() else None,
            platform=ext("platform"),
            job_type=job_type if job_type in ("fixed", "hourly") else None,
            budget_min=_decimal(ext("budget_min")),
            budget_max=_decimal(ext("budget_max")),
            proposal_count=_integer(ext("proposal_count")),
            proposal_count_exact=_flag(ext("proposal_count_exact")),
            payment_verified=_flag(ext("client_payment_verified")),
            client_spend=_decimal(ext("client_spend")),
            client_rating=_rating(ext("client_rating")),
            client_reviews=reviews,
            client_hire_rate=hire_rate,
            invited=_flag(ext("invited")) is True,
            saved=_flag(ext("saved")) is True,
            attachments=tuple(attachments),
        )

    @property
    def on_default_platform(self) -> bool:
        return self.platform in (None, UPWORK)


# The clause codes a hold carries, one per failed sentence, for the review queue.
LOW_SPEND: Final = "low_spend"
LOW_RATING: Final = "low_rating"
LOW_HIRE_RATE: Final = "low_hire_rate"
HIGH_PROPOSALS: Final = "high_proposals"
UNKNOWN_PAYMENT: Final = "Payment verification is unknown; confirm it before applying."
UNVERIFIED_PAYMENT: Final = (
    "The client's payment method is not verified; confirm it before applying."
)


def payment_condition(job: JobFacts) -> tuple[str, ...]:
    """The payment line an assessment carries: one when the client's payment method
    is unverified or unknown, none when it is verified or off Upwork."""
    if not job.on_default_platform or job.payment_verified is True:
        return ()
    return (UNKNOWN_PAYMENT,) if job.payment_verified is None else (UNVERIFIED_PAYMENT,)


@dataclass(frozen=True)
class Tier1Result:
    """``failed`` clauses hold the job back; ``soft`` ones go on to the model.
    ``codes`` names each failed clause, in the same order."""

    failed: tuple[str, ...] = ()
    soft: tuple[str, ...] = ()
    new_client: bool = False
    codes: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.failed


def _money(value: Decimal) -> str:
    return f"${value:,.0f}" if value == value.to_integral_value() else f"${value:,.2f}"


def _percent(value: Decimal) -> str:
    return f"{value * 100:.0f}%"


def run_tier1(job: JobFacts, policy: Tier1Policy) -> Tier1Result:
    """The filters for one job, each failing clause as a sentence the owner reads.

    An invited job is never held: the client asked, so it goes to the model like a
    job that passed, and every clause it fails is kept as a soft condition the owner
    checks on its assessment (as for a promoted job), the payment line included. A
    job the owner saved is treated the same way: the owner picked it."""
    result = _filters(job, policy)
    if (job.invited or job.saved) and result.failed:
        # A held result carries no payment line; this one keeps it after every
        # failed clause.
        return Tier1Result(
            soft=result.failed + payment_condition(job), new_client=result.new_client
        )
    return result


def _crowded(policy: Tier1Policy) -> str:
    return f"More than {policy.max_proposals} proposals already."


def _filters(job: JobFacts, policy: Tier1Policy) -> Tier1Result:
    if not job.on_default_platform:
        return Tier1Result()
    over_cap = (
        job.proposal_count is not None and job.proposal_count > policy.max_proposals
    )
    crowded = _crowded(policy)
    new_client = job.client_spend == 0 and job.client_reviews == 0
    if new_client:
        if over_cap:
            return Tier1Result(
                failed=(crowded,), new_client=True, codes=(HIGH_PROPOSALS,)
            )
        return Tier1Result(soft=payment_condition(job), new_client=True)

    failed: list[str] = []
    codes: list[str] = []
    if job.client_spend is not None and job.client_spend < policy.min_client_spend:
        codes.append(LOW_SPEND)
        failed.append(
            f"The client has spent {_money(job.client_spend)}, below the "
            f"{_money(policy.min_client_spend)} minimum."
        )
    if job.client_rating is not None and job.client_rating < policy.min_client_rating:
        codes.append(LOW_RATING)
        failed.append(
            f"The client's rating is {job.client_rating}, below "
            f"{policy.min_client_rating}."
        )
    if job.client_hire_rate is not None and job.client_hire_rate < policy.min_hire_rate:
        codes.append(LOW_HIRE_RATE)
        failed.append(
            f"The client hires on {_percent(job.client_hire_rate)} of their jobs, "
            f"below {_percent(policy.min_hire_rate)}."
        )
    if over_cap:
        failed.append(crowded)
        codes.append(HIGH_PROPOSALS)
    return Tier1Result(
        failed=tuple(failed),
        soft=() if failed else payment_condition(job),
        codes=tuple(codes),
    )
