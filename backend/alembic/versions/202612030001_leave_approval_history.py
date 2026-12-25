"""Approval history for leave, and one more notification type.

Revision ID: 202612030001
Revises: 202611040001

WHY A TABLE AND NOT MORE COLUMNS
--------------------------------
`leave_requests` records a decision in three columns on the row itself:
`decided_by`, `decided_at`, `decision_notes`. That holds exactly one
decision, which was enough while a request could only be decided once - the
endpoint refused a second decision outright.

Two requirements break that. An admin must be able to override a
supervisor's decision, so a second decision exists. And the approval history
must be kept "with approver ID, date, status and remarks" - which, written
to those same three columns, is not a history: the override would overwrite
the very thing it is meant to be an audit of, and the fact that a supervisor
ever rejected the request would be gone.

So decisions are appended here, and the columns on `leave_requests` remain
the current state. Nothing that reads them has to change.

WHY THE NOTIFICATION CHECK IS REBUILT FROM WHAT IS THERE
--------------------------------------------------------
`notifications.type` is constrained to a whitelist, and the new
`leave_decision_overridden` type has to be added to it.

The first version of this migration spelled the whole list out literally,
copied from a September database. By December that list had grown by six
values - stock_request, plan_submitted, plan_decided, login_issue,
login_resolved, kpi_nudge - and applying it would have **silently dropped
them**, so every stock request, plan decision, login issue and KPI nudge
notification would have started failing its CHECK on insert.

A migration that hardcodes the state of something it did not create is only
correct on the database it was written against. This one reads the current
constraint, adds one value, and puts it back, so it is correct whatever the
list happens to contain - including values added between now and whenever
it actually runs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "202612030001"
down_revision = "202611040001"
branch_labels = None
depends_on = None

_NEW_NOTIFICATION_TYPE = "leave_decision_overridden"

# Pull the quoted literals out of the live CHECK definition, add or remove
# one, and rebuild. Raises rather than guessing if the constraint is missing,
# because silently creating a permissive one would be worse than failing.
_REBUILD_CHECK = """
DO $$
DECLARE
    vals text[];
BEGIN
    SELECT array_agg(DISTINCT m[1])
      INTO vals
      FROM pg_constraint c,
           LATERAL regexp_matches(
               pg_get_constraintdef(c.oid),
               '''([a-z_]+)''::character varying',
               'g'
           ) AS m
     WHERE c.conname = 'notifications_type_check'
       AND c.conrelid = 'notifications'::regclass;

    IF vals IS NULL THEN
        RAISE EXCEPTION 'notifications_type_check not found - refusing to guess its contents';
    END IF;

    vals := %(mutation)s;

    EXECUTE 'ALTER TABLE notifications DROP CONSTRAINT notifications_type_check';
    EXECUTE 'ALTER TABLE notifications ADD CONSTRAINT notifications_type_check CHECK (type IN ('
            || (SELECT string_agg(quote_literal(v), ', ' ORDER BY v) FROM unnest(vals) v)
            || '))';
END $$;
"""


def upgrade() -> None:
    op.create_table(
        "leave_approval_history",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "leave_request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("leave_requests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # approved | rejected - the same vocabulary as leave_requests.status,
        # so the two never need translating between.
        sa.Column("status", sa.String(length=20), nullable=False),
        # RESTRICT, not SET NULL: "who approved this" with the name removed
        # is not an audit record. Ordinary removal in this system is the
        # is_deleted flag, which this does not block.
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("remarks", sa.Text(), nullable=True),
        # True when this decision replaced an earlier one. Without it the
        # trail shows two rows and no way to tell which was the override,
        # and "the admin overrode the supervisor" is exactly what somebody
        # reading an audit trail wants to see.
        sa.Column(
            "is_override",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('approved', 'rejected')",
            name="ck_leave_approval_history_status",
        ),
    )

    # The history is always read for one request, newest first.
    op.create_index(
        "ix_leave_approval_history_request",
        "leave_approval_history",
        ["leave_request_id", sa.text("decided_at DESC")],
    )
    # "what has this approver decided" - for an admin reviewing a supervisor.
    op.create_index(
        "ix_leave_approval_history_decided_by",
        "leave_approval_history",
        ["decided_by"],
    )

    op.execute(
        _REBUILD_CHECK
        % {"mutation": f"(SELECT array_agg(DISTINCT v) FROM unnest(vals || '{_NEW_NOTIFICATION_TYPE}'::text) v)"}
    )


def downgrade() -> None:
    # Rows carrying the new type would fail the restored constraint. They are
    # notifications - transient UI messages - so dropping them loses nothing
    # of record; the decisions themselves live in leave_approval_history,
    # which is removed separately below.
    op.execute(
        f"DELETE FROM notifications WHERE type = '{_NEW_NOTIFICATION_TYPE}'"
    )
    op.execute(
        _REBUILD_CHECK
        % {"mutation": f"(SELECT array_agg(v) FROM unnest(vals) v WHERE v <> '{_NEW_NOTIFICATION_TYPE}')"}
    )

    op.drop_index("ix_leave_approval_history_decided_by", table_name="leave_approval_history")
    op.drop_index("ix_leave_approval_history_request", table_name="leave_approval_history")
    op.drop_table("leave_approval_history")
