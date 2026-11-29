"""Frozen: the Job search preset learns an Expired stage, and the collector keeps
what it last learned about each posting's state (#653).

A preset version is immutable once used, so the stage arrives in a new version: a
full copy of the preset's current version (stages, transitions, requirements,
fields, rubric, template) plus a terminal ``expired`` stage (outcome ``lost``,
after Passed), the moves into it from Review and Qualified, and the moves back out
of it to the same two stages, so a reopen returns a job to where it was. The
preset's current version moves to it, and every opportunity on the old current
version moves with it, as 0023 did. The new version is a strict superset with the
same stages and outcomes plus one, so each opportunity keeps its stage, its field
states and its disposition. A queue dismiss still picks Passed: it ranks the
``disqualified`` outcome before ``lost``.

``leads.jobfeed_posting`` gains four nullable or defaulted columns: when the
collector last checked the posting (``checked_at``), when it saw
the provider's closed state (``closed_at``), and how many separate UTC days a
detail read was refused while other reads in the same run succeeded
(``refused_days``, ``refused_on``). Existing rows read as never checked.

Nothing is deleted or rewritten in place; a workspace whose current version already
has the stage is left alone.
"""

from alembic import op

revision = "0024_expired_jobs"
down_revision = "0023_saved_jobs"
branch_labels = None
depends_on = None
# Adds rows and nullable or defaulted columns, and repoints opportunities to a
# superset of what they had; nothing is removed or narrowed.
non_destructive_upgrade = True

PRESET = "019bf0b0-0000-7000-8000-000000000002"
STAGE = "expired"
MOVES = (
    ("review", STAGE),
    ("qualified", STAGE),
    (STAGE, "review"),
    (STAGE, "qualified"),
)


def upgrade() -> None:
    pairs = ", ".join(f"('{start}', '{end}')" for start, end in MOVES)
    op.execute(
        f"""
DO $$
DECLARE
    from_v INTEGER;
    to_v INTEGER;
    last_ordinal INTEGER;
BEGIN
    SELECT current_version INTO from_v
    FROM leads.pipeline_preset WHERE id = '{PRESET}';
    IF from_v IS NULL OR EXISTS (
        SELECT 1 FROM leads.preset_stage
        WHERE preset_id = '{PRESET}' AND version = from_v AND stage_id = '{STAGE}'
    ) THEN
        RETURN;
    END IF;
    to_v := from_v + 1;
    SELECT max(ordinal) INTO last_ordinal
    FROM leads.preset_stage WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_version
        (preset_id, version, created_at, created_by_id, note)
    VALUES ('{PRESET}', to_v, CURRENT_TIMESTAMP, NULL,
            'Package preset: expired jobs');
    INSERT INTO leads.preset_stage
        (preset_id, version, stage_id, label, ordinal, kind, outcome)
    SELECT preset_id, to_v, stage_id, label, ordinal, kind, outcome
    FROM leads.preset_stage WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_stage
        (preset_id, version, stage_id, label, ordinal, kind, outcome)
    VALUES ('{PRESET}', to_v, '{STAGE}', 'Expired', last_ordinal + 1, 'terminal',
            'lost');
    INSERT INTO leads.preset_transition
        (preset_id, version, from_stage_id, to_stage_id)
    SELECT preset_id, to_v, from_stage_id, to_stage_id
    FROM leads.preset_transition WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_transition
        (preset_id, version, from_stage_id, to_stage_id)
    SELECT '{PRESET}', to_v, pair.start, pair.finish
    FROM (VALUES {pairs}) AS pair (start, finish)
    WHERE EXISTS (
        SELECT 1 FROM leads.preset_stage s
        WHERE s.preset_id = '{PRESET}' AND s.version = to_v
          AND s.stage_id = pair.start
    ) AND EXISTS (
        SELECT 1 FROM leads.preset_stage s
        WHERE s.preset_id = '{PRESET}' AND s.version = to_v
          AND s.stage_id = pair.finish
    );
    INSERT INTO leads.preset_requirement (preset_id, version, to_stage_id, field)
    SELECT preset_id, to_v, to_stage_id, field
    FROM leads.preset_requirement WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_field
        (preset_id, version, target, type, required, sensitivity, enum_values)
    SELECT preset_id, to_v, target, type, required, sensitivity, enum_values
    FROM leads.preset_field WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_rubric (preset_id, version, rubric_slug, rubric_version)
    SELECT preset_id, to_v, rubric_slug, rubric_version
    FROM leads.preset_rubric WHERE preset_id = '{PRESET}' AND version = from_v;
    INSERT INTO leads.preset_template (preset_id, version, kind, body)
    SELECT preset_id, to_v, kind, body
    FROM leads.preset_template WHERE preset_id = '{PRESET}' AND version = from_v;
    UPDATE leads.pipeline_preset SET current_version = to_v
    WHERE id = '{PRESET}' AND current_version = from_v;
    UPDATE leads.opportunity SET preset_version = to_v
    WHERE preset_id = '{PRESET}' AND preset_version = from_v;
END $$;
"""
    )
    op.execute(
        """
ALTER TABLE leads.jobfeed_posting
    ADD COLUMN IF NOT EXISTS checked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS refused_days INTEGER NOT NULL DEFAULT 0
        CONSTRAINT jobfeed_posting_refused_days CHECK (refused_days >= 0),
    ADD COLUMN IF NOT EXISTS refused_on DATE
"""
    )


def downgrade() -> None:
    raise RuntimeError("restore a backup to reverse this data migration")
