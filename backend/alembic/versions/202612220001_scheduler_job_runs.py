"""Record what the scheduler has already run, so a restart can catch up.

WHY THIS EXISTS

scripts/retention_scheduler.py computed the next run time from the clock
alone. If the container was down, restarting, or being redeployed at the
minute a job was due, that job was simply skipped - the loop woke up,
saw the time had passed, and slept until tomorrow. Nothing recorded the
miss and nothing noticed.

That was tolerable while the only daily jobs were KPI recalculation and
the friendly goal nudge. It is not tolerable for anything with a
deadline, and the retention purge silently not running is a data
retention promise quietly broken.

This table is the scheduler's memory: one row per job, holding when it
last started and finished. The loop compares the most recent scheduled
instant against last_finished_at, so a job whose minute passed while the
process was down runs as soon as the process is back.

FIRST-BOOT BEHAVIOUR

A fresh row is seeded with last_finished_at = now, deliberately. Seeding
it NULL would make every job look overdue the moment this migration
lands and fire the whole day's work - including the retention purge -
during a deploy. Seeding it to now means jobs start at their next
ordinary scheduled time.
"""

from alembic import op
import sqlalchemy as sa


revision = "202612220001"
down_revision = "202612110001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduler_job_run",
        sa.Column("job", sa.Text(), primary_key=True),
        sa.Column("last_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_finished_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_status", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "last_status IS NULL OR last_status IN ('ok', 'failed')",
            name="ck_scheduler_job_run_status",
        ),
    )

    # The heartbeat lives in its own tiny table rather than as a magic row
    # in the one above, so a "which jobs are configured?" query never has
    # to remember to exclude it.
    op.create_table(
        "scheduler_heartbeat",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "beat_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("id = 1", name="ck_scheduler_heartbeat_single_row"),
    )
    op.execute("INSERT INTO scheduler_heartbeat (id, beat_at) VALUES (1, now())")


def downgrade() -> None:
    op.drop_table("scheduler_heartbeat")
    op.drop_table("scheduler_job_run")
