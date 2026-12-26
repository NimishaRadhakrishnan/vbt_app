"""Defaults and date arithmetic for tasks. No I/O, no permissions.

Kept apart from task_access.py: that module answers "may this person",
this one answers "what does this task default to and is it late". Both
are used by the routers; neither knows about the other.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Optional

from app.infrastructure.config.company_time import company_now, company_tz

TASK_TYPES = ("general", "order_placement", "document", "diary")
PRIORITIES = ("low", "normal", "high", "urgent")

#: Types whose work is finished when the assignee says so. An order
#: placed is placed; there is nothing for a manager to approve, and
#: routing it through review would leave real deadlines sitting in a
#: queue.
_NO_REVIEW_BY_DEFAULT = ("order_placement", "document", "diary")

#: Diary tasks are the MD's own notes to herself. Never reviewed, and
#: the creator may not override that - mirrored by a check constraint.
_REVIEW_NEVER = ("diary",)


def default_priority(task_type: str) -> str:
    """order_placement defaults to high; everything else to normal."""
    return "high" if task_type == "order_placement" else "normal"


def resolve_requires_review(task_type: str, requested: Optional[bool]) -> bool:
    """What to store on the task.

    The default comes from the type. The creator may override it for
    general, order_placement and document - some order placements really
    do want a second pair of eyes - but never for diary.
    """
    if task_type in _REVIEW_NEVER:
        return False
    if requested is not None:
        return bool(requested)
    return task_type not in _NO_REVIEW_BY_DEFAULT


def review_override_allowed(task_type: str) -> bool:
    return task_type not in _REVIEW_NEVER


def is_overdue(
    due_date: Optional[date],
    due_time: Optional[time],
    now: Optional[datetime] = None,
) -> bool:
    """Late in company time, not UTC.

    With a due_time, a task is overdue once that clock time has passed
    on the due date. Without one it is overdue only after the day ends,
    which is how every existing task behaves and must keep behaving.
    """
    if due_date is None:
        return False
    moment = now or company_now()
    today = moment.date()
    if due_date > today:
        return False
    if due_date < today:
        return True
    # Due today: only a due_time can make it late before midnight.
    if due_time is None:
        return False
    return moment.time() > due_time


def overdue_sql_condition() -> str:
    """The same rule, for list filtering.

    Compared against company-local now, passed in as :now_date/:now_time
    so the database never has to agree with the app about the timezone.
    """
    return (
        "(t.due_date < :now_date "
        " OR (t.due_date = :now_date AND t.due_time IS NOT NULL AND t.due_time < :now_time))"
    )


def overdue_params() -> dict:
    moment = company_now()
    return {"now_date": moment.date(), "now_time": moment.time()}


def company_wall_clock() -> datetime:
    """Now, as the company reads a clock on the wall."""
    return company_now().astimezone(company_tz())
