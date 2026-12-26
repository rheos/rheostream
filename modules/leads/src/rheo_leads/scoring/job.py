"""The scoring sweep, ``leads.jobsearch_score``: every open Job search opportunity gets
a tier-1 disposition and, when it passes, a tier-2 score.

**What triggers a sweep.** The schedule (every 30 minutes while job search is on,
turned on by setting the profile), the profile operation itself, and every processed
delivery into a Job search pipeline (:func:`queue_sweep`, deduplicated to one job per
minute). A sweep with nothing to do reads two small tables and ends.

**What it does.** First a refresh: each open Job search opportunity's scoring inputs
are digested (:func:`input_digest`), and an opportunity seen for the first time, or
whose description, competition band or client metrics moved, becomes ``pending``
with a fresh attempt count. Then the age cutoff (:func:`age_out`): a pending job
imported more than ``leads.scoring.max_age_hours`` ago is set aside as ``failed``
with the word :data:`TOO_OLD`, with no model call and no attempt counted, so a sweep
that resumes after a long pause scores the recent jobs and not the whole backlog. A
job the owner promoted or the client invited the owner to is never too old, and a
job that already had a score keeps it. Then up to ``leads.scoring.max_per_run``
pending jobs, newest first, one at a time: claim it (count the attempt, hold it for
the claim window) in a short unit that commits at once; decide tier 1; ask the model
when tier 1 lets it through and the description is there; record the result as a
qualification in another short unit. No unit is open while the model runs, and the
cancellation token's heartbeat keeps the lease.

**Failures are explicit.** A failure that is the account's or the deployment's (a
usage limit, a missing or refused login, no executable or adapter, a crashed or
timed-out run) gives the attempt back and makes every waiting job wait
:data:`USAGE_DEFER`; the sweep stops there. Only a failure that says something about
the job or the answer (:data:`JOB_FAILURES`) counts: it waits the job substrate's
backoff, and the fifth attempt records a ``needs_information`` assessment that says
scoring failed. Setting the profile again puts failed and unscored jobs back in line
(:func:`repend_unscored`), except the ones set aside as too old. A job never simply
disappears from the queue.

**Promoted jobs.** A job the owner promoted from the review queue
(``job_promotion``) is not held by tier 1: it goes to the model like a job that
passed, and the clauses that would have held it are kept on its assessment as
conditions to check. The promotion is its own row, so it outlives every rescore.
A job the client invited the owner to (``ext.jobsearch.invited``) or the owner
saved (``ext.jobsearch.saved``) is treated the same way, by tier 1 itself.

**Content-free.** Log lines carry counts and fixed failure words, and a database
error leaves as a fixed word. The profile text reaches the model's stdin, and a
score's reasons quote what they cite from it (project names and recorded experience
boundaries) on the qualification record, which workspace members can read. No log
line, exception or audit row carries it.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from rheo_contracts import ContextPurpose, Role, WorkspaceContext
from rheo_contracts.judgment import JudgmentFailed
from rheo_core.boundary.context import Refusal
from rheo_core.boundary.factories import context_for_scheduled_job
from rheo_core.log_config import content_free_extra
from rheo_core.refs import uuid7
from rheo_core.runtime.judgment import JudgmentRunner, judgment_runner
from rheo_core.runtime.oneshot import (
    ADAPTER_UNAVAILABLE,
    OneShotCredentialNotOwned,
    OneShotDeferred,
    OneShotFailed,
    OneShotRunner,
    oneshot_runner,
)
from rheo_core.settings import resolve
from rheo_core.settings.storage_source import TransactionBoundOverrideSource
from rheo_core.storage.backend import HandlerUnitOfWork, UnitOfWork
from rheo_core.storage.control_plane import get_membership
from rheo_core.storage.postgres import get_backend
from rheo_core.storage.routing import open_unit_of_work
from rheo_core.work.backoff import backoff_for
from rheo_core.work.cancellation import CancellationToken
from rheo_core.work.jobs import enqueue_job
from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import StatementError

from rheo_leads import job_attachments, model_calls
from rheo_leads import pipeline_common as h
from rheo_leads.references import ref
from rheo_leads.scoring import prefilter, tier2
from rheo_leads.scoring.profile import StoredProfile, read_profile
from rheo_leads.scoring.tier1 import (
    EXTENSION,
    JobFacts,
    Tier1Result,
    payment_condition,
    run_tier1,
)
from rheo_leads.storage import pipeline as p
from rheo_leads.storage import scoring as s

_log = logging.getLogger(__name__)

SCORE_JOB_KIND: Final = "leads.jobsearch_score"
SCORE_JOB_MAX_ATTEMPTS: Final = 8
"""The job's own retry budget, for a sweep that raised (a database fault)."""
SCORE_INTERVAL_SECONDS: Final = 1800
MODEL_ID_KEY: Final = "leads.scoring.model_id"
MAX_PER_RUN_KEY: Final = "leads.scoring.max_per_run"
MAX_AGE_KEY: Final = "leads.scoring.max_age_hours"
TOO_OLD: Final = "too_old"
"""The failure word of a job set aside unscored because it was imported before the
age cutoff."""
SCRATCH_SUBDIR: Final = "jobscore"
SCORE_ATTEMPTS: Final = 5
"""The attempt that records a failed assessment instead of backing off again."""
USAGE_DEFER: Final = timedelta(minutes=15)
CLAIM_MARGIN: Final = timedelta(minutes=5)
"""A claimed job is held for the run's deadline plus this; a sweep that died
mid-run frees it after that, and no live run can outlast its claim."""
DEADLINE_KEY: Final = "runtime.max_deadline_seconds"
HARD_DEADLINE_SECONDS: Final = 3600
RUN_BUDGET: Final = timedelta(minutes=5)
"""No new claim starts once a sweep has run this long; a follow-up sweep goes on."""
TRIGGER_GRANULARITY: Final = timedelta(minutes=1)

RUBRIC_OBJECTIVE: Final = "Job search score"
ASSESSMENT_CREATOR: Final = "system"

SCORED_LOG: Final = "job_scoring_finished"
DEFERRED_LOG: Final = "job_scoring_deferred"
FAILED_LOG: Final = "job_scoring_failed"
ACCOUNT_LOG: Final = "job_scoring_account_unavailable"

CREDENTIAL_NOT_OWNED: Final = "credential_not_owned"
ASSESSMENT_INVALID: Final = "assessment_invalid"
USAGE_LIMITED: Final = "usage_limited"
# The failures that say something about the job or the answer, and so count an
# attempt. Every other failure (a usage limit, a missing or refused login, an
# executable or adapter that is not there, a crashed or timed-out run) is the
# account's or the deployment's, and pauses scoring without counting anything.
JOB_FAILURES: Final = frozenset(
    {
        "output_invalid",
        "no_structured_result",
        "iteration_limit",
        "approval_required",
        "tool_denied",
        ASSESSMENT_INVALID,
    }
)
STORAGE_FAILED: Final = "job_scoring_storage_failed"
PROFILE_INVALID_LOG: Final = "job_scoring_profile_invalid"

# The inputs a score depends on, by target. Competition and client metrics are
# bucketed (:func:`_bucket`), so a re-sighting that moves them a little does not
# spend a model call; the description and the price are compared whole.
DIGEST_TARGETS: Final = (
    "message",
    EXTENSION + "platform",
    EXTENSION + "job_type",
    EXTENSION + "budget_min",
    EXTENSION + "budget_max",
    EXTENSION + "client_payment_verified",
)
READ_TARGETS: Final = (
    "message",
    *(
        EXTENSION + name
        for name in (
            "platform",
            "job_type",
            "budget_min",
            "budget_max",
            "proposal_count",
            "proposal_count_exact",
            "client_payment_verified",
            "client_spend",
            "client_rating",
            "client_reviews",
            "client_hire_rate",
            "invited",
            "saved",
        )
    ),
)


class ScorePayload(BaseModel):
    """What the ticker and the triggers enqueue: the workspace, and nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: UUID


@dataclass(frozen=True)
class Claimed:
    opportunity_id: UUID
    digest: str
    attempts: int
    title: str
    fields: Mapping[str, str]
    revision: int
    preset_version: int
    rubric_slug: str
    rubric_version: int
    evidence_digest: str
    observation_refs: tuple[str, ...]
    promoted: bool = False
    attachments: tuple[job_attachments.Attachment, ...] = ()


@dataclass(frozen=True)
class Outcome:
    """What one claimed job ends as: an assessment, a wait, or a counted failure."""

    fit: str | None = None
    score: int | None = None
    lines: tuple[str, ...] = ()
    uncertainty: str = "high"
    completeness: str = "needs_information"
    model: bool = False
    deferred: str | None = None
    """Why scoring paused for every job: no attempt is counted."""
    failure: str | None = None
    prefilter_model: str | None = None
    prefilter_version: str | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _runner() -> OneShotRunner | None:
    return oneshot_runner()


@dataclass
class Hooks:
    """Injected by tests; production reads the clock and the process runner."""

    clock: Callable[[], datetime] = _now
    runner: Callable[[], OneShotRunner | None] = _runner
    judgment: Callable[[], JudgmentRunner | None] = judgment_runner


HOOKS = Hooks()


def queue_sweep(
    uow: UnitOfWork, workspace_id: UUID, *, now: datetime, at: datetime | None = None
) -> None:
    """Enqueue one sweep due at the minute boundary after ``at`` (default ``now``),
    at most one per minute.

    On the caller's transaction, so a sweep is queued only with what triggered it.
    """
    due = ((at or now) + TRIGGER_GRANULARITY).replace(second=0, microsecond=0)
    enqueue_job(
        uow.connection,
        kind=SCORE_JOB_KIND,
        payload={"workspace_id": str(workspace_id)},
        now=now,
        max_attempts=SCORE_JOB_MAX_ATTEMPTS,
        next_run_at=due,
        dedupe=True,
    )
    if isinstance(uow, HandlerUnitOfWork):
        uow.request_due_mark()


def profile_set(uow: UnitOfWork) -> bool:
    return (
        uow.connection.execute(
            select(func.count()).select_from(s.jobsearch_profile)
        ).scalar_one()
        > 0
    )


def _bucket(name: str, value: str | None, cap: int) -> str | None:
    """A coarse value for the digest: what would change the filters or the score."""
    if value is None:
        return None
    try:
        number = Decimal(value)
    except ArithmeticError:
        return value
    if not number.is_finite():
        return None
    if name == "proposal_count":
        if number > cap:
            return "over"
        for top in (4, 10, 15, 20, 50):
            if number <= top:
                return f"<={top}"
        return f"<={cap}"
    if name == "client_spend":
        for top in (0, 499, 999, 9999, 99999):
            if number <= top:
                return f"<={top}"
        return "more"
    if name == "client_hire_rate":
        return str(int(number * 10))
    if name == "client_rating":
        return str(round(number, 1))
    if name == "client_reviews":
        return "0" if number == 0 else "few" if number < 10 else "many"
    return value


def input_digest(title: str, fields: Mapping[str, str], cap: int) -> str:
    """A fingerprint of what a score judged: the title, the description and price
    whole, the competition and client metrics by bucket."""
    facts: dict[str, Any] = {"title": title}
    facts.update({target: fields.get(target) for target in DIGEST_TARGETS})
    for name in (
        "proposal_count",
        "client_spend",
        "client_rating",
        "client_reviews",
        "client_hire_rate",
    ):
        facts[name] = _bucket(name, fields.get(EXTENSION + name), cap)
    if fields.get(EXTENSION + "invited") == "true":
        # Only an invitation joins the fingerprint, so a job the client invited the
        # owner to is scored again, and no other job's fingerprint moves.
        facts["invited"] = True
    if fields.get(EXTENSION + "saved") == "true":
        # Likewise a job the owner saved: it is scored again past tier 1, and only
        # saved jobs' fingerprints move.
        facts["saved"] = True
    attached = fields.get(job_attachments.FINGERPRINT_FIELD)
    if attached:
        # Likewise the text of attached files that were read (#678): only a job
        # that has such text carries the key, so every other job's fingerprint is
        # byte for byte what it was and a deploy requeues nothing. Attachments
        # arrive with a posting's first description and never change after it.
        facts["attachments"] = attached
    canonical = json.dumps(facts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _open_jobs() -> Any:
    o, stage = p.opportunity, p.preset_stage
    return (
        select(o.c.id, o.c.title)
        .join(
            stage,
            and_(
                stage.c.preset_id == o.c.preset_id,
                stage.c.version == o.c.preset_version,
                stage.c.stage_id == o.c.stage_id,
            ),
        )
        .where(o.c.preset_id == h.JOBSEARCH_PRESET_ID, stage.c.kind == "open")
    )


def read_fields(uow: UnitOfWork, ids: list[UUID]) -> dict[UUID, dict[str, str]]:
    """The scoring inputs of these opportunities, by target, and for a job with
    read attachment text that text's digest under
    :data:`~rheo_leads.job_attachments.FINGERPRINT_FIELD`."""
    state = p.opportunity_field_state
    found: dict[UUID, dict[str, str]] = {i: {} for i in ids}
    if not ids:
        return found
    for r in uow.connection.execute(
        select(state.c.opportunity_id, state.c.target, state.c.value_text).where(
            state.c.opportunity_id.in_(ids),
            state.c.target.in_(READ_TARGETS),
            state.c.value_kind == "value",
            state.c.orphaned.is_(False),
        )
    ):
        if r.value_text is not None:
            found[r.opportunity_id][r.target] = r.value_text
    for identifier, digest in job_attachments.fingerprints(uow, ids).items():
        found[identifier][job_attachments.FINGERPRINT_FIELD] = digest
    return found


def refresh(uow: UnitOfWork, *, cap: int, now: datetime) -> int:
    """Make every open job whose inputs are new or moved ``pending``; the count."""
    jobs = {r.id: r.title for r in uow.connection.execute(_open_jobs())}
    fields = read_fields(uow, list(jobs))
    known = {
        r.opportunity_id: r.input_digest
        for r in uow.connection.execute(
            select(s.job_score_state.c.opportunity_id, s.job_score_state.c.input_digest)
        )
    }
    changed = 0
    for identifier, title in jobs.items():
        digest = input_digest(title, fields[identifier], cap)
        if known.get(identifier) == digest:
            continue
        values = {
            "input_digest": digest,
            "state": "pending",
            "attempts": 0,
            "retry_after": None,
            "failure_kind": None,
            "updated_at": now,
        }
        # An upsert, so a sweep running beside this one cannot collide on a new row.
        uow.connection.execute(
            pg_insert(s.job_score_state)
            .values(opportunity_id=identifier, **values)
            .on_conflict_do_update(
                index_elements=[s.job_score_state.c.opportunity_id], set_=values
            )
        )
        changed += 1
    return changed


def age_out(uow: UnitOfWork, *, now: datetime, max_age: timedelta | None) -> int:
    """Set aside every pending open job imported before ``now - max_age``; the count.

    No model call and no attempt: the job is ``failed`` with :data:`TOO_OLD`, and an
    earlier assessment, if any, stays its current one. Exempt: a promoted job, an
    invited one, and one whose current assessment waited for the full posting (its
    description arrived late, often pasted by the owner, and nothing else could get
    it scored). A job the owner saved is exempt too, as an invited one is: saving an
    older job is a request to score it. A job a sweep holds a claim on is left to
    that sweep. ``None`` turns the cutoff off."""
    if max_age is None:
        return 0
    state, o, field = s.job_score_state, p.opportunity, p.opportunity_field_state
    qual = p.qualification
    old_ids = (
        _open_jobs().with_only_columns(o.c.id).where(o.c.created_at < now - max_age)
    )
    flagged = select(field.c.opportunity_id).where(
        field.c.target.in_([EXTENSION + "invited", EXTENSION + "saved"]),
        field.c.value_kind == "value",
        field.c.value_text == "true",
        field.c.orphaned.is_(False),
    )
    # The current assessment's explanation, picked as the queue picks it.
    latest_explanation = (
        select(qual.c.explanation)
        .where(qual.c.opportunity_id == state.c.opportunity_id)
        .order_by(
            qual.c.input_revision.desc(), qual.c.created_at.desc(), qual.c.id.desc()
        )
        .limit(1)
        .scalar_subquery()
    )
    # A claim leaves the row pending with no failure word and a future retry_after;
    # a usage deferral sets a word, so a paused job still ages out.
    unclaimed = or_(
        state.c.retry_after.is_(None),
        state.c.retry_after <= now,
        state.c.failure_kind.is_not(None),
    )
    count: int = uow.connection.execute(
        update(state)
        .where(
            state.c.state == "pending",
            unclaimed,
            state.c.opportunity_id.in_(old_ids),
            state.c.opportunity_id.not_in(select(s.job_promotion.c.opportunity_id)),
            state.c.opportunity_id.not_in(flagged),
            func.coalesce(
                func.starts_with(latest_explanation, UNDESCRIBED_LINE), False
            ).is_(False),
        )
        .values(
            state="failed",
            attempts=0,
            retry_after=None,
            failure_kind=TOO_OLD,
            updated_at=now,
        )
    ).rowcount
    return count


def _claimable(now: datetime) -> Any:
    state = s.job_score_state
    return and_(
        state.c.state == "pending",
        (state.c.retry_after.is_(None)) | (state.c.retry_after <= now),
    )


def claim(uow: UnitOfWork, *, now: datetime, window: timedelta) -> Claimed | None:
    """Count an attempt on the newest claimable job and hold it for ``window``;
    ``None`` when nothing is claimable."""
    state, o = s.job_score_state, p.opportunity
    open_ids = _open_jobs().with_only_columns(o.c.id)
    row = (
        uow.connection.execute(
            select(state.c.opportunity_id, state.c.input_digest, state.c.attempts)
            .join(o, o.c.id == state.c.opportunity_id)
            .where(_claimable(now), state.c.opportunity_id.in_(open_ids))
            .order_by(o.c.created_at.desc(), o.c.id.desc())
            .limit(1)
            .with_for_update(of=state, skip_locked=True)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    attempts = row["attempts"] + 1
    uow.connection.execute(
        update(state)
        .where(state.c.opportunity_id == row["opportunity_id"])
        # In progress: the previous attempt's failure word no longer describes it.
        .values(
            attempts=attempts,
            retry_after=now + window,
            failure_kind=None,
            updated_at=now,
        )
    )
    record = h.row(uow, o, row["opportunity_id"])
    rubric = (
        uow.connection.execute(
            select(p.preset_rubric).where(
                p.preset_rubric.c.preset_id == record["preset_id"],
                p.preset_rubric.c.version == record["preset_version"],
            )
        )
        .mappings()
        .one()
    )
    observations: list[UUID] = list(
        uow.connection.execute(
            select(p.opportunity_observation.c.observation_id).where(
                p.opportunity_observation.c.opportunity_id == record["id"]
            )
        ).scalars()
    )
    return Claimed(
        opportunity_id=record["id"],
        digest=row["input_digest"],
        attempts=attempts,
        title=record["title"],
        fields=read_fields(uow, [record["id"]])[record["id"]],
        revision=record["revision"],
        preset_version=record["preset_version"],
        rubric_slug=rubric["rubric_slug"],
        rubric_version=rubric["rubric_version"],
        evidence_digest=h.evidence_digest(uow, record),
        observation_refs=tuple(ref("observation", i) for i in observations),
        promoted=promoted(uow, record["id"]),
        attachments=job_attachments.for_opportunity(uow, record["id"]),
    )


def promoted(uow: UnitOfWork, opportunity_id: UUID) -> bool:
    """Whether the owner promoted this job past the client filters."""
    table = s.job_promotion
    return (
        uow.connection.execute(
            select(table.c.opportunity_id).where(
                table.c.opportunity_id == opportunity_id
            )
        ).one_or_none()
        is not None
    )


def _completeness(job: JobFacts) -> str:
    known = sum(
        value is not None
        for value in (
            job.description,
            job.budget_max or job.budget_min,
            job.proposal_count,
            job.payment_verified,
            job.client_spend,
            job.client_rating,
            job.client_hire_rate,
        )
    )
    return "high" if known >= 6 else "medium" if known >= 4 else "low"


HELD_LINE: Final = "Held back by the client filters before scoring."
"""The first line of every tier-1 hold's explanation; the review queue reads it."""


def _held(job: JobFacts, decided: Tier1Result) -> Outcome:
    return Outcome(
        fit="low",
        lines=(HELD_LINE, *decided.failed),
        uncertainty="low",
        completeness=_completeness(job),
    )


UNDESCRIBED_LINE: Final = "Not scored: the posting's full description is missing."
"""The first line of an assessment that waits for the full posting."""


def _undescribed(job: JobFacts) -> Outcome:
    return Outcome(
        fit="needs_information",
        lines=(
            UNDESCRIBED_LINE,
            "Paste the full posting on this job to score it.",
        ),
        completeness=_completeness(job),
    )


PROMOTED_LINE: Final = "Promoted past the client filters by the owner."


def assess(
    job: JobFacts,
    profile: StoredProfile,
    *,
    runner: OneShotRunner | None,
    workspace_id: UUID,
    heartbeat: Callable[[], None],
    promoted: bool = False,
    track: model_calls.CallTracker = model_calls.NO_TRACKING,
    filter_config: prefilter.Config = prefilter.DISABLED,
    filter_runner: JudgmentRunner | None = None,
) -> Outcome:
    """Tier 1, optional typed pre-filter, then full scoring of described jobs.
    Invited/promoted jobs bypass both gates. ``track`` records each model call."""
    decided = run_tier1(job, profile.policy.tier1)
    if not decided.passed and not promoted:
        return _held(job, decided)
    if not decided.passed:
        # The owner's override: the failed clauses become conditions to check,
        # with the payment line a held result leaves out.
        decided = Tier1Result(
            soft=(PROMOTED_LINE, *decided.failed, *payment_condition(job)),
            new_client=decided.new_client,
        )
    if job.description is None:
        return _undescribed(job)
    if filter_config.enabled and not promoted and not job.invited and not job.saved:
        held = _prefilter(job, profile, filter_config, filter_runner, heartbeat, track)
        if held is not None:
            return held
    if runner is None:
        return Outcome(deferred=ADAPTER_UNAVAILABLE)
    text = tier2.source_text(job)
    catalog = tier2.evidence_catalog(profile.profile, profile.policy)
    failure: str | None = None
    rendered: tier2.Rendered | None = None
    try:
        with track.call(
            model_calls.SCORING,
            MODEL_ID_KEY,
            defers=lambda kind: kind not in JOB_FAILURES,
        ) as call:
            answer = runner.run(
                workspace_id=workspace_id,
                account_id=profile.scoring_account_id,
                purpose=ContextPurpose.INTERNAL_ANALYSIS,
                task=tier2.build_task(
                    job,
                    profile=profile.profile,
                    policy=profile.policy,
                    new_client=decided.new_client,
                ),
                json_schema=tier2.response_schema(catalog, tier2.job_excerpts(text)),
                model_id_key=MODEL_ID_KEY,
                scratch_subdir=SCRATCH_SUBDIR,
                heartbeat=heartbeat,
                on_usage=call.usage,
            )
            try:
                rendered = tier2.render_assessment(answer, text, catalog, job)
            except ValueError:
                call.unusable(ASSESSMENT_INVALID)
    except OneShotDeferred:
        return Outcome(deferred=USAGE_LIMITED)
    except OneShotFailed as exc:
        failure = exc.kind
    except OneShotCredentialNotOwned:
        failure = CREDENTIAL_NOT_OWNED
    if failure is not None:
        if failure in JOB_FAILURES:
            return Outcome(failure=failure)
        return Outcome(deferred=failure)
    if rendered is None:
        return Outcome(failure=ASSESSMENT_INVALID)
    lines = (*rendered.lines, *decided.soft)
    uncertainty = (
        "high"
        if rendered.economics == "uncertain" and len(rendered.conditions) >= 2
        else "medium"
        if rendered.economics == "uncertain" or rendered.conditions or decided.soft
        else "low"
    )
    return Outcome(
        fit=tier2.fit_band(rendered.score),
        score=rendered.score,
        lines=lines,
        uncertainty=uncertainty,
        completeness=_completeness(job),
        model=True,
    )


def _prefilter(
    job: JobFacts,
    profile: StoredProfile,
    config: prefilter.Config,
    runner: JudgmentRunner | None,
    heartbeat: Callable[[], None],
    track: model_calls.CallTracker,
) -> Outcome | None:
    """Provider failures are logged, then the existing full scorer takes over."""
    request = prefilter.request(job, profile, config.model)
    with track.call(model_calls.PREFILTER, prefilter.MODEL_KEY) as call:
        try:
            if runner is None:
                raise JudgmentFailed("adapter_unavailable")
            result = runner.run(request, heartbeat=heartbeat, on_usage=call.usage)
        except JudgmentFailed as exc:
            call.unusable(exc.kind)
            return None
        decision = prefilter.decide(
            result, has_economics=bool(profile.policy.economics)
        )
        if not decision.holds(config.threshold):
            return None
        return Outcome(
            fit="low",
            lines=(
                prefilter.HELD_LINE,
                f"Pre-filter estimate {decision.score}/100 is below the "
                f"{config.threshold}/100 threshold; this is not a final score.",
                *decision.reasons,
                "Promote this job from the Review queue to request full scoring.",
            ),
            uncertainty="high",
            completeness=_completeness(job),
            prefilter_model="jev:" + result.model,
            prefilter_version=prefilter.config_version(config)
            + "/"
            + prefilter.version_for(request),
        )


def refresh_prefilter_holds(
    uow: UnitOfWork, config: prefilter.Config, *, profile_version: int, now: datetime
) -> None:
    """Release old holds when disabled or when the model, threshold or rubric moves.

    Only terminal holds are requeued; never disturb a claim another sweep owns.
    Profile changes requeue unscored jobs; the version check also recovers a hold
    recorded by an in-flight call after that requeue.
    """
    state, qual = s.job_score_state, p.qualification
    latest = (
        select(qual.c.id)
        .where(qual.c.opportunity_id == state.c.opportunity_id)
        .correlate(state)
        .order_by(
            qual.c.input_revision.desc(), qual.c.created_at.desc(), qual.c.id.desc()
        )
        .limit(1)
        .scalar_subquery()
    )
    held = (
        select(qual.c.id)
        .where(
            qual.c.id == latest,
            qual.c.score.is_(None),
            qual.c.explanation.startswith(prefilter.HELD_LINE),
        )
        .correlate(state)
    )
    if config.enabled:
        held = held.where(
            (~qual.c.prompt_version.startswith(prefilter.config_version(config) + "/"))
            | (~qual.c.prompt_version.endswith(f"/profile.{profile_version}"))
        )
    uow.connection.execute(
        update(state)
        .where(
            state.c.state == "scored",
            state.c.opportunity_id.in_(
                _open_jobs().with_only_columns(p.opportunity.c.id)
            ),
            held.exists(),
        )
        .values(
            state="pending",
            attempts=0,
            retry_after=None,
            failure_kind=None,
            updated_at=now,
        )
    )


def _model_id(workspace_id: UUID, uow: UnitOfWork) -> str:
    settings = resolve(
        workspace_id=workspace_id,
        source=TransactionBoundOverrideSource(uow, workspace_id=workspace_id),
    )
    return "claude_cli:" + (settings.get_str(MODEL_ID_KEY).strip() or "default")


def record(
    ctx: WorkspaceContext,
    uow: HandlerUnitOfWork,
    claimed: Claimed,
    outcome: Outcome,
    *,
    profile_version: int,
    now: datetime,
) -> bool:
    """Write the outcome; ``False`` when the job's inputs moved while it was scored
    (the refresh made it pending again, and its next claim scores the new inputs),
    or when the owner promoted it after the claim (the promotion made it pending,
    and its next claim scores it past the filters)."""
    state = s.job_score_state
    current = uow.connection.execute(
        select(state.c.input_digest, state.c.attempts)
        .where(state.c.opportunity_id == claimed.opportunity_id)
        .with_for_update()
    ).one_or_none()
    if current is None or current.input_digest != claimed.digest:
        return False
    if not claimed.promoted and promoted(uow, claimed.opportunity_id):
        return False
    if outcome.deferred:
        # The cause is the account's, so every claimable job waits with this one,
        # and only this one had an attempt counted to give back.
        uow.connection.execute(
            update(state)
            .where(state.c.opportunity_id == claimed.opportunity_id)
            .values(attempts=max(current.attempts - 1, 0))
        )
        uow.connection.execute(
            update(state)
            .where((state.c.opportunity_id == claimed.opportunity_id) | _claimable(now))
            .values(
                retry_after=now + USAGE_DEFER,
                failure_kind=outcome.deferred,
                updated_at=now,
            )
        )
        return True
    if outcome.failure is not None and claimed.attempts < SCORE_ATTEMPTS:
        uow.connection.execute(
            update(state)
            .where(state.c.opportunity_id == claimed.opportunity_id)
            .values(
                retry_after=now + backoff_for(claimed.attempts, jitter=None),
                failure_kind=outcome.failure,
                updated_at=now,
            )
        )
        return True
    if outcome.failure is not None:
        outcome = Outcome(
            fit="needs_information",
            lines=(
                f"Scoring failed after {claimed.attempts} attempts "
                f"({outcome.failure}).",
                "It is tried again when the posting changes.",
            ),
            failure=outcome.failure,
        )
    identifier = uuid7()
    uow.connection.execute(
        insert(p.qualification).values(
            id=identifier,
            opportunity_id=claimed.opportunity_id,
            preset_version=claimed.preset_version,
            rubric_slug=claimed.rubric_slug,
            rubric_version=claimed.rubric_version,
            objective=RUBRIC_OBJECTIVE,
            evidence_refs=list(claimed.observation_refs),
            input_revision=claimed.revision,
            evidence_digest=claimed.evidence_digest,
            fit=outcome.fit,
            intent="needs_information",
            urgency="needs_information",
            evidence_completeness=outcome.completeness,
            explanation="\n".join(outcome.lines),
            uncertainty=outcome.uncertainty,
            model_id=_model_id(ctx.workspace_id, uow)
            if outcome.model
            else outcome.prefilter_model,
            prompt_version=(
                f"{tier2.PROMPT_VERSION}/profile.{profile_version}"
                if outcome.model
                else f"{outcome.prefilter_version}/profile.{profile_version}"
                if outcome.prefilter_version
                else None
            ),
            score=outcome.score,
            created_by_kind=ASSESSMENT_CREATOR,
            created_by_id=None,
            created_at=now,
        )
    )
    uow.connection.execute(
        update(state)
        .where(state.c.opportunity_id == claimed.opportunity_id)
        .values(
            state="failed" if outcome.failure is not None else "scored",
            retry_after=None,
            failure_kind=outcome.failure,
            updated_at=now,
        )
    )
    h.event(
        ctx,
        uow,
        "opportunity.qualified",
        {"id": claimed.opportunity_id, "revision": claimed.revision},
        ref("qualification", identifier),
    )
    return True


def repend_unscored(uow: UnitOfWork, *, now: datetime) -> None:
    """After the profile changes: every job that failed, or whose current assessment
    has no model score (held by the filters, or waiting for its description), goes
    back to
    pending, so the new thresholds and evidence apply. Scored jobs keep their score
    until their posting changes, and a job set aside as too old stays aside."""
    state, qual = s.job_score_state, p.qualification
    # The current assessment's score, ordered as the queue picks the latest; an
    # older score does not count once a later assessment held the job back.
    latest_score = (
        select(qual.c.score)
        .where(qual.c.opportunity_id == state.c.opportunity_id)
        .order_by(
            qual.c.input_revision.desc(), qual.c.created_at.desc(), qual.c.id.desc()
        )
        .limit(1)
        .scalar_subquery()
    )
    uow.connection.execute(
        update(state)
        .where(
            (state.c.state == "failed") | latest_score.is_(None),
            state.c.failure_kind.is_distinct_from(TOO_OLD),
        )
        .values(
            state="pending",
            attempts=0,
            retry_after=None,
            failure_kind=None,
            updated_at=now,
        )
    )


def follow_up_at(uow: UnitOfWork, *, now: datetime) -> datetime | None:
    """When the next sweep is needed: now while claimable work is left, else the
    earliest wait; ``None`` when nothing is pending."""
    state = s.job_score_state
    o = p.opportunity
    open_ids = _open_jobs().with_only_columns(o.c.id)
    pending = state.c.state == "pending"
    open_pending = and_(pending, state.c.opportunity_id.in_(open_ids))
    if uow.connection.execute(
        select(func.count()).select_from(state).where(open_pending, _claimable(now))
    ).scalar_one():
        return now
    earliest: datetime | None = uow.connection.execute(
        select(func.min(state.c.retry_after)).where(open_pending)
    ).scalar_one()
    return earliest


def _account_ready(workspace_id: UUID, account_id: UUID) -> bool:
    """The scoring account is still an owner of the workspace."""
    with get_backend().control_engine.connect() as connection:
        membership = get_membership(
            connection, account_id=account_id, workspace_id=workspace_id
        )
    return membership is not None and membership.role is Role.OWNER


def score_job(
    uow: HandlerUnitOfWork, payload: BaseModel, token: CancellationToken
) -> None:
    """One sweep (module docstring). Expected failures never raise.

    A database error is re-raised as a fixed word with nothing chained: the
    driver's message can quote bound parameters, and an explanation is one."""
    if not isinstance(payload, ScorePayload):
        raise TypeError(f"expected a ScorePayload, got {type(payload).__name__}")
    escaped = False
    try:
        _sweep(uow, payload, token)
    except StatementError:
        escaped = True
    if escaped:
        raise RuntimeError(STORAGE_FAILED)


def _sweep(
    uow: HandlerUnitOfWork, payload: ScorePayload, token: CancellationToken
) -> None:
    token.checkpoint()
    ctx = context_for_scheduled_job(payload.workspace_id)
    if isinstance(ctx, Refusal):
        return
    hooks = HOOKS
    now = hooks.clock()
    with open_unit_of_work(ctx) as short:
        enabled = h.jobsearch_enabled(ctx, short)
        try:
            profile = read_profile(short) if enabled else None
        except ValidationError:
            # Its text would quote the policy; the owner sets the profile again.
            profile = None
            _log.warning(PROFILE_INVALID_LOG)
        settings = resolve(
            workspace_id=ctx.workspace_id,
            source=TransactionBoundOverrideSource(short, workspace_id=ctx.workspace_id),
        )
        if profile is not None:
            refresh(short, cap=profile.policy.tier1.max_proposals, now=now)
            hours = settings.get_int(MAX_AGE_KEY)
            age_out(short, now=now, max_age=timedelta(hours=hours) if hours else None)
        budget = settings.get_int(MAX_PER_RUN_KEY)
        filter_config = prefilter.Config(
            enabled=(
                settings.get_bool("runtime.jev.enabled")
                and settings.set_by_workspace(prefilter.ENABLED_KEY)
                and settings.get_bool(prefilter.ENABLED_KEY)
            ),
            threshold=settings.get_int(prefilter.THRESHOLD_KEY),
            model=settings.get_str(prefilter.MODEL_KEY),
        )
        if profile is not None:
            refresh_prefilter_holds(
                short, filter_config, profile_version=profile.version, now=now
            )
        window = (
            timedelta(
                seconds=min(settings.get_int(DEADLINE_KEY), HARD_DEADLINE_SECONDS)
            )
            + CLAIM_MARGIN
        )
        short.commit()
    if profile is None:
        return
    if not _account_ready(ctx.workspace_id, profile.scoring_account_id):
        _log.warning(ACCOUNT_LOG)
        return
    runner = hooks.runner()
    counts = {"scored": 0, "held": 0, "failed": 0, "deferred": 0}
    started = now
    for _ in range(budget):
        token.checkpoint()
        now = hooks.clock()
        if now - started >= RUN_BUDGET:
            break
        with open_unit_of_work(ctx) as short:
            claimed = claim(short, now=now, window=window)
            short.commit()
        if claimed is None:
            break
        job = JobFacts.from_fields(claimed.title, claimed.fields, claimed.attachments)
        token.checkpoint(force=True)
        outcome = assess(
            job,
            profile,
            runner=runner,
            workspace_id=ctx.workspace_id,
            heartbeat=token.checkpoint,
            promoted=claimed.promoted,
            track=model_calls.Tracker(ctx, claimed.opportunity_id, hooks.clock),
            filter_config=filter_config,
            filter_runner=hooks.judgment() if filter_config.enabled else None,
        )
        token.checkpoint(force=True)
        now = hooks.clock()
        with open_unit_of_work(ctx) as short:
            record(
                ctx,
                HandlerUnitOfWork(short, consumers=uow.consumers),
                claimed,
                outcome,
                profile_version=profile.version,
                now=now,
            )
            short.commit()
        if outcome.deferred:
            counts["deferred"] += 1
            _log.warning(
                DEFERRED_LOG,
                extra=content_free_extra({"failure_kind": outcome.deferred}),
            )
            break
        if outcome.failure is not None:
            counts["failed"] += 1
            _log.warning(
                FAILED_LOG,
                extra=content_free_extra(
                    {"failure_kind": outcome.failure, "attempts": claimed.attempts}
                ),
            )
        elif outcome.model:
            counts["scored"] += 1
        else:
            counts["held"] += 1
    # The total only: the content-free allowlist names a count, not a breakdown.
    _log.info(
        SCORED_LOG, extra=content_free_extra({"unit_count": sum(counts.values())})
    )
    now = hooks.clock()
    due = follow_up_at(uow, now=now)
    if due is not None:
        queue_sweep(uow, ctx.workspace_id, now=now, at=max(due, now))
