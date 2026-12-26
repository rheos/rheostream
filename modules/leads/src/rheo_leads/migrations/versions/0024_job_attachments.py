"""Frozen: the files a client attached to a job posting: one row per attachment
with its name, size and kind, and the text of the small text files that were read."""

from alembic import op

revision = "0024_job_attachments"
down_revision = "0023_saved_jobs"
branch_labels = None
depends_on = None
# Creates one empty owned table; no row changes.
non_destructive_upgrade = True


def upgrade() -> None:
    op.execute("""CREATE TABLE leads.job_attachment (
        posting_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        size_bytes BIGINT,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        content TEXT,
        content_digest TEXT,
        truncated BOOLEAN DEFAULT false NOT NULL,
        recorded_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (posting_id, ordinal),
        CONSTRAINT job_attachment_kind CHECK (kind IN (
            'text','image','pdf','document','spreadsheet','presentation',
            'audio','video','archive','other')),
        CONSTRAINT job_attachment_status CHECK (status IN (
            'read','not_text','too_large','over_limit','no_link',
            'host_not_allowed','no_time','expired','http_error','wrong_type',
            'undecodable','empty','timeout','unavailable')),
        CONSTRAINT job_attachment_content CHECK (
            (status = 'read') = (content IS NOT NULL)
            AND (content IS NULL) = (content_digest IS NULL)),
        CONSTRAINT job_attachment_ordinal CHECK (ordinal >= 0)
    )""")


def downgrade() -> None:
    raise RuntimeError("restore a backup to reverse this data migration")
