"""Record who cancelled a task and why.

Rule (b): an officer can no longer cancel their own task - their manager
or an admin does, with a reason. "With a reason" needs somewhere to put
it, and `rejection_reason` is not that place: it belongs to the review
flow (proof submitted, manager rejects it), and overloading it would
make "why was this rejected?" and "why was this cancelled?" the same
column with no way to tell them apart afterwards.

Nullable, no backfill. Tasks cancelled before this have no recorded
reason and inventing one would be worse than leaving it empty.
"""

from alembic import op
import sqlalchemy as sa


revision = "202612250001"
down_revision = "202612230001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("cancelled_by", sa.UUID(), nullable=True))
    op.add_column("tasks", sa.Column("cancellation_reason", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_tasks_cancelled_by_users", "tasks", "users", ["cancelled_by"], ["id"],
        ondelete="SET NULL",
    )
    # A canceller must have given a reason. A reason may outlive its
    # canceller.
    #
    # The first version of this demanded both or neither, which
    # contradicted the FK's ON DELETE SET NULL one line above: deleting a
    # user who had cancelled a task would NULL cancelled_by, leave
    # cancellation_reason set, and the constraint would refuse the
    # delete. A user who had cancelled anything could never be removed.
    #
    # Keeping the reason is the right outcome anyway. "Cancelled because
    # the dealer closed the account" stays true after the manager who
    # wrote it leaves the company; throwing the sentence away to tidy up
    # a foreign key would destroy the only record of why the work
    # stopped.
    op.create_check_constraint(
        "ck_tasks_cancellation_reason_required",
        "tasks",
        "cancelled_by IS NULL OR cancellation_reason IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint("ck_tasks_cancellation_reason_required", "tasks", type_="check")
    op.drop_constraint("fk_tasks_cancelled_by_users", "tasks", type_="foreignkey")
    op.drop_column("tasks", "cancellation_reason")
    op.drop_column("tasks", "cancelled_by")
