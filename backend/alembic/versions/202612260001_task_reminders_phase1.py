"""Task and Deadline Reminder, phase 1: structure only.

Additive. Every new column is nullable or carries a default chosen so
that an existing row reads as exactly what it already is - a general,
normal-priority, review-required, non-private task. The current phone
app sends none of these fields and must keep working unchanged, which
is what tests/integration/test_phase1_tasks.py pins.

No reminders, no scheduled job, no push. This lays the table structure
the reminder work needs later.

ON DELETE, chosen deliberately
------------------------------
v4 shipped a check constraint that contradicted an ON DELETE SET NULL
and made anyone who had cancelled a task undeletable. So, explicitly:

  task_watchers.user_id    CASCADE   - a watcher row means nothing
                                       without the person
  task_events.actor_id     SET NULL  - the history outlives the actor.
                                       actor_name is copied in at write
                                       time so "who" survives the delete
  diary_notes.owner_id     CASCADE   - notes are private to one person
  tasks.dealer_id          SET NULL  - a task about a removed dealer is
                                       still a real task
  task_items.product_id    SET NULL  - item_name keeps the meaning

No constraint spans two columns where one can be nulled by a foreign
key. That is the mistake from last time, and it is why there is a test
that deletes a user who did all of these things at once.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "202612260001"
down_revision = "202612250001"
branch_labels = None
depends_on = None

_TASK_TYPES = ("general", "order_placement", "document", "diary")
_PRIORITIES = ("low", "normal", "high", "urgent")
_NOTE_STATUSES = ("open", "converted", "dismissed")


def upgrade() -> None:
    # ---------------------------------------------------------- tasks
    op.add_column("tasks", sa.Column("task_type", sa.Text(), nullable=False, server_default="general"))
    op.add_column("tasks", sa.Column("priority", sa.Text(), nullable=False, server_default="normal"))
    op.add_column("tasks", sa.Column("due_time", sa.Time(), nullable=True))
    # Default TRUE so every row that already exists keeps counting toward
    # momentum exactly as it does today. The app sets false per type.
    op.add_column("tasks", sa.Column("requires_review", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("tasks", sa.Column("dealer_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("tasks", sa.Column("supplier_name", sa.Text(), nullable=True))
    op.add_column("tasks", sa.Column("is_private", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("tasks", sa.Column("client_request_id", sa.Text(), nullable=True))

    op.create_check_constraint(
        "ck_tasks_task_type", "tasks", "task_type IN " + str(_TASK_TYPES)
    )
    op.create_check_constraint(
        "ck_tasks_priority", "tasks", "priority IN " + str(_PRIORITIES)
    )
    # A diary task is never reviewed. Stated in the database as well as
    # the app, because it is the one combination the creator may not
    # override and a bug that produced it would be silent.
    op.create_check_constraint(
        "ck_tasks_diary_never_reviewed",
        "tasks",
        "task_type <> 'diary' OR requires_review = false",
    )
    op.create_foreign_key(
        "fk_tasks_dealer", "tasks", "dealers", ["dealer_id"], ["id"], ondelete="SET NULL"
    )
    # Idempotency: one request id per creator. Partial, so the millions of
    # existing rows with NULL do not collide with each other.
    op.create_index(
        "uq_tasks_client_request_per_creator",
        "tasks",
        ["assigned_by", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )
    op.create_index("ix_tasks_type_priority", "tasks", ["task_type", "priority"])
    op.create_index(
        "ix_tasks_open_by_due", "tasks", ["due_date"],
        postgresql_where=sa.text("is_deleted = false AND status NOT IN ('done', 'cancelled')"),
    )

    # ----------------------------------------------------- task_items
    op.create_table(
        "task_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("item_name", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Numeric(12, 2), nullable=True),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="SET NULL"),
        sa.CheckConstraint("quantity IS NULL OR quantity > 0", name="ck_task_items_quantity_positive"),
        sa.CheckConstraint("length(btrim(item_name)) > 0", name="ck_task_items_name_not_blank"),
    )
    op.create_index("ix_task_items_task", "task_items", ["task_id"])

    # -------------------------------------------------- task_watchers
    op.create_table(
        "task_watchers",
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("added_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("task_id", "user_id"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["added_by"], ["users.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_task_watchers_user", "task_watchers", ["user_id"])

    # ---------------------------------------------------- task_events
    op.create_table(
        "task_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        # Copied in at write time so the history still says WHO after the
        # account is deleted and actor_id goes null.
        sa.Column("actor_name", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("old_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "event_type IN ('note','status','deadline','assignee','priority',"
            "'watcher_added','watcher_removed','created','privacy')",
            name="ck_task_events_type",
        ),
    )
    op.create_index("ix_task_events_task_time", "task_events", ["task_id", "created_at"])

    # ---------------------------------------------------- diary_notes
    op.create_table(
        "diary_notes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="open"),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("client_request_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="SET NULL"),
        sa.CheckConstraint("status IN " + str(_NOTE_STATUSES), name="ck_diary_notes_status"),
        sa.CheckConstraint("length(btrim(text)) > 0", name="ck_diary_notes_text_not_blank"),
        # NO constraint tying status='converted' to task_id being set.
        # It is tempting, and it would be the v4 bug again: task_id is
        # ON DELETE SET NULL, so deleting the task would null the column
        # and leave a 'converted' row the constraint forbids, making the
        # task undeletable. A converted note whose task was deleted is a
        # true statement about what happened, and the app treats a
        # converted note with no task as converted-then-deleted.
    )
    op.create_index("ix_diary_notes_owner_status", "diary_notes", ["owner_id", "status"])
    op.create_index(
        "uq_diary_notes_client_request_per_owner",
        "diary_notes",
        ["owner_id", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_request_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("diary_notes")
    op.drop_table("task_events")
    op.drop_table("task_watchers")
    op.drop_table("task_items")

    op.drop_index("ix_tasks_open_by_due", table_name="tasks")
    op.drop_index("ix_tasks_type_priority", table_name="tasks")
    op.drop_index("uq_tasks_client_request_per_creator", table_name="tasks")
    op.drop_constraint("fk_tasks_dealer", "tasks", type_="foreignkey")
    op.drop_constraint("ck_tasks_diary_never_reviewed", "tasks", type_="check")
    op.drop_constraint("ck_tasks_priority", "tasks", type_="check")
    op.drop_constraint("ck_tasks_task_type", "tasks", type_="check")

    for col in ("client_request_id", "is_private", "supplier_name", "dealer_id",
                "requires_review", "due_time", "priority", "task_type"):
        op.drop_column("tasks", col)
