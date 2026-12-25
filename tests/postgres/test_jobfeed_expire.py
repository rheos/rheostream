"""#653: the collector checks tracked jobs on its spare reads, and a job that is
closed, refused for days, or stale moves to Expired.

Every test runs real collector runs through a tick and a worker visit against the
fake MCP server, with a daily read allowance so the checks are on."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from harness.jobfeed import (
    FakeAuthorizationServer,
    FakeClock,
    FakeMcpServer,
    configure_connector,
    detail_document,
    feed_row,
    invitation_row,
    saved_row,
    tool_result,
)
from rheo_core.boundary.context import Refusal
from rheo_core.boundary.factories import context_for_connection
from rheo_core.storage.routing import open_unit_of_work
from rheo_leads.jobfeed.expire import ExpireResult, expire_jobs
from rheo_leads.references import ref
from rheo_leads.storage import jobfeed as jf
from rheo_leads.storage import pipeline as p
from sqlalchemy import select, update

from postgres.test_jobfeed_delivery import opportunities, states
from postgres.test_jobfeed_run import (
    JOB_HOST,
    collected,
    connected_collector,
    gets,
)
from postgres.test_jobfeed_run import (
    clock as clock,
)
from postgres.test_jobfeed_run import (
    mcp as mcp,
)
from postgres.test_jobfeed_run import (
    resolver as resolver,
)
from postgres.test_jobfeed_run import (
    served as served,
)
from postgres.test_jobfeed_run import (
    server as server,
)
from postgres.test_leads_intake import Intake
from postgres.test_leads_intake import intake as intake

DAY = 24.0
REFUSED = tool_result({"error_code": "PERMISSION"}, is_error=True)


@pytest.fixture
def root(intake: Intake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    configure_connector(monkeypatch, tmp_path, job_hosts=JOB_HOST, read_allowance=400)
    return tmp_path


def job(intake: Intake, posting_id: str) -> dict[str, Any]:
    (row,) = opportunities(intake, posting_id)
    return row


def notes(intake: Intake, posting_id: str) -> list[str]:
    identifier = job(intake, posting_id)["id"]
    with open_unit_of_work(intake.ctx) as uow:
        return list(
            uow.connection.execute(
                select(p.opportunity_note.c.body).where(
                    p.opportunity_note.c.opportunity_id == identifier
                )
            ).scalars()
        )


def posting_state(c: Any, posting_id: str) -> dict[str, Any]:
    with open_unit_of_work(c.owner) as uow:
        return dict(
            uow.connection.execute(
                select(jf.jobfeed_posting).where(
                    jf.jobfeed_posting.c.connection_id == c.connection_id,
                    jf.jobfeed_posting.c.posting_id == posting_id,
                )
            )
            .mappings()
            .one()
        )


def last_reads(c: Any) -> int:
    run = jf.jobfeed_run
    with open_unit_of_work(c.owner) as uow:
        return int(
            uow.connection.execute(
                select(run.c.detail_reads).order_by(run.c.finished_at.desc()).limit(1)
            ).scalar_one()
        )


def dated(number: int, posted: datetime) -> dict[str, object]:
    row = feed_row(number)
    row["published_date"] = posted.isoformat()
    return row


def test_a_job_read_closed_moves_to_expired_in_the_same_run(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(901)]]}
    collected(c, clock)
    assert gets(mcp) == ["901"]
    # Listed by a search, it counts as checked open without a read.
    assert posting_state(c, "~02901")["checked_at"] is not None
    assert job(intake, "~02901")["stage_id"] == "review"

    mcp.feeds = {}
    mcp.details = {"~02901": detail_document(status="ACTIVE")}
    collected(c, clock, hours=DAY)
    assert gets(mcp) == ["901", "~02901"]
    assert last_reads(c) == 1
    assert job(intake, "~02901")["stage_id"] == "review"

    mcp.details = {"~02901": detail_document(status="CLOSED")}
    collected(c, clock, hours=DAY)
    assert gets(mcp) == ["901", "~02901", "~02901"]
    expired = job(intake, "~02901")
    assert (expired["stage_id"], expired["disposition_outcome"]) == ("expired", "lost")
    assert notes(intake, "~02901") == ["Expired: the job site shows this job closed."]
    assert posting_state(c, "~02901")["closed_at"] is not None

    # Closed, it is never read again.
    collected(c, clock, hours=DAY)
    assert gets(mcp) == ["901", "~02901", "~02901"]


def test_a_job_listed_again_or_checked_today_is_not_read(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(902)]]}
    collected(c, clock)
    collected(c, clock, hours=DAY)
    assert gets(mcp) == ["902"]
    # Not listed, but listed two hours ago: no read either.
    mcp.feeds = {}
    collected(c, clock, hours=2)
    assert gets(mcp) == ["902"]


def test_three_days_of_refusals_after_a_good_read_expire_the_job(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(903), feed_row(904)]]}
    collected(c, clock)
    mcp.feeds = {}
    # ~02903 reads first and succeeds, so ~02904's refusal counts.
    mcp.details = {"~02903": detail_document(status="ACTIVE"), "~02904": REFUSED}
    for day in (1, 2):
        collected(c, clock, hours=DAY)
        assert posting_state(c, "~02904")["refused_days"] == day
        assert job(intake, "~02904")["stage_id"] == "review"
    collected(c, clock, hours=DAY)
    assert job(intake, "~02904")["stage_id"] == "expired"
    assert "refused" in notes(intake, "~02904")[0]
    assert job(intake, "~02903")["stage_id"] == "review"


def test_a_refusal_with_no_good_read_first_does_not_count(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(905), feed_row(906)]]}
    collected(c, clock)
    mcp.feeds = {}
    mcp.details = {"~02905": REFUSED, "~02906": detail_document(status="ACTIVE")}
    collected(c, clock, hours=DAY)
    # The first read was refused, so the sweep stopped there and counted nothing.
    assert gets(mcp)[-1] == "~02905"
    assert posting_state(c, "~02905")["refused_days"] == 0


def arrived(intake: Intake, posting_id: str, at: datetime) -> None:
    """Backdate the opportunity's arrival, which the age rule also needs past."""
    identifier = job(intake, posting_id)["id"]
    with open_unit_of_work(intake.ctx) as uow:
        uow.connection.execute(
            update(p.opportunity)
            .where(p.opportunity.c.id == identifier)
            .values(created_at=at)
        )
        uow.commit()


def test_a_stale_job_expires_unless_saved_invited_or_applied(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    old, fresh = clock.now() - timedelta(days=9), clock.now() - timedelta(days=2)
    rows = [dated(911, old), dated(912, fresh), dated(913, old), dated(915, old)]
    mcp.feeds = {"best_match": [rows]}
    mcp.invitations = [invitation_row(914)]
    mcp.saved = [saved_row(913)]
    collected(c, clock)
    for number in (911, 912, 913, 914, 915):
        arrived(intake, f"~02{number}", old)
    # Applied to on the job site, as a later sighting records it.
    identifier = job(intake, "~02915")["id"]
    with open_unit_of_work(intake.ctx) as uow:
        uow.connection.execute(
            update(p.opportunity_field_state)
            .where(
                p.opportunity_field_state.c.opportunity_id == identifier,
                p.opportunity_field_state.c.target == "ext.jobsearch.applied",
            )
            .values(value_text="true")
        )
        uow.commit()
    assert states(intake, "~02915")["ext.jobsearch.applied"] == "true"
    mcp.feeds = {}
    collected(c, clock, hours=2)
    assert job(intake, "~02911")["stage_id"] == "expired"
    on = old.date().isoformat()
    assert notes(intake, "~02911") == [
        f"Expired: posted {on} and in Leads since {on}, both more than 5 days ago."
    ]
    assert job(intake, "~02912")["stage_id"] == "review"
    # Saved: checked live instead of aged out.
    assert job(intake, "~02913")["stage_id"] == "review"
    assert job(intake, "~02914")["stage_id"] == "review"
    assert job(intake, "~02915")["stage_id"] == "review"


def test_an_old_job_that_just_arrived_gets_its_days(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[dated(916, clock.now() - timedelta(days=9))]]}
    collected(c, clock)
    arrived(intake, "~02916", clock.now() - timedelta(days=1))
    collected(c, clock, hours=2)
    assert job(intake, "~02916")["stage_id"] == "review"


def test_a_reopened_job_stays_open(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    old = clock.now() - timedelta(days=30)
    mcp.feeds = {"best_match": [[dated(921, old)]]}
    collected(c, clock)
    arrived(intake, "~02921", old)
    mcp.feeds = {}
    collected(c, clock, hours=2)
    row = job(intake, "~02921")
    assert row["stage_id"] == "expired"
    outcome = intake.call(
        "leads.opportunity.transition",
        ref=ref("opportunity", row["id"]),
        revision=row["revision"],
        to_stage_id="review",
    )
    assert outcome.ok, outcome
    # The next runs leave a job a person reopened alone.
    collected(c, clock, hours=2)
    collected(c, clock, hours=DAY)
    reopened = job(intake, "~02921")
    assert (reopened["stage_id"], reopened["disposition_outcome"]) == ("review", None)


def test_a_closed_job_seen_open_again_is_no_longer_closed(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(922)]]}
    collected(c, clock)
    with open_unit_of_work(c.owner) as uow:
        uow.connection.execute(
            update(jf.jobfeed_posting)
            .where(jf.jobfeed_posting.c.posting_id == "~02922")
            .values(closed_at=clock.now(), refused_days=1)
        )
        uow.commit()
    collected(c, clock, hours=2)
    state = posting_state(c, "~02922")
    assert (state["closed_at"], state["refused_days"]) == (None, 0)


def test_a_read_that_says_nothing_waits_its_turn(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(923), feed_row(924)]]}
    collected(c, clock)
    mcp.feeds = {}
    # No state on ~02923, a refusal on ~02924 with nothing good before it.
    mcp.details = {"~02923": detail_document(), "~02924": REFUSED}
    collected(c, clock, hours=DAY)
    first = posting_state(c, "~02923")["checked_at"]
    assert first is not None and posting_state(c, "~02924")["refused_days"] == 0
    # Both were stamped, so the next run within the day reads neither.
    before = len(gets(mcp))
    collected(c, clock, hours=2)
    assert len(gets(mcp)) == before


def test_one_run_moves_at_most_its_limit(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rheo_leads.jobfeed import run as run_module

    monkeypatch.setattr(run_module, "EXPIRE_LIMIT", 2)
    c = connected_collector(intake, served)
    old = clock.now() - timedelta(days=20)
    mcp.feeds = {"best_match": [[dated(n, old) for n in (931, 932, 933)]]}
    collected(c, clock)
    for n in (931, 932, 933):
        arrived(intake, f"~02{n}", old)
    mcp.feeds = {}
    collected(c, clock, hours=2)
    stages = [job(intake, f"~02{n}")["stage_id"] for n in (931, 932, 933)]
    assert sorted(stages) == ["expired", "expired", "review"]
    collected(c, clock, hours=2)
    assert all(job(intake, f"~02{n}")["stage_id"] == "expired" for n in (931, 932, 933))
    # With nothing left, a call moves nothing.
    ctx = context_for_connection(
        intake.ctx.workspace_id, c.connection_id, "leads", "poll"
    )
    assert not isinstance(ctx, Refusal)
    with open_unit_of_work(intake.ctx) as uow:
        assert expire_jobs(ctx, uow, now=clock.now(), limit=10) == ExpireResult()
