"""The job feed collector's tables. Every queryable value is a column. The one JSON
value is the run history's ``read_failures``: a tally of fixed reason codes that is
only ever read whole, never queried by.

``jobfeed_connection`` and ``jobfeed_authorization`` hold at most one row each per
workspace. ``token_ref``, ``client_secret_ref`` and ``registration_token_ref`` are
secret-store references, never secret values. The pending authorization's
``connection_id`` has no foreign key: a first connect allocates it before the
connection row exists.

``job_attachment`` is the one table here that holds a client's own words: the text of
a posting's small text attachments, and for every attachment its name, size and
kind (migration 0024). It never holds a download link.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

from rheo_leads.storage.tables import metadata

AUTH_METHODS = "('none','client_secret_basic','client_secret_post')"
REPORT_COUNTS = (
    "fetched",
    "imported",
    "skipped_dup",
    "refreshed",
    "filtered",
    "skipped_untracked",
    "errors",
    "detail_reads",
    "pages",
)


def _text(name: str, *, nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(name, Text, nullable=nullable)


def _time(name: str, *, nullable: bool = False) -> Column:  # type: ignore[type-arg]
    return Column(name, DateTime(timezone=True), nullable=nullable)


def _count(name: str) -> Column:  # type: ignore[type-arg]
    return Column(name, Integer, nullable=False, server_default="0")


def _endpoints() -> list[Column]:  # type: ignore[type-arg]
    return [
        *(
            _text(name)
            for name in (
                "resource_url",
                "issuer",
                "authorization_endpoint",
                "token_endpoint",
                "registration_endpoint",
            )
        ),
        _text("revocation_endpoint", nullable=True),
    ]


jobfeed_connection = Table(
    "jobfeed_connection",
    metadata,
    Column(
        "connection_id",
        Uuid,
        ForeignKey("leads.intake_connection.id"),
        primary_key=True,
    ),
    Column("singleton", Boolean, nullable=False, server_default="true", unique=True),
    Column("pipeline_id", Uuid, ForeignKey("leads.pipeline.id"), nullable=False),
    _text("authorization_state"),
    _text("token_ref", nullable=True),
    _count("credential_generation"),
    *_endpoints(),
    _text("client_id", nullable=True),
    _text("client_auth_method", nullable=True),
    _text("client_redirect_uri", nullable=True),
    _time("client_secret_expires_at", nullable=True),
    _text("client_secret_ref", nullable=True),
    _text("registration_token_ref", nullable=True),
    _text("organization_id", nullable=True),
    _time("run_claimed_at", nullable=True),
    _time("last_completed_at", nullable=True),
    _count("consecutive_failures"),
    _time("not_before", nullable=True),
    *(_count(name) for name in REPORT_COUNTS),
    _time("created_at"),
    _time("updated_at"),
    CheckConstraint("singleton", name="jobfeed_connection_singleton_true"),
    CheckConstraint(
        "authorization_state IN ('connected','authorization_required','revoked')",
        name="jobfeed_connection_authorization_state",
    ),
    CheckConstraint(
        f"client_auth_method IN {AUTH_METHODS}",
        name="jobfeed_connection_client_auth_method",
    ),
    CheckConstraint(
        "(client_id IS NULL) = (client_auth_method IS NULL) "
        "AND (client_id IS NULL) = (client_redirect_uri IS NULL)",
        name="jobfeed_connection_client_complete",
    ),
)
jobfeed_authorization = Table(
    "jobfeed_authorization",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("singleton", Boolean, nullable=False, unique=True),
    Column("state_hash", LargeBinary, nullable=False, unique=True),
    _text("code_verifier"),
    Column("account_id", Uuid, nullable=False),
    Column("connection_id", Uuid, nullable=False),
    Column("pipeline_id", Uuid, nullable=False),
    _text("mode"),
    *_endpoints(),
    _text("redirect_uri"),
    _text("client_id"),
    _text("client_auth_method"),
    _time("client_secret_expires_at", nullable=True),
    _text("client_secret_ref", nullable=True),
    _text("registration_token_ref", nullable=True),
    Column("client_registered", Boolean, nullable=False),
    _time("created_at"),
    _time("expires_at"),
    CheckConstraint("singleton", name="jobfeed_authorization_singleton_true"),
    CheckConstraint(
        "mode IN ('connect','reconnect')", name="jobfeed_authorization_mode"
    ),
    CheckConstraint(
        f"client_auth_method IN {AUTH_METHODS}",
        name="jobfeed_authorization_client_auth_method",
    ),
)
jobfeed_posting = Table(
    "jobfeed_posting",
    metadata,
    Column(
        "connection_id",
        Uuid,
        ForeignKey("leads.intake_connection.id"),
        primary_key=True,
    ),
    Column("posting_id", Text, primary_key=True),
    Column("seq", Integer, nullable=False),
    _text("field_digests"),
    _text("last_event_id"),
    _time("first_delivered_at"),
    _time("last_delivered_at"),
)
jobfeed_account_choice = Table(
    "jobfeed_account_choice",
    metadata,
    Column(
        "connection_id",
        Uuid,
        ForeignKey("leads.intake_connection.id"),
        primary_key=True,
    ),
    Column("organization_id", Text, primary_key=True),
    _text("label", nullable=True),
    Column("ordinal", Integer, nullable=False),
    _time("seen_at"),
)
# One content-free row per collector run, newest kept for RUN_RETENTION (migration
# 0016). The connection row holds only the last run's counts; this keeps why each
# detail read failed (codes in ``read_failures``) across runs and deploys.
jobfeed_run = Table(
    "jobfeed_run",
    metadata,
    Column("id", Uuid, primary_key=True),
    _time("finished_at"),
    _text("outcome"),
    _text("stop_code", nullable=True),
    *(_count(name) for name in REPORT_COUNTS),
    Column("read_failures", JSONB, nullable=False, server_default="{}"),
    CheckConstraint(
        "outcome IN ('completed','partial','stopped')", name="jobfeed_run_outcome"
    ),
)
Index("jobfeed_run_finished", jobfeed_run.c.finished_at)
ATTACHMENT_KINDS = (
    "text",
    "image",
    "pdf",
    "document",
    "spreadsheet",
    "presentation",
    "audio",
    "video",
    "archive",
    "other",
)
ATTACHMENT_STATUSES = (
    "read",
    "not_text",
    "too_large",
    "over_limit",
    "no_link",
    "host_not_allowed",
    "no_time",
    "expired",
    "http_error",
    "wrong_type",
    "undecodable",
    "empty",
    "timeout",
    "unavailable",
)


def _closed(values: tuple[str, ...]) -> str:
    return "(" + ",".join(f"'{value}'" for value in values) + ")"


# The files a client attached to a posting, as the posting's one detail read listed
# them (migration 0024), keyed by the posting's id and the file's place in that
# list. ``content`` is the text of a file that was read (``status`` ``read``) and
# null otherwise; ``content_digest`` is its SHA-256, which the scoring fingerprint
# reads without loading the text. Client-written, so untrusted like a description.
job_attachment = Table(
    "job_attachment",
    metadata,
    Column("posting_id", Text, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    _text("file_name"),
    Column("size_bytes", BigInteger, nullable=True),
    _text("kind"),
    _text("status"),
    _text("content", nullable=True),
    _text("content_digest", nullable=True),
    Column("truncated", Boolean, nullable=False, server_default="false"),
    _time("recorded_at"),
    CheckConstraint(f"kind IN {_closed(ATTACHMENT_KINDS)}", name="job_attachment_kind"),
    CheckConstraint(
        f"status IN {_closed(ATTACHMENT_STATUSES)}", name="job_attachment_status"
    ),
    CheckConstraint(
        "(status = 'read') = (content IS NOT NULL)"
        " AND (content IS NULL) = (content_digest IS NULL)",
        name="job_attachment_content",
    ),
    CheckConstraint("ordinal >= 0", name="job_attachment_ordinal"),
)
TABLES = (
    jobfeed_connection,
    jobfeed_authorization,
    jobfeed_posting,
    jobfeed_account_choice,
    jobfeed_run,
    job_attachment,
)
