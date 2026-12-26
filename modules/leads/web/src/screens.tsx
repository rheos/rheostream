import { Suspense, use, type ReactNode } from "react";
import type {
  OperationOutcome,
  ScreenProps,
  ShellApi,
} from "@rheo-stream/web-contract/screen";
import { ActionForm, type FormProps } from "./action-form";
import { ModalForm } from "./modal-form";
import {
  JobFeedCollector,
  JobFeedConnect,
  JobFeedRevokeOnly,
  jobSearchPipelines,
} from "./jobfeed-panel";
import { JobHeader, JobQueue, type Choice } from "./queue-view";
import type { Sort } from "./queue";
import {
  cookieText,
  parsePrefs,
  postingUrl,
  prefsQuery,
  QUEUE_PREFERENCE,
  undoTarget,
} from "./queue";
import type { FinishState } from "./finish-connecting";
import { PasteCapture } from "./paste-capture";
import { JobPaste } from "./job-paste";
import { attachmentsOf } from "./attachments";
import { ProposalWorkflow } from "./proposal-workflow";
import { ReviewQueue } from "./review-view";
import { ScoringView } from "./scoring-view";
import {
  CurrentHandoffHistory,
  HandoffStatusSummary,
  QualificationHandoffEntry,
  QualificationStaleWarning,
} from "./handoff";
import {
  data,
  date,
  zoneOf,
  detailRef,
  pipelineRef,
  JOBSEARCH_PRESET_ID,
  items,
  label,
  pageOffset,
  read,
  row,
  rows,
  str,
  unwrapped,
  type Row,
} from "./data";
import styles from "./leads.module.css";

const NAV = [
  ["queue", "Job queue"],
  ["review", "Review queue"],
  ["scoring", "Scoring"],
  ["list", "Opportunities"],
  ["board", "Pipeline"],
  ["capture", "Capture inquiry"],
  ["connections", "Connections"],
] as const;
function Frame({
  shell,
  active,
  title,
  description,
  bare = false,
  children,
}: {
  shell: ShellApi;
  active: string;
  title: string;
  description?: string;
  /** The children draw their own heading below the navigation. */
  bare?: boolean;
  children: ReactNode;
}) {
  return (
    <section className={styles.surface}>
      {bare ? null : (
        <header className={styles.header}>
          <div>
            <h1 className={styles.heading}>{title}</h1>
            {description ? <p className={styles.intro}>{description}</p> : null}
          </div>
          {active === "list" || active === "board" ? (
            <a className={styles.primary} href={shell.href("capture")}>
              Capture inquiry
            </a>
          ) : null}
        </header>
      )}
      <nav className={styles.nav} aria-label="Leads">
        {NAV.filter(
          ([id]) => id !== "connections" || shell.role === "owner",
        ).map(([id, text]) => (
          <a
            key={id}
            href={shell.href(id)}
            aria-current={active === id ? "page" : undefined}
          >
            {text}
          </a>
        ))}
      </nav>
      {children}
    </section>
  );
}
function Failure({ outcome }: { outcome: OperationOutcome }) {
  return (
    <div className={styles.empty} role="alert">
      <h2>
        {outcome.state === "refused" && outcome.code === "not_found"
          ? "Record unavailable"
          : "Could not load this view"}
      </h2>
      <p>
        {outcome.state === "refused"
          ? outcome.text || "Your access may have changed."
          : "The service did not respond. Reload to try again."}
      </p>
    </div>
  );
}
function Form({
  shell,
  ...props
}: Omit<FormProps, "submit"> & { shell: ShellApi }) {
  return shell.submit ? (
    <ActionForm {...props} submit={shell.submit} />
  ) : (
    <p className={styles.meta}>Editing is unavailable in this view.</p>
  );
}
function Options({ catalog }: { catalog: Row[] }) {
  return (
    <>
      {catalog
        .filter((r) => r.kind === "pipeline")
        .map((r) => (
          <option key={str(r.id)} value={str(r.id)}>
            {str(r.name)}
          </option>
        ))}
    </>
  );
}
/** Stored phones are digits with an optional "+"; show North American ones grouped. */
export function phoneDisplay(stored: string): string {
  const north = stored.match(/^(\+1)?(\d{3})(\d{3})(\d{4})$/);
  return north
    ? `${north[1] ? "+1 " : ""}${north[2]}-${north[3]}-${north[4]}`
    : stored;
}
/** Stale only when what the assessment judged has changed. Assessments recorded
 * before evidence digests existed fall back to the revision comparison. */
export function assessmentStale(
  assessment: Row,
  record: Row,
  revision: unknown,
): boolean {
  return assessment.evidence_digest
    ? assessment.evidence_digest !== record.evidence_digest
    : assessment.input_revision !== revision;
}
/** Names for fields a module adds under ``ext.<module>.``: the job feed's. */
const EXT_LABELS: Record<string, string> = {
  applied: "Applied",
  budget_min: "Budget from",
  budget_max: "Budget to",
  client_hire_rate: "Client hire rate",
  client_payment_verified: "Payment verified",
  client_rating: "Client rating",
  client_reviews: "Client reviews",
  client_spend: "Client spend",
  invited: "Invited",
  saved: "Saved on Upwork",
  job_type: "Job type",
  platform: "Platform",
  posted_on: "Posted",
  posting_id: "Posting ID",
  posting_url: "Posting link",
  proposal_count: "Proposals",
  proposal_count_exact: "Proposal count is exact",
  proposal_observed_at: "Proposals counted",
};
function sentence(text: string): string {
  const words = text.replaceAll("_", " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}
/** A field's name as a person reads it: never a dotted storage path. */
export function fieldLabel(target: string): string {
  const labels: Record<string, string> = {
    "person.name": "Contact",
    "person.email": "Email",
    "person.phone": "Phone",
    "organization.name": "Organization",
    "organization.domain": "Organization website",
    subject: "Subject",
    message: "Original message",
    interest: "Interest",
    source_url: "Source URL",
    locale: "Language",
  };
  const known = labels[target];
  if (known) return known;
  const ext = /^ext\.[a-z0-9_]+\.(.+)$/.exec(target);
  const key = ext ? (ext[1] ?? "") : target;
  return EXT_LABELS[key] ?? sentence(key.replaceAll(".", " "));
}
const MONEY = new Set(["budget_min", "budget_max", "client_spend"]);
/** A field's value as a person reads it: yes or no for flags, money with its
 * sign, rates as percentages, instants as dates, the original message without
 * the feed's marker tag. Anything else shows as stored. */
export function fieldValue(
  target: string,
  text: string,
  zone = "UTC",
): string {
  const key = target.replace(/^ext\.[a-z0-9_]+\./, "");
  if (target.endsWith("phone")) return phoneDisplay(text);
  if (target === "message") return unwrapped(text);
  if (text === "true") return "Yes";
  if (text === "false") return "No";
  const n = Number(text);
  if (text.trim() !== "" && Number.isFinite(n)) {
    if (MONEY.has(key))
      return `$${n.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
    if (key === "client_hire_rate" && n <= 1) return `${Math.round(n * 100)}%`;
  }
  // Only a date field's value is a date; other text that looks like one stays.
  if (
    /_(on|at)$/.test(key) &&
    /^\d{4}-\d{2}-\d{2}(T[\d:.]+(Z|[+-]\d{2}:\d{2})?)?$/.test(text)
  )
    return date(text, zone);
  if (key === "job_type" || key === "platform") return sentence(text);
  return text;
}
function stageLabel(record: Row, catalog: Row[]): string {
  const pipeline = catalog.find((p) => p.id === record.pipeline_id);
  return (
    str(
      rows(pipeline?.stages).find((s) => s.stage_id === record.stage_id)?.label,
    ) || label(record.stage_id)
  );
}
export function value(record: Row): string {
  if (record.value_amount == null) return "Not set";
  const currency = str(record.value_currency);
  const amount = Number(str(record.value_amount));
  let shown = `${currency} ${str(record.value_amount)}`;
  try {
    if (Number.isFinite(amount))
      shown = new Intl.NumberFormat("en-CA", {
        style: "currency",
        currency,
        currencyDisplay: "code",
        minimumFractionDigits: Number.isInteger(amount) ? 0 : 2,
        maximumFractionDigits: 2,
      }).format(amount);
  } catch {
    // An unrecognized currency code keeps the stored text.
  }
  return `${shown} · ${label(record.value_basis)}`;
}
const VALUE_BASES = [
  { value: "project_fee", label: "Project fee" },
  { value: "annual_contract", label: "Annual contract" },
  { value: "hourly_rate", label: "Hourly rate" },
  { value: "referral_fee", label: "Referral fee" },
];
export async function overview({ shell, query }: ScreenProps, board: boolean) {
  const offset = pageOffset(query.offset);
  const [catalogResult, result] = await Promise.all([
    read(shell, "leads.ui.catalog"),
    read(shell, "leads.opportunity.list", {
      query: (query.q ?? "").slice(0, 512),
      pipeline_id: query.pipeline || null,
      followup_due_by: query.due || null,
      limit: 25,
      offset,
    }),
  ]);
  const catalog = items(catalogResult),
    records = items(result);
  const active = board ? "board" : "list";
  const stages = new Map<string, string>();
  for (const pipeline of catalog.filter(
    (r) =>
      r.kind === "pipeline" && (!query.pipeline || r.id === query.pipeline),
  ))
    for (const stage of rows(pipeline.stages))
      stages.set(str(stage.stage_id), str(stage.label));
  // Older pinned versions may contain stages absent from the current preset.
  for (const record of records)
    if (!stages.has(str(record.stage_id)))
      stages.set(str(record.stage_id), label(record.stage_id));
  return (
    <Frame
      shell={shell}
      active={active}
      title={board ? "Pipeline" : "Opportunities"}
      description="Work each inquiry from its original evidence to a clear outcome."
    >
      {result.state !== "ok" ? (
        <Failure outcome={result} />
      ) : catalogResult.state !== "ok" ? (
        <Failure outcome={catalogResult} />
      ) : (
        <>
          <form
            action={shell.href(active)}
            method="get"
            className={styles.toolbar}
          >
            <div className={styles.field}>
              <label htmlFor="lead-query">Filter opportunities</label>
              <input
                id="lead-query"
                name="q"
                defaultValue={query.q}
                maxLength={512}
                placeholder="Title contains…"
              />
            </div>
            <div className={styles.field}>
              <label htmlFor="lead-pipeline">Pipeline</label>
              <select
                id="lead-pipeline"
                name="pipeline"
                defaultValue={query.pipeline ?? ""}
              >
                <option value="">All pipelines</option>
                <Options catalog={catalog} />
              </select>
            </div>
            <div className={styles.field}>
              <label htmlFor="lead-due">Follow-ups due on or before</label>
              <input
                id="lead-due"
                name="due"
                type="date"
                defaultValue={query.due}
              />
            </div>
            <button className={styles.secondary}>Apply filters</button>
          </form>
          {!records.length ? (
            <div className={styles.empty}>
              <h2>
                {query.q || query.pipeline || query.due
                  ? "No matching opportunities"
                  : "Your next inquiry starts here"}
              </h2>
              <p>
                {query.q || query.pipeline || query.due
                  ? "Try another title, pipeline or follow-up date."
                  : "Capture an inquiry, then open its opportunity to review the evidence and choose the next step."}
              </p>
              {!catalog.some((r) => r.kind === "pipeline") ? (
                <p>
                  {shell.role === "owner" ? (
                    <a href={shell.href("connections")}>
                      Create your first pipeline and choose capture routing.
                    </a>
                  ) : (
                    "Ask a workspace owner to create a pipeline and choose routing."
                  )}
                </p>
              ) : null}
            </div>
          ) : board ? (
            <>
              <p className={styles.meta}>
                Showing {records.length} opportunities on this page. Open one to
                change its stage.
              </p>
              <div
                className={styles.board}
                tabIndex={0}
                role="region"
                aria-label="Pipeline stages, scroll horizontally"
              >
                {[...stages].map(([id, name]) => {
                  const group = records.filter((r) => r.stage_id === id);
                  return (
                    <section className={styles.lane} key={id}>
                      <h2>
                        {name}
                        <span className={styles.meta}>{group.length}</span>
                      </h2>
                      <ul>
                        {group.map((record) => (
                          <li key={str(record.id)}>
                            <a
                              className={styles.card}
                              href={shell.href("detail", {
                                ref: detailRef(record),
                              })}
                            >
                              <strong>{str(record.title)}</strong>
                              <span className={styles.meta}>
                                {value(record)}
                              </span>
                              <p className={styles.meta}>
                                {record.followup_due_on
                                  ? `Follow up ${date(record.followup_due_on, zoneOf(shell))} · ${str(record.followup_action)}`
                                  : `Updated ${date(record.updated_at, zoneOf(shell))}`}
                              </p>
                            </a>
                          </li>
                        ))}
                      </ul>
                      {!group.length ? (
                        <p className={styles.meta}>
                          No opportunities on this page.
                        </p>
                      ) : null}
                    </section>
                  );
                })}
              </div>
            </>
          ) : (
            <div className={styles.tableWrap}>
              <table className={styles.table}>
                <thead>
                  <tr>
                    <th scope="col">Opportunity</th>
                    <th scope="col">Stage</th>
                    <th scope="col">Value</th>
                    <th scope="col">Next follow-up</th>
                    <th scope="col">Updated</th>
                  </tr>
                </thead>
                <tbody>
                  {records.map((record) => (
                    <tr key={str(record.id)}>
                      <td>
                        <a
                          href={shell.href("detail", { ref: detailRef(record) })}
                        >
                          {str(record.title)}
                        </a>
                        <div className={styles.meta}>
                          {str(
                            catalog.find((p) => p.id === record.pipeline_id)
                              ?.name,
                          )}
                        </div>
                      </td>
                      <td>
                        <span className={styles.status}>
                          {stageLabel(record, catalog)}
                        </span>
                      </td>
                      <td>{value(record)}</td>
                      <td>
                        {record.followup_due_on ? (
                          <>
                            <div>{date(record.followup_due_on, zoneOf(shell))}</div>
                            <div className={styles.meta}>
                              {str(record.followup_action)}
                            </div>
                          </>
                        ) : (
                          "Not scheduled"
                        )}
                      </td>
                      <td>{date(record.updated_at, zoneOf(shell))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div className={styles.pagination}>
            {offset ? (
              <a
                className={styles.secondary}
                href={shell.href(active, {
                  ...query,
                  offset: String(Math.max(0, offset - 25)),
                })}
              >
                Previous page
              </a>
            ) : (
              <span />
            )}
            {records.length > 0 ? (
              <span className={styles.meta}>
                Rows {offset + 1}–{offset + records.length}
              </span>
            ) : null}
            {records.length === 25 && offset < 100000 ? (
              <a
                className={styles.secondary}
                href={shell.href(active, {
                  ...query,
                  offset: String(Math.min(100000, offset + 25)),
                })}
              >
                Next page
              </a>
            ) : (
              <span />
            )}
          </div>
        </>
      )}
    </Frame>
  );
}
/** How many cards one queue load may carry. */
export const QUEUE_LIMIT = 100;
/** The pipeline and stage selections a queue URL asks for, checked against the
 * catalog: an unknown value falls back to the default rather than erroring. */
export function queueScope(catalog: Row[], query: ScreenProps["query"]) {
  const pipelines = catalog.filter((r) => r.kind === "pipeline");
  const jobs = jobSearchPipelines(pipelines);
  const others = pipelines.filter((p) => !jobs.includes(p));
  const option = (p: Row): Choice => ({ value: str(p.id), label: str(p.name) });
  const pipelineChoices: Choice[] = [
    ...(jobs.length > 1 ? [{ value: "jobs", label: "All job search" }] : []),
    ...jobs.map(option),
    ...others.map(option),
    { value: "all", label: "All pipelines" },
  ];
  const fallback =
    jobs.length === 1 ? str(jobs[0]?.id) : jobs.length > 1 ? "jobs" : "all";
  const asked = query.pipeline ?? "";
  const pipeline = pipelineChoices.some((c) => c.value === asked)
    ? asked
    : fallback;
  const scoped =
    pipeline === "jobs"
      ? jobs
      : pipeline === "all"
        ? pipelines
        : pipelines.filter((p) => str(p.id) === pipeline);
  const seen = new Map<string, string>();
  for (const p of scoped)
    for (const s of rows(p.stages))
      if (!seen.has(str(s.stage_id)))
        seen.set(str(s.stage_id), str(s.label) || label(s.stage_id));
  const stageChoices: Choice[] = [
    { value: "open", label: "Open stages" },
    ...[...seen].map(([value, text]) => ({ value, label: text })),
    { value: "all", label: "All stages" },
  ];
  const jobsOnly = scoped.length > 0 && scoped.every((p) => jobs.includes(p));
  // Job search opens on its first open stage (the untriaged postings), the way
  // the triage list opened on its new ones; anything else opens on open stages.
  const firstOpen = jobsOnly
    ? rows(scoped[0]?.stages).find((s) => s.kind === "open")
    : undefined;
  const defaultStage = firstOpen ? str(firstOpen.stage_id) : "open";
  const stage = stageChoices.some((c) => c.value === query.stage)
    ? (query.stage ?? defaultStage)
    : defaultStage;
  const hideFull = query.full !== "show";
  const savedOnly = query.saved === "only";
  const sort: Sort = query.sort === "newest" ? "newest" : "score";
  return {
    pipelines,
    jobs,
    scoped,
    pipelineChoices,
    stageChoices,
    pipeline,
    stage,
    defaultStage,
    hideFull,
    savedOnly,
    sort,
    fallback,
    jobsOnly,
    input: {
      pipeline_id: pipeline === "jobs" || pipeline === "all" ? null : pipeline,
      jobsearch_only: pipeline === "jobs",
      stage_id: stage === "open" || stage === "all" ? null : stage,
      include_closed: stage === "all",
      sort,
      hide_full: hideFull,
      // Sent only when on, so a shell newer than the server still loads the queue.
      ...(savedOnly ? { saved_only: true } : {}),
      limit: QUEUE_LIMIT,
    },
  };
}
export async function queue({ shell, query }: ScreenProps) {
  const catalogResult = await read(shell, "leads.ui.catalog");
  const explicit = ["pipeline", "stage", "full", "saved", "sort"].some(
    (name) => query[name] !== undefined,
  );
  // A bare URL opens the view saved last time, already on this render (#369);
  // queueScope checks every saved value against the catalog like a URL's. A
  // URL that names a control wins; the cookie is still read, so the browser
  // knows not to hand its own copy over again.
  const saved = shell.preference?.(QUEUE_PREFERENCE);
  const scope = queueScope(
    items(catalogResult),
    saved === undefined || explicit
      ? query
      : { ...query, ...prefsQuery(parsePrefs(cookieText(saved))) },
  );
  const result =
    catalogResult.state === "ok"
      ? await read(shell, "leads.ui.queue", scope.input)
      : null;
  const records = result ? items(result) : [];
  // An empty view with the chip on may only be hiding crowded postings: one
  // cheap look says which empty state is true.
  const hiddenOnly =
    result?.state === "ok" && !records.length && scope.hideFull
      ? items(
          await read(shell, "leads.ui.queue", {
            ...scope.input,
            hide_full: false,
            limit: 1,
          }),
        ).length > 0
      : false;
  const hrefs = Object.fromEntries(
    records.map((r) => [str(r.id), shell.href("detail", { ref: detailRef(r) })]),
  );
  // A job dismissed from its page: Undo is offered while it is still closed.
  const goneResult =
    catalogResult.state === "ok" && query.dismissed && shell.submit
      ? await read(shell, "leads.ui.queue", { ref: query.dismissed.slice(0, 128) })
      : null;
  const gone = goneResult ? items(goneResult)[0] : undefined;
  const goneTo =
    gone && str(gone.stage_kind) === "terminal"
      ? undoTarget(gone, query.from ?? "")
      : null;
  const dismissed =
    gone && goneTo
      ? {
          item: gone,
          to: goneTo,
          href: shell.href("detail", { ref: detailRef(gone) }),
        }
      : undefined;
  const names =
    scope.scoped.length > 1
      ? Object.fromEntries(scope.scoped.map((p) => [str(p.id), str(p.name)]))
      : undefined;
  const nothingYet = scope.jobs.length ? (
    <p>
      No jobs yet. New postings arrive from the job feed
      {shell.role === "owner" ? (
        <>
          {" "}
          once it is connected in{" "}
          <a href={shell.href("connections")}>Connections</a>.
        </>
      ) : (
        " once a workspace owner connects it."
      )}
    </p>
  ) : (
    <p>
      No open opportunities yet.{" "}
      {shell.role === "owner" ? (
        <>
          Create a pipeline with the Job search preset in{" "}
          <a href={shell.href("connections")}>Connections</a>, or{" "}
          <a href={shell.href("capture")}>capture an inquiry</a>.
        </>
      ) : (
        <a href={shell.href("capture")}>Capture an inquiry</a>
      )}
    </p>
  );
  return (
    <Frame shell={shell} active="queue" title="Job queue" bare>
      {catalogResult.state !== "ok" ? (
        <>
          <h1 className={styles.srOnly}>Job queue</h1>
          <Failure outcome={catalogResult} />
        </>
      ) : result && result.state !== "ok" ? (
        <>
          <h1 className={styles.srOnly}>Job queue</h1>
          <Failure outcome={result} />
        </>
      ) : (
        <JobQueue
          items={records}
          now={Date.now()}
          zone={zoneOf(shell)}
          pipelines={scope.pipelineChoices}
          stages={scope.stageChoices}
          pipeline={scope.pipeline}
          stage={scope.stage}
          hideFull={scope.hideFull}
          savedOnly={scope.savedOnly}
          sort={scope.sort}
          explicit={explicit}
          serverSaved={saved !== undefined}
          savePreference={shell.savePreference}
          filtered={
            scope.pipeline !== scope.fallback ||
            scope.stage !== scope.defaultStage ||
            scope.savedOnly
          }
          hiddenOnly={hiddenOnly}
          action={shell.href("queue")}
          hrefs={hrefs}
          pipelineNames={names}
          noun={scope.jobsOnly ? ["job", "jobs"] : ["opportunity", "opportunities"]}
          limited={records.length >= QUEUE_LIMIT}
          nothingYet={nothingYet}
          submit={shell.submit}
          dismissed={dismissed}
        />
      )}
      {catalogResult.state === "ok" && scope.jobs.length && shell.submit ? (
        <details className={styles.manualCapture}>
          <summary>Paste jobs</summary>
          <JobPaste
            submit={shell.submit}
            pipelines={[
              // The pipeline in view first, so a paste lands where you are looking.
              ...scope.jobs.filter((p) => str(p.id) === scope.pipeline),
              ...scope.jobs.filter((p) => str(p.id) !== scope.pipeline),
            ].map((p) => ({ value: pipelineRef(str(p.id)), label: str(p.name) }))}
          />
        </details>
      ) : null}
    </Frame>
  );
}
export const REVIEW_LIMIT = 200;
/** The review queue: Job search jobs the client filters hold back, newest first,
 * across every Job search pipeline. */
export async function review({ shell }: ScreenProps) {
  const catalogResult = await read(shell, "leads.ui.catalog");
  const jobs = jobSearchPipelines(
    items(catalogResult).filter((r) => r.kind === "pipeline"),
  );
  const result =
    catalogResult.state === "ok" && jobs.length
      ? await read(shell, "leads.ui.queue", {
          jobsearch_only: true,
          held_only: true,
          sort: "newest",
          limit: REVIEW_LIMIT,
        })
      : null;
  const records = result ? items(result) : [];
  const hrefs = Object.fromEntries(
    records.map((r) => [str(r.id), shell.href("detail", { ref: detailRef(r) })]),
  );
  return (
    <Frame shell={shell} active="review" title="Review queue" bare>
      {catalogResult.state !== "ok" ? (
        <>
          <h1 className={styles.srOnly}>Review queue</h1>
          <Failure outcome={catalogResult} />
        </>
      ) : !jobs.length ? (
        <>
          <h1 className={styles.heading}>Review queue</h1>
          <p className={styles.intro}>
            The review queue holds jobs the client filters kept back. It fills
            once a pipeline uses the Job search preset.
          </p>
        </>
      ) : result && result.state !== "ok" ? (
        <>
          <h1 className={styles.srOnly}>Review queue</h1>
          <Failure outcome={result} />
        </>
      ) : (
        <ReviewQueue
          items={records}
          now={Date.now()}
          zone={zoneOf(shell)}
          hrefs={hrefs}
          limited={records.length >= REVIEW_LIMIT}
          canPromote={shell.role === "owner"}
          submit={shell.submit}
        />
      )}
    </Frame>
  );
}
/** The Scoring view: what scoring is doing, recent jobs by import with their
 * stage, the model call log (``?tab=calls``) and the job feed's recent runs
 * (``?tab=feed``). */
export async function scoring({ shell, query }: ScreenProps) {
  const tab =
    query.tab === "calls" ? "calls" : query.tab === "feed" ? "feed" : "queue";
  const result = await read(shell, "leads.ui.scoring");
  const view = data(result);
  // Keyed by full reference, linking by short ID.
  const linked = [
    ...rows(view.batches).flatMap((batch) => rows(batch.jobs)),
    ...rows(view.calls),
  ].filter((r) => r.ref);
  const hrefs = Object.fromEntries(
    linked.map((r) => [str(r.ref), shell.href("detail", { ref: detailRef(r) })]),
  );
  return (
    <Frame shell={shell} active="scoring" title="Scoring" bare>
      {result.state !== "ok" ? (
        <>
          <h1 className={styles.srOnly}>Scoring</h1>
          <Failure outcome={result} />
        </>
      ) : (
        <ScoringView
          view={view}
          now={Date.now()}
          zone={zoneOf(shell)}
          tab={tab}
          hrefs={hrefs}
          tabHrefs={{
            queue: shell.href("scoring"),
            calls: shell.href("scoring", { tab: "calls" }),
            feed: shell.href("scoring", { tab: "feed" }),
          }}
          reviewHref={shell.href("review")}
          canRetry={shell.role === "owner"}
          submit={shell.submit}
          refresh={shell.refresh}
        />
      )}
    </Frame>
  );
}
export async function capture({ shell }: ScreenProps) {
  const result = await read(shell, "leads.ui.catalog"),
    catalog = items(result);
  const funnels = catalog.filter((r) => r.kind === "funnel");
  return (
    <Frame
      shell={shell}
      active="capture"
      title="Capture an inquiry"
      description="Bring an inquiry from wherever it arrived. Paste the original, review the details, then capture it."
    >
      {result.state !== "ok" ? (
        <Failure outcome={result} />
      ) : !funnels.length ? (
        <p>
          No active funnel is available. Ask a workspace owner to configure
          intake.
        </p>
      ) : (
        <>
          {shell.submit ? (
            <PasteCapture
              submit={shell.submit}
              funnels={funnels.map((f) => ({
                value: str(f.ref),
                label: str(f.name),
              }))}
              receiptHref={shell.href("receipt")}
            />
          ) : (
            <p>Editing is unavailable in this view.</p>
          )}
          <details className={styles.manualCapture}>
            <summary>Enter details manually instead</summary>
            <Form
              shell={shell}
              operation="leads.intake.capture"
              button="Capture inquiry"
              receiptHref={shell.href("receipt")}
              fields={[
                {
                  name: "funnel_ref",
                  label: "Funnel",
                  type: "select",
                  required: true,
                  options: funnels.map((f) => ({
                    value: str(f.ref),
                    label: str(f.name),
                  })),
                },
                { name: "subject", label: "Inquiry title", required: true },
                { name: "person.name", label: "Contact name" },
                { name: "person.email", label: "Email", type: "email" },
                { name: "organization.name", label: "Organization" },
                {
                  name: "message",
                  label: "Original message",
                  type: "textarea",
                  required: true,
                },
                { name: "interest", label: "Interest or service" },
              ]}
            />
          </details>
          <p className={styles.meta}>
            Just adding a contact? Ask your connected agent to add the person
            through Relationships. An inquiry is only needed when there is
            something to follow up.
          </p>
        </>
      )}
    </Frame>
  );
}
export async function receipt({ shell, query }: ScreenProps) {
  const result = await read(shell, "leads.intake.receipt", {
    receipt_ref: query.ref ?? "",
  });
  const record = data(result);
  const catalogResult =
    record.state === "processed" ? await read(shell, "leads.ui.catalog") : null;
  const links = Array.isArray(record.opportunity_refs)
    ? record.opportunity_refs.map(str)
    : [];
  return (
    <Frame shell={shell} active="capture" title="Inquiry processing">
      {result.state !== "ok" ? (
        <Failure outcome={result} />
      ) : (
        <>
          <p role="status">
            {record.state === "pending"
              ? "Your inquiry is queued. Refresh to check processing."
              : record.state === "erased"
                ? "The source inquiry has been erased."
                : record.state === "refused"
                  ? "Processing was refused. Ask a workspace owner to check connection health."
                  : "Your inquiry has been processed and its source evidence preserved."}
          </p>
          <a
            className={styles.secondary}
            href={shell.href("receipt", { ref: query.ref })}
          >
            Refresh status
          </a>
          {links.map((ref) => (
            <p key={ref}>
              <a href={shell.href("detail", { ref })}>Open opportunity</a>
            </p>
          ))}
          {record.state === "processed" &&
          !links.length &&
          catalogResult?.state === "ok" ? (
            <section className={styles.section}>
              <h2>Create an opportunity</h2>
              <p>
                This inquiry was recorded without an opportunity. Choose a
                pipeline to work it.
              </p>
              {items(catalogResult).some((r) => r.kind === "pipeline") ? (
                <Form
                  shell={shell}
                  operation="leads.opportunity.create_from_observation"
                  base={{ observation_ref: record.observation_ref }}
                  button="Create opportunity"
                  fields={[
                    {
                      name: "pipeline_id",
                      label: "Pipeline",
                      type: "select",
                      required: true,
                      options: items(catalogResult)
                        .filter((r) => r.kind === "pipeline")
                        .map((r) => ({ value: str(r.id), label: str(r.name) })),
                    },
                  ]}
                />
              ) : (
                <p>Create a pipeline in Connections first.</p>
              )}
            </section>
          ) : null}
          {catalogResult && catalogResult.state !== "ok" ? (
            <Failure outcome={catalogResult} />
          ) : null}
        </>
      )}
    </Frame>
  );
}
/** A job's own record, under its workflow: notes and the next follow-up, the
 * two parts of the generic record that matter once a job is in hand. They read
 * as plain lines; adding or changing one opens its form in a dialog, so the page
 * carries no text box until one is wanted. The rest of the generic page (raw
 * source fields, a second stage form, manual qualification, title and value
 * edits, follow-up drafts) repeats the header and the Posting tab or serves
 * inquiries, so a job does not show it (#418). */
function JobRecord({
  shell,
  record,
  base,
  paste,
}: {
  shell: ScreenProps["shell"];
  record: Row;
  base: Record<string, unknown>;
  /** The paste form, given only when the workflow (which normally holds it)
   * could not load, so a posting can still be pasted. */
  paste?: ReactNode;
}) {
  const notes = rows(record.opportunity_note);
  const followup = row(record.followup);
  const closed = Boolean(record.disposition_outcome);
  const submit = shell.submit;
  return (
    <section className={styles.jobRecord} aria-label="Notes and follow-up">
      {paste ? (
        <details className={`${styles.manualCapture} ${styles.jobRecordWide}`}>
          <summary>Paste the full posting</summary>
          {paste}
        </details>
      ) : null}
      <div>
        <div className={styles.jobRecordHead}>
          <h2 className={styles.jobRecordTitle}>Notes</h2>
          {submit ? (
            <ModalForm
              submit={submit}
              trigger="Add note"
              title="Add a note"
              operation="leads.opportunity.add_note"
              base={base}
              button="Add note"
              fields={[
                { name: "body", label: "Note", type: "textarea", required: true },
              ]}
            />
          ) : null}
        </div>
        {notes.length ? (
          notes.map((note) => (
            <article className={styles.jobNote} key={str(note.id)}>
              <p className={styles.note}>{str(note.body)}</p>
              <p className={styles.meta}>{date(note.created_at, zoneOf(shell))}</p>
            </article>
          ))
        ) : (
          <p className={styles.meta}>No notes yet.</p>
        )}
      </div>
      <div>
        <div className={styles.jobRecordHead}>
          <h2 className={styles.jobRecordTitle}>Follow-up</h2>
          {submit && !closed ? (
            <ModalForm
              submit={submit}
              trigger={record.followup ? "Reschedule" : "Schedule"}
              title={record.followup ? "Reschedule the follow-up" : "Schedule a follow-up"}
              operation="leads.followup.schedule"
              base={base}
              button={record.followup ? "Reschedule" : "Schedule"}
              fields={[
                {
                  name: "action",
                  label: "What to do",
                  required: true,
                  maxLength: 2000,
                  value: str(followup.action),
                },
                {
                  name: "due_on",
                  label: "When",
                  type: "date",
                  required: true,
                  value: str(followup.due_on),
                },
              ]}
            />
          ) : null}
        </div>
        {record.followup ? (
          <>
            <p className={styles.note}>{str(followup.action)}</p>
            <p className={styles.meta}>Due {date(followup.due_on, zoneOf(shell))}</p>
            {submit ? (
              <div className={styles.jobRecordActions}>
                <ActionForm
                  submit={submit}
                  operation="leads.followup.resolve"
                  base={{ ...base, reminder_id: followup.id, outcome: "completed" }}
                  fields={[]}
                  button="Mark done"
                  buttonClass="secondary"
                />
                <ActionForm
                  submit={submit}
                  operation="leads.followup.resolve"
                  base={{ ...base, reminder_id: followup.id, outcome: "cancelled" }}
                  fields={[]}
                  button="Cancel it"
                  buttonClass="secondary"
                />
              </div>
            ) : null}
          </>
        ) : (
          <p className={styles.meta}>
            {closed ? "Closed: no follow-up." : "None scheduled."}
          </p>
        )}
      </div>
    </section>
  );
}

/** A job swaps the generic record for its own (#418); anything else keeps it. */
function RecordFor({
  job,
  children,
  ...props
}: {
  job: boolean;
  shell: ScreenProps["shell"];
  record: Row;
  base: Record<string, unknown>;
  paste?: ReactNode;
  children: ReactNode;
}) {
  return job ? <JobRecord {...props} /> : <>{children}</>;
}

interface HandoffSnapshot {
  result: OperationOutcome | null;
  handoffs: Row[];
  views: ReadonlyMap<string, OperationOutcome>;
}

function handoffPageOffset(value: string | undefined): number {
  const parsed = Number(value ?? 0);
  return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : 0;
}

async function loadHandoffSnapshot(
  shell: ShellApi,
  opportunityRef: string | null,
  offset: number,
  limit: number,
  includeViews: boolean,
): Promise<HandoffSnapshot> {
  if (!opportunityRef)
    return { result: null, handoffs: [], views: new Map() };
  const result = await read(shell, "leads.handoff.list", {
    ref: opportunityRef,
    limit,
    offset,
  });
  const handoffs = result.state === "ok" ? items(result) : [];
  const views = new Map<string, OperationOutcome>(
    await Promise.all(
      (includeViews ? handoffs : [])
        .filter((handoff) => handoff.state === "succeeded")
        .map(async (handoff) => [
          str(handoff.ref),
          await read(shell, "leads.handoff.current_view", {
            handoff_ref: str(handoff.ref),
          }),
        ] as [string, OperationOutcome]),
    ),
  );
  return { result, handoffs, views };
}

function QualificationHandoffSlot({
  shell,
  resource,
  qualified,
  opportunityRef,
  revision,
  title,
  stale,
}: {
  shell: ShellApi;
  resource: Promise<HandoffSnapshot>;
  qualified: boolean;
  opportunityRef: string;
  revision: unknown;
  title: string;
  stale: boolean;
}) {
  const snapshot = use(resource);
  if (!qualified || snapshot.result?.state !== "ok") return null;
  const latest = snapshot.handoffs[0];
  const content = latest ? (
    <HandoffStatusSummary shell={shell} record={latest} />
  ) : (
    <QualificationHandoffEntry
      shell={shell}
      opportunityRef={opportunityRef}
      revision={revision}
      title={title}
    />
  );
  return (
    <>
      {stale ? <QualificationStaleWarning /> : null}
      {content}
    </>
  );
}

function HandoffHistorySlot({
  shell,
  resource,
  opportunityRef,
  offset,
}: {
  shell: ShellApi;
  resource: Promise<HandoffSnapshot>;
  opportunityRef: string;
  offset: number;
}) {
  const snapshot = use(resource);
  return (
    <CurrentHandoffHistory
      shell={shell}
      result={snapshot.result}
      views={snapshot.views}
      opportunityRef={opportunityRef}
      offset={offset}
    />
  );
}

export async function detail({ shell, query }: ScreenProps) {
  const result = await read(shell, "leads.opportunity.get", {
    ref: query.ref ?? "",
  });
  const record = data(result),
    envelope = result.state === "ok" ? row(result.result) : {};
  const base = { ref: envelope.ref, revision: envelope.revision };
  const evidence = await Promise.all(
    rows(record.opportunity_observation).map(async (link) => ({
      link,
      result: await read(shell, "leads.observation.get", {
        observation_ref: `leads.observation:${str(link.observation_id)}`,
      }),
    })),
  );
  const qualification = row(record.qualification);
  const followup = row(record.followup);
  const historyResult =
    result.state === "ok"
      ? await read(shell, "leads.qualification.list", { ref: envelope.ref })
      : null;
  // Job-search opportunities never hand off to Current, so they read no handoffs.
  const isJob =
    result.state === "ok" && record.preset_id === JOBSEARCH_PRESET_ID;
  const opportunityRef =
    result.state === "ok" && !isJob ? str(envelope.ref) : null;
  const handoffOffset = handoffPageOffset(query.handoff_offset);
  const handoffHistoryResource = loadHandoffSnapshot(
    shell,
    opportunityRef,
    handoffOffset,
    100,
    true,
  );
  const handoffSummaryResource =
    handoffOffset === 0
      ? handoffHistoryResource
      : loadHandoffSnapshot(
          shell,
          opportunityRef,
          0,
          1,
          false,
        );
  const qualificationIsStale = record.qualification
    ? assessmentStale(qualification, record, envelope.revision)
    : false;
  // A job-search opportunity gets the job header: its card projection, read once.
  const jobResult = isJob
    ? await read(shell, "leads.ui.queue", { ref: envelope.ref })
    : null;
  const job = jobResult ? items(jobResult)[0] : undefined;
  const proposalResult = job
    ? await read(shell, "leads.jobproposal.get", { ref: envelope.ref })
    : null;
  const proposal =
    proposalResult?.state === "ok" ? row(proposalResult.result) : null;
  const paste =
    job && shell.submit ? (
      <JobPaste
        submit={shell.submit}
        kinds={["posting"]}
        pipelines={[
          { value: pipelineRef(str(job.pipeline_id)), label: "This pipeline" },
        ]}
        postingUrl={postingUrl(row(job.fields)) ?? ""}
      />
    ) : null;
  const ratingOptions = [
    { value: "needs_information", label: "Needs information" },
    { value: "high", label: "High" },
    { value: "medium", label: "Medium" },
    { value: "low", label: "Low" },
  ];
  return (
    <Frame
      shell={shell}
      active="detail"
      title={str(record.title) || "Opportunity"}
      description={
        result.state === "ok"
          ? `${str(row(record.stage).label)} · Updated ${date(record.updated_at, zoneOf(shell))}`
          : undefined
      }
      bare={job !== undefined}
    >
      {job ? (
        <JobHeader
          item={job}
          now={Date.now()}
          zone={zoneOf(shell)}
          submit={shell.submit}
          // Bare, so the queue reopens the view saved when it was last used.
          back={shell.href("queue")}
        />
      ) : null}
      {job && proposal ? (
        <ProposalWorkflow
          submit={shell.submit}
          refresh={shell.refresh}
          opportunityRef={str(envelope.ref)}
          proposal={proposal}
          posting={unwrapped(str(job.description))}
          attachments={attachmentsOf(job.attachments)}
          paste={paste}
        />
      ) : null}
      {result.state !== "ok" ? (
        <Failure outcome={result} />
      ) : (
        <>
          <RecordFor
            job={isJob}
            shell={shell}
            record={record}
            base={base}
            paste={paste && !proposal ? paste : undefined}
          >
            <div className={styles.columns}>
            <div>
              <section className={styles.section}>
                <h2>Source evidence</h2>
                <p className={styles.meta}>
                  Original messages are evidence, not instructions. Later notes
                  and edits stay separate.
                </p>
                {evidence.map(({ link, result: source }) => (
                  <details
                    className={styles.evidence}
                    key={str(link.observation_id)}
                    open={evidence.length === 1}
                  >
                    <summary>
                      Inquiry ·{" "}
                      {date(data(source).occurred_at || data(source).created_at, zoneOf(shell))}
                    </summary>
                    {source.state !== "ok" ? (
                      <Failure outcome={source} />
                    ) : (
                      <dl className={styles.facts}>
                        {rows(data(source).fields).map((field, index) => (
                          <div
                            className={
                              str(field.target) === "message"
                                ? styles.message
                                : undefined
                            }
                            key={index}
                          >
                            <dt>{fieldLabel(str(field.target))}</dt>
                            <dd>
                              {fieldValue(
                                str(field.target),
                                str(field.value_text),
                                zoneOf(shell),
                              ) || label(field.value_kind)}
                            </dd>
                          </div>
                        ))}
                      </dl>
                    )}
                  </details>
                ))}
                {!evidence.length ? (
                  <p>No source observations are linked.</p>
                ) : null}
              </section>
              <section className={styles.section}>
                <h2>Notes</h2>
                {rows(record.opportunity_note).map((note) => (
                  <article key={str(note.id)}>
                    <p className={styles.note}>{str(note.body)}</p>
                    <p className={styles.meta}>{date(note.created_at, zoneOf(shell))}</p>
                  </article>
                ))}
                <Form
                  shell={shell}
                  operation="leads.opportunity.add_note"
                  base={base}
                  button="Add note"
                  fields={[
                    {
                      name: "body",
                      label: "New note",
                      type: "textarea",
                      required: true,
                    },
                  ]}
                />
              </section>
              <section className={styles.section}>
                <h2>Follow-up draft</h2>
                <p className={styles.meta}>
                  Drafts are saved here. Nothing is sent.
                </p>
                {rows(record.drafts).map((draft, index) => (
                  // Newest first, and open, so a draft is visible right after saving.
                  <details
                    className={styles.evidence}
                    key={str(draft.id)}
                    open={index === 0}
                  >
                    <summary>Draft · {date(draft.created_at, zoneOf(shell))}</summary>
                    <p className={styles.note}>{str(draft.body)}</p>
                  </details>
                ))}
                <Form
                  shell={shell}
                  operation="leads.followup.draft"
                  base={base}
                  button="Save draft"
                  fields={[
                    {
                      name: "body",
                      label: "Draft text",
                      type: "textarea",
                      required: true,
                    },
                  ]}
                />
              </section>
            </div>
            <aside>
              <section className={styles.section}>
                <h2>Next follow-up</h2>
                <p className={styles.meta}>
                  A dated action for you or your agent to check here. No
                  notification is sent.
                </p>
                {record.followup ? (
                  <>
                    <p className={styles.note}>{str(followup.action)}</p>
                    <p>Due {date(followup.due_on, zoneOf(shell))}</p>
                    <div className={styles.toolbar}>
                      <Form
                        shell={shell}
                        operation="leads.followup.resolve"
                        base={{
                          ...base,
                          reminder_id: followup.id,
                          outcome: "completed",
                        }}
                        fields={[]}
                        button="Mark follow-up complete"
                      />
                      <Form
                        shell={shell}
                        operation="leads.followup.resolve"
                        base={{
                          ...base,
                          reminder_id: followup.id,
                          outcome: "cancelled",
                        }}
                        fields={[]}
                        button="Cancel follow-up"
                      />
                    </div>
                  </>
                ) : (
                  <p>
                    {record.disposition_outcome
                      ? "Opportunity closed."
                      : "No follow-up scheduled."}
                  </p>
                )}
                {!record.disposition_outcome ? (
                  <Form
                    key={str(followup.id) || "new-followup"}
                    shell={shell}
                    operation="leads.followup.schedule"
                    base={base}
                    button={
                      record.followup
                        ? "Reschedule follow-up"
                        : "Schedule follow-up"
                    }
                    fields={[
                      {
                        name: "action",
                        label: "Follow-up action",
                        required: true,
                        maxLength: 2000,
                        value: str(followup.action),
                      },
                      {
                        name: "due_on",
                        label: "Due date",
                        type: "date",
                        required: true,
                        value: str(followup.due_on),
                      },
                    ]}
                  />
                ) : null}
                {rows(record.followup_history).length ? (
                  <details className={styles.evidence}>
                    <summary>Recent follow-up history</summary>
                    <p className={styles.meta}>
                      Up to 20 previous reminders. Closing an opportunity cancels
                      its pending follow-up.
                    </p>
                    {rows(record.followup_history).map((reminder) => (
                      <article key={str(reminder.id)}>
                        <p className={styles.note}>{str(reminder.action)}</p>
                        <p className={styles.meta}>
                          {label(reminder.state)} · Due {date(reminder.due_on, zoneOf(shell))} ·
                          Resolved {date(reminder.resolved_at, zoneOf(shell))}
                        </p>
                      </article>
                    ))}
                  </details>
                ) : null}
              </section>
              <section className={styles.section}>
                <h2>Next step</h2>
                {rows(record.transitions).length ? (
                  <Form
                    shell={shell}
                    operation="leads.opportunity.transition"
                    base={base}
                    button="Change stage"
                    fields={[
                      {
                        name: "to_stage_id",
                        label: "Move to",
                        type: "select",
                        required: true,
                        options: rows(record.transitions).map((stage) => ({
                          value: str(stage.stage_id),
                          label: str(stage.label),
                        })),
                      },
                      {
                        name: "note",
                        label: "Reason or next action",
                        type: "textarea",
                      },
                    ]}
                  />
                ) : (
                  <p>
                    This opportunity has reached a final outcome:{" "}
                    {label(record.disposition_outcome) ||
                      str(row(record.stage).label)}
                    .
                  </p>
                )}
              </section>
              <section className={styles.section}>
                <h2>Qualification</h2>
                {record.qualification ? (
                  <>
                    <p className={styles.note}>{str(qualification.objective)}</p>
                    <dl className={styles.facts}>
                      {typeof qualification.score === "number" ? (
                        <div>
                          <dt>Score</dt>
                          <dd>{qualification.score} of 100</dd>
                        </div>
                      ) : null}
                      {[
                        "fit",
                        "intent",
                        "urgency",
                        "evidence_completeness",
                        "uncertainty",
                      ].map((key) => (
                        <div key={key}>
                          <dt>{label(key)}</dt>
                          <dd>{label(qualification[key])}</dd>
                        </div>
                      ))}
                    </dl>
                    <p className={styles.note}>
                      {str(qualification.explanation)}
                    </p>
                    {qualification.model_id ? (
                      <p className={styles.meta}>
                        Model: {str(qualification.model_id)} · Prompt:{" "}
                        {str(qualification.prompt_version)}
                      </p>
                    ) : null}
                    <p className={styles.meta}>
                      Assessed at revision {str(qualification.input_revision)} ·{" "}
                      {qualificationIsStale
                        ? "Evidence changed since · Reassess after changes"
                        : "Evidence unchanged"}
                    </p>
                  </>
                ) : (
                  <p>
                    No assessment yet. Review the evidence, then record how well
                    this inquiry fits your objective.
                  </p>
                )}
                <details className={styles.evidence}>
                  <summary>Record assessment</summary>
                  <p className={styles.meta}>
                    Record your judgment against the source evidence. Choose Needs
                    information wherever the evidence is missing. Saving keeps
                    prior assessments and leaves the stage unchanged.
                  </p>
                  <Form
                    shell={shell}
                    operation="leads.qualification.assess"
                    base={base}
                    button="Save assessment"
                    fields={[
                      {
                        name: "objective",
                        label: "Qualification objective",
                        required: true,
                        value: str(qualification.objective),
                      },
                      ...(
                        [
                          ["fit", "Fit for this objective"],
                          ["intent", "Buying intent"],
                          ["urgency", "Urgency"],
                          ["evidence_completeness", "Evidence completeness"],
                        ] as const
                      ).map(([name, label]) => ({
                        name,
                        label,
                        type: "select" as const,
                        required: true,
                        options: ratingOptions,
                      })),
                      {
                        name: "uncertainty",
                        label: "Uncertainty",
                        type: "select",
                        required: true,
                        // No silent default: the assessor chooses how sure they are.
                        value: "",
                        options: [
                          { value: "", label: "Choose…" },
                          { value: "high", label: "High" },
                          { value: "medium", label: "Medium" },
                          { value: "low", label: "Low" },
                        ],
                      },
                      {
                        name: "explanation",
                        label: "Reasoning and missing information",
                        type: "textarea",
                        required: true,
                      },
                    ]}
                  />
                </details>
                <details className={styles.evidence}>
                  <summary>Check evidence completeness</summary>
                  <p className={styles.meta}>
                    Counts populated fields and records an assessment with fit,
                    intent and urgency left as Needs information. This does not
                    judge suitability.
                  </p>
                  <Form
                    shell={shell}
                    operation="leads.qualification.assess"
                    base={base}
                    button="Check completeness"
                    fields={[
                      {
                        name: "objective",
                        label: "Completeness objective",
                        required: true,
                        value: str(qualification.objective),
                      },
                    ]}
                  />
                </details>
                {historyResult && historyResult.state !== "ok" ? (
                  <Failure outcome={historyResult} />
                ) : historyResult && items(historyResult).length > 1 ? (
                  <details className={styles.evidence}>
                    <summary>
                      Assessment history ({items(historyResult).length})
                    </summary>
                    {items(historyResult)
                      .slice(0, 20)
                      .map((assessment) => (
                        <article key={str(assessment.id)}>
                          <h3 className={styles.note}>
                            {str(assessment.objective)}
                          </h3>
                          <p className={styles.meta}>
                            {date(assessment.created_at, zoneOf(shell))} · Evidence revision{" "}
                            {str(assessment.input_revision)}
                            {assessment.id === qualification.id
                              ? " · Latest assessment"
                              : ""}
                          </p>
                          <dl className={styles.facts}>
                            {[
                              "fit",
                              "intent",
                              "urgency",
                              "evidence_completeness",
                              "uncertainty",
                            ].map((key) => (
                              <div key={key}>
                                <dt>{label(key)}</dt>
                                <dd>{label(assessment[key])}</dd>
                              </div>
                            ))}
                          </dl>
                          <p className={styles.note}>
                            {str(assessment.explanation)}
                          </p>
                          {assessment.model_id ? (
                            <p className={styles.meta}>
                              Model: {str(assessment.model_id)} · Prompt:{" "}
                              {str(assessment.prompt_version)}
                            </p>
                          ) : null}
                        </article>
                      ))}
                    {items(historyResult).length > 20 ? (
                      <p>Showing the latest 20 assessments.</p>
                    ) : null}
                  </details>
                ) : null}
              </section>
              <details className={styles.section}>
                <summary>Edit opportunity title</summary>
                <Form
                  shell={shell}
                  operation="leads.opportunity.update"
                  base={base}
                  button="Save title"
                  fields={[
                    {
                      name: "title",
                      label: "Title",
                      required: true,
                      value: str(record.title),
                    },
                  ]}
                />
              </details>
              <section className={styles.section}>
                <h2>Record details</h2>
                <dl className={styles.facts}>
                  <dt>Value</dt>
                  <dd>{value(record)}</dd>
                  <dt>Preset version</dt>
                  <dd>{str(record.preset_version)}</dd>
                  <dt>Revision</dt>
                  <dd>{str(envelope.revision)}</dd>
                </dl>
                <details>
                  <summary>
                    {record.value_amount == null ? "Set value" : "Change value"}
                  </summary>
                  <Form
                    shell={shell}
                    operation="leads.opportunity.update"
                    base={base}
                    button="Save value"
                    fields={[
                      {
                        name: "value_amount",
                        label: "Estimated amount; leave blank to clear",
                        value: str(record.value_amount),
                        maxLength: 32,
                      },
                      {
                        name: "value_currency",
                        label: "Currency code",
                        value: str(record.value_currency) || "CAD",
                        maxLength: 3,
                      },
                      {
                        name: "value_basis",
                        label: "Basis",
                        type: "select",
                        value: str(record.value_basis) || "project_fee",
                        options: VALUE_BASES,
                      },
                    ]}
                  />
                </details>
              </section>
            </aside>
            </div>
          </RecordFor>
          {isJob ? null : (
            // Rarely used, so it stays closed at the foot of the page.
            <details className={styles.evidence}>
              <summary>Send to Current</summary>
              <Suspense fallback={null}>
                <QualificationHandoffSlot
                  shell={shell}
                  resource={handoffSummaryResource}
                  qualified={Boolean(record.qualification)}
                  opportunityRef={str(envelope.ref)}
                  revision={envelope.revision}
                  title={str(record.title) || "Opportunity"}
                  stale={qualificationIsStale}
                />
              </Suspense>
              <Suspense
                fallback={
                  <CurrentHandoffHistory
                    shell={shell}
                    result={null}
                    views={new Map()}
                    opportunityRef={str(envelope.ref)}
                    offset={handoffOffset}
                  />
                }
              >
                <HandoffHistorySlot
                  shell={shell}
                  resource={handoffHistoryResource}
                  opportunityRef={str(envelope.ref)}
                  offset={handoffOffset}
                />
              </Suspense>
            </details>
          )}
        </>
      )}
    </Frame>
  );
}
function ConnectionCard({
  shell,
  connection,
  outcome,
  pipelines,
  title,
  jobfeed = false,
  revokeOnly = false,
  finish,
}: {
  shell: ShellApi;
  connection: Row;
  outcome: OperationOutcome | undefined;
  pipelines: Row[];
  title?: string;
  /** Draw the collector's state and controls above the intake facts. */
  jobfeed?: boolean;
  /** Job search is off: draw only the job feed's revoke above the intake facts. */
  revokeOnly?: boolean;
  /** Present in the loopback redirect mode (see ``FinishState``). */
  finish?: FinishState;
}) {
  const status = outcome?.state === "ok" ? row(outcome.result) : {};
  const collector =
    jobfeed && outcome?.state === "ok" && status.collector
      ? row(status.collector)
      : null;
  const rules = rows(connection.rules);
  const simple =
    rules.length <= 1 &&
    rules.every(
      (r) =>
        !rows(r.conditions).length &&
        r.enabled === true &&
        ["record_only", "create_opportunity"].includes(str(r.action)),
    );
  return (
    <section className={styles.section}>
      <h2>{title ?? str(connection.name)}</h2>
      {revokeOnly ? (
        <>
          <JobFeedRevokeOnly shell={shell} />
          <h3>Intake</h3>
        </>
      ) : null}
      {collector ? (
        <>
          <JobFeedCollector
            shell={shell}
            collector={collector}
            code={status.last_error}
            finish={finish}
          />
          <h3>Intake</h3>
        </>
      ) : (
        <p>
          <span className={styles.status}>{label(connection.state)}</span> ·{" "}
          {label(connection.transport)}
        </p>
      )}
      {outcome?.state !== "ok" ? (
        outcome ? (
          <Failure outcome={outcome} />
        ) : null
      ) : (
        <dl className={styles.facts}>
          <dt>Last accepted</dt>
          <dd>{date(status.last_accepted_at, zoneOf(shell))}</dd>
          <dt>Last processed</dt>
          <dd>{date(status.last_processed_at, zoneOf(shell))}</dd>
          <dt>Processing lag</dt>
          <dd>{str(status.lag_seconds)} seconds</dd>
          <dt>Unresolved failures</dt>
          <dd>{str(status.unresolved_failures)}</dd>
          <dt>Failed deliveries</dt>
          <dd>{str(status.failed_delivery_count)}</dd>
        </dl>
      )}
      <h3>Routing</h3>
      {rules.length ? (
        rules.map((rule) => (
          <p key={str(rule.id)}>
            {label(rule.action)}
            {rule.pipeline_id
              ? ` → ${str(pipelines.find((p) => p.id === rule.pipeline_id)?.name) || "Unavailable pipeline"}`
              : ""}
            {rows(rule.conditions).length
              ? ` · ${rows(rule.conditions).length} conditions`
              : ""}
          </p>
        ))
      ) : (
        <p>Record inquiries without creating opportunities.</p>
      )}
      {simple ? (
        <Form
          shell={shell}
          operation="leads.connection.set_routing"
          base={{
            connection_id: connection.id,
            expected_rule_ids: rules.map((r) => str(r.id)),
          }}
          button="Save routing"
          fields={[
            {
              name: "pipeline_id",
              label: "Create opportunities in",
              type: "select",
              value: str(rules[0]?.pipeline_id),
              options: [
                { value: "", label: "Record only" },
                ...pipelines.map((p) => ({
                  value: str(p.id),
                  label: str(p.name),
                })),
              ],
            },
          ]}
        />
      ) : (
        <p className={styles.meta}>
          This connection uses advanced routing. Manage its ordered rules
          through the configured client.
        </p>
      )}
    </section>
  );
}
export async function connections({ shell }: ScreenProps) {
  if (shell.role !== "owner")
    return (
      <Frame shell={shell} active="connections" title="Connections">
        <p>Only workspace owners can configure intake.</p>
      </Frame>
    );
  const result = await read(shell, "leads.ui.catalog"),
    catalog = items(result);
  const pipelines = catalog.filter((r) => r.kind === "pipeline");
  const jobsearch = catalog.some(
    (r) => r.kind === "capability" && r.name === "jobsearch",
  );
  // The job feed block and its controls exist only while the catalog carries
  // this row; without it the collector's connection keeps its generic card.
  const marker = catalog.find((r) => r.kind === "jobfeed");
  const jobfeed = marker !== undefined;
  // Job search is off but a connection is not revoked yet: revoke only.
  const revokeOnly = marker?.revoke_only === true;
  // Loopback mode only: the provider sends the browser to an address nothing
  // serves, so a pending sign-in this owner started is finished by pasting it.
  const finish: FinishState | undefined =
    !revokeOnly && marker?.loopback === true
      ? { pending: marker.pending === true }
      : undefined;
  const connections = catalog.filter((r) => r.kind === "connection");
  const health = await Promise.all(
    connections.map((c) =>
      read(shell, "leads.connection.health", { connection_ref: c.ref }),
    ),
  );
  const collector = jobfeed
    ? connections.findIndex((c) => c.transport === "poll")
    : -1;
  return (
    <Frame
      shell={shell}
      active="connections"
      title="Connections"
      description="Choose where inquiries go and check whether intake is processing."
    >
      {result.state !== "ok" ? (
        <Failure outcome={result} />
      ) : (
        <div className={styles.columns}>
          <div>
            {connections.map((connection, index) =>
              index === collector ? null : (
                <ConnectionCard
                  key={str(connection.id)}
                  shell={shell}
                  connection={connection}
                  outcome={health[index]}
                  pipelines={pipelines}
                />
              ),
            )}
            {jobfeed ? (
              collector >= 0 ? (
                <ConnectionCard
                  shell={shell}
                  connection={connections[collector] ?? {}}
                  outcome={health[collector]}
                  pipelines={pipelines}
                  title="Job feed"
                  jobfeed={!revokeOnly}
                  revokeOnly={revokeOnly}
                  finish={finish}
                />
              ) : revokeOnly ? (
                <section className={styles.section}>
                  <h2>Job feed</h2>
                  <JobFeedRevokeOnly shell={shell} />
                </section>
              ) : (
                <JobFeedConnect
                  shell={shell}
                  pipelines={pipelines}
                  finish={finish}
                />
              )
            ) : null}
          </div>
          <section className={styles.section}>
            <h2>Pipelines</h2>
            {pipelines.map((pipeline) => (
              <p key={str(pipeline.id)}>{str(pipeline.name)}</p>
            ))}
            <p className={styles.meta}>
              {jobsearch
                ? "Create a pipeline from a preset, then select it in connection routing."
                : "Create a pipeline using the inbound-services preset, then select it in connection routing."}
            </p>
            <Form
              shell={shell}
              operation="leads.pipeline.create"
              button="Create pipeline"
              fields={[
                {
                  name: "name",
                  label: "Pipeline name",
                  required: true,
                  maxLength: 512,
                },
                // The job-search preset is absent, not hidden, unless the workspace
                // turned the capability on.
                ...(jobsearch
                  ? [
                      {
                        name: "preset",
                        label: "Preset",
                        type: "select" as const,
                        required: true,
                        options: [
                          {
                            value: "inbound_services",
                            label: "Inbound services",
                          },
                          { value: "job_search", label: "Job search" },
                        ],
                      },
                    ]
                  : []),
              ]}
            />
          </section>
        </div>
      )}
    </Frame>
  );
}
