"""Allow the scheduler to record 'timeout' and 'skipped'.

202612220001 created scheduler_job_run with a CHECK limiting last_status
to 'ok' or 'failed'. The scheduler now has two more honest outcomes:

  timeout - the job exceeded its per-job time limit and was terminated.
            Previously a hung job simply hung, holding its row in
            "started" until someone noticed.

  skipped - a daily slot was missed by more than the job's catch_up_within
            and was deliberately not run. The 09:30 goal message is the
            case this exists for: after an overnight outage it must be
            dropped, not delivered at eleven at night. Recording it stops
            the loop reconsidering the same stale slot every tick.

Separate from 202612220001 rather than an edit to it, because that one is
already applied in production. Editing an applied migration changes
nothing on the server that ran it and quietly diverges from the one that
did not.
"""

from alembic import op


revision = "202612230001"
down_revision = "202612220001"
branch_labels = None
depends_on = None

_OLD = "last_status IS NULL OR last_status IN ('ok', 'failed')"
_NEW = "last_status IS NULL OR last_status IN ('ok', 'failed', 'timeout', 'skipped')"


def upgrade() -> None:
    op.drop_constraint("ck_scheduler_job_run_status", "scheduler_job_run", type_="check")
    op.create_check_constraint("ck_scheduler_job_run_status", "scheduler_job_run", _NEW)


def downgrade() -> None:
    # Rows holding a status the old constraint forbids would make the
    # constraint un-creatable, so they are reset to the nearest older
    # meaning first. 'timeout' was a failure; a 'skipped' slot never ran,
    # which under the old vocabulary is best left unsaid.
    op.execute("UPDATE scheduler_job_run SET last_status = 'failed' WHERE last_status = 'timeout'")
    op.execute("UPDATE scheduler_job_run SET last_status = NULL WHERE last_status = 'skipped'")
    op.drop_constraint("ck_scheduler_job_run_status", "scheduler_job_run", type_="check")
    op.create_check_constraint("ck_scheduler_job_run_status", "scheduler_job_run", _OLD)
