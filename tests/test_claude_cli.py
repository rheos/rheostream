"""ClaudeCliRuntime start/poll, stdin document, and secret-resolution seams.

Adapter unit tests point ``runtime.claude_cli.executable`` at stub scripts under
``tmp_path``. They never invoke a host-PATH ``claude``.
"""

from __future__ import annotations

import ast
import hashlib
import json
import stat
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from harness import isolate_rheo_environment
from rheo_app_worker.main import ADAPTERS, main, refuse_misconfigured_login
from rheo_contracts import (
    Actor,
    ActorKind,
    AdapterSpawn,
    Audience,
    AudienceKind,
    ContextItem,
    ContextPurpose,
    ContextTier,
    Isolation,
    RuntimeLimits,
    RuntimeRequest,
    StructuredOutput,
    TextOutput,
    UsageEvent,
    UsageKind,
    UsageReporting,
)
from rheo_runtimes.claude_cli import (
    CLAUDE_CLI_OAUTH_SCOPE_PREFIXES,
    CLAUDE_CLI_SCOPE_COMPONENT,
    CLAUDE_CLI_SCOPE_PREFIXES,
    POLL_WAIT_SECONDS,
    ClaudeCliRuntime,
    stdin_document,
)

_OPERATION_ID = UUID("018f6b2e-8c1a-7d3e-9a4b-1c2d3e4f5a6b")
_WORKSPACE_ID = UUID("018f6b2f-0000-7000-8000-000000000001")
_ACTOR_ID = UUID("018f6b2f-0000-7000-8000-000000000002")
_AUDIENCE_ID = UUID("018f6b2f-0000-7000-8000-000000000003")
_TASK = "UNIQUE_TASK_TEXT_FOR_ARGV"
_ITEM_A = "UNIQUE_ITEM_ALPHA"
_ITEM_B = "UNIQUE_ITEM_BRAVO"
_API_SECRET = "sk-ant-test-not-a-real-key"
_OAUTH_SECRET = "sk-ant-oat-test-not-a-real-token"
_CREDENTIAL_VARIABLES = frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"})
_RUNTIMES_SRC = (
    Path(__file__).resolve().parents[1] / "runtimes" / "src" / "rheo_runtimes"
)

_CAPTURE_STUB = """#!/usr/bin/env python3
import hashlib
import json
import os
import sys
from pathlib import Path

stdin = sys.stdin.read()
Path("stdin.txt").write_text(stdin)
Path("argv.json").write_text(json.dumps(sys.argv))
Path("env_names.txt").write_text("\\n".join(sorted(os.environ)))
Path("fixed_env.json").write_text(json.dumps({
    name: os.environ.get(name)
    for name in ("DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
}))
key = os.environ.get("ANTHROPIC_API_KEY", "")
Path("api_key_sha256.txt").write_text(
    hashlib.sha256(key.encode()).hexdigest() if key else ""
)
oauth = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
Path("oauth_token_sha256.txt").write_text(
    hashlib.sha256(oauth.encode()).hexdigest() if oauth else ""
)
payload = Path("result.json")
if payload.is_file():
    sys.stdout.write(payload.read_text())
    if not payload.read_text().endswith("\\n"):
        sys.stdout.write("\\n")
else:
    sys.stdout.write(
        '{"type": "result", "session_id": "sess-capture", "result": "ok"}\\n'
    )
sys.stdout.flush()
"""

_HANG_STUB = """#!/usr/bin/env python3
import time
time.sleep(3600)
"""

_TRUNCATED_STUB = """#!/usr/bin/env python3
print('{"type": "assistant", "message": "partial"}')
print("not-json")
"""

_AUTH_STUB = """#!/usr/bin/env python3
print(
    '{"type": "result", "is_error": true, "result": "authentication_failed"}'
)
"""

_DENIED_STUB = """#!/usr/bin/env python3
print('{"type": "result", "is_error": true, "result": "tool_denied"}')
"""

# The executable's own shape when the subscription's limit refuses the run (#376):
# ``subtype`` says success, the prose names the limit, the status is 429.
_USAGE_LIMIT_STUB = """#!/usr/bin/env python3
print(
    '{"type": "result", "subtype": "success", "is_error": true, '
    '"api_error_status": 429, '
    '"result": "You have hit your weekly limit, resets 1am (UTC)"}'
)
"""

_SERVER_ERROR_STUB = """#!/usr/bin/env python3
print(
    '{"type": "result", "is_error": true, "api_error_status": 500, '
    '"result": "API Error: 500"}'
)
"""


def _write_stub(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


def _request(
    *,
    context: bool = False,
    output: TextOutput | StructuredOutput | None = None,
    tools: list[str] | None = None,
) -> RuntimeRequest:
    items = []
    if context:
        items = [
            ContextItem(ref="note:a", tier=ContextTier.INTERNAL, text=_ITEM_A),
            ContextItem(ref="note:b", tier=ContextTier.INTERNAL, text=_ITEM_B),
        ]
    return RuntimeRequest(
        operation_id=_OPERATION_ID,
        actor=Actor(kind=ActorKind.ACCOUNT, id=_ACTOR_ID),
        workspace_id=_WORKSPACE_ID,
        audience=Audience(kind=AudienceKind.JOB, id=_AUDIENCE_ID),
        purpose=ContextPurpose.RESPOND,
        task=_TASK,
        context_items=items,
        permitted_tools=tools or ["core.note.get"],
        output=output or TextOutput(),
        requirements=[],
        limits=RuntimeLimits(deadline_seconds=60, max_iterations=7),
        continuation=None,
        credential_slot="model",
        runtime_id="claude_cli",
        model_id="sonnet",
    )


def _spawn(
    tmp_path: Path,
    *,
    native_handle: str | None = None,
    model_override: str | None = None,
    disable_builtin_tools: bool | None = None,
) -> AdapterSpawn:
    work_dir = tmp_path / "work"
    config_dir = tmp_path / "config-dir"
    work_dir.mkdir()
    config_dir.parent.mkdir(parents=True, exist_ok=True)
    fields: dict[str, Any] = {
        "mcp_url": "http://127.0.0.1:8080/mcp",
        "run_token": "rheo_runtime_test_token",
        "work_dir": str(work_dir),
        "config_dir": str(config_dir),
        "native_handle": native_handle,
    }
    # The new fields reach the constructor only when a test sets them, so the
    # default spawn is built exactly as every pre-existing caller builds it
    # and a set value still goes through validation.
    if model_override is not None:
        fields["model_override"] = model_override
    if disable_builtin_tools is not None:
        fields["disable_builtin_tools"] = disable_builtin_tools
    return AdapterSpawn(**fields)


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    executable: Path,
    kind: str = "login",
    seed: Path | None = None,
    credential_ref: str = "",
    account_id: str = "018f6b2f-0000-7000-8000-000000000099",
) -> None:
    isolate_rheo_environment(monkeypatch, tmp_path / "data-root")
    monkeypatch.setenv("RHEO__runtime__claude_cli__executable", str(executable))
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_kind", kind)
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_account_id", account_id)
    if seed is not None:
        monkeypatch.setenv("RHEO__runtime__claude_cli__login_seed_dir", str(seed))
    if credential_ref:
        monkeypatch.setenv("RHEO__runtime__claude_cli__credential_ref", credential_ref)


def _fill_seed(path: Path, *, marker: str = "seed-login") -> Path:
    path.mkdir(parents=True)
    (path / "credentials").write_text(marker)
    return path


# How long a helper waits for the stub to reach its terminal event. The stubs answer in
# milliseconds and the helpers return as soon as they do, so a generous bound costs a
# passing test nothing; a 2 s bound failed under load (#512). ``poll`` itself blocks up
# to ``POLL_WAIT_SECONDS`` between events, so the loops do not spin.
TERMINAL_WAIT_SECONDS = 30.0


def drain_until_terminal(
    handle: object, *, timeout: float = TERMINAL_WAIT_SECONDS
) -> object:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        event = handle.poll()  # type: ignore[attr-defined]
        if event is not None:
            last = event
            if event.type in {"failure", "final_output", "cancelled"}:
                return event
        elif handle.finished():  # type: ignore[attr-defined]
            if last is not None:
                return last
            raise AssertionError("handle finished without a terminal event")
    raise AssertionError(f"no terminal event before timeout; last={last!r}")


def test_capabilities_match_the_advisory_vector() -> None:
    caps = ClaudeCliRuntime().capabilities()
    assert caps.tool_calling is True
    assert caps.structured_output is True
    assert caps.streaming is True
    assert caps.continuation is True
    assert caps.cancellation is True
    assert caps.usage_reporting is UsageReporting.EXACT
    assert caps.isolation is Isolation.ADVISORY


def test_stdin_document_is_task_then_items_with_blank_lines() -> None:
    request = _request(context=True)
    document = stdin_document(request)
    assert document == f"{_TASK}\n\n{_ITEM_A}\n\n{_ITEM_B}"
    empty = stdin_document(_request(context=False))
    assert empty == _TASK


def test_capture_stub_writes_stdin_and_keeps_task_off_argv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    handle = ClaudeCliRuntime().start(_request(context=True), spawn=spawn)
    event = drain_until_terminal(handle)
    assert event.type == "final_output"
    assert event.text == "ok"
    assert handle.native_handle == "sess-capture"
    work = Path(spawn.work_dir)
    stdin = (work / "stdin.txt").read_text()
    assert _TASK in stdin
    assert _ITEM_A in stdin
    assert _ITEM_B in stdin
    argv = json.loads((work / "argv.json").read_text())
    joined = " ".join(argv)
    assert _TASK not in joined
    assert _ITEM_A not in joined
    assert _ITEM_B not in joined
    assert "--model" not in argv
    assert argv[1:6] == [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
    ]
    assert "7" in argv
    assert "--mcp-config" in argv
    assert "--resume" not in argv
    mcp_path = work / "mcp.json"
    mcp = mcp_path.read_text()
    assert spawn.mcp_url in mcp
    assert spawn.run_token in mcp
    assert stat.S_IMODE(mcp_path.stat().st_mode) == 0o600
    env_names = (work / "env_names.txt").read_text().splitlines()
    assert "ANTHROPIC_API_KEY" not in env_names
    assert "CLAUDE_CONFIG_DIR" in env_names
    assert "HOME" in env_names


def test_resume_uses_spawn_native_handle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path, native_handle="cli-session-99")
    handle = ClaudeCliRuntime().start(_request(), spawn=spawn)
    drain_until_terminal(handle)
    argv = json.loads((Path(spawn.work_dir) / "argv.json").read_text())
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "cli-session-99"


def _captured_argv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    native_handle: str | None = None,
    model_override: str | None = None,
    disable_builtin_tools: bool | None = None,
) -> list[str]:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(
        tmp_path,
        native_handle=native_handle,
        model_override=model_override,
        disable_builtin_tools=disable_builtin_tools,
    )
    handle = ClaudeCliRuntime().start(_request(), spawn=spawn)
    assert drain_until_terminal(handle).type == "final_output"
    argv: list[str] = json.loads((Path(spawn.work_dir) / "argv.json").read_text())
    return argv


def test_default_spawn_leaves_both_new_fields_off() -> None:
    spawn = AdapterSpawn(
        mcp_url="http://127.0.0.1:8080/mcp",
        run_token="rheo_runtime_test_token",
        work_dir="/tmp/example-work",
        config_dir="/tmp/example-config",
        native_handle=None,
    )
    assert spawn.model_override is None
    assert spawn.disable_builtin_tools is False


def test_default_spawn_emits_neither_model_nor_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(monkeypatch, tmp_path)
    work = tmp_path / "work"
    assert argv[1:] == [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "7",
        "--mcp-config",
        str(work / "mcp.json"),
        "--allowedTools",
        "core.note.get",
    ]
    assert "--model" not in argv
    assert "--tools" not in argv
    # The request's own model_id is still ignored, as before.
    assert "sonnet" not in argv


def test_model_override_appends_the_exact_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(monkeypatch, tmp_path, model_override="haiku-example")
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "haiku-example"
    assert "--tools" not in argv


def test_empty_model_override_emits_no_model_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(monkeypatch, tmp_path, model_override="")
    assert "--model" not in argv


def test_disable_builtin_tools_false_emits_no_tools_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(monkeypatch, tmp_path, disable_builtin_tools=False)
    assert "--tools" not in argv
    assert "--model" not in argv


def test_disable_builtin_tools_appends_tools_then_empty_string(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(monkeypatch, tmp_path, disable_builtin_tools=True)
    assert argv.count("--tools") == 1
    assert argv[argv.index("--tools") + 1] == ""
    assert "--model" not in argv
    # --allowedTools is untouched; --tools is a separate, additional flag.
    assert argv[argv.index("--allowedTools") + 1] == "core.note.get"


def test_both_new_flags_sit_after_allowed_tools_and_before_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    argv = _captured_argv(
        monkeypatch,
        tmp_path,
        native_handle="cli-session-42",
        model_override="haiku-example",
        disable_builtin_tools=True,
    )
    allowed = argv.index("--allowedTools")
    assert argv[allowed + 2 :] == [
        "--model",
        "haiku-example",
        "--tools",
        "",
        "--resume",
        "cli-session-42",
    ]
    assert argv[1:6] == [
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
    ]


def test_empty_login_seed_is_credential_invalid_and_does_not_write_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    empty_seed = tmp_path / "empty-seed"
    empty_seed.mkdir()
    _configure(monkeypatch, tmp_path, executable=stub, seed=empty_seed)
    spawn = _spawn(tmp_path)
    handle = ClaudeCliRuntime().start(_request(), spawn=spawn)
    event = drain_until_terminal(handle)
    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"
    assert not Path(spawn.config_dir).exists()
    assert not (Path(spawn.work_dir) / "argv.json").exists()


def test_missing_login_seed_is_credential_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(monkeypatch, tmp_path, executable=stub, seed=tmp_path / "no-such-seed")
    spawn = _spawn(tmp_path)
    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))
    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"


def test_second_login_start_does_not_recopy_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed", marker="original")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    runtime = ClaudeCliRuntime()
    drain_until_terminal(runtime.start(_request(), spawn=spawn))
    copied = Path(spawn.config_dir) / "credentials"
    assert copied.read_text() == "original"
    (Path(spawn.config_dir) / "projects").mkdir()
    (seed / "credentials").write_text("updated-seed")
    (seed / "extra").write_text("new-file")
    drain_until_terminal(runtime.start(_request(), spawn=spawn))
    assert copied.read_text() == "original"
    assert not (Path(spawn.config_dir) / "extra").exists()


def test_api_key_resolves_into_child_env_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind="api_key",
        credential_ref="secret://env/RHEO_ANTHROPIC_API_KEY",
    )
    monkeypatch.setenv("RHEO_ANTHROPIC_API_KEY", _API_SECRET)
    spawn = _spawn(tmp_path)
    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))
    assert event.type == "final_output"
    work = Path(spawn.work_dir)
    digest = (work / "api_key_sha256.txt").read_text()
    assert digest == hashlib.sha256(_API_SECRET.encode()).hexdigest()
    argv = json.loads((work / "argv.json").read_text())
    assert _API_SECRET not in json.dumps(argv)
    assert _API_SECRET not in (work / "stdin.txt").read_text()
    assert _API_SECRET not in (work / "mcp.json").read_text()
    assert Path(spawn.config_dir).is_dir()
    assert list(Path(spawn.config_dir).iterdir()) == []
    assert CLAUDE_CLI_SCOPE_COMPONENT == "runtime.claude_cli"
    assert "secret://env/RHEO_ANTHROPIC_API_KEY" in CLAUDE_CLI_SCOPE_PREFIXES


@pytest.mark.parametrize(
    ("kind", "credential_ref", "secret", "variable", "digest_file"),
    [
        (
            "api_key",
            "secret://file/runtime/claude-cli/api-key",
            _API_SECRET,
            "ANTHROPIC_API_KEY",
            "api_key_sha256.txt",
        ),
        (
            "oauth_token",
            "secret://file/runtime/claude-cli/oauth-token",
            _OAUTH_SECRET,
            "CLAUDE_CODE_OAUTH_TOKEN",
            "oauth_token_sha256.txt",
        ),
    ],
)
def test_file_secret_resolves_into_the_expected_child_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    credential_ref: str,
    secret: str,
    variable: str,
    digest_file: str,
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind=kind,
        credential_ref=credential_ref,
    )
    secret_path = (
        tmp_path
        / "data-root"
        / "secrets"
        / credential_ref.removeprefix("secret://file/")
    )
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    secret_path.write_text(secret)
    secret_path.chmod(0o600)
    spawn = _spawn(tmp_path)

    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))

    assert event.type == "final_output"
    work = Path(spawn.work_dir)
    assert (work / digest_file).read_text() == hashlib.sha256(
        secret.encode()
    ).hexdigest()
    env_names = set((work / "env_names.txt").read_text().splitlines())
    assert env_names & _CREDENTIAL_VARIABLES == {variable}


def test_a_replaced_token_file_reaches_the_next_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The flagship's account switcher (rheos/reauth-web) relies on this: it moves
    the deployment to another Claude account by replacing the token file, with no
    restart, and the next run must pick the new token up (issue #596)."""
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    credential_ref = "secret://file/runtime/claude-cli/oauth-token"
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind="oauth_token",
        credential_ref=credential_ref,
    )
    secret_path = (
        tmp_path
        / "data-root"
        / "secrets"
        / credential_ref.removeprefix("secret://file/")
    )
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    runtime = ClaudeCliRuntime()
    digests = []
    for name, token in (("first", _OAUTH_SECRET), ("second", "sk-ant-oat-test-other")):
        # Replace the way the switcher does: a new file renamed over the old one.
        staged = secret_path.with_name("oauth-token.tmp")
        staged.write_text(token)
        staged.chmod(0o600)
        staged.replace(secret_path)
        (tmp_path / name).mkdir()
        spawn = _spawn(tmp_path / name)
        event = drain_until_terminal(runtime.start(_request(), spawn=spawn))
        assert event.type == "final_output"
        digests.append((Path(spawn.work_dir) / "oauth_token_sha256.txt").read_text())

    assert digests == [
        hashlib.sha256(_OAUTH_SECRET.encode()).hexdigest(),
        hashlib.sha256(b"sk-ant-oat-test-other").hexdigest(),
    ]


def test_empty_api_key_ref_is_credential_invalid_before_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(
        monkeypatch, tmp_path, executable=stub, kind="api_key", credential_ref=""
    )
    spawn = _spawn(tmp_path)
    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))
    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"
    assert not (Path(spawn.work_dir) / "argv.json").exists()


# --- oauth_token: a `claude setup-token` token on the operator's subscription ---------


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("login", frozenset()),
        ("api_key", frozenset({"ANTHROPIC_API_KEY"})),
        ("oauth_token", frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})),
    ],
)
def test_the_child_sees_exactly_its_kinds_one_credential_variable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    expected: frozenset[str],
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    refs = {
        "login": "",
        "api_key": "secret://env/RHEO_ANTHROPIC_API_KEY",
        "oauth_token": "secret://env/RHEO_CLAUDE_OAUTH_TOKEN",
    }
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind=kind,
        seed=_fill_seed(tmp_path / "seed"),
        credential_ref=refs[kind],
    )
    monkeypatch.setenv("RHEO_ANTHROPIC_API_KEY", _API_SECRET)
    monkeypatch.setenv("RHEO_CLAUDE_OAUTH_TOKEN", _OAUTH_SECRET)
    # Host decoys: the allowlist must keep both out whatever the kind.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-decoy-api-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-decoy-oauth-token")
    # A host that turns updates back on must not reach the child either.
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "0")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", raising=False)
    spawn = _spawn(tmp_path)

    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))

    assert event.type == "final_output"
    work = Path(spawn.work_dir)
    env_names = set((work / "env_names.txt").read_text().splitlines())
    assert env_names & _CREDENTIAL_VARIABLES == expected
    assert json.loads((work / "fixed_env.json").read_text()) == {
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    api_digest = (work / "api_key_sha256.txt").read_text()
    oauth_digest = (work / "oauth_token_sha256.txt").read_text()
    if kind == "api_key":
        assert api_digest == hashlib.sha256(_API_SECRET.encode()).hexdigest()
    if kind == "oauth_token":
        assert oauth_digest == hashlib.sha256(_OAUTH_SECRET.encode()).hexdigest()


def test_oauth_token_gets_an_empty_config_dir_and_no_login_seed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind="oauth_token",
        seed=_fill_seed(tmp_path / "seed", marker="must-not-be-copied"),
        credential_ref="secret://env/RHEO_CLAUDE_OAUTH_TOKEN",
    )
    monkeypatch.setenv("RHEO_CLAUDE_OAUTH_TOKEN", _OAUTH_SECRET)
    spawn = _spawn(tmp_path)

    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))

    assert event.type == "final_output"
    config_dir = Path(spawn.config_dir)
    assert config_dir.is_dir()
    assert list(config_dir.iterdir()) == []
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    work = Path(spawn.work_dir)
    assert _OAUTH_SECRET not in (work / "argv.json").read_text()
    assert _OAUTH_SECRET not in (work / "stdin.txt").read_text()
    assert _OAUTH_SECRET not in (work / "mcp.json").read_text()


@pytest.mark.parametrize(
    ("kind", "credential_ref", "variable", "value"),
    [
        (
            "oauth_token",
            "secret://env/RHEO_CLAUDE_OAUTH_TOKEN",
            "RHEO_CLAUDE_OAUTH_TOKEN",
            _OAUTH_SECRET,
        ),
        (
            "api_key",
            "secret://env/RHEO_ANTHROPIC_API_KEY",
            "RHEO_ANTHROPIC_API_KEY",
            _API_SECRET,
        ),
    ],
)
def test_a_secret_kind_removes_a_stale_login_seed_but_keeps_sessions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    credential_ref: str,
    variable: str,
    value: str,
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = tmp_path / "seed"
    (seed / ".claude").mkdir(parents=True)
    (seed / ".credentials.json").write_text("stale-login")
    (seed / ".claude" / ".credentials.json").write_text("stale-login-home")
    (seed / "settings.json").write_text("{}")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    runtime = ClaudeCliRuntime()
    # The workspace runs under login first, which copies the seed in.
    drain_until_terminal(runtime.start(_request(), spawn=spawn))
    config_dir = Path(spawn.config_dir)
    assert (config_dir / ".credentials.json").is_file()
    session = config_dir / "projects" / "p" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("native-session")

    # The deployment then switches kind; the workspace's directory stays.
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_kind", kind)
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_ref", credential_ref)
    monkeypatch.setenv(variable, value)
    for stale in ("stdin.txt", "argv.json"):
        (Path(spawn.work_dir) / stale).unlink()
    event = drain_until_terminal(runtime.start(_request(), spawn=spawn))

    assert event.type == "final_output"
    assert not (config_dir / ".credentials.json").exists()
    assert not (config_dir / ".claude" / ".credentials.json").exists()
    assert session.read_text() == "native-session"
    assert (config_dir / "settings.json").is_file()


def test_an_unknown_credential_kind_is_credential_invalid_before_any_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import rheo_runtimes.claude_cli as adapter_module

    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(monkeypatch, tmp_path, executable=stub)
    real_resolve = adapter_module.resolve

    class _UnknownKind:
        """Real settings, except a kind the schema would refuse at load."""

        def __init__(self) -> None:
            self._real = real_resolve()

        def get_str(self, key: str) -> str:
            if key == "runtime.claude_cli.credential_kind":
                return "keychain"
            return self._real.get_str(key)

    monkeypatch.setattr(adapter_module, "resolve", _UnknownKind)
    spawn = _spawn(tmp_path)

    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))

    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"
    assert not (Path(spawn.work_dir) / "argv.json").exists()
    assert not Path(spawn.config_dir).exists()


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("login", "login:018f6b2f-0000-7000-8000-000000000099"),
        ("oauth_token", "oauth_token:018f6b2f-0000-7000-8000-000000000099"),
        ("api_key", "api_key"),
    ],
)
def test_the_continuation_credential_scope_names_the_bound_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, expected: str
) -> None:
    from rheo_core.runtime.operations import _credential_scope
    from rheo_core.settings import resolve

    _configure(monkeypatch, tmp_path, executable=tmp_path / "claude", kind=kind)

    assert _credential_scope(resolve()) == expected


def test_the_oauth_scope_admits_its_own_references_and_no_wider() -> None:
    assert CLAUDE_CLI_OAUTH_SCOPE_PREFIXES == (
        "secret://file/runtime/claude-cli/",
        "secret://env/RHEO_CLAUDE_OAUTH_TOKEN",
    )
    assert "secret://env/RHEO_CLAUDE_OAUTH_TOKEN" not in CLAUDE_CLI_SCOPE_PREFIXES


@pytest.mark.parametrize(
    ("credential_ref", "env_value"),
    [
        pytest.param("", _OAUTH_SECRET, id="empty-ref"),
        pytest.param("secret://env/RHEO_CLAUDE_OAUTH_TOKEN", None, id="unset-variable"),
        pytest.param("secret://env/RHEO_CLAUDE_OAUTH_TOKEN", "", id="empty-token"),
        pytest.param(
            "secret://file/runtime/claude-cli/no-such-token", None, id="missing-file"
        ),
        pytest.param(
            "secret://env/RHEO_ANTHROPIC_API_KEY", _OAUTH_SECRET, id="api-key-variable"
        ),
        pytest.param("secret://env/RHEO_CLUSTER_DSN", _OAUTH_SECRET, id="out-of-scope"),
        pytest.param("not-a-secret-ref", _OAUTH_SECRET, id="malformed"),
    ],
)
def test_an_unusable_oauth_token_is_credential_invalid_before_any_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    credential_ref: str,
    env_value: str | None,
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind="oauth_token",
        credential_ref=credential_ref,
    )
    if env_value is not None:
        monkeypatch.setenv("RHEO_CLAUDE_OAUTH_TOKEN", env_value)
        # The api-key-variable and out-of-scope cases name a variable that holds
        # the token, so only the scope stands between it and the child.
        monkeypatch.setenv("RHEO_ANTHROPIC_API_KEY", env_value)
        monkeypatch.setenv("RHEO_CLUSTER_DSN", env_value)
    spawn = _spawn(tmp_path)
    caplog.set_level("DEBUG")

    handle = ClaudeCliRuntime().start(_request(), spawn=spawn)
    event = drain_until_terminal(handle)

    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"
    assert not (Path(spawn.work_dir) / "argv.json").exists()
    assert not Path(spawn.config_dir).exists()
    for text in (repr(event), event.detail, str(event.model_dump()), caplog.text):
        assert _OAUTH_SECRET not in text


def test_a_resolved_oauth_token_reaches_no_log_or_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _AUTH_STUB)
    _configure(
        monkeypatch,
        tmp_path,
        executable=stub,
        kind="oauth_token",
        credential_ref="secret://env/RHEO_CLAUDE_OAUTH_TOKEN",
    )
    monkeypatch.setenv("RHEO_CLAUDE_OAUTH_TOKEN", _OAUTH_SECRET)
    caplog.set_level("DEBUG")

    handle = ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    event = drain_until_terminal(handle)

    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"
    for text in (repr(event), event.detail, repr(handle), caplog.text):
        assert _OAUTH_SECRET not in text


def test_auth_error_maps_to_credential_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _AUTH_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    event = drain_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )
    assert event.type == "failure"
    assert event.kind.value == "credential_invalid"


def test_tool_denied_maps_to_tool_denied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _DENIED_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    event = drain_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )
    assert event.type == "failure"
    assert event.kind.value == "tool_denied"


@pytest.mark.parametrize(
    ("body", "kind"),
    [(_USAGE_LIMIT_STUB, "usage_limited"), (_SERVER_ERROR_STUB, "runtime_error")],
)
def test_a_429_error_result_maps_to_usage_limited_and_no_other_status_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str, kind: str
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", body)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    event = drain_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )
    assert event.type == "failure"
    assert event.kind.value == kind


def test_exit_without_result_is_stream_truncated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _TRUNCATED_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    event = drain_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )
    assert event.type == "failure"
    assert event.kind.value == "stream_truncated"


def test_missing_binary_is_executable_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "no-claude"
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=missing, seed=seed)
    spawn = _spawn(tmp_path)
    event = drain_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))
    assert event.type == "failure"
    assert event.kind.value == "executable_unavailable"
    assert not (Path(spawn.work_dir) / "argv.json").exists()


def test_non_executable_file_is_executable_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blob = tmp_path / "not-exec"
    blob.write_text("#!/usr/bin/env python3\n")
    blob.chmod(0o644)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=blob, seed=seed)
    event = drain_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )
    assert event.type == "failure"
    assert event.kind.value == "executable_unavailable"


def test_poll_waits_then_cancel_is_deadline_exceeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _HANG_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    handle = ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    try:
        started = time.monotonic()
        assert handle.poll() is None
        assert handle.finished() is False
        assert time.monotonic() - started >= POLL_WAIT_SECONDS
        handle.cancel()
        event = drain_until_terminal(handle)
        assert event.type == "failure"
        assert event.kind.value == "deadline_exceeded"
    finally:
        handle.cancel()


def test_structured_output_match_emits_final_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
    }
    (Path(spawn.work_dir) / "result.json").write_text(
        json.dumps(
            {"type": "result", "session_id": "sess-struct", "result": '{"ok": true}'}
        )
        + "\n"
    )
    event = drain_until_terminal(
        ClaudeCliRuntime().start(
            _request(output=StructuredOutput(json_schema=schema)),
            spawn=spawn,
        )
    )
    assert event.type == "final_output"
    assert event.structured == {"ok": True}


def _events_until_terminal(
    handle: object, *, timeout: float = TERMINAL_WAIT_SECONDS
) -> list[object]:
    """Every event up to and including the terminal one, in order."""
    deadline = time.monotonic() + timeout
    events: list[object] = []
    while time.monotonic() < deadline:
        event = handle.poll()  # type: ignore[attr-defined]
        if event is not None:
            events.append(event)
            if event.type in {"failure", "final_output", "cancelled"}:  # type: ignore[attr-defined]
                return events
        elif handle.finished():  # type: ignore[attr-defined]
            return events
    raise AssertionError(f"no terminal event before timeout; events={events!r}")


def test_result_line_usage_is_emitted_as_exact_usage_before_the_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#128: the adapter declares exact usage, so it reports the result line's own.
    Input counts fresh, cache-write and cache-read tokens together."""
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    (Path(spawn.work_dir) / "result.json").write_text(
        json.dumps(
            {
                "type": "result",
                "session_id": "sess-usage",
                "result": "ok",
                "total_cost_usd": 0.0125,
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 300,
                    "output_tokens": 45,
                },
            }
        )
        + "\n"
    )

    events = _events_until_terminal(ClaudeCliRuntime().start(_request(), spawn=spawn))

    assert [event.type for event in events] == ["usage", "final_output"]  # type: ignore[attr-defined]
    usage = events[0]
    assert usage == UsageEvent(
        input_tokens=420, output_tokens=45, cost=0.0125, kind=UsageKind.EXACT
    )


def test_a_result_line_without_usage_reports_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)

    events = _events_until_terminal(
        ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    )

    assert [event.type for event in events] == ["final_output"]  # type: ignore[attr-defined]


def test_structured_output_mismatch_is_output_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
    }
    (Path(spawn.work_dir) / "result.json").write_text(
        json.dumps(
            {"type": "result", "session_id": "sess-bad", "result": '{"ok": "nope"}'}
        )
        + "\n"
    )
    event = drain_until_terminal(
        ClaudeCliRuntime().start(
            _request(output=StructuredOutput(json_schema=schema)),
            spawn=spawn,
        )
    )
    assert event.type == "failure"
    assert event.kind.value == "output_invalid"


_OK_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
}
_FENCE = "`" * 3


def _structured_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: str
) -> object:
    stub = _write_stub(tmp_path / "claude-stub", _CAPTURE_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    spawn = _spawn(tmp_path)
    (Path(spawn.work_dir) / "result.json").write_text(
        json.dumps({"type": "result", "session_id": "sess-fence", "result": result})
        + "\n"
    )
    return drain_until_terminal(
        ClaudeCliRuntime().start(
            _request(output=StructuredOutput(json_schema=_OK_SCHEMA)),
            spawn=spawn,
        )
    )


@pytest.mark.parametrize(
    "result",
    [
        f'{_FENCE}json\n{{"ok": true}}\n{_FENCE}',
        f'{_FENCE}\n{{"ok": true}}\n{_FENCE}',
        f'\n{_FENCE}JSON \r\n{{\n  "ok": true\n}}\r\n{_FENCE}\n',
        f'{_FENCE}json\n{{"ok": true, "note": "use {_FENCE}py blocks"}}\n{_FENCE}',
    ],
    ids=["json-fence", "bare-fence", "padded-crlf", "backticks-in-a-string"],
)
def test_structured_output_in_one_code_fence_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: str
) -> None:
    """A model told to answer with a bare object still fences it now and then."""
    event = _structured_event(monkeypatch, tmp_path, result)
    assert event.type == "final_output"  # type: ignore[attr-defined]
    assert event.structured["ok"] is True  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "result",
    [
        f'Here is the JSON:\n{_FENCE}json\n{{"ok": true}}\n{_FENCE}',
        f'{_FENCE}json\n{{"ok": true}}\n{_FENCE}\nThat is my answer.',
        f"{_FENCE}json\nnot json at all\n{_FENCE}",
        f'{_FENCE}json\n{{"ok": "nope"}}\n{_FENCE}',
        f'{_FENCE}json {{"ok": true}} {_FENCE}',
        f'{_FENCE}json\n{{"ok": true}}',
        "\n".join([f'{_FENCE}json\n{{"ok": true}}\n{_FENCE}'] * 2),
        f'{_FENCE}`json\n{{"ok": true}}\n{_FENCE}`',
        '~~~json\n{"ok": true}\n~~~',
        f"{_FENCE}json\n\n{_FENCE}",
        f"{_FENCE}json\n[true]\n{_FENCE}",
        "[" * 100_000 + "]" * 100_000,
        f"{_FENCE}json\n" + "[" * 100_000 + "]" * 100_000 + f"\n{_FENCE}",
        '{"ok": true, "n": ' + "9" * 5_000 + "}",
        f'{_FENCE}json\n{{"ok": true, "n": ' + "9" * 5_000 + f"}}\n{_FENCE}",
    ],
    ids=[
        "text-before",
        "text-after",
        "fenced-prose",
        "fenced-schema-mismatch",
        "one-line",
        "unclosed",
        "two-fences",
        "four-backticks",
        "tilde-fence",
        "empty-body",
        "fenced-array-misses-the-schema",
        "nested-too-deep",
        "fenced-nested-too-deep",
        "integer-past-the-limit",
        "fenced-integer-past-the-limit",
    ],
)
def test_structured_output_only_a_whole_fence_around_json_is_forgiven(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: str
) -> None:
    event = _structured_event(monkeypatch, tmp_path, result)
    assert event.type == "failure"  # type: ignore[attr-defined]
    assert event.kind.value == "output_invalid"  # type: ignore[attr-defined]


def test_start_and_poll_do_not_raise_named_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub = _write_stub(tmp_path / "claude-stub", _AUTH_STUB)
    seed = _fill_seed(tmp_path / "seed")
    _configure(monkeypatch, tmp_path, executable=stub, seed=seed)
    handle = ClaudeCliRuntime().start(_request(), spawn=_spawn(tmp_path))
    event = drain_until_terminal(handle)
    assert event.type == "failure"


def test_production_registry_holds_claude_cli() -> None:
    assert ADAPTERS.lookup("claude_cli") is not None
    assert isinstance(ADAPTERS.lookup("claude_cli"), ClaudeCliRuntime)


@pytest.mark.parametrize("kind", ["login", "oauth_token"])
def test_startup_guard_refuses_an_account_bound_kind_without_account_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    isolate_rheo_environment(monkeypatch, tmp_path)
    monkeypatch.setenv(
        "RHEO__runtime__claude_cli__executable", str(tmp_path / "claude")
    )
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_kind", kind)
    with pytest.raises(SystemExit, match="credential_account_id"):
        main()


def test_startup_guard_allows_api_key_without_account_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    isolate_rheo_environment(monkeypatch, tmp_path)
    monkeypatch.setenv(
        "RHEO__runtime__claude_cli__executable", str(tmp_path / "claude")
    )
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_kind", "api_key")
    refuse_misconfigured_login()


def test_startup_guard_allows_unconfigured_skeleton(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    isolate_rheo_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("RHEO__runtime__claude_cli__credential_kind", "login")
    refuse_misconfigured_login()


def test_runtimes_ast_scan_keeps_storage_operations_and_routing_out() -> None:
    sources = sorted(_RUNTIMES_SRC.rglob("*.py"))
    assert sources
    violations: dict[str, list[str]] = {}
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders: list[str] = []
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for name in names:
                if name == "rheo_core.storage" or (
                    name.startswith("rheo_core.storage.")
                    and not (
                        name == "rheo_core.storage.data_root"
                        or name.startswith("rheo_core.storage.data_root.")
                    )
                ):
                    offenders.append(name)
                if name == "rheo_core.operations" or name.startswith(
                    "rheo_core.operations."
                ):
                    offenders.append(name)
                if name == "rheo_core.routing" or name.startswith("rheo_core.routing."):
                    offenders.append(name)
        if offenders:
            violations[str(path)] = offenders
    assert not violations, violations
