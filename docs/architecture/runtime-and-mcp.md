# Runtime contract, the MCP facade, and the redaction contract

**Part of:** the [architecture specification](README.md). Designs against D4, FR 13, FR 19 to
FR 25, FR 27, and criteria 15 to 20. Closes idea-document question 12 (what reaches a model
provider) and the capability-check half of question 10.
**Decisions:** A9 (runtime contract), A10 (MCP facade), A13 (redaction tiers). See the
[decision list](README.md#architecture-decisions).

## Runtime contract, version 1

The runtime owns model conversation mechanics. rheoStream owns identity, authorization, tool
policy, domain data, audit, and durable work state (idea document). The contract is the seam
between the two, in `rheo_contracts.runtime` (`packages/contracts`), and every domain service that wants a model
depends on it and on nothing more specific (FR 19, guardrail 4).

### Request binding

A `RuntimeRequest` is built by the core's `runtime` package from a `WorkspaceContext` and an
operation; no module constructs one.

| Field | Meaning |
| --- | --- |
| `operation_id` | The durable operation this run belongs to. Every run is an operation. |
| `actor`, `workspace_id`, `audience` | Copied from the originating operation record (a run inside a job carries the operation's actor and audience, not the worker's `system` actor); the runtime may not change them. The actor must have an account behind it, because the run-scoped token is issued to that account: an operation started by the operator or by a schedule cannot start a run and is refused `runtime_actor_required` before any adapter is invoked. |
| `purpose` | From the purpose vocabulary; drives redaction and permission filtering. |
| `task` | The instruction text, as data. Never interpolated into a shell command. |
| `context_items` | List of `ContextItem(ref, tier, text)` already permission-checked and redacted by the [context builder](#the-context-builder). `tier` is the highest tier of what went into the text: `public` for an untiered record's `display`, and for a tiered record the highest tier among the fields the policy let through. |
| `permitted_tools` | List of MCP tool names, the adapter's allow list. The tool names the caller requested in `core.runtime.run`'s `permitted_tools` input, intersected with the tools whose operations the originating actor may call and stripped of non-token-issuable operations; never wider than the actor. The [run-scoped token](#the-run-scoped-token) holds the *operations* these tools name, not the tool names. |
| `output` | `text`, `structured(json_schema)`, or `stream`. |
| `requirements` | Set of capability names the workflow needs (below). |
| `limits` | `deadline_seconds` (default and ceiling `runtime.max_deadline_seconds`, package default 600, floor `min`, and a hard ceiling of 3600 in code), `max_iterations` (default 40), `max_output_bytes` (default 1000000; recorded, not yet enforced by the adapter). |
| `continuation` | `None`, or the id of a `runtime_session` row the caller may resume. |
| `credential_slot` | A slot name such as `model`. The adapter maps it to a secret reference from its private configuration; the reference never enters the request ([secrets](storage-and-workspaces.md#a4-the-secret-store-fr-13-guardrail-14)). |
| `runtime_id`, `model_id` | Chosen from the workspace's permitted set, itself a subset of the operator's (`runtime.allowed_runtimes`, `runtime.allowed_models`, floor `subset`). Runtime and model are separate settings. |

### Capability discovery (FR 20)

```text
RuntimeAdapter.capabilities() -> RuntimeCapabilities
  tool_calling: bool
  structured_output: bool
  streaming: bool
  continuation: bool
  cancellation: bool
  usage_reporting: "exact" | "estimate" | "none"
  isolation: "enforced" | "advisory"      # can the adapter bound filesystem and network access
```

`RuntimeGate.check(request.requirements, adapter.capabilities())` runs before the adapter is
invoked and refuses with `UnmetCapability(name)` naming the first unmet requirement (criterion
15). A workflow that requires `isolation = enforced` is refused on an adapter that reports
`advisory`; that is the "CLI without enforceable isolation is rejected before the workflow
starts" case in the idea document's scenario table.

### Normalized outcomes

The adapter yields `RuntimeEvent`s and ends with exactly one terminal event:

| Event | Fields | Notes |
| --- | --- | --- |
| `progress` | `text`, `fraction` | Forwarded to the operation record. |
| `tool_call` | `tool`, `arguments_digest` | Arguments are not stored in the runtime request record; the tool's own audit row carries the request digest. |
| `tool_result` | `tool`, `outcome` | `ok`, `refused`, `approval_required(approval_id)`, `error`. |
| `usage` | `input_tokens`, `output_tokens`, `cost`, `kind` | `kind` is `exact` or `estimate`, kept separate. |
| `final_output` | `text` or `structured` | Structured output is validated client-side against the request's schema; a mismatch is `failure(output_invalid)`. |
| `failure` | `kind`, `detail` | Terminal. |
| `cancelled` | | Terminal. |
| `approval_required` | `approval_id` | Terminal for this run: the run stops, the operation goes `approval_required`, and a later run resumes with `continuation` after approval. |

Failure kinds, fixed: `executable_unavailable`, `credential_invalid`, `credential_not_owned`,
`tool_denied`, `deadline_exceeded`, `stream_truncated`, `output_invalid`, `iteration_limit`,
`runtime_error`.
The five criterion 16 induces are the first five. Each maps to an operation `failed` with the kind
as `error_code`, within the deadline, with no `succeeded` possible: the operation's
`terminal_check_kind` for a run is `handler_returned` only when a `final_output` was received, so
"a text reply is not proof a domain action succeeded" is enforced by the domain operation that
consumed the output checking its own record, not by the runtime.

### Native session handles

| `core.runtime_session` column | Meaning |
| --- | --- |
| `id uuid` | The handle the core hands out as `continuation`. |
| `runtime_id`, `credential_scope text`, `actor_kind`, `actor_id`, `audience_kind`, `audience_id` | The binding. A lookup must supply all of them; there is no "latest". |
| `native_handle text` | The adapter's own session id, opaque to the core. |
| `created_at`, `last_used_at`, `expires_at` | Sessions expire with `runtime.session_ttl_hours` (default 72). |
| `purpose text null`, `policy_digest bytea null` | The redaction policy the session was built under (core revision `0009_runtime_session_policy`): the run's purpose and a SHA-256 over the tier-policy inputs (purpose, effective `redaction.internal_purposes`, whether contact values are released, every module's effective `exclude_types`). Written on every run that records a session. Null on rows written before 0009, which are therefore never resumed. |

Switching runtimes starts a new native session with the selected authorized context; nothing
is carried across adapters. Completed effects are never replayed because effects are external
actions with their own records, not part of the transcript.

**The binding includes the redaction policy.** A continuation resumes only when the
stored session's `purpose` and `policy_digest` equal the new run's, besides the binding
columns and the expiry. A native session holds whatever its earlier runs were shown, and
nothing re-redacts it, so resuming one built under a wider purpose (`internal_analysis`
for a `share_with_referral` run) or a looser policy (before the workspace narrowed
`redaction.internal_purposes`, excluded a record type or withdrew the contact allowance)
would keep what the current policy withholds. Any mismatch, and any row written before
revision 0009, starts a fresh session instead; the run itself is not refused.

### The run-scoped token

Every run reaches the deployment's tools through the MCP surface with a token of kind `runtime`,
issued by the core's `runtime` package through `rheo_core.tokens.issue.issue_runtime_token`
(not the `core.token.issue` operation, and never by the adapter, which opens no database) on
behalf of the originating actor: `account_id` is the account behind that
actor, `issued_from = runtime`, `purpose` the run's, `expires_at` the run's deadline, and the
snapshot is the operations the run's `permitted_tools` name, intersected with the originating
actor's own permitted set and stripped of the non-token-issuable set
([tokens](identity-and-topology.md#what-a-token-can-never-carry-and-what-it-holds-for-a-gated-operation)).
The permitted set is therefore enforced by the facade on every call, not only by an adapter's
allow list, and tool outputs are rendered under the run's purpose. The token and its snapshot
rows are deleted when the run ends; `runtime_request.permitted_tools` keeps what the run could
reach.

### What the core records about a run

| Table | Columns | Notes |
| --- | --- | --- |
| `core.runtime_request` | `id`, `operation_id`, `runtime_id`, `model_id`, `purpose`, `context_digest bytea`, `permitted_tools text[]`, `requirements text[]`, `deadline_seconds`, `max_iterations`, `max_output_bytes`, `terminal_event text`, `failure_kind null`, `usage_input_tokens null`, `usage_output_tokens null`, `usage_cost null`, `usage_kind null`, `started_at`, `ended_at null` | One row per run. `context_digest` is a digest of the redacted text, never the text. `permitted_tools` and `requirements` stay arrays because nothing queries them. |
| `core.runtime_request_context` | `request_id`, `ref text` | Primary key both columns. Which references the run was sent; a child table because the [deletion cascade](deletion-export-migration.md#the-cascade) queries it to find the transcripts of every run whose context named an erased record. |
| `core.runtime_transcript` | `id`, `request_id`, `ordinal integer`, `kind text`, `body text`, `byte_length integer`, `recorded_at`, `retention_until timestamptz` | `kind` in `model_output`, `tool_result_summary`, `progress`. `retention_until` is `recorded_at` plus `runtime.transcript_retention_days` (default 90, floor `min`); `core.retention_sweep` removes rows past it. Rows for a run whose context named a deleted record are to be removed by the deletion cascade at once, because a transcript can restate what the model was shown; that cascade step is not built yet, so today only the sweep removes transcripts. |

No secret value or reference, no tool argument, and no raw context text is in any of the three
tables (criterion 17).

### Automatic memory's two producers

Automatic memory has two producers: a permission-bound Rheo runtime evidence handoff and a
separately enrolled local Claude Code CLI/Desktop Code bridge. Existing
model-output/tool-summary/progress rows do not by themselves prove attributable explicit
statements; the automatic-memory carrier adds a typed speaker/evidence boundary before
extraction. Local capture requires both machine and project/workspace enrollment and excludes
arbitrary claude.ai/cloud chats. Stop checkpoints and SessionEnd finalization hand off locators
quickly; durable workers parse, sanitize, digest and extract. Raw tool results/file contents are
not blindly promoted. Acknowledged ranges recover while sources remain readable; pre-handoff
crashes, tails, failed hooks and expired/missing sources remain explicit gaps. No hook-finality
or spawned-process durability guarantee is claimed.

This amendment fixes the later carrier's bounds and what it may ask of the core. It adds no
public transcript path, no credential, and no local-settings example carrying user data
([memory](memory.md#provenance-and-links)).

The Rheo runtime producer holds its evidence in one core table beside the runtime tables,
`core.evidence_unit` (revision `0010_evidence_unit`), not in `core.runtime_transcript`. A
row is one turn waiting to become memory: `pending` with its sanitized body, or `settled` or
`gap` with the body cleared and a content-free `outcome` word. It is transient working state,
never exported. Its `source_expires_at` is its recording time plus
`automatic_memory.max_pending_hours`; the first daily `core.retention_sweep` after that
instant ages a still-pending row to `gap/expired_pending`, so its text can stay until the
next daily sweep, unless a drain job ages it sooner: Recallatron's automatic-memory drain ages
every expired pending row before it claims. The sweep skips rows another transaction holds
locked (`SKIP LOCKED`); if that transaction rolls back, the row remains pending until a later
sweep can lock it, so there is no hard one-sweep-interval upper bound. The same sweep deletes
settled and gap rows older than `runtime.transcript_retention_days`. A run's turn is recorded only when
six conditions all hold, checked in order: `automatic_memory.enabled` is true at both the
operator and the workspace level; an extraction provider resolves (the default `"none"`
resolves nothing, so production records nothing until one is configured); an enabled module
subscribes to `core.evidence.recorded`; the speaker is a person (an account, or a
person-held `cli` token, never an `mcp` or `runtime` token); the run is bound to a purpose;
and the task text is non-empty after sanitation. A failure while recording is logged without
content and the run carries on without its evidence, and the recorder only accepts a turn
attributed to the run's own account and bound purpose. The runtime producer itself has no
transcript reader or hook; the local bridge below ships both.

### The local Claude Code bridge

The second producer is `apps/bridge`, installed as the `rheo-bridge` command and run on the
person's own machine from a checkout's virtualenv. A standard-library-only hook notes where
each session's transcript is. A bridge has one of two scopes. In directory scope (the
default) the hook is in one enrolled directory's project settings and captures the sessions
started there. In machine scope it is in the user's Claude Code settings,
`~/.claude/settings.json`, and captures every session on the machine. A worker reads the human-typed
lines from those transcripts, runs the same `sanitize()` locally, and posts them to one
core operation. The rows it creates carry `producer_kind = "claude_code_local"`; revision
`0011_local_evidence` admits that value in `core.evidence_unit`'s CHECK and adds
`core.evidence_enrollment`. The frozen 0010 tuples are not edited.

**Enrollment.** One `core.evidence_enrollment` row binds one account, one machine and one
directory or the machine scope. The machine is `machine_fingerprint`, the sha256 of
`"rheo-machine:"` plus the hex of a 32-byte `machine.key` that never leaves the laptop. The
directory is `project_fingerprint`, the sha256 of `"rheo-project:"` plus the directory's
realpath; the path itself never leaves the laptop either. A machine-scope bridge sends the
sha256 of `"rheo-scope:machine"` as its `project_fingerprint`; the different prefix means no
directory's fingerprint can equal it. The server does not tell the two apart. A partial unique index allows one active
enrollment per fingerprint pair, across all accounts. `enroll` answers `enrollment_exists`
only when the target account itself holds the pair; a pair another account holds answers
a `not_found` refusal. It names no account and no enrollment, though the create still
fails, so the pair is visibly unavailable. A create that loses a race for the pair revokes
the token it minted; in the rare case the winner is revoked again before the loser can
answer, it refuses `enrollment_contended`, and a retried `create` is safe. Both
`enroll` and `rotate` refuse `membership_missing` for an account that is not a member of the
workspace, before a token is minted. The row's id is the `authority_id` of every evidence
row ingested under it. Its purpose is always `internal_analysis` in this version, and every row
it admits is audience `member`, bound to the enrolled account. The operator runs
`rheo evidence enroll`, `rotate` and `revoke` inside the deployment's `core` container
(operations `core.evidence_enrollment.create`, `.rotate` and `.revoke`); no token may carry
`create` or `rotate`.

**The bridge token.** A `cli` token whose snapshot is exactly `core.evidence.ingest` and
whose purpose is the enrollment's; every other operation refuses it. `rotate` mints a
replacement under the same enrollment id, so rows still pending stay verifiable, and revokes
the old token. `enroll --json` and `rotate --json` print one JSON line, `enrollment_id`,
`token` and `expires_at`, and nothing else on stdout, so the line pipes straight into
`rheo-bridge set-token` over ssh. `rheo doctor` reports each active enrollment's token:
`FAIL` when it is revoked, expired or within 7 days of expiry, `warn` within 14. Rotation is
an operator step; nothing rotates on its own.

**Ingest.** `core.evidence.ingest` is an ordinary operation on the existing bearer route,
`POST /api/v1/operations/core.evidence.ingest`. It finds the one active enrollment bound to
the presenting token, compares the two fingerprints the request carries, asks the recording
gate unchanged, clamps any future clock to the server's `now`, and hands records to
`record_evidence` and gaps to `record_gaps`. Speaker and audience come from the enrollment
row, never from the request. The server re-sanitizes every record with its own `sanitize()`,
whatever version the bridge ran. The answer is four tuples of native keys, `accepted`,
`deferred`, `gapped` and `dropped`, with no text and no counts. While recording is off every
key comes back `deferred`, and the worker holds (15 minutes, doubling to a 6-hour cap) and
re-probes with a single item instead of resending its backlog. From there the runtime
producer's pipeline runs as it does for runtime rows, except that `claim_units` picks each
row's authority by that row's own `producer_kind`. `LocalEvidenceAuthority` refuses with one
of six words: `producer_mismatch`, `source_unavailable`, `speaker_mismatch`,
`enrollment_inactive`, `enrollment_mismatch` and `membership_revoked`. Revoking an enrollment
makes each of its still-pending rows settle `authority_unverified` at its next claim. So does
revoking its bridge token any other way (`rheo token revoke`, say), or letting it expire: the
authority answers `enrollment_inactive` when the enrollment's current token is revoked,
expired or missing, even while the row itself is still `active`. A `rotate` keeps pending
rows verifiable, because the enrollment then holds the new, live token.

**Keys.** Nothing that leaves the laptop names a session, a message, a path or a project. A
record's native key is `cc1:` plus 64 hex, the HMAC-SHA256 under `machine.key` of the
transcript line's session id and message id; a gap's is `cc1g:` plus 64 hex. The keys do not
change with the sanitizer or the model, so a resent range is answered from what the server
already holds and writes nothing new. The cost: a lost `machine.key` means new keys, and a
replay after re-enrolling is not recognised as held.

**The laptop side.** The hook runs on `Stop` and `SessionEnd`, appends one line to
`~/.rheo-bridge/spool/` (the event, a salted hash of the session id, the transcript path and
the time, and no other payload string), spawns the worker detached if none holds
`worker.lock`, prints nothing and exits 0. The worker reads only the transcripts the spool
names, and only under `~/.claude/projects/<slug>` for the enrolled directory's slug; a path
anywhere else is refused and counted. In machine scope the worker accepts a `*.jsonl` file
directly inside any directory directly under `~/.claude/projects`, where that directory is
not a symlink and the file resolves inside it; everything else is still refused. It reads from a byte cursor that moves only in the same
SQLite commit as the server's acknowledgement, so a crash re-reads a range the server already
holds. Local limits in `~/.rheo-bridge/config.json` bound one pass: 1 MiB, 1000 records, and
24 hours before an unsent line becomes a gap. A session's local row is kept until its whole
range is acknowledged. `entrypoint` (`cli` for Claude Code CLI, `claude-desktop` for Desktop
Code) is counted locally and never sent; both clients run the same project hook.

**First-message recall (opt-in).** The bridge can also give a Claude Code session the
memories relevant to its opening request (issue #292). A second standard-library-only hook,
`recall_hook.py`, runs on `UserPromptSubmit` from the same settings file as the capture
hooks. On a session's first prompt that is not a slash command, it calls
`recallatron.memory.recall` on the api surface with the prompt as the query, and prints the
relevant items as `additionalContext`, which Claude Code adds to the session. Each item gives
its kind, recorded date, title, a body trimmed to 400 characters, and its ref, under a header
that calls the items dated claims to check, not instructions. Hybrid recall always returns its
`k` nearest items, so relevance is decided by the reranker. Only items whose `rerank_score` is
at least `recall_min_score` (default 0) are kept, and an answer without reranker scores
injects nothing. Defaults: 5 items, 2,000 characters in all, a 3-second request timeout.

The hook does nothing unless `CLAUDE_CODE_ENTRYPOINT` is `cli` or `claude-desktop`. A headless
`claude -p` run reports `sdk-cli` and gets nothing, and `RHEO_RECALL_DISABLE=1` opts any run
out. One limit: a `claude -p` started from inside an interactive session's shell inherits that
session's entrypoint, so set the opt-out variable there. Once per session is enforced by a marker
file in `~/.rheo-bridge/recall-seen/`, named by the salted hash of the session id and created
before the request. A resumed session that keeps its session id injects nothing (a forked
session has a new id and injects once), and a failed lookup is not retried on every prompt.
The whole lookup runs under one deadline, `recall_timeout_seconds` capped at 5, so a slow name
lookup or a dripping response cannot hold the prompt longer. The first prompt after a server
restart may miss that deadline while the reranker loads, and its session then gets nothing. Markers older than 30 days are pruned. Every failure is silent and
exits 0. The hook presents its own `cli` token from `recall-token` (0600), never the capture
token, which can only ingest. Mint it on the flagship with `rheo token issue --account <id>
--workspace <id> --set read_only --kind cli` and pipe it into `rheo-bridge set-recall-token`.
The prompt reaches the server as a recall query; the recall operation keeps no audit row, so
the query text is not stored.

**Gaps.** The bridge reports what it knows it cannot deliver as content-free gap rows:
`source_truncated` when a transcript shrank, was replaced or vanished under the cursor, and
`expired_pending` for a line older than the local pending limit by the time the worker could
send it. What leaves no trace is not reported: if every hook call for a session failed (a
full disk, a disabled hook), there is no locator to gap-report. No hook-finality guarantee
is claimed.

**Known limit: the slug is lossy.** The slug maps every character outside `[A-Za-z0-9]` to
`-`, so `/work/a-b`, `/work/a_b` and `/work/a/b` share one slug, and an exact-slug match is
not an exact-directory match. The mitigation is that the worker reads only paths the enrolled
directory's own hook wrote to the spool and never crawls `~/.claude/projects`, so a session
from a colliding directory is read only if that directory also runs the enrolled hook. A
bridge home holds one enrollment, so a directory-scope bridge home captures one enrolled
directory. None of this applies in machine scope, which reads every project's sessions and
needs no slug match.

**`rheo-bridge` commands.**

| Command | What it does |
| --- | --- |
| `init --enrolled-dir <dir> --api-url <url>`, or `init --scope machine --api-url <url>` | Creates `~/.rheo-bridge/` (0700), the machine key, the install salt and `config.json`, then prints both fingerprints and the `rheo evidence enroll ... --json` command for the operator. No network call. Refuses if a machine key already exists. |
| `set-scope machine` | Converts a directory-scope bridge home in place. Keeps the machine key, the state and the cursors, so lines already sent are not read again. The server dedupes per enrollment, so a line replayed after the conversion (a session resumed after its 30-day tombstone, a rewritten transcript, a batch whose answer was lost) is stored again under the new enrollment. Deletes the old token, re-points the worker at the checkout running the command, and prints the new `enroll` command and the old enrollment's `revoke` command, to run once its pending rows have settled. Refuses while the directory hook is still installed. |
| `set-token` | Reads the one JSON line from stdin, refuses a terminal, never echoes the token, stores it at 0600, and clears any back-off hold so the next drain posts at once. Also takes a `rotate --json` line. |
| `install-hook --enrolled-dir <dir> [--dry-run]` | Adds the `Stop` and `SessionEnd` hooks to `<dir>/.claude/settings.local.json` with an absolute interpreter path. Refuses a directory other than the enrolled one, and refuses inside a Git working tree unless Git ignores that file. `--dry-run` prints the diff and writes nothing. In machine scope it takes no `--enrolled-dir` and edits `~/.claude/settings.json` under the same rules; `remove-hook`, `uninstall` and `status` follow the scope the same way. |
| `remove-hook --enrolled-dir <dir>` | Removes only this bridge's entries, and deletes the file or an emptied container only if install created it. Retains detectable indentation and newline style, but other formatting may be normalised; refuses to overwrite a file changed since it was read (a change after the final check is still possible). |
| `uninstall --enrolled-dir <dir> [--purge]` | Removes the hooks, the token and the machine key, then prints the `rheo evidence revoke` command. `--purge` first prints `discarded_unacknowledged: N`, the sessions the server has not acknowledged, then deletes `~/.rheo-bridge/`. |
| `status` | Session counts, hold state, local ledger counters, `enrollment_id`, `token_expires_at` and days remaining. Never a hash, key, path or text. |
| `drain` | One worker pass in the foreground. Exit 0 ok, 1 the worker could not run, 2 the server refused the batch (rotate the token or re-enroll). |
| `set-recall-token` | Reads the recall hook's `cli` token from a pipe (the raw value `rheo token issue` prints), refuses a terminal, never echoes it, and stores it at 0600. |
| `recall on` / `recall off` | Turns the first-message recall hook on or off. `on` needs a stored recall token. When the capture hooks are installed, the settings file is updated at once (the `UserPromptSubmit` entry added or removed); otherwise the next `install-hook` applies it. `status` reports `recall`, `recall_token` and `recall_hook_installed`. `uninstall` deletes the recall token with the others. |

**Enrollment `create` and `rotate` are not idempotent.** An operator retrying either needs
to know two things:

- A `create` whose response was lost, for example because the
  `ssh ... | rheo-bridge set-token` pipe broke, has still enrolled the pair, under a token
  nobody holds. Retrying `create` answers `enrollment_exists`. (`not_found` instead means
  another account holds the pair: check which enrollment that is before revoking it.) Find
  that enrollment's id with a read-only query that selects the id and no other column. The table lives in the
  enrolling workspace's own database, not the control database: that database is named
  `ws_` followed by the workspace id's 32 hex digits without dashes (the id is the first
  column of `rheo workspace list`, run in the `core` container). Run the query there, for
  example with `psql -d ws_<32 hex>` in the Postgres container:
  `SELECT id FROM core.evidence_enrollment WHERE machine_fingerprint = '<machine>' AND
  project_fingerprint = '<project>' AND state = 'active'`, using the two fingerprints
  `rheo-bridge init` printed. Then run `rheo evidence rotate <enrollment-id> --account
  <account> --workspace <workspace> --json` through the same pipe into `rheo-bridge
  set-token`. That keeps the enrollment id and revokes the token nobody holds.
  `rheo evidence revoke <enrollment-id>` followed by a fresh `enroll` also works, but mints
  a new enrollment id.
- A retried `rotate` mints a second token and revokes the first, so the token the first call
  returned is already dead. Never retry a rotate outside the pipe. If a rotate's response was
  lost, run one more `rotate` through the pipe, so `set-token` receives the token that is now
  current.
- A `rotate` can revoke the old token in the control plane and then fail to commit the
  workspace row, leaving the enrollment pointing at a revoked token (`rheo doctor` shows
  `FAIL`). Retry the rotate at once. Until it succeeds, any claim settles the enrollment's
  pending rows `authority_unverified`, and the retry does not bring those rows back.

**The two gates.** Nothing here records anything until two separate steps are taken, each
authorized on its own. Gate A installs the hook in the real enrolled directory; until then
the worker has no locator to read, and the installer's tests run only against a settings
file under a temporary home. Gate B sets `automatic_memory.extraction.provider =
"claude_cli"` (default `"none"`), which registers at both composition roots but resolves
only when configured; `automatic_memory.extraction.model_id` picks its model, and empty
leaves the CLI's default. The provider runs one tool-less CLI turn per batch: no built-in
tools (`--tools ""`), an empty-snapshot run token, nothing pre-approved, and an empty
throwaway directory. Between the two gates the server defers every key and the worker holds,
so turns stay local, and those that age past the pending limit arrive later as
`expired_pending` gaps, not memories. Gate B's documented server credential is
`runtime.claude_cli.credential_kind = oauth_token`: a long-lived token minted with
`claude setup-token` on the operator's own subscription, named by
`runtime.claude_cli.credential_ref` and bound to the operator's account through
`runtime.claude_cli.credential_account_id`. Its cost is subscription quota, not dollars. The
shared core/worker image carries the pinned CLI at `/opt/claude/bin/claude` for
`runtime.claude_cli.executable` to point at. `login` (the package default) stays the laptop
path, and `api_key` remains a supported but unused configuration.

## `ClaudeCliRuntime`

The first adapter, `rheo_runtimes.claude_cli` in `runtimes/`. It spawns the local `claude` executable in print mode
and uses that program's own agent loop.

| Concern | Design |
| --- | --- |
| Executable | `runtime.claude_cli.executable`, a deployment setting (absolute path); never from a workspace setting or a request. Missing or non-executable at spawn is `executable_unavailable`. |
| Arguments | A fixed list: `-p`, `--output-format stream-json`, `--verbose`, `--max-turns <max_iterations>`, `--mcp-config <generated file>`, `--allowedTools <permitted tool names>`, `--resume <native_handle>` when continuing. No argument is built from task text. |
| Task input | Written to the child's stdin as data. |
| Tools | The adapter writes a per-run MCP configuration file pointing at this deployment's MCP endpoint with the [run-scoped token](#the-run-scoped-token) the core handed it, and passes `permitted_tools` as the executable's allow list. The facade enforces the token's snapshot on every call, so the allow list is a convenience and the token is the boundary. |
| Working directory | `<data_root>/workspaces/<id>/runs/<operation_id>/`, created empty, removed after the run. The parent development workspace is never the working directory. |
| Configuration directory | `<data_root>/workspaces/<id>/runtime/claude-cli/`, passed as the executable's configuration-directory variable (`CLAUDE_CONFIG_DIR`) and as `HOME`, so that everything the executable writes by convention (its session files among them) lands under the data root and nowhere else. It is per workspace, not per run, because `continuation` resumes a native session from a later operation; a per-run directory would lose it. The retention sweep removes regular files under `projects/` only (`config_dir / "projects"`), older than `runtime.transcript_retention_days`. The once-copied login seed at the configuration-directory root is not a session file and is not unlinked. |
| Credential and seeding | `runtime.claude_cli.credential_kind`, a deployment setting, is `login`, `oauth_token` or `api_key`; the package default is `login`. `oauth_token` is the documented server path, `login` the laptop and interactive path, and `api_key` is supported but not used by this deployment. With `oauth_token`, the operator mints a long-lived token once with `claude setup-token` on their own subscription (usage counts against that subscription's quota, never a dollar bill), stores it where `runtime.claude_cli.credential_ref` points (the adapter's scope for this kind admits only `secret://file/runtime/claude-cli/...` and `secret://env/RHEO_CLAUDE_OAUTH_TOKEN`), and records whose subscription it is in `runtime.claude_cli.credential_account_id`, exactly as for `login` ([below](#the-login-credential-is-bound-to-one-account)). The adapter resolves the reference through that scope, passes the value in the child environment as `CLAUDE_CODE_OAUTH_TOKEN` and nothing else, and creates the configuration directory empty, with no seed copy. Under either secret kind, a directory that already holds a seed from an earlier `login` run loses its `.credentials.json` files at spawn and keeps `projects/`, so the child cannot fall back to the old login. A missing, empty or unresolvable token is `credential_invalid` at spawn, before any process starts. The reference is resolved again at every spawn, so replacing the file a `secret://file/runtime/claude-cli/...` reference names moves the next run onto the new token with no restart, and a run already in flight keeps the token it started with; the flagship's account switcher (rheos/reauth-web) depends on this, and a test pins it. With `login`, the operator completes the executable's interactive login once on the host into `runtime.claude_cli.login_seed_dir` (a directory under the data root, mode 0700; unset, it is `<data_root>/config/claude-cli-login`), records whose login it is in `runtime.claude_cli.credential_account_id` ([below](#the-login-credential-is-bound-to-one-account)), and the adapter **seeds** each workspace's configuration directory by copying that directory into it the first time the workspace runs; a missing or empty seed directory is `credential_invalid` at spawn, before any process starts. With `api_key`, the `model` credential slot maps to the secret reference in `runtime.claude_cli.credential_ref` (a deployment setting; the adapter's secret scope for this kind admits only `secret://file/runtime/claude-cli/...` and `secret://env/RHEO_ANTHROPIC_API_KEY`), resolved through that scope and passed in the child environment as `ANTHROPIC_API_KEY`, and the configuration directory is created empty. Whatever the kind, nothing about the credential enters the request, the operation record, or the transcript (criterion 17). A hosted edition never uses `login` or `oauth_token` ([later phases](later-phases.md#phase-8-the-hosted-edition)). |
| Environment | An allowlist: locale, path, the two directory variables above, `DISABLE_AUTOUPDATER=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (set by the adapter on every child, since the image's own `ENV` does not pass the allowlist), and exactly one credential variable for a secret kind: `ANTHROPIC_API_KEY` under `api_key`, `CLAUDE_CODE_OAUTH_TOKEN` under `oauth_token`, neither under `login`. Nothing else from the host environment reaches the child, including a credential variable the host itself has set. |
| Capability vector | `tool_calling = true`, `structured_output = true` (the adapter validates the final output against the request's schema itself and fails `output_invalid`; a reply that is exactly one three-backtick code fence around JSON, with nothing but whitespace outside it, is read as that JSON first, and any other wrapping is `output_invalid`), `streaming = true`, `continuation = true`, `cancellation = true` (the process group is killed at the deadline and whenever the job leaves the poll loop with the process still running, including a cancelled job), `usage_reporting = exact`, `isolation = advisory`. Criterion 15's gate runs against this vector: a request requiring `isolation = enforced` is the one release-one requirement it cannot meet. |
| Isolation | Reports `advisory` in release one: the adapter constrains the working directory and the tool allow list but cannot enforce a filesystem or network sandbox on its own. Workflows requiring `enforced` are refused on it until an operator-provided sandbox is configured. |
| Deadline | The core's poll loop cancels the handle once `deadline_seconds` has passed, which kills the process group; `deadline_exceeded`. |
| Stream parsing | One JSON object per line. Only the terminal `result` object is read; it yields a `usage` event when it carries a well-formed `usage` object, and no `progress`, `tool_call` or `tool_result` event is emitted yet. A process exit with no terminal `result` object is `stream_truncated`. An error `result` whose `result` is `authentication_failed` is `credential_invalid`, one whose `result` is `tool_denied` is `tool_denied`, and any other error `result` is `runtime_error`. |
| Continuation | The `session_id` in the stream is stored as `native_handle`; resumed only through the bound lookup. The phase-one runtime test starts a run, ends it, and resumes it from a second operation with `continuation`, which is what proves the per-workspace configuration directory carries the native session across runs. |
| Usage | `exact`, read from the result object before the terminal event: `input_tokens` sums fresh, cache-write and cache-read input, `output_tokens` is the CLI's, and `cost` is `total_cost_usd`. A result without a well-formed `usage` object reports nothing and the `usage_*` columns stay null. |

The adapter never opens a database, never sees a `WorkspaceContext`, and never sees a secret
reference outside its own configuration.

### The `login` credential is bound to one account

`credential_kind = login` seeds every workspace's configuration directory from one operator's
interactive login. That credential is a **person's** subscription, not a service credential, and
the deployment has no way to make it anything else. So the runtime binds it:

- `runtime.claude_cli.credential_account_id` (deployment setting, required when
  `credential_kind = login`) names the account whose login was seeded. The worker refuses to
  start, naming the setting, when `runtime.claude_cli.executable` is set under `login` without
  it; the seed directory is checked at spawn, where a missing one is `credential_invalid`.
- Before any process is spawned, the runtime compares the run's originating account — the account
  behind `RuntimeRequest.actor`, which the [run-scoped token](#the-run-scoped-token) is already
  issued to — with that setting. A mismatch is the terminal failure `credential_not_owned`, and
  the operation `failed` with that code. No child process starts and nothing is written to the
  seeded directory.
- `credential_kind = oauth_token` is bound the same way, by the same setting and at the same
  three places (the worker's startup check, the runtime job, and the extraction provider's
  batch speaker), because a `claude setup-token` token is that same person's subscription in
  another form.
- `credential_kind = api_key` carries no such binding, because a deployment-owned API credential
  is a service credential and serving several members is what it is for.

**Why this is a release-one rule and not a hosted-edition one.** R1 gives every workspace
membership and roles from the first day, and `rheo member add` is the release-one path to a second
member. Without the binding, that member's first run spawns the executable against the operator's
personal subscription — one person's plan silently serving another person's usage, which is
exactly the arrangement a personal subscription is not. The spec already said "a hosted edition
never uses `login`"; the check is what makes the sentence true one member earlier than the hosted
edition, where it is first *noticed* rather than first *true*.

The consequence is deliberate and narrow: on a `login` deployment, a second member can use every
surface except a model run, and the refusal names the reason. An operator who wants runs for
everyone moves the deployment to `api_key`, which is one setting and a secret reference.

## The OpenRouter adapter (phase six, shape only)

Recorded so the contract above is known to fit a structurally different adapter. It calls the
provider's API and supplies its own loop: send the task and context, receive tool-call requests,
dispatch each through the same facade with the same run-scoped token, return results, repeat to
`max_iterations`. It reports `tool_calling`, `structured_output`, `streaming`, `cancellation`,
and `usage_reporting = exact`; `continuation` is implemented by the core storing the message list
under the `runtime_session`, and `isolation = enforced` because nothing runs locally. Model and
provider allow lists, required-parameter enforcement, and a fallback policy that cannot widen who
receives private context are adapter settings under the operator floor. It changes no domain
module, which is the point of the second adapter (D4).

## One-shot model questions

A module job that needs one structured answer from a model, with no tools, does not build a
`RuntimeRequest` itself. It calls `rheo_core.runtime.oneshot.OneShotRunner`, which the worker
registers over its `claude_cli` adapter. Recallatron's evidence extraction, Finance's model
steps, and Leads' job scoring, proposal drafting and pricing use it. Leads' three choose
their model through a module setting (`leads.scoring.model_id`, `leads.proposals.model_id`,
`leads.proposals.analysis_model_id`; empty leaves the CLI's default). A run is one turn with the CLI's built-in tools disabled, a run token with an empty
snapshot, nothing pre-approved, the deadline capped by `runtime.max_deadline_seconds`, and a
throwaway directory the runner tries to remove whatever happens. That removal is best effort: a
filesystem error is ignored, and nothing sweeps a directory left behind, transcript included.
The task carries the account the work belongs to, and the [single-account login rule](#the-login-credential-is-bound-to-one-account) applies to it
as to any run. The runner returns the reply's structured mapping unvalidated; the caller owns the
schema and checks it. A failure of the run itself raises a fixed word and no task text or model
output: `OneShotDeferred` when the account's usage limit refused the run (the caller waits without
spending an attempt), `OneShotCredentialNotOwned`, and `OneShotFailed` for the rest. An error
raised outside the run (a settings read, token issuance, creating the directory, starting the
adapter, or the caller's own `heartbeat`) propagates unchanged.

## Typed judgments

A typed judgment is a separate, tool-free protocol (`rheo_contracts.judgment`), not a
conversational runtime. A `JudgmentRequest` is a model id, a mapping of state and a set of named
questions (`score` or `noul`); a `JudgmentResult` is a number per question with its confidence and
token counts, never generated prose. A provider fails only with one of a closed set of kinds
(`disabled`, `adapter_unavailable`, `credential_invalid`, `input_too_large`, `input_invalid`,
`output_invalid`, `rate_limited`, `provider_unavailable`, `deadline_exceeded`). The worker
composes `rheo_core.runtime.judgment.JudgmentRunner`, which bounds a call at 30 seconds and keeps
the job's lease alive while it waits, over the one shipped provider.

That provider is `rheo_runtimes.jev.JevProvider`, which calls TypeSafe's System One API at a
fixed HTTPS endpoint: one bounded attempt, no redirects, no ambient proxy, size limits on the
request and the response, and every answer and token count validated. It needs both an operator
and the workspace owner. The deployment sets `runtime.jev.enabled = true`,
`runtime.jev.credential_ref` (the adapter's scope admits only `secret://file/runtime/jev/...` and
`secret://env/RHEO_TYPESAFE_API_KEY`) and optionally `runtime.jev.model_id` (default
`jev-latest`). The owner then sets `leads.scoring.prefilter_enabled` to true, which is the consent
to send that workspace's postings and scoring profile to the provider; deployment defaults cannot
opt a workspace in.

Its one caller is the Leads scoring pre-filter: after the deterministic first tier and before the
full model score, a job whose confident estimate is below `leads.scoring.prefilter_threshold`
(1 to 100, default 50) is held with no final score, for review and promotion in Leads. An
uncertain estimate (low confidence about experience, when no exclusion, unmet requirement or
goal mismatch decided first) is never held and goes on to full scoring. Any provider failure
falls through to full scoring and leaves a content-free failed-call record. Setup and rollback
are in [the runtimes README](../../runtimes/README.md#jev-typed-judgments). The provider
receives posting and profile text that has not passed through the
[context builder](#the-context-builder); the owner's opt-in is what authorizes that.

## The embedding provider

Embeddings are model-provider calls and sit behind the same kind of seam:
`EmbeddingProvider.embed(texts) -> vectors` with `model_id` and `dimensions` reported. The memory
module's dense strategy depends on the protocol. Release one ships one implementation, and it
runs in process: `LocalEmbeddingProvider`, fastembed's ONNX build of
`sentence-transformers/all-MiniLM-L6-v2` at 384 dimensions, selected by
`recallatron.embedding.provider = "local"` (deployment scope, default `none`). It reads no
credential and makes no HTTP call to embed anything, so no memory text leaves the deployment.
The one network access is the first fetch of the model artifact into
`<data_root>/models/fastembed/` ([data root](storage-and-workspaces.md#the-data-root-fr-10));
later loads read it from disk. It ships as Recallatron's `local-embeddings` extra, and the
module registers it only when that extra is installed. The model loads on first use in every
process that embeds: the worker, for memories, and whichever process serves a `dense` or
`hybrid` recall, for the query. One `embed()` call serves memories and queries alike, and a
returned vector that is not unit length fails the call.

What release one's provider receives is the memory's stored title and body, composed as
`embed_input(title, body)` (the title, one newline, the body), or a recall's bare query.
Recallatron's manifest declares an empty `sensitivity`, so no memory field carries the
`internal` or `restricted` tier. The embed input does not pass through the redaction renderer:
the release-one provider runs in process and sends nothing anywhere, and a remote provider
would have to route its input through the renderer before it could ship.

**Setting the provider in a deployment (issue #108, fixed in run 0d).** Core startup, the
worker and every CLI command call `register_module_settings()` before their first strict
resolve. It reads `modules.installed` on its own and registers the allowlisted modules'
settings, so `RHEO__recallatron__embedding__provider` or the same key in `deployment.toml`
resolves instead of failing with `SettingUndeclared`. The default image still installs without
the `local-embeddings` extra; the build argument `UV_SYNC_ARGS="--extra local-embeddings"` adds
it, and the flagship overlay sets both that argument and provider `local`. A deployment that
sets no provider runs with none: no embed job is enqueued, the `hybrid` default answers lexical
results with `dense_available = false`, and `recallatron.embedding.rebuild` refuses.

## The MCP facade

`apps/mcp`, served by the `core` process over streamable HTTP at the `mcp` surface (subdomain
mode `mcp.<base>/`; path mode `/mcp`). Bearer token only, of kind `mcp` or `runtime`; a `cli`
token is refused `token_wrong_kind`, and cookies are ignored on this surface
([presentation](identity-and-topology.md#tokens-for-cli-and-mcp-fr-4)).

**Mounting.** `rheo_app_mcp.transport.build_mcp_app` builds the gated application, and
`apps/core`'s `mcp_mount.py` serves it from the public listener. The core process's lifespan
builds it after startup, from the resolved `routing.*` settings and the loaded modules' surfaces,
binds it to the process's consumer registry, and runs the SDK's session manager until shutdown.
The server is **stateless**: each request gets a fresh transport, no `Mcp-Session-Id` is issued
or honoured, and a `POST` is answered with one JSON body. The bearer is resolved on every request
anyway, so no session state is needed, and SDK 2.2.0 would bind a session only to an
authenticated user object this gate never sets, which would let one token drive another's
session. Only `POST` reaches the facade; `GET`, `DELETE` and every other method answer 405. A
pure ASGI router in front of the FastAPI routes decides which requests are the surface:

- Path mode: exactly the surface path and that path with a trailing slash (`/mcp` and `/mcp/`),
  both answered by the one SDK route with no redirect. Longer paths under it go to FastAPI.
- Subdomain mode: every request whose `Host` is the `mcp` host, compared lowercased with the
  port and any trailing dot stripped. `/` is the endpoint; every other path on that host is a
  404, so the `mcp` host serves no `/auth/*`, `/api/*` or `/healthz`. A request on any other host
  never reaches MCP. Startup refuses an empty `routing.mcp.host`, or one whose host is also the
  shell, identity, `api` or a module host.

**The OAuth metadata exception (issue #287).** When [connector
sign-in](identity-and-topology.md#connector-sign-in-oauth-for-mcp-clients) is configured, the
router answers exactly two more documents ahead of the endpoint match, and nothing else: the
RFC 9728 protected-resource document and the RFC 8414 authorization-server document. Subdomain
mode serves them on the `mcp` host only, at `/.well-known/oauth-protected-resource` (with or
without a trailing `/`) and `/.well-known/oauth-authorization-server`; path mode serves them on
any host at `/.well-known/oauth-protected-resource/mcp` (and `.../mcp/`) and
`/.well-known/oauth-authorization-server/mcp`. Only `GET` is answered (JSON,
`Cache-Control: no-store`); any other method is `405` with `Allow: GET`. They need no bearer. The
surface is resolved once in the core lifespan, so a settings change takes effect at restart;
unconfigured, these paths behave exactly as before (404). `GET /` on the `mcp` host is still
`405` with `Allow: POST`.

The runtime's `url_for(config, "mcp", "/")` (`https://<public_host>/mcp/` or
`https://mcp.<public_host>/`) is therefore served in both modes. It is also the OAuth resource
identifier and the URL a connector is added by, trailing slash included. The bearer gate still
answers first: no bearer, or a refused one, is a 401 with the refusal state and no tool runs.
Unconfigured, the 401's `WWW-Authenticate` is the bare `Bearer` it has always been. Configured,
`build_mcp_app(..., resource_metadata_url=...)` makes every refusal from the gate send
`Bearer resource_metadata="<protected-resource URL>"` instead, the URL built through `url_for` by
the composition root and passed in as a string, so `apps/mcp` still imports nothing from routing.
The states, bodies and status are unchanged, and the bearer is read from the `Authorization`
header only, never from a query string.

**DNS-rebinding protection** is the SDK's, kept on and configured from the routing settings
rather than from its loopback default. The allowed `Host` values are exactly the surface's hosts:
`base_host` in path mode, `mcp.<base_host>` in subdomain mode, plus the same name under
`public_host` when that differs (a published port, `example.test:8443`). No wildcard port is
admitted for a real name, so a deployment reached on a non-default port says so in
`routing.public_host`, which is also what makes `url_for` print a usable URL. The allowed origins
are those authorities under `routing.scheme`; a client that sends no `Origin`, which is every
non-browser MCP client, is admitted. When `base_host` is `localhost` or `127.0.0.1` the list also
admits `localhost:*`, `127.0.0.1:*` and `[::1]:*` (and `mcp.<base_host>:*` in subdomain mode),
with origins under `http` and `https`, as the SDK's own loopback default does: a rebinding attack
presents the attacker's domain in `Host`, never a loopback name. A disallowed `Host` is 421 and a disallowed `Origin` 403, in both cases before a tool
runs.

**Session resolution.** The token resolves to an `access_token` row, and the boundary builds the
`WorkspaceContext` from it: workspace, actor `token`, role from the token's account membership,
`operation_set` from the token's snapshot rows, `audience = token`. A malformed, wrong-kind,
expired, revoked, or scope-invalid token is refused at the transport with a distinct state and
no tool runs (criterion 9).

**Connector tokens are ordinary `mcp` tokens.** A grant from connector sign-in is one
`access_token` row of kind `mcp` with `issued_from = connector` and `set_name = agent_default`, its
operation set snapshotted at issuance like any other. `resolve_token` does not know it came from
OAuth: the session resolution, the listing, the redaction and the audit (every call under one grant carries
the grant's token id) are the ones above. A refresh rotates the value in place on the same
row, so a superseded value matches no row and is `token_malformed`, which with the pointer in the
`401` is what sends the client to refresh. A tool outside the snapshot answers as for any token.

**Listing.** `tools/list` returns the registered tools whose operation is in the token's operation
set and whose module is enabled in the workspace, filtered again on every `tools/call`, so a tool
listed before a revocation is refused after it (idea document: discovery grants nothing).
That is **direct mode**, the default. A token issued in discover-then-call mode is listed a fixed
set instead ([discover-then-call](#discover-then-call)).

**Signature conventions.**

- Name: `<module>_<verb>[_<noun>]`; core tools use `workspace_`, `operations_`, `audit_`.
- Input: the operation's input model, with the reserved names forbidden at registration
  (criterion 6). Record references are strings in the documented form; a reference from another
  workspace resolves to nothing and the call fails `not_found`.
- Class: declared on the tool and required to equal the operation's ([module contract](module-contract.md#operations-tools-events)).
- Output: the operation's output model, rendered by the facade under the [redaction
  tiers](#tiers) with the token's `purpose` (`internal_analysis` when the token carries none),
  so a tool never returns a `restricted` field, a contact value, or a secret reference to a
  model, whatever the operation returns to a person.
  `rheo_core.operations.tool_facade.call_registered_tool` fills the outcome's `model_view` and
  the transport sends that as `result`, never the raw model; an outcome with a result and no
  `model_view` sends no `result` at all. An output model tiers its fields with the `Tiered`
  marker in `Annotated` metadata (`email: Annotated[str, Tiered(SensitivityTier.RESTRICTED)]`),
  because a tool's output is a model rather than a record and the manifest's `sensitivity` map
  is keyed by record type. The marker is read in any spelling: `X | None`, `Optional[X]`, a
  union arm or a container element (`list[Annotated[str, Tiered(...)]]`) tiers the field, the
  strictest marker winning. A field above the policy's tier is dropped, nested models,
  dataclasses, lists and mappings included; a class that marks any field withholds every field
  it leaves unmarked (extra and computed fields among them); every string left, set members and
  mapping keys included, and the error text, is masked as below; a `RootModel` renders its
  root; a set's members are rendered one by one. Wherever the walk cannot pair a value with
  its type (a serializer that reshaped it, a model that dumps to a string, a mapping key that
  does not dump as expected) it withholds the value if anything tiered could be inside it
  (a marker in its annotation, or a tiered model, dataclass, `TypedDict` or `NamedTuple`), and
  otherwise falls back to the dump with every string masked; never the raw dump. Operation
  registration refuses those shapes up front: an output holding a tiered model with a
  `@model_serializer`, a tiered field with a custom serializer, or a tiered `NamedTuple` is
  `RegistrationRefused`. A record of a type the workspace excludes
  (`<module>.redaction.exclude_types`) is dropped from a result, and a result that is itself
  one (its own `ref` names the type, checked before tiering so an unmarked `ref` still counts)
  comes back with `result: null` and a `withheld` reason, for a person's MCP token and a run's
  token alike. A write into an excluded type still succeeds and commits; the model is told
  only that the result is withheld, which avoids a retry writing it twice. A result's
  aggregate fields are not recomputed when excluded items are dropped: a `recallatron_read`
  window's `total` and positions, and a recall's provenance counts, still count them, a
  one-bit residual (the model can tell excluded memories exist) recorded here rather than
  closed. A number, a flag or a null is sent as dumped once its field's tier allows it. An
  output model may define `model_projection(policy)`, which runs before the walk and must
  return an instance of the same class: it is for a payload whose sensitivity is per row
  rather than per field, and it can only take away, since its return is still tiered and
  masked. Leads uses it (issue #436): its generic outputs are `internal`, the tier this
  table gives opportunity data, with `ref` and `revision` `public`, and the projection drops
  the `person.email` and `person.phone` field values and an observation's `verified_email`
  unless contact values are released, any extension field value a preset declares
  `restricted` (or that the handler did not look up), and a handoff's outbound `snapshot`.
  It also drops an observation's `external_subject_id`, and nested rows of an excluded
  record type that carry no `ref` (an opportunity's `qualification`, `drafts` and
  observation links). The hook runs on the result itself, never on a projecting model
  nested inside another output. A plain row that names itself with a `ref` (a list item)
  is dropped whole when that `ref` names an excluded type, as a model whose `ref` does is.
  A class with no marker is untiered and
  answers its JSON dump with contact values and secret references masked, which is every
  Recallatron, Current and core output model (Leads, Relationships and Finance's registered
  views carry markers): Recallatron's and the core's tools return the same fields as before,
  and a contact value inside a memory's text reaches a model as `[email withheld]` or `[phone
  withheld]` unless the allowance below is on. A write-class tool (every class above `read`)
  refuses input carrying one of those mask tokens `input_invalid`, so a model shown masked text
  cannot write the mask back over the real value through `recallatron_correct`,
  `recallatron_supersede` or `recallatron_remember`. A destructive, external, or financial call
  without an approval returns `approval_required` with the approval id and the operation id,
  distinct from success and from error (criterion 19). Both ids are fields of the tool result's
  structured payload (`approval_id`, `operation_id`), beside `state` and `error`; `error_text`
  names the approval in prose as well.
- Long-running operations return `{ operation_id, state }` and the caller polls
  `core.operation.get` through `operations_get`.

**No SQL, no repository.** A tool has no handler; `apps/mcp` imports the service registry and the
contracts and nothing from `rheo_core.storage` or any driver (criterion 20).

**Approvals are never given through MCP.** No token of any kind can carry `core.approval.*`:
the operations are non-token-issuable, refused at issuance and again at presentation
([tokens](identity-and-topology.md#what-a-token-can-never-carry-and-what-it-holds-for-a-gated-operation)),
so there is no MCP session in which the approval operation exists, and a model cannot approve
what it proposed. Approval happens in the web interface (R3 item 8). A tool may *request* an
approval on behalf of the actor, which is what `approval_required` is, and a destructive tool in
a token's set is that request right and nothing more.

**The tool set.** Each names one operation and restates its class and roles; the
operation tables in the module documents are authoritative. Phases one to three are release
one; the Leads job-search tools, Current and Finance came after it.

| Phase | Tool | Class | Roles |
| --- | --- | --- | --- |
| One (core) | `workspace_status` | read | owner, member, operator |
| One (core) | `operations_get`, `operations_list` | read | owner, member, operator |
| One (core) | `audit_list` (`limit` only; see below) | read | owner, operator |
| Core, discover-then-call only | `operations_catalog`, `operations_describe`, `operations_call` | read (the named tool's own class applies to a call) | owner, member, operator, service |
| Two (memory) | recallatron_recall, recallatron_read | read | owner, member, service |
| Two (memory) | recallatron_remember, recallatron_derive | mutate | owner, member, service |
| Two (memory) | recallatron_correct, recallatron_supersede | mutate | owner, member |
| Two (memory) | recallatron_forget | destructive | owner, member |
| Three (relationships) | `relationships_find_party`, `relationships_get_party`, `relationships_list_review` | read | owner, member |
| Three (relationships) | `relationships_create_contact`, `relationships_merge_parties`, `relationships_unmerge`, `relationships_resolve_review` | mutate | owner, member |
| Three (relationships) | `relationships_delete_party` | destructive | owner |
| Three (leads) | `leads_search`, `leads_list`, `leads_get`, `leads_get_observation`, `leads_pipelines` | read | owner, member, service |
| Three (leads) | `leads_get_handoff` | read | owner, member |
| Three (leads) | `leads_ingest_link`, `leads_attach_observation`, `leads_qualify`, `leads_schedule_followup`, `leads_resolve_followup` | mutate | owner, member, service |
| Three (leads) | `leads_capture`, `leads_update`, `leads_transition` | mutate | owner, member |
| Three (leads) | `leads_handoff` | mutate; writes the handoff record and, with Current enabled, stages `current.item.create_external`, which waits for a person's approval; with no destination it returns `unavailable` (criterion 64) | owner, member |
| Three (leads) | `leads_connection_create_webhook`, `leads_connection_rotate_secret`, `leads_connection_revoke_secret`, `leads_connection_revoke` | mutate | owner |
| Three (leads) | `leads_prepare_followup` | draft | owner, member, service |
| Three (leads) | `leads_delete` | destructive | owner |
| Leads job search | `leads_get_proposal`, `leads_match_library_answer` | read | owner, member, service |
| Leads job search | `leads_save_library_answer` | mutate | owner, member |
| Leads job search | `leads_request_proposal`, `leads_update_proposal`, `leads_delete_proposal`, `leads_set_proposal_section`, `leads_use_library_answer`, `leads_request_pricing`, `leads_set_proposal_milestone` | draft; text only, nothing is sent to the job board | owner, member |
| Five (current) | `current_get`, `current_list`, `current_list_projects`, `current_areas`, `current_summary` | read | owner, member, service |
| Five (current) | `current_create`, `current_update`, `current_status` | mutate | owner, member, service |
| Five (current) | `current_close_by_source`, `current_comment`, `current_add_dependency`, `current_remove_dependency`, `current_create_project`, `current_update_project` | mutate | owner, member |
| Five (current) | `current_delete_item`, `current_delete_project` | destructive | owner |
| Finance | `finance_status`, `finance_coverage`, `finance_documents`, `finance_sinks`, `finance_lines`, `finance_open_items`, `finance_owed`, `finance_trace`, `finance_upcoming` | read; every restricted field left out of the registered output | owner. `explicit_only`: reached only by a `module_read:finance` token or an explicit list ([package sets](identity-and-topology.md#the-named-package-operation-sets)) |

`audit_list` declares `limit` and nothing else. `core.audit.list`'s two opt-ins,
`include_tool_telemetry` and `include_deletions`, open owner/operator-only collections (tool
telemetry, and the deletion ledger with its exact closure counters), so a tool call naming either
is `input_invalid` and a model reads the audit records alone: metadata (actor, operation, subject
reference, request digest, outcome) with no payload. The tool's narrowing binds the tool call
only, so the operation enforces the same rule on every surface: it refuses either opt-in
`operation_not_permitted` for an `mcp` or `runtime` token (a token whose row is gone counts as
one). Since issue #130 the `api` surface refuses `mcp` tokens outright (`token_wrong_kind`), so
over HTTP that refusal is reached first. A person with the role still asks for both through a
session or a `cli` token. The listing filters on role, so a member's token is never offered
`audit_list`.
A runtime run's token holds only the tools its caller named in `core.runtime.run`, so none of the
three reaches a run that did not ask for it.

Entity list/get have no MCP tool in release one, so no model reaches them; they are reachable over
the API by a token whose set holds them. Tool origin and delegated operation availability
are checked on every discovery/call; a cached listing grants no authority. READ query text is not
persisted in release-one tool telemetry. Metadata telemetry is workspace-scoped,
owner/operator-readable and bounded to seven days and ten thousand rows or a tighter workspace
setting; failure cannot change a tool result.

No tool in the production set is external or financial class. The recording sink and the
destructive fixture are test-harness registrations, never in the production set (criterion 18).
The one production external-class operation, `current.item.create_external`, has no tool: Leads
stages it, and it runs only after a person approves it in the web interface.

Release one ships **no no-query context bundle**: every memory a run is shown is one its caller
named by reference in `core.runtime.run` or one the run fetched itself through
`recallatron_recall` or `recallatron_read`, and a tool that handed a model a bundle of memories
it never asked for is out of scope for this release.

### Discover-then-call

Every tool a client can see costs its schema in every session's context, and every module adds
tools to the one surface. A token issued with `--discover` (`rheo token issue ... --set
agent_default --kind mcp --discover`, or `discover: true` on `core.token.issue`) is listed at
most five tools, however many modules are installed:

| Tool | What it does |
| --- | --- |
| `operations_catalog` | Lists the tools this token may call through `operations_call`: name, class and description, sorted by name, with an optional `query` substring filter and a `limit` (1 to 500, default 100). |
| `operations_describe` | One of those tools' name, description and input JSON schema, as `tools/list` would have shown them in direct mode, plus its safety class. |
| `operations_call` | Calls one of those tools by name with `input`, and returns what calling it directly returns. |
| `operations_get`, `operations_list` | Unchanged. They stay direct because they are how a client polls a long-running call or one held at `approval_required`. |

`operations_list` lists this workspace's operation *records* (calls that ran or are pending), not
the operations a token may call; the catalogue is `operations_catalog`. `workspace_status`,
`audit_list` and every module tool are one `operations_call` away when the token holds them.

**How the mode is represented.** `--discover` adds one operation, `core.tool.call`, to the token's
snapshot, and holding it is the mode. The three new tools name it, so a token holds all three or
none. No named package set contains it (the three rule sets each subtract it, and `alert_writer`
does not name it), so every existing token and every `--set` issuance keeps the direct listing.
No schema change: the grant is an ordinary `access_token_operation` row, and revoking the token or deleting that row
returns nothing but the listing to direct mode. `core.tool.call`'s own handler refuses
`tool_facade_only` if it is dispatched directly (the `api` surface, a `cli` token): the facade
answers the three tools itself, and the tool registry refuses any other tool that names the grant.

**`operations_call` is the direct path, not a second one.** The facade answers it by running its
own call function again for the named tool, so the named tool goes through every step a direct
call does, in the same order, against the same context: tool origin, delegated operation, the
token's snapshot and the role (a tool outside the grants is `not_found` with the same text a direct
call gets); the tool's own input model, with unknown argument names refused `input_invalid` and
reserved names impossible; the mask-token refusal for a write-class tool; `dispatch` with its
authorization, safety class, approval hold (`approval_required` with `approval_id` and
`operation_id`, never a success wrapping it) and audit row, which names the operation that ran;
the telemetry row, which names the tool that ran; and the rendering under the token's `purpose`.
`operations_call` cannot name itself or the other two discover tools. The catalogue and the
description are built from the same availability check, so they list exactly what
`operations_call` accepts, and a name it would refuse is `not_found` in both. A token in this mode
that calls a hidden tool directly by name gets `not_found`: callable directly still means listed.

**Not for runtime runs.** A run's `permitted_tools` become the adapter's pre-approved tool list
(the Claude CLI's `--allowedTools`), and pre-approving `operations_call` would pre-approve every
tool the run's snapshot reaches, including ones the caller never named. So `core.runtime.run`
refuses `operations_call`, `operations_catalog`, `operations_describe` and `core.tool.call` in
`permitted_tools` with `discover_tool_not_permitted`, and a run's token is always in direct mode.

**When to use which.** Use direct mode for a client that calls a few tools often and benefits from
seeing their schemas up front, or a token scoped to one module; runtime runs are always direct. Use discover-then-call for a general-purpose agent client
whose token spans many modules, where paying for every schema in every session costs more than one
extra `operations_describe` round trip before the first call to a tool. The grants are the
authority either way; the mode changes only what is listed.

## The redaction contract

What leaves the deployment for a model provider, and what does not. FR 13 and FR 27 fix the
boundary; this is the operational rule.

### Tiers

Every field of every record type is in one tier, declared in the owning module's manifest
(`sensitivity`).

The enforcement lives in `rheo_core.redaction`. A record type's fields are tiered in the
manifest's `sensitivity` map (record type, then field, then tier); a pydantic model's fields
(an event's `data`, an operation's output) are tiered with the `Tiered` marker on the field,
because a model is not a record type and a name match across the two would refuse events the
design names on purpose (a contact-permission record is `restricted` whole, and
`leads.contact_permission.withdrawn` carries its `party_ref` and `purpose`). The policy is
`TierPolicy`: `public` always, `internal` for the purposes `redaction.internal_purposes` lists,
`restricted` never as a field. Recallatron declares no tiered field, so the only change to
what it sends is the free-text mask and the exclusion list.

| Tier | Contents | Sent to a model |
| --- | --- | --- |
| `public` | Titles, stage labels, notes the workspace wrote for itself, message bodies the sender addressed to the workspace, qualification explanations | Yes, when the caller may read the record. |
| `internal` | Party display names, organization names, opportunity value estimates, dates | Yes for purposes the workspace enables (`redaction.internal_purposes`, default `respond, follow_up, internal_analysis`, `subset` floor), no otherwise. |
| `restricted` | Contact point values (email, phone, address), permission records, member credentials, every secret reference, other members' personal material, raw delivery payloads | Never by default. `redaction.contact_points_to_model` (`and` floor, package default false) allows contact point values for **every** purpose when both the operator's value and the workspace's are explicitly true (widened from `respond` only by the maintainer's decision in the issue #130 review). The workspace's opt-in must be a row: a workspace with no row for the key is not opted in whatever the deployment says, so the operator's `true` is a permission, never a default (`ResolvedSettings.set_by_workspace`). Nothing enables the rest. As built, the allowance lifts the free-text contact mask; the default renderers never release a `restricted` field, because the tier does not say which restricted fields are contact values, and a module's own `render_for_model` may release its contact point fields when `TierPolicy.contact_points_allowed` is true. Secret references are masked whatever the allowance says. |

Secrets are not a tier; they cannot enter a context item because no domain service can resolve
one. The tier for secrets exists so that a *reference* string in a record is also withheld.

### The context builder

`rheo_core.runtime.build_context(ctx, refs, *, uow)`. For each reference, in order:

1. Resolve it under `ctx` through the record resolver (`resolve_in`, which for a memory
   applies Recallatron's eligibility rule) and drop it unless it is live and readable.
2. Drop it if `<module>.redaction.exclude_types` lists its record type (below).
3. An **untiered** record type (no `sensitivity` entry and no `render_for_model`, which is
   every Recallatron type) sends its head's `display` text (for a memory, its title), tagged
   `public`: a module that tiers none of a type's fields has declared nothing withheld, and the
   tier table puts titles in `public`.
4. A **tiered** record type sends what its renderer allows. The manifest's `RecordType`
   declares `load_for_model(ctx, uow, ref)`, which reads the record's fields (a resolver
   answers only a head), and optionally `render_for_model(record, tier_policy)`, the ratified
   renderer. With none, the default renderer writes one `name: value` line per field the
   policy allows and omits the rest; a field the loader returns and the tier map does not name
   is omitted too, the fail-closed reading of a point the design leaves open. A record that
   renders to nothing is skipped, and its `display` is never the fallback, because for a tiered
   type the label's tier is exactly what nobody declared.
5. Mask free text, then cap total bytes at `runtime.max_context_bytes` (package default
   200000, floor `min`). Secret references (`secret://...`, any case) are always masked;
   email addresses and phone numbers are masked unless the contact-point allowance is on,
   which takes the operator's value **and** an explicit workspace row of `true`: a workspace
   with no row for the key is not opted in, whatever the deployment says.
   The patterns are conservative on purpose (`rheo_core/redaction/masking.py`): an address
   with a letters-only top-level domain (Unicode letters allowed), a `+` international
   number with a country code starting 2-9 and 9 to 15 digits, or a North American
   `NPA-NXX-XXXX` whose area code and exchange start 2-9, one separator throughout,
   optionally led by `1` or `+1`, a `Tel.` prefix and an extension (`x12`, `ext. 7`)
   included, non-breaking hyphens and en dashes accepted as separators; never a bare run of
   digits, an ISO date, a UUID, a dotted quad or a longer dashed id. They are a backstop
   behind the field tiers. Known limits: three space-separated numbers that satisfy the NANP
   digit rule (`256 512 1024`, `299 399 4999`) still mask; full-width digits, a seven-digit
   local number and a postal address are not recognised. The write-back refusal matches mask
   tokens after NFKC normalisation, casefolding and whitespace collapsing, so
   `[EMAIL WITHHELD]` and a no-break-space variant are refused too.

The run's task text has its secret references masked before the request is built, so no
adapter can send one. Contact values in the task are not masked: the task is the person's own
instruction, so an address they typed into it is meant to reach the model (#149).

The mask runs on the text the renderer hands over, so a resolver that truncates its own
`display` can cut an address before the mask sees it; Recallatron's label is the whole
title and is not exposed to this. The design goes further than what is built in one respect:
obtain memory items only through `recallatron.memory.recall` with the same `purpose` (which
applies the audience, purpose, link, and contact-permission filters,
[memory](memory.md#retrieval-fr-27-fr-30-criteria-27-and-31); FR 27). Derived memories carry
the intersection of their sources' audiences and purposes, so the filter on a memory is never
looser than on what it was made from (criterion 28).

**Purpose comes from the context's principal, not from the argument.** When
[`ctx.principal`](overview.md#the-workspace-context) carries a bound purpose — a runtime token's,
or a job's or approval's stored purpose on a rebuild — that purpose is the one applied.
`build_context` takes no purpose argument at all, and a stored job purpose that disagrees with
its token's refuses `purpose_mismatch` when the job's context is rebuilt, rather than narrowing
or widening silently. A run therefore cannot reach memory outside the purpose its token was
issued for by passing a different value. An unbound authenticated person or
service browsing without a bound purpose has no memory-purpose gate at all, which is the
ordinary interface case and not a bypass: the audience, link and contact-permission filters
still run in full.

### Retention and control

- The core stores context references and a digest, and transcripts for the retention period or
  until a record the run was shown is deleted, whichever comes first
  ([the cascade](deletion-export-migration.md#the-cascade); the deletion half is not built yet,
  so today only `core.retention_sweep` removes transcripts).
  The provider's copy is outside the deployment's control, and the documentation says so rather
  than claiming otherwise. The CLI's local files are directed under the data root by the
  per-workspace configuration directory and swept with the transcripts; the contract claims only
  that the deployment removes what it can see, and the phase-one runtime test (a run resumed
  from a second operation) is where a builder verifies the executable writes nowhere else
  before the claim is widened.
- The workspace owner controls the internal-purpose list and the contact-point allowance within
  the operator's floor, the runtime and model allow lists within the operator's, and transcript
  retention within the operator's maximum.
- A record type can be marked `never_to_model` at the workspace level per module
  (`<module>.redaction.exclude_types`, a list of the module's record type names, `union`
  floor so a workspace can only add to the operator's list), which the builder honours before
  tiering, for tiered and untiered types alike. The loader declares the key for every loaded
  module that owns a record type, and the manifest reserves `<module_id>.redaction.*` to the
  core so no module declares a key there itself. An operator value for it in the environment
  or `deployment.toml` resolves, because module settings are registered before the first strict
  resolve (issue #108).
