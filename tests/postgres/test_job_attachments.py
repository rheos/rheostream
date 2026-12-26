"""A posting's attached files, end to end (#678): the collector reads the list its
one detail read already carries and fetches small text files from the configured
file host; the text is stored with the posting, shown on the job, and handed to
scoring, drafting and pricing as the client's untrusted material; erasure removes
it; and the migration that adds the table requeues nothing.

The collector runs through a real scheduler tick and worker visit against the fake
provider, whose file host answers only what a test scripts. Scoring and drafting
run through their real sweeps with a scripted model. Every posting, file and
brief here is invented.
"""

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from harness.jobfeed import (
    BRIEF_TEXT,
    FILE_HOST,
    FILE_SIGNATURE,
    FakeAuthorizationServer,
    FakeClock,
    FakeMcpServer,
    attachment_entry,
    call,
    configure_connector,
    connected_collector,
    detail_document,
    feed_row,
    text_file,
)
from harness.jobfeed import collector as collector
from rheo_contracts import RecordRef
from rheo_core.storage.core_tables import module_schema_version
from rheo_core.storage.routing import open_unit_of_work
from rheo_core.storage.work_tables import audit_record, job
from rheo_leads import job_attachments
from rheo_leads.job_attachments import HEADING, Attachment
from rheo_leads.references import ref
from rheo_leads.storage import jobfeed as j
from rheo_leads.storage import pipeline as p
from rheo_leads.storage import scoring as s
from rheo_leads.storage import tables as t
from sqlalchemy import delete, select

from postgres.test_job_proposals import PRICING, Drafting
from postgres.test_job_proposals import drafting as drafting
from postgres.test_job_scoring import FULL, Scoring, final
from postgres.test_job_scoring import scored as scored
from postgres.test_jobfeed_delivery import rows, the_opportunity
from postgres.test_jobfeed_erasure import FIRST, collect
from postgres.test_jobfeed_erasure import OTHER as KEPT
from postgres.test_jobfeed_erasure import POSTING as ERASED
from postgres.test_jobfeed_run import (
    JOB_HOST,
    collected,
    counts,
    gets,
    last_error,
    quietly_succeeded,
    runs,
)
from postgres.test_jobfeed_run import clock as clock
from postgres.test_jobfeed_run import mcp as mcp
from postgres.test_jobfeed_run import resolver as resolver
from postgres.test_jobfeed_run import served as served
from postgres.test_jobfeed_run import server as server
from postgres.test_leads_intake import Intake
from postgres.test_leads_intake import intake as intake
from postgres.test_leads_pipeline import approve_delete, rewind_leads
from postgres.test_module_upgrade import upgrade

pytestmark = pytest.mark.postgres

HEAD = "0024_job_attachments"
PREVIOUS = "0023_saved_jobs"
IMAGE = "storefront.jpg"
BRIEF = "brief.txt"
IMAGE_BYTES = 2_900_000
BRIEF_BYTES = len(BRIEF_TEXT.encode())
# One line of the brief: a row dump shows a line break escaped, so the whole text
# is never found in one.
BRIEF_LINE = BRIEF_TEXT.splitlines()[0]


@pytest.fixture
def root(intake: Intake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The collector's configuration with the fake file host allowed."""
    configure_connector(
        monkeypatch, tmp_path, job_hosts=JOB_HOST, attachment_hosts=FILE_HOST
    )
    return tmp_path


def with_files(*entries: dict[str, object]) -> dict[str, object]:
    return detail_document(attachments=list(entries))


def one_text_one_image() -> dict[str, object]:
    return with_files(
        attachment_entry(IMAGE, IMAGE_BYTES), attachment_entry(BRIEF, BRIEF_BYTES)
    )


def stored(i: Intake, posting_id: str) -> list[dict[str, Any]]:
    table = j.job_attachment
    return rows(
        i,
        select(table).where(table.c.posting_id == posting_id).order_by(table.c.ordinal),
    )


def shape(found: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (r["file_name"], r["size_bytes"], r["kind"], r["status"], r["content"])
        for r in found
    ]


def attach(i: Intake, posting_id: str, *attachments: Attachment) -> None:
    """Store a posting's attachments the way a delivery does."""
    with open_unit_of_work(i.ctx) as uow:
        job_attachments.replace_for_posting(
            uow,
            posting_id=posting_id,
            attachments=attachments,
            now=datetime.now(UTC),
        )
        uow.commit()


def whole_database(i: Intake) -> str:
    """Every row of every Leads table, and the work and audit rows, as text."""
    with open_unit_of_work(i.ctx) as uow:
        found = [
            repr(list(uow.connection.execute(select(table)).mappings()))
            for table in (*t.metadata.sorted_tables, job, audit_record)
        ]
    return "\n".join(found)


# --- the collector -------------------------------------------------------------------


def test_a_text_attachment_is_read_and_an_image_is_only_recorded(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One posting with a text file and an image: the text is fetched at once from
    the address the detail read listed and stored with the posting; the image is
    recorded by name, size and kind and never requested; the run makes no detail
    read it did not make before; and the signed address reaches no stored row and
    no log line."""
    caplog.set_level(logging.DEBUG)
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(701), feed_row(702)]]}
    mcp.details = {"701": one_text_one_image()}
    mcp.files = {f"/files/{BRIEF}": text_file()}
    collected(c, clock)
    quietly_succeeded(c)

    # One detail read per posting, as before, and one file request: the text.
    assert gets(mcp) == ["701", "702"]
    assert mcp.file_paths() == [f"/files/{BRIEF}"]
    (request,) = mcp.file_requests
    assert request.method == "GET"
    assert "authorization" not in request.headers
    assert shape(stored(intake, "~02701")) == [
        (IMAGE, IMAGE_BYTES, "image", "not_text", None),
        (BRIEF, BRIEF_BYTES, "text", "read", BRIEF_TEXT),
    ]
    assert stored(intake, "~02702") == []
    run = runs(c)[0]
    assert (run["outcome"], run["read_failures"]) == ("completed", {})
    assert counts(c)["errors"] == 0 and last_error(c) is None

    # The job says what is attached and which file was read.
    opportunity = ref("opportunity", the_opportunity(intake, "~02701")["id"])
    one = call(intake, c.owner, "leads.ui.queue", ref=opportunity)
    assert one.items[0]["attachments"] == [
        {
            "name": IMAGE,
            "size_bytes": IMAGE_BYTES,
            "kind": "image",
            "status": "not_text",
            "read": False,
            "truncated": False,
            "text": None,
        },
        {
            "name": BRIEF,
            "size_bytes": BRIEF_BYTES,
            "kind": "text",
            "status": "read",
            "read": True,
            "truncated": False,
            "text": BRIEF_TEXT,
        },
    ]
    listed = call(
        intake, c.owner, "leads.ui.queue", pipeline_id=str(c.pipeline_id), sort="newest"
    )
    # The list keeps to its preview: no attachment text rides along with it.
    assert all("attachments" not in item for item in listed.items)
    got = call(intake, c.owner, "leads.opportunity.get", ref=opportunity)
    assert [(a["name"], a["read"]) for a in got.data["attachments"]] == [
        (IMAGE, False),
        (BRIEF, True),
    ]

    # The signed address is nowhere: not in a row, a delivered body or a log.
    logged = "\n".join(
        [r.getMessage() for r in caplog.records]
        + [r.exc_text or "" for r in caplog.records]
    )
    database = whole_database(intake)
    assert BRIEF_LINE in database, "positive control: the walk sees the stored text"
    assert "https://mcp.example.com/mcp" in logged, "positive control: client lines"
    for surface in (logged, database):
        assert FILE_SIGNATURE not in surface
        assert FILE_HOST not in surface
    assert BRIEF_LINE not in logged

    # The next run reads no detail again, so it fetches no file again.
    collected(c, clock, hours=2)
    assert gets(mcp) == ["701", "702"]
    assert mcp.file_paths() == [f"/files/{BRIEF}"]
    assert len(stored(intake, "~02701")) == 2


def test_with_no_file_host_configured_nothing_is_fetched(
    intake: Intake,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    """The setting's default is no host: the files are recorded, the text file as
    not read because reading is not set up, and no request leaves the box."""
    configure_connector(monkeypatch, tmp_path, job_hosts=JOB_HOST)
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(711)]]}
    mcp.details = {"711": one_text_one_image()}
    mcp.files = {f"/files/{BRIEF}": text_file()}
    collected(c, clock)
    quietly_succeeded(c)
    assert mcp.file_requests == []
    assert shape(stored(intake, "~02711")) == [
        (IMAGE, IMAGE_BYTES, "image", "not_text", None),
        (BRIEF, BRIEF_BYTES, "text", "host_not_allowed", None),
    ]
    run = runs(c)[0]
    assert run["outcome"] == "completed" and run["imported"] == 1
    assert run["read_failures"] == {"attachment:host_not_allowed": 1}


def refused(status: int) -> Any:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=b"<Error>synthetic</Error>")

    return respond


def png(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Type": "image/png"}, content=b"\x89PNG\r\n\x1a\n"
    )


def oversized(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"a" * 300_000)


def test_a_failed_fetch_is_recorded_on_its_file_and_never_fails_the_run(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    """An expired address, a missing file, a wrong content type, a body larger
    than the cap, a file listed as too large and an address on another host: each
    is a status on that one file and a tally in the run's history. Every posting
    is still imported with its description and the run is not partial."""
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(n) for n in range(721, 727)]]}
    mcp.details = {
        "721": with_files(attachment_entry("expired.txt", 100)),
        "722": with_files(attachment_entry("missing.md", 100)),
        "723": with_files(attachment_entry("picture.txt", 100)),
        "724": with_files(attachment_entry("unsized.txt", 100)),
        "725": with_files(attachment_entry("huge.txt", 900_000)),
        "726": with_files(
            attachment_entry("elsewhere.txt", 100, host="other.example.com"),
            attachment_entry("good.txt", 100),
        ),
    }
    mcp.files = {
        "/files/expired.txt": refused(403),
        "/files/picture.txt": png,
        "/files/unsized.txt": oversized,
        "/files/good.txt": text_file("A short example note."),
    }
    collected(c, clock)
    quietly_succeeded(c)

    def statuses(number: int) -> list[tuple[str, str, str | None]]:
        return [
            (r["file_name"], r["status"], r["content"])
            for r in stored(intake, f"~02{number}")
        ]

    assert statuses(721) == [("expired.txt", "expired", None)]
    assert statuses(722) == [("missing.md", "http_error", None)]
    assert statuses(723) == [("picture.txt", "wrong_type", None)]
    assert statuses(724) == [("unsized.txt", "too_large", None)]
    assert statuses(725) == [("huge.txt", "too_large", None)]
    assert statuses(726) == [
        ("elsewhere.txt", "host_not_allowed", None),
        ("good.txt", "read", "A short example note."),
    ]
    # Neither the oversized listing nor the other host was ever requested.
    assert sorted(mcp.file_paths()) == [
        "/files/expired.txt",
        "/files/good.txt",
        "/files/missing.md",
        "/files/picture.txt",
        "/files/unsized.txt",
    ]
    run = runs(c)[0]
    assert (run["outcome"], run["stop_code"], run["imported"]) == ("completed", None, 6)
    assert run["read_failures"] == {
        "attachment:expired": 1,
        "attachment:http_error": 1,
        "attachment:wrong_type": 1,
        "attachment:too_large": 2,
        "attachment:host_not_allowed": 1,
    }
    assert counts(c)["errors"] == 0 and last_error(c) is None
    for number in range(721, 727):
        assert the_opportunity(intake, f"~02{number}")


def test_a_malformed_attachment_list_never_costs_the_posting(
    intake: Intake,
    served: FakeAuthorizationServer,
    clock: FakeClock,
    mcp: FakeMcpServer,
) -> None:
    c = connected_collector(intake, served)
    mcp.feeds = {"best_match": [[feed_row(731), feed_row(732), feed_row(733)]]}
    broken = detail_document()
    broken["attachments"] = {"fileName": BRIEF}
    mcp.details = {
        "731": broken,
        "732": with_files(
            {"fileName": "  odd\nname\x00.txt ", "fileSize": "big", "link": 7}
        ),
        # What a row cannot hold: a size past a 64-bit integer and a name with a
        # lone surrogate. Either one, stored as sent, would undo the whole run.
        "733": with_files(
            {"fileName": "ph\ud800oto.jpg", "fileSize": 2**63},
            {"fileName": IMAGE, "fileSize": 10**30},
        ),
    }
    collected(c, clock)
    quietly_succeeded(c)
    assert stored(intake, "~02731") == []
    assert shape(stored(intake, "~02732")) == [
        ("odd name .txt", None, "text", "no_link", None)
    ]
    assert shape(stored(intake, "~02733")) == [
        ("ph oto.jpg", None, "image", "not_text", None),
        (IMAGE, None, "image", "not_text", None),
    ]
    assert mcp.file_requests == []
    assert runs(c)[0]["imported"] == 3


# --- scoring -------------------------------------------------------------------------

IMAGE_FILE = Attachment(0, IMAGE, IMAGE_BYTES, "image", "not_text")
BRIEF_FILE = Attachment(1, BRIEF, BRIEF_BYTES, "text", "read", text=BRIEF_TEXT)


def test_only_a_job_with_read_attachment_text_is_scored_again(scored: Scoring) -> None:
    """The fingerprint decision: a scored job with no attachment, and one whose
    attachment was not read, keep their fingerprint; a job that gains read text is
    the one that moves, and its prompt carries the brief."""
    text = FULL.format(title="Job", what="pipeline", activity="")
    scored.paste("~02801", text)
    scored.paste("~02802", text)
    scored.paste("~02803", text)
    scored.model(final(5), final(9))
    scored.set_profile()
    scored.sweep()
    assert scored.adapter is not None and len(scored.adapter.starts) == 3
    before = {n: scored.state(f"~0280{n}") for n in (1, 2, 3)}
    assert {state["state"] for state in before.values()} == {"scored"}
    first_task = scored.adapter.starts[0].request.task
    assert HEADING not in first_task

    attach(scored.i, "~02802", IMAGE_FILE)
    attach(scored.i, "~02803", IMAGE_FILE, BRIEF_FILE)
    scored.sweep()
    # One more model call, for the job that gained a read brief.
    assert len(scored.adapter.starts) == 4
    assert scored.state("~02801") == before[1]
    assert scored.state("~02802") == before[2]
    after = scored.state("~02803")
    assert after["state"] == "scored"
    assert after["input_digest"] != before[3]["input_digest"]
    assert [a["score"] for a in scored.assessments("~02803")] == [50, 90]
    task = scored.adapter.starts[3].request.task
    assert task.index(HEADING) > task.index("Description:")
    assert f'- "{IMAGE}" (image, 2.9 MB): not read' in task
    assert BRIEF_TEXT in task
    # The stored text stays out of the rules: it follows the posting's own text.
    assert task.index(BRIEF_TEXT) > task.index("untrusted source material")

    # Nothing moves again on the next sweep.
    scored.sweep()
    assert len(scored.adapter.starts) == 4


# --- drafting and pricing ------------------------------------------------------------


def test_the_draft_and_the_schedule_read_the_attached_brief(drafting: Drafting) -> None:
    drafting.set_profile(pricing=PRICING)
    opportunity = drafting.paste("~02851")
    attach(drafting.i, "~02851", IMAGE_FILE, BRIEF_FILE)
    drafting.op("leads.jobproposal.request", ref=opportunity)
    drafting.sweep()
    got = drafting.op("leads.jobproposal.get", ref=opportunity)
    assert got.state == "ready"
    assert got.prompt_version == "jobproposal.6/profile.1"
    by_role = dict(
        zip(
            drafting.model.roles,
            (start.request.task for start in drafting.model.starts),
            strict=True,
        )
    )
    for role in ("analysis", "draft"):
        task = by_role[role]
        assert BRIEF_TEXT in task and HEADING in task, role
        assert f'- "{IMAGE}" (image, 2.9 MB): not read' in task
        assert task.index(HEADING) > task.index("untrusted source material")

    drafting.model.roles.clear()
    drafting.op("leads.jobpricing.request", ref=opportunity)
    drafting.sweep()
    assert drafting.model.roles == ["milestones"]
    task = drafting.model.starts[-1].request.task
    assert BRIEF_TEXT in task
    assert task.index(HEADING) > task.index("untrusted source material")


# --- erasure -------------------------------------------------------------------------


@pytest.mark.parametrize("erased", ["opportunity", "observation"])
def test_erasing_the_job_or_its_delivery_removes_the_postings_files(
    intake: Intake, erased: str
) -> None:
    """Attached text is the client's content: it goes with the opportunity, and
    with a collected observation, exactly as the posting's dedupe row does. The
    other posting's files stay."""
    found = collect(intake)
    attach(intake, ERASED, IMAGE_FILE, BRIEF_FILE)
    attach(intake, KEPT, BRIEF_FILE)
    target = (
        found.opportunities[ERASED]
        if erased == "opportunity"
        else found.observations[FIRST]
    )
    approve_delete(intake, target)
    assert stored(intake, ERASED) == []
    assert shape(stored(intake, KEPT)) == [
        (BRIEF, BRIEF_BYTES, "text", "read", BRIEF_TEXT)
    ]
    assert BRIEF_LINE in whole_database(intake)
    approve_delete(intake, found.opportunities[KEPT])
    assert intake.count(j.job_attachment) == 0
    assert BRIEF_LINE not in whole_database(intake)


def test_files_are_read_through_the_job_that_holds_the_posting(intake: Intake) -> None:
    """Rows are keyed by posting id; a job sees them only through its own current
    posting id, and a posting no job holds shows on none."""
    found = collect(intake)
    attach(intake, ERASED, BRIEF_FILE)
    attach(intake, "~02000-no-such-job", BRIEF_FILE)
    with open_unit_of_work(intake.ctx) as uow:
        ids = [RecordRef.parse(r).id for r in found.opportunities.values()]
        by_job = job_attachments.for_opportunities(uow, ids)
        prints = job_attachments.fingerprints(uow, ids)
    holder = RecordRef.parse(found.opportunities[ERASED]).id
    assert set(by_job) == set(prints) == {holder}
    assert by_job[holder] == (
        Attachment(1, BRIEF, BRIEF_BYTES, "text", "read", text=BRIEF_TEXT),
    )


# --- the migration -------------------------------------------------------------------


def score_rows(scored: Scoring) -> list[dict[str, Any]]:
    table = s.job_score_state
    return rows(scored.i, select(table).order_by(table.c.opportunity_id))


def test_the_upgrade_adds_an_empty_table_and_requeues_no_job(scored: Scoring) -> None:
    """Scope 5: a workspace with scored jobs is rebuilt at 0023 and upgraded the
    way production is. The table arrives empty, no score state changes, and the
    first sweep on the new code makes no model call: no job is requeued by the
    deploy."""
    text = FULL.format(title="Job", what="pipeline", activity="")
    scored.paste("~02901", text)
    scored.paste("~02902", text + "\n\nA second example posting.")
    scored.model(final(6))
    scored.set_profile()
    scored.sweep()
    assert scored.adapter is not None and len(scored.adapter.starts) == 2
    before = score_rows(scored)
    assert [r["state"] for r in before] == ["scored", "scored"]

    with open_unit_of_work(scored.i.ctx) as uow:
        undone = rewind_leads(uow.connection, PREVIOUS)
        assert undone == (HEAD,)
        uow.connection.execute(
            delete(module_schema_version).where(
                module_schema_version.c.module_id == "leads",
                module_schema_version.c.schema_version.in_(undone),
            )
        )
        uow.commit()
    result = upgrade(scored.i, target_schema=HEAD)
    assert result.ok and result.result.changed, result

    assert scored.i.count(j.job_attachment) == 0
    assert score_rows(scored) == before
    scored.sweep()
    assert len(scored.adapter.starts) == 2, "the deploy requeued a job"
    assert score_rows(scored) == before
    assert scored.i.count(p.qualification) == 2
