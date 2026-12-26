# Deletion, export and restore, and migration verification

**Part of:** the [architecture specification](README.md). Designs against R5, FR 28, FR 46,
FR 51 to FR 53, and criteria 21, 29, 32, 36, 65, 67. Also answers the disaster-recovery half of
idea-document question 13 for release one.
**Decision:** A14 (deletion coordinator with synchronous participants). See the
[decision list](README.md#architecture-decisions).

## Record-level deletion (R5, FR 51)

### The operation

`core.record.delete(ref)`, destructive class, per-action confirmation, no standing grant. Any
module can call it for a record type whose manifest marks `deletable = true`. Six types are
deletable today, all built: the three R5 types (`leads.observation`, `relationships.party`,
`leads.opportunity`), `recallatron.memory`, whose `recallatron_forget` tool is this same
coordinator, and Current's `current.item` and `current.project`, whose `current_delete_item`
and `current_delete_project` tools call it too. Finance declares no record type, so nothing of
its ledger is deletable through it.
Who may call it per type is the manifest's `delete_roles`
([module contract](module-contract.md#operations-tools-events)).

### The cascade

The coordinator runs the whole cascade in **one transaction** against the workspace database,
which the one-database-per-workspace layout makes possible without a distributed step. Order:

1. **Guards.** The approval is rechecked (window, both actors); the record must still exist at
   the approved revision.
2. **Owning module.** The owner's registered `delete(ref)` removes the record and every row it
   owns for that record and returns the set of references it removed:
   - an observation: its fields and payload, its `opportunity_observation` rows, and the
     `opportunity_field_state` rows that name it as their evidence, after which Leads re-derives
     each affected field from the opportunity's remaining observations in the same transaction
     ([field derivation](intake-and-events.md#field-derivation-fr-37)), so no value whose only
     evidence was the erased observation stays on an opportunity;
   - an opportunity: its field state, notes, observation links, party links, qualifications,
     drafts, handoffs and snapshots;
   - a party: its contact points and affiliations, and the free-text `evidence` of every
     `merge_record` that names it as survivor or merged (set null; `evidence_refs` stay), because
     a reviewer's note about why two records were one person can restate that person
     ([relationships](relationships.md#deletion-r5));
   - a memory: its purposes, embeddings, links, and mentions;
   - a work item: its comments, signals and dependency edges in both directions; its
     `source_item_link` row stays as a tombstone with its project unchanged
     ([ADR-0001](../adr/0001-leads-current-project-link.md));
   - a project: nothing it owns is removed with it; its items are detached (`project_id`
     cleared, revision moved on) and its source links record the deletion.

   That set is normally the one reference; a party that is a merge survivor also returns its
   alias rows, which it removes with it ([relationships](relationships.md#deletion-r5)). Steps 3
   to 6 run once per reference in the set.
3. **Deletion participants.** Every module enabled in the workspace that declared a
   `DeletionParticipant` for the type runs its handler in the same transaction:
   - `recallatron.on_record_deleted`: run the memory module's one invalidation rule with reason
     `source_deleted`, which removes every memory linked to the reference and every memory
     derived from those, with their embeddings and index entries
     ([memory](memory.md#correction-and-supersession-fr-28-criterion-29); FR 28, criterion 29).
   - `leads.on_party_deleted`: null `observation.party_ref` for every observation that named the
     reference, so they remain as unlinked evidence (R5); set `opportunity_party.removed_at`
     for every link that named it.
   - `leads.on_observation_deleted`: keep the `delivery_receipt` row; delete its
     `delivery_payload`; null `body` on every `delivery_conflict` row of that receipt; set the
     receipt's `state_detail = observation_deleted`.
4. **Core participants.** Queued jobs and pending external actions with
   `depends_on_ref = ref` (or whose destination is the deleted party) are set `cancelled`
   (criterion 65). Approvals bound to the reference go `invalidated` and their
   `approval_payload` rows are deleted. Every `runtime_transcript` row of a run whose
   `runtime_request_context` names the reference is deleted, because a transcript can restate
   what the model was shown; the `runtime_request` row stays, holding references and a digest
   ([runtime](runtime-and-mcp.md#what-the-core-records-about-a-run)). Outbox rows are not
   touched, because event `data` never carries personal content
   ([events](intake-and-events.md#events-and-the-outbox-fr-15)); only references, which are
   to resolve to `deleted` once the resolver reads the deletion record (not built yet; see
   below).
5. **Held exports.** Every `export_record` whose `export_record_ref` rows include the reference is
   marked `state = removed_by_deletion` with `removed_at` and the deletion record id.
6. **Deletion record.** `core.deletion_record` is written.
7. **Commit.** After commit, the coordinator deletes the marked export artifacts from the data
   root; the erasure transaction always enqueues
   `core.exports.sweep` as a durable retry, so failure to remove a file leaves the
   export record marked and cleanup queued. The record says why the artifact
   is gone before the artifact is gone, never the reverse.

A participant that raises aborts the whole deletion; the record survives untouched and the
operation reports the participant's error. Deletion never cascades to another workspace, to
shared credentials, or to unrelated records (idea document).

### The deletion record

| `core.deletion_record` column | Meaning |
| --- | --- |
| `id uuid`, `deleted_at` | |
| `record_type text`, `record_id uuid` | What, by identifier only. |
| `actor_kind`, `actor_id`, `approval_id uuid null` | Who, and the confirmation. `approval_id` is null only when `actor_kind = system` and the deletion is the memory retention sweep, which is R5's one permitted scheduled expiry ([memory](memory.md#retention-fr-29-criterion-30)). |
| `participants text[]` | Which participants ran. |
| `cancelled_job_count integer`, `cancelled_action_count integer`, `removed_export_count integer`, `invalidated_memory_count integer` | Counts only, and restricted audit data rather than caller output: a count of what a deletion reached can describe records across audiences the caller may not read, so the four are readable through the owner/operator audit surface (`core.audit.list`) and are never part of the operation's own result. |
| `cause text` | user_erasure or retention_expiry; never a caller-selectable approval bypass. |
| `retained_successor_ref text null` | Canonical successor captured only for scheduled expiry of a superseded memory, so restore can validate content-free ancestry after physical predecessor removal. Never source content. |

No column can hold content from the deleted record; the model has no field for it, and the test
in criterion 65 asserts no field value from the deleted record appears anywhere in the row. The
record resolver is to return `state = deleted` for the reference from this table; that lookup is
not built yet, so today a deleted reference resolves to `Unavailable` like any absent row.

The persisted outcome has exactly four counters, restricted to owner/operator audit
data; the caller receives `deletion_ref` only. Core now records cancellation of
reference-bound queued/leased jobs and held approvals, removes matching runtime
transcripts, and marks held exports for deletion in the same transaction. Newly
published exports index owned record references and canonical provenance references
from the exact archived snapshot. Legacy artifacts without an index are invalidated
conservatively. Local artifact bytes are removed after commit, with a durable worker
retry for failed cleanup. A lifecycle lock serializes export publication with erasure.

For confirmed user erasure, Recallatron removes memories linked to erased Leads
observations/opportunities and Relationships parties, then their derived descendants,
with embeddings and index entries. Unrelated memories survive. Scheduled memory expiry
retains its separate supersession-lineage rule. Deletion cause/successor metadata is exported and
validated with the ledger; it is not an erasure bypass for restoration.

### Deletion is not withdrawal

`leads.contact_permission.withdraw(party_ref, purpose, channel, reason)` sets `withdrawn_at` on
the permission, or writes a withdrawal row when no permission was ever recorded
([contact permission](intake-and-events.md#contact-permission-records-fr-46)), and leaves every
record in place; queued actions fail closed at their guard and derived memory stops being
retrievable for the purpose (criterion 61). `core.record.delete` removes the record and leaves
permissions and suppressions untouched. The interface offers them as two actions on a party with
two confirmations, and neither operation calls the other (FR 46, R5).

### Receipts and re-delivery

The receipt outlives the observation with `source_event_id`, `content_digest`, `byte_length`,
`received_at`, `source_occurred_at`, and no payload. A later delivery with the same identifier
hits the unique index; the intake path finds the receipt's `state_detail = observation_deleted`
and records a `delivery_conflict` of `kind = deleted_observation` whatever the digest, holding
the new delivery's digest, byte length, and receipt time and **no body**, so the observation is
never recreated, the erased person's payload never lands again, and the conflict is visible on
the connection (criterion 65, FR 51). A `digest_differs` conflict recorded before the deletion
had its body nulled by the cascade, so after deletion no row under that receipt holds a payload.
Only an operator command that deletes the *receipt* would allow the event to be accepted again,
and release one ships no such command.

## Export and restore (FR 52)

### The artifact

One zstd-compressed tar, `<data_root>/workspaces/<id>/exports/<export_id>/<export_id>.tar.zst`,
written by the export job from one read-only `REPEATABLE READ` snapshot of the workspace:

```text
manifest.json          core version, contract version, workspace id and slug, owner account id,
                       created_at,
                       modules: [{ module_id, package_version, state, schema_version,
                                   export_format_version }],
                       settings_digest, record_counts per category, approval_count
settings.jsonl         workspace and member settings, one row each; secret references, never values
core/
  approvals.jsonl      every non-terminal approval, written with state = requires_reapproval
  operations.jsonl     non-terminal operations, written as unresolved
  audit.jsonl          the audit log
  deletions.jsonl      deletion records
modules/
  <module_id>.jsonl    one line per row, each carrying a `record` discriminator, in the module's
                       declared export format, validated against its JSON Schema before the
                       export completes
```

Every exportable module's rows are written by its `exporter` through a core writer that
enforces the schema. The core writes its own tables. Secret values are absent by construction:
no exporter can resolve one. Copies of workspace files are to travel with the records that
reference them; the artifact carries none yet. The one module that stores files in the data
root, Finance (under `workspaces/<id>/uploads/finance/`), is not in the export at all.

A module is in the artifact only when the workspace installed it and its manifest declares at
least one exportable record type (`_exportable` in `rheo_core/exports/artifact.py`). Today that
is Recallatron, Relationships, Leads and Current. Finance declares none, so its ledger state
never enters a workspace export; it moves with `finance state export` instead
([Finance](../../modules/finance/README.md)). Some rows are left out or rewritten on purpose:

- **Leads** leaves out the job feed's pending authorization, its run history
  (`leads.jobfeed_run`), the model call log and the Current link repair cursor; it exports the
  job feed connection without its token reference, registered client, run claim and backoff.
  A posting's attached files (`leads.job_attachment`, export format 18) are exported whole,
  the text of the files that were read included; their download addresses were never stored.
- **Current** exports every table, `source_item_link` included.
- **Core** writes no `external_action` rows, so a pending action does not travel.

`export_format_version` is the compatibility contract for a module's exported rows. If the
row shape changes, the module must bump that version; the core refuses an artifact whose
recorded version differs from the host's version. An importer owns the upgrade logic for
older rows within the format it accepts. The manifest's recorded `schema_version` is
informational for the restored workspace and is not used to select a migration point for
export rows.

Format versions today (each manifest's `ExportDeclaration.format_version`):

| Module | Format | What the latest version added |
| --- | --- | --- |
| `leads` | 17 | the Job search preset's fifth version and the job mappings' fourth, which add `saved`; 16 carried the moves that reopen a passed or lost job, 15 the stated-price version and 14 each handoff's attempt count, Current project projection and qualification (`modules/leads/src/rheo_leads/export.py`) |
| `current` | 2 | `source_item_link`, row for row (`modules/current/src/rheo_current/export.py`) |
| `recallatron` | 1 | |
| `relationships` | 1 | |
| `finance` | 1 | declared, but its exporter and importer refuse, since it has no exportable record type |

### Export records

| Table | Columns |
| --- | --- |
| `core.export_record` | `id uuid`, `kind` (`export`, `restore`), `artifact_path null`, `source_digest bytea null`, `created_at`, `created_by_id`, `state` (`in_progress`, `complete`, `failed`, `removed_by_deletion`), `removed_at null`, `deletion_record_id null`, `byte_length null`. A `restore` row records the digest of the artifact restored from and holds no path; the reference index below is written only for `export` rows. |
| `core.export_record_ref` | `export_id`, `record_ref` for every record of a deletable type in the artifact. `run_export_job` populates this index from the exact archived module snapshot, including canonical provenance references. |

The reference index exists for one reason: criterion 65's "the export artifact is gone from the
data root and its export record says why" needs the coordinator to find which artifacts carry a
record without opening them. It is bounded by the number of deletable records times the number
of held exports, and the sweep removes rows with their artifacts.

### Restore

`rheo workspace restore <artifact>` on the operator command, or `core.workspace.restore` for an
owner into a workspace the control plane does not yet know:

1. Read and validate `manifest.json`; refuse if the contract version is unsupported, or if any
   listed module is not loaded by this host or declares an `export_format_version` other than
   the host's, naming it. An older format is therefore refused; the module's importer upgrades
   older rows only when they remain within the current format contract.
2. Create the workspace row with the recorded id and slug (identifiers are globally safe, so the
   id is kept and comparison in criteria 21, 36, 67 is by id), provision the database, apply the
   core chain, and hold the row in state `restoring`.
3. In one transaction from here to the commit: create each loadable module's extensions and run
   its whole chain to the host's head, then write its `module_state` row from the artifact. This
   schema migration is separate from export-row compatibility; the module importer handles any
   older rows admitted by its format contract.
4. Import settings, approvals, operations and the audit log; then each module's rows through its
   `importer`, parents first; then the deletion records, which a module's ancestry check reads;
   then each module's second pass, which resolves self-references.
5. Every approval lands `requires_reapproval`. An operation bound to a restored approval lands
   `approval_required` and any other lands `unresolved`, so nothing executes until a person
   approves again (criterion 21). External actions are not in the artifact, so nothing can
   execute from one. Modules restore their own in-flight state as unproven: a Leads handoff
   that was `pending` lands `unresolved` (`result_detail = restored_unresolved`) and never
   restages; a queued or running proposal or pricing request lands `failed`
   (`failure_kind = restored`); an active webhook connection lands `needs_credential`; the job
   feed connection lands `authorization_required`, so the owner reconnects. Member credentials
   landing `needs_value` is not built.
6. Write an `export_record` of `kind = restore` with the source artifact's digest, commit, and
   set the workspace `active`.

The comparison the criteria require is a supported operation, `core.workspace.digest`, that
returns a line count and a SHA-256 digest per category of the export serialisation (the core
categories plus one per exportable module), read through the same snapshot an export uses, so
"match by comparison" is one call on each side.

## Migration verification (FR 53)

Predecessor migrations are verified before switchover and the result is kept where
the data lives. The maintainer's 2026-09-28 amendment replaces the previously
proposed old/new retrieval-match tolerance, including its 0.05 default, with the
preservation, index/access and new-memory function checks in FR 53 and criterion 32.
Planned legacy-memory queries, labelled expected records and old-memory relevance
scores are not gates; random spot checks are optional/informal and partial or
missing recall of preserved legacy material may be improved later. The
generic `core.migration_verification` table and module switchover API proposed
here were not built; they are not prerequisites for the one-time release-one
transfer. See [decision-ledger entry 16](../ideas/rheo-stream-idea.md#recorded-changes-of-direction).

Its private, checksum-bound verification record must identify:

- the exact source snapshot and approved mapping/extract artifacts, target
  workspace and tested importer version;
- source-to-destination counts and identity accounting by source class, valid
  destinations and explicit loss/omission decisions; an unexplained missing
  record is not a pass;
- preservation of original timestamps, lifecycle/status, available provenance
  and intended searchability/access, with historical evidence distinguished from
  curated memory;
- repeated-import and erasure/no-resurrection proof, index coverage and access
  checks, with any informal legacy-recall observations recorded only as optional
  diagnostics, not a relevance pass/fail;
- separate automatic save-and-recall proof for new eligible memories through the
  intended client with correct access, using benign operator-chosen examples
  rather than an owner-authored query plan or benchmark;
- backup/restore, producer/drain/one-writer evidence, rollback and the separately
  authorized final cutover boundary.

Preparation or synthetic checks alone do not prove final data transfer. The
one-time job must not switch clients or writers automatically. The maintainer
reviews the exact private artifacts and verification before separately authorizing
live actions; unsupported/lossy mappings retain their own decision gate. Reports,
source artifacts and source identifiers must not be published in repositories,
messages, logs or unrelated external services. Authorized owner-only destination
storage is not public disclosure. Keep the exact tested importer and private
verification and rollback records after its execution path is retired. Repository isolation checks
guard migration-output paths; they do not approve arbitrary report contents.

## Disaster recovery for release one

Answers the remainder of idea-document question 13 at release-one scale.

- **What is backed up.** The control-plane database and every workspace database, plus the
  data root (secrets directory, workspace files, exports). Postgres backups are the
  operator's, on the operator's schedule. `deploy/backup/rheostream-pgdumpall.sh` is the
  flagship's nightly job: one `pg_dumpall` of the whole cluster (so every workspace database
  is in it), checked for a clean gzip stream, a minimum size and pg_dumpall's completion line,
  then kept by count (14 daily, 8 weekly by default). It does not copy the data root; that
  stays the operator's ([deploy](../../deploy/README.md#backups)).
- **What restore means.** Two paths, both exercised: a database-level restore of a cluster
  backup, which is Postgres's own procedure; and the application-level export and restore above,
  which is the path the acceptance criteria drill at the end of each phase.
- **How it is tested.** Criteria 21, 36, and 67 are the drill: export, restore into an empty
  deployment, compare by digest. Running them in CI at every phase end is the release-one
  disaster-recovery test plan. Restoring a cluster backup into an empty cluster is written up
  in the [deploy guide](../../deploy/README.md#restore); it is not automated as a drill.
- **What is not covered.** Point-in-time recovery, replica failover, and per-workspace encryption
  keys are the hosted edition's ([later phases](later-phases.md#phase-8-the-hosted-edition)).
