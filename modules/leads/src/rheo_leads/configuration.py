"""Leads intake settings and the closed release-one fact vocabulary."""

from typing import Final

from rheo_core.settings import KeySpec, Scope, ValueType
from rheo_core.settings.schema import Floor

MODULE_ID: Final = "leads"
FACTS: Final = (
    "person.name",
    "person.email",
    "person.phone",
    "organization.name",
    "organization.domain",
    "subject",
    "message",
    "interest",
    "source_url",
    "locale",
    "value.amount",
    "value.currency",
    "value.basis",
)
JOBSEARCH_KEY: Final = "leads.capabilities.jobsearch"
# Off unless the workspace itself turned it on: the reader requires a workspace row.
# The deployment default permits that opt-in; ``Floor.AND`` lets an operator who sets
# ``false`` veto it for every workspace.
JOBSEARCH_SETTING: Final = KeySpec(
    key=JOBSEARCH_KEY,
    type=ValueType.BOOL,
    scope=Scope.WORKSPACE,
    floor=Floor.AND,
    explicit_per_workspace=False,
    default=True,
)
# The job feed's endpoint configuration, set by the operator. Empty means not
# configured; no vendor host is a package default.
JOBFEED_SETTINGS: Final = (
    KeySpec(
        key="leads.jobfeed.resource_url",
        type=ValueType.STR,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
    KeySpec(
        key="leads.jobfeed.job_hosts",
        type=ValueType.STR_LIST,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default=(),
    ),
    # Put in front of each tool name the collector calls, for a provider that
    # names its tools with a prefix. The run checks its shape.
    KeySpec(
        key="leads.jobfeed.tool_prefix",
        type=ValueType.STR,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
    # When on, each run also asks the provider for ``tools/list`` and logs the tool
    # names and argument shapes it saw. Best effort; it never touches collection.
    KeySpec(
        key="leads.jobfeed.list_tools",
        type=ValueType.BOOL,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default=False,
    ),
    # The searches a run issues, as the JSON array ``validate_presets`` accepts. Empty
    # (the default) runs the package defaults. The owner sets it per workspace.
    KeySpec(
        key="leads.jobfeed.presets",
        type=ValueType.STR,
        scope=Scope.WORKSPACE,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
    # A job still in Review this many days after it was posted moves to Expired
    # (#653); saved and invited jobs, and jobs with a proposal or a pending
    # follow-up, are exempt. 0 turns the age rule off.
    KeySpec(
        key="leads.jobfeed.expire_after_days",
        type=ValueType.INT,
        scope=Scope.WORKSPACE,
        floor=None,
        explicit_per_workspace=False,
        default=5,
        minimum=0,
        maximum=365,
    ),
    # The detail reads this deployment lets one account spend per UTC day: below
    # the provider's own limit (about 400 since Nov 6 2026), for headroom. Each run
    # spends what is left, after a reserve for the
    # day's remaining runs, checking whether open jobs are still open. 0 turns the
    # check off.
    KeySpec(
        key="leads.jobfeed.daily_read_allowance",
        type=ValueType.INT,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default=360,
        minimum=0,
        maximum=10000,
    ),
    KeySpec(
        key="leads.jobfeed.reads_reserved_per_run",
        type=ValueType.INT,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default=25,
        minimum=0,
        maximum=1000,
    ),
)
# Job scoring: the model the scorer asks (empty leaves the CLI's default), and how
# many jobs one sweep scores before a follow-up sweep takes over.
SCORING_SETTINGS: Final = (
    KeySpec(
        key="leads.scoring.prefilter_enabled",
        type=ValueType.BOOL,
        scope=Scope.WORKSPACE,
        floor=None,
        explicit_per_workspace=False,
        default=False,
    ),
    KeySpec(
        key="leads.scoring.prefilter_threshold",
        type=ValueType.INT,
        scope=Scope.WORKSPACE,
        floor=None,
        explicit_per_workspace=False,
        default=50,
        minimum=1,
        maximum=100,
    ),
    KeySpec(
        key="leads.scoring.model_id",
        type=ValueType.STR,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
    KeySpec(
        key="leads.scoring.max_per_run",
        type=ValueType.INT,
        scope=Scope.WORKSPACE,
        floor=Floor.MIN,
        explicit_per_workspace=False,
        default=10,
        minimum=1,
    ),
    # A pending job imported more than this many hours ago is set aside unscored, so
    # a sweep resuming after a long pause scores recent jobs only. 0 turns it off.
    KeySpec(
        key="leads.scoring.max_age_hours",
        type=ValueType.INT,
        scope=Scope.WORKSPACE,
        floor=None,
        explicit_per_workspace=False,
        default=24,
        minimum=0,
        maximum=24 * 365,
    ),
)
# Proposal drafting: the model for the letter and its repair, and the one for the
# posting analysis and the accuracy extraction (empty leaves the CLI's default).
PROPOSAL_SETTINGS: Final = (
    KeySpec(
        key="leads.proposals.model_id",
        type=ValueType.STR,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
    KeySpec(
        key="leads.proposals.analysis_model_id",
        type=ValueType.STR,
        scope=Scope.DEPLOYMENT,
        floor=None,
        explicit_per_workspace=False,
        default="",
    ),
)
# Business days from receipt to the first follow-up on an inquiry opportunity that
# routing creates. 0 (the default) schedules none. Job search pipelines never get one.
INQUIRY_FOLLOWUP_KEY: Final = "leads.intake.followup_business_days"
INQUIRY_FOLLOWUP_SETTING: Final = KeySpec(
    key=INQUIRY_FOLLOWUP_KEY,
    type=ValueType.INT,
    scope=Scope.WORKSPACE,
    floor=None,
    explicit_per_workspace=False,
    default=0,
    minimum=0,
    maximum=30,
)
SETTINGS: Final = (
    (JOBSEARCH_SETTING, INQUIRY_FOLLOWUP_SETTING)
    + tuple(
        KeySpec(
            key=f"leads.intake.{name}",
            type=ValueType.INT,
            scope=Scope.WORKSPACE,
            floor=Floor.MIN,
            explicit_per_workspace=False,
            default=default,
            minimum=1,
        )
        for name, default in (
            ("max_payload_bytes", 262144),
            ("replay_window_seconds", 300),
            ("health_write_interval_seconds", 60),
            ("max_rotation_overlap_seconds", 3600),
            ("max_import_rows", 10000),
        )
    )
    + JOBFEED_SETTINGS
    + SCORING_SETTINGS
    + PROPOSAL_SETTINGS
)
