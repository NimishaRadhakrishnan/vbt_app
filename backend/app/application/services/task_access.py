"""Who may see and do what to a task. One place, used by every endpoint.

The December regressions all had the same shape: the rule lived at the
call site, so one endpoint got it and the next one did not. Everything
about task permission is decided here and returned as a set of flags the
routers read.

PRIVACY IS A 404, NOT A 403
---------------------------
A person who may not see a private task is told it does not exist, on
every endpoint including DELETE. A 403 would confirm that a task with
that id exists and that someone is keeping something from them, which
for a private diary task is most of what is being kept private. So
`load_task_access` returns None for both "no such task" and "not yours
to see", and the routers cannot tell them apart either.

THE RULES
---------
visible         private  -> creator, assignee, watchers. NOBODY else:
                           not other admins, not HR, not the assignee's
                           manager (the creator can add them as a
                           watcher if they want them in)
                not      -> creator, assignee, watchers, or anyone whose
                           officer scope covers the assignee
may_note        anyone who can see it (watchers included)
may_edit        creator, admin (not on a private task), assignee's
                manager
may_change_
  deadline      private  -> creator only
                not      -> creator, any admin, or the assignee's
                           manager unless an admin created the task
may_cancel /
  may_reopen    creator (even of their own task - a manager's own diary
                task would otherwise be uncancellable), admin, the
                assignee's manager
may_manage_
  watchers      creator, admin (not on a private task), assignee's
                manager. Anyone may remove themselves, which is handled
                at the call site because it depends on the target.
may_toggle_
  privacy       creator only
may_review      requires_review tasks only, never your own work unless
                you are an admin
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.officer_scope import (
    can_supervise_officer,
    can_view_officer,
    is_admin,
)

_TASK_SQL = text(
    """
    SELECT t.id, t.title, t.description, t.assigned_to, t.assigned_by,
           t.due_date, t.due_time, t.status, t.task_type, t.priority,
           t.requires_review, t.is_private, t.dealer_id, t.supplier_name,
           t.cancelled_by, t.cancellation_reason, t.completed_at,
           t.created_at, t.updated_at, t.is_deleted,
           a.full_name AS assignee_name,
           c.full_name AS creator_name,
           a.manager_id AS assignee_manager_id,
           creator.role AS creator_role
    FROM tasks t
    LEFT JOIN users a ON a.id = t.assigned_to
    LEFT JOIN users c ON c.id = t.assigned_by
    LEFT JOIN users creator ON creator.id = t.assigned_by
    WHERE t.id = :task_id AND t.is_deleted = false
    """
)

_IS_WATCHER_SQL = text(
    "SELECT 1 FROM task_watchers WHERE task_id = :task_id AND user_id = :user_id"
)


#: Returned instead of (row, access) when the caller may not have it.
#:
#: The two are kept apart on purpose. A PRIVATE task answers 404 so a
#: stranger cannot confirm it exists. A task that is merely outside the
#: caller's reporting line answers 403, as it always has - everyone
#: already knows other teams have tasks, and turning that into a 404
#: would silently change an error every client handles today.
TASK_NOT_FOUND = "not_found"
TASK_FORBIDDEN = "forbidden"


@dataclass(frozen=True)
class TaskAccess:
    may_note: bool
    may_edit: bool
    may_change_deadline: bool
    may_cancel: bool
    may_manage_watchers: bool
    may_toggle_privacy: bool
    may_review: bool
    is_creator: bool
    is_assignee: bool
    is_watcher: bool


async def _is_watcher(session: AsyncSession, task_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    return (
        await session.execute(_IS_WATCHER_SQL, {"task_id": task_id, "user_id": user_id})
    ).first() is not None


async def load_task_access(session: AsyncSession, current_user, task_id: uuid.UUID):
    """(row, TaskAccess), or TASK_NOT_FOUND / TASK_FORBIDDEN.

    TASK_NOT_FOUND covers both "no such task" and "private, and not
    yours" - indistinguishable to the caller, which is the point.
    TASK_FORBIDDEN is the ordinary out-of-scope case and keeps its 403.
    """
    row = (await session.execute(_TASK_SQL, {"task_id": task_id})).first()
    if row is None:
        return TASK_NOT_FOUND

    me = current_user.user_id
    admin = is_admin(current_user)
    creator = row.assigned_by == me
    assignee = row.assigned_to == me
    watcher = await _is_watcher(session, task_id, me)

    if row.is_private:
        if not (creator or assignee or watcher):
            return TASK_NOT_FOUND
        supervises = False
    else:
        supervises = (
            row.assigned_to is not None
            and row.assigned_to != me
            and await can_supervise_officer(session, current_user, row.assigned_to)
        )
        in_scope = row.assigned_to is not None and await can_view_officer(
            session, current_user, row.assigned_to
        )
        if not (creator or assignee or watcher or in_scope):
            return TASK_FORBIDDEN

    creator_is_admin = str(row.creator_role or "") == "admin"

    if row.is_private:
        # Deliberately narrow: a private task is the creator's. An admin
        # who is not the creator has no powers over it at all, which is
        # the point of the feature.
        may_edit = creator
        may_change_deadline = creator
        may_cancel = creator
        may_manage_watchers = creator
    else:
        may_edit = creator or admin or supervises
        # "The assignee's manager can also change it, but not if an admin
        # created the task" - a manager does not overrule an admin's date.
        may_change_deadline = creator or admin or (supervises and not creator_is_admin)
        may_cancel = creator or admin or supervises
        may_manage_watchers = creator or admin or supervises

    # A task that needs no review cannot be reviewed; and nobody signs
    # off their own work unless they are an admin.
    #
    # A PRIVATE task is reviewed by its creator and nobody else. An admin
    # cannot even see it, and the assignee's manager must not become its
    # reviewer just because the assignee moved teams - the creator chose
    # who sees this, and review is seeing.
    if row.is_private:
        may_review = bool(row.requires_review) and creator and not assignee
    else:
        may_review = bool(row.requires_review) and (admin or (supervises and not assignee))

    return row, TaskAccess(
        may_note=True,  # reaching here at all means the task is visible
        may_edit=may_edit,
        may_change_deadline=may_change_deadline,
        may_cancel=may_cancel,
        may_manage_watchers=may_manage_watchers,
        may_toggle_privacy=creator,
        may_review=may_review,
        is_creator=creator,
        is_assignee=assignee,
        is_watcher=watcher,
    )


#: Roles that may be added as a watcher. Dealers and farmers are company
#: outsiders with accounts; they never watch internal work.
WATCHER_ROLES = ("admin", "manager", "hr", "field_officer")


async def validate_watcher(session: AsyncSession, user_id: uuid.UUID) -> Optional[str]:
    """None if this person may watch, else why not."""
    row = (
        await session.execute(
            text("SELECT role, is_active, is_deleted FROM users WHERE id = :uid"),
            {"uid": user_id},
        )
    ).first()
    if row is None:
        return "That user does not exist."
    if not row.is_active or row.is_deleted:
        return "That user is not active."
    if str(row.role) not in WATCHER_ROLES:
        return f"A {row.role} cannot be a watcher."
    return None


def visible_tasks_filter(current_user) -> tuple[str, dict]:
    """SQL and params restricting a task list to what this person may see.

    Appended to a WHERE clause. The private half is the important part:
    a private task appears only for its creator, its assignee and its
    watchers, so it is absent from every list, count and export for
    everyone else without each of those endpoints having to remember.
    """
    return (
        """
        AND (
            t.is_private = false
            OR t.assigned_by = :vis_me
            OR t.assigned_to = :vis_me
            OR EXISTS (SELECT 1 FROM task_watchers w
                       WHERE w.task_id = t.id AND w.user_id = :vis_me)
        )
        """,
        {"vis_me": current_user.user_id},
    )


# ---------------------------------------------------------------------
# Who may be given work, in one place
# ---------------------------------------------------------------------


async def assert_may_assign_to(session: AsyncSession, current_user, target_id: uuid.UUID) -> None:
    """403 unless this person may put work on that person.

        admin    any active user, including another admin and themselves
        others   someone in their own reporting line, or themselves
        nobody   an inactive or deleted user

    One function, because the rule was previously written out at the
    task-create call site and simply missing from the diary path - so a
    manager could assign to another team's officer, or to the MD, by
    going through POST /diary-notes instead of POST /tasks. A rule that
    exists in one of two doorways is not a rule.
    """
    row = (
        await session.execute(
            text("SELECT id, is_active, is_deleted FROM users WHERE id = :uid"),
            {"uid": target_id},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Assigned user not found.")
    if not row.is_active or row.is_deleted:
        raise HTTPException(
            status_code=400,
            detail="That user is not active, so work cannot be assigned to them.",
        )

    if is_admin(current_user):
        return
    if target_id == current_user.user_id:
        return
    if await can_supervise_officer(session, current_user, target_id):
        return
    raise HTTPException(
        status_code=403,
        detail="You can only assign tasks to officers in your own team, or to yourself.",
    )


def review_needed(task_type: str, requested, *, is_private: bool, assignee_id, creator_id) -> bool:
    """requires_review for a task, including the private-to-self case.

    A private task assigned to its own creator can never be reviewed:
    nobody else can see it, and the one person who can is the one who
    did the work. Before this it defaulted to requiring review and
    became unfinishable - "done" was refused, pending_review was
    accepted, and then no one on earth could approve it.
    """
    from app.application.services.task_rules import resolve_requires_review

    if is_private and assignee_id == creator_id:
        return False
    return resolve_requires_review(task_type, requested)
