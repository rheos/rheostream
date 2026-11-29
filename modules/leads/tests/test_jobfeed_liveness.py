"""The open-job checks (#653): the state a detail read carries, the day's budget, and
the sweep's reads, stops and refusals. No database."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from rheo_leads.jobfeed.liveness import runs_left_today, sweep, sweep_budget
from rheo_leads.jobfeed.normalize import posting_state
from rheo_leads.jobfeed.upstream import RunCut, Upstream, UpstreamFailure


def detail(status: object = "ACTIVE", *, ok: bool = True) -> dict[str, Any]:
    posting: dict[str, Any] = {"id": "1", "content": {"description": "x"}}
    if status is not None:
        posting["workFlowState"] = {"status": status, "closeResult": "2"}
    return {
        "status": "ok" if ok else "error",
        "data": {"marketplaceJobPosting": posting},
    }


def test_the_closed_status_is_closed_and_any_other_status_is_open() -> None:
    assert posting_state(detail("CLOSED")) == "closed"
    assert posting_state(detail("ACTIVE")) == "open"
    assert posting_state(detail("OPEN")) == "open"
    # Only the exact value: a lower-case or padded one is some other state.
    assert posting_state(detail("closed")) == "open"


@pytest.mark.parametrize(
    "document",
    [
        detail(None),
        detail(""),
        detail(5),
        detail("CLOSED", ok=False),
        {"status": "ok"},
        {"status": "ok", "data": {"marketplaceJobPosting": {"workFlowState": []}}},
        None,
        "CLOSED",
    ],
)
def test_a_read_without_a_state_says_nothing(document: object) -> None:
    assert posting_state(document) is None


def test_runs_left_count_the_two_hour_slots_before_midnight_utc() -> None:
    assert runs_left_today(datetime(2026, 11, 29, 0, 50, tzinfo=UTC)) == 11
    assert runs_left_today(datetime(2026, 11, 29, 21, 50, tzinfo=UTC)) == 1
    assert runs_left_today(datetime(2026, 11, 29, 23, 50, tzinfo=UTC)) == 0


def test_the_budget_keeps_a_reserve_for_the_runs_still_to_come() -> None:
    late = datetime(2026, 11, 29, 23, 50, tzinfo=UTC)
    early = datetime(2026, 11, 29, 0, 50, tzinfo=UTC)
    assert (
        sweep_budget(allowance=400, spent_today=90, reserved_per_run=25, now=late)
        == 310
    )
    # 11 runs to come keep 275 back.
    assert (
        sweep_budget(allowance=400, spent_today=10, reserved_per_run=25, now=early)
        == 115
    )
    assert (
        sweep_budget(allowance=400, spent_today=390, reserved_per_run=25, now=early)
        == 0
    )
    assert sweep_budget(allowance=0, spent_today=0, reserved_per_run=0, now=late) == 0


class Stub:
    """An upstream answering ``get`` from a script, one entry per posting id."""

    def __init__(self, answers: Mapping[str, object]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def find_jobs(
        self, action: str, org_uid: str, params: Mapping[str, object], **_: object
    ) -> dict[str, object]:
        assert action == "get" and org_uid == "org"
        posting_id = str(params["id"])
        self.asked.append(posting_id)
        answer = self.answers[posting_id]
        if isinstance(answer, BaseException):
            raise answer
        return cast(dict[str, object], answer)


def run(
    stub: Stub, ids: list[str], *, budget: int = 10, ok_before: bool = False
) -> Any:
    return sweep(
        cast(Upstream, stub),
        ids,
        "org",
        budget=budget,
        deadline=1e9,
        read_ok_before=ok_before,
    )


def refusal(code: str = "PERMISSION") -> UpstreamFailure:
    return UpstreamFailure("tool_error", tool_code=code)


def test_reads_sort_postings_into_open_closed_and_unknown() -> None:
    stub = Stub({"a": detail("ACTIVE"), "b": detail("CLOSED"), "c": detail(None)})
    result = run(stub, ["a", "b", "c"])
    assert (result.reads, result.open, result.closed, result.unknown) == (
        3,
        {"a"},
        {"b"},
        1,
    )
    assert result.stop is None and not result.refused


def test_the_budget_caps_the_reads() -> None:
    stub = Stub({k: detail() for k in "abc"})
    assert run(stub, ["a", "b", "c"], budget=2).reads == 2
    assert stub.asked == ["a", "b"]
    assert run(Stub({}), ["a"], budget=0).reads == 0


def test_a_refusal_stops_the_sweep_and_counts_only_after_a_success() -> None:
    stub = Stub({"a": detail(), "b": refusal(), "c": detail()})
    result = run(stub, ["a", "b", "c"])
    assert stub.asked == ["a", "b"]
    assert result.refused == {"b"} and result.stop == "check:tool_error:PERMISSION"
    # First read refused, nothing succeeded yet: likely the throttle, so not counted.
    first = run(Stub({"b": refusal(), "c": detail()}), ["b", "c"])
    assert not first.refused and first.reads == 1
    # A discovery read that succeeded earlier in the run counts as the success.
    earlier = run(Stub({"b": refusal()}), ["b"], ok_before=True)
    assert earlier.refused == {"b"}


@pytest.mark.parametrize("code", ["UPSTREAM", "JOB_BROWSE_COOLDOWN", None])
def test_other_failures_stop_without_counting_against_the_posting(
    code: str | None,
) -> None:
    stub = Stub(
        {"a": detail(), "b": refusal(code) if code else UpstreamFailure("unavailable")}
    )
    result = run(stub, ["a", "b", "c"])
    assert not result.refused and result.stop is not None and result.reads == 2


def test_a_read_without_a_state_is_not_a_success_for_refusals() -> None:
    stub = Stub({"a": detail(None), "b": refusal()})
    assert not run(stub, ["a", "b"]).refused


def test_the_deadline_cuts_the_sweep_quietly() -> None:
    result = run(Stub({"a": detail(), "b": RunCut()}), ["a", "b", "c"])
    assert result.cut and result.stop is None and result.open == {"a"}


def test_a_refused_credential_is_raised() -> None:
    with pytest.raises(UpstreamFailure):
        run(Stub({"a": UpstreamFailure("unauthorized", terminal=True)}), ["a"])


def test_reads_that_say_nothing_are_reported_as_attempted() -> None:
    stub = Stub({"a": detail(None), "b": refusal()})
    result = run(stub, ["a", "b"])
    assert result.attempted == {"a", "b"} and not result.refused


def test_a_refusal_past_the_countable_reads_is_only_attempted() -> None:
    stub = Stub({"a": detail(), "b": detail(), "c": refusal()})
    late = sweep(
        cast(Upstream, stub),
        ["a", "b", "c"],
        "org",
        budget=10,
        deadline=1e9,
        read_ok_before=False,
        countable=2,
    )
    assert not late.refused and late.attempted == {"c"}
    early = sweep(
        cast(Upstream, Stub({"a": detail(), "c": refusal()})),
        ["a", "c"],
        "org",
        budget=10,
        deadline=1e9,
        read_ok_before=False,
        countable=2,
    )
    assert early.refused == {"c"}
