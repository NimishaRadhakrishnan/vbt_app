"""
Task assignment router.

Lets an admin/manager assign a concrete job to a specific officer with a
due date, and lets the officer move it through assigned -> in_progress ->
done. This is deliberately separate from Weekly Plans: plans are the
officer's own proposed week; tasks are company-directed work items handed
down to them — the "track and assign jobs" half of the app's stated goal.

`is_overdue` is computed at read time from due_date rather than stored,
so it's always correct without a background job flipping statuses.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.config.company_time import company_today
from app.infrastructure.momentum.detection import check_momentum_milestones
from app.domain.repositories.notification_repository import NotificationRepository
from app.domain.entities.notification import Notification
from app.core.container import get_notification_repository
from app.domain.value_objects.role import Role
from app.infrastructure.database.session import get_db_session
from app.application.services.officer_scope import (
    can_supervise_officer,
    is_admin,
    can_view_officer,
    restrict_to_ids,
    visible_officer_ids,
)
from app.presentation.api.v1.dependencies import CurrentUser, TeamAccess, require_role
from app.presentation.schemas.task_schemas import (
    TaskCreateRequest,
    TaskResponse,
    TaskReviewRequest,
    TaskStatusUpdateRequest,
    TaskUpdateRequest,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])

_ALLOWED_STATUSES = {"assigned", "in_progress", "pending_review", "done", "cancelled"}
# Officers can move a task through these via PATCH /tasks/{id}/status.
# "done" is deliberately excluded - it's only ever reachable via
# PATCH /tasks/{id}/review (admin/manager approval), so there's exactly
# one code path that sets status='done', not two with different rules.
# Rule (b): "cancelled" is NOT here. An officer closing their own task
# with no reason and no second pair of eyes is how work disappears
# quietly. Their manager or an admin cancels, and must say why.
_OFFICER_SETTABLE_STATUSES = {"assigned", "in_progress", "pending_review"}

#: Terminal. Reaching one of these closes the task; leaving one is a
#: supervisory act, never something the assignee does alone.
_TERMINAL_STATUSES = {"cancelled", "done"}
# related_type values that require photo proof before a task can move to
# pending_review - a farmer/dealer visit needs evidence; a general task
# doesn't have anywhere to point a camera.
_PROOF_REQUIRED_RELATED_TYPES = {"farmer", "dealer"}

_SELECT_TASK_SQL = """
    SELECT
        t.id, t.title, t.description, t.assigned_to,
        assignee.full_name AS assigned_to_name,
        t.assigned_by,
        assigner.full_name AS assigned_by_name,
        t.due_date, t.status, t.related_type, t.related_id,
        t.proof_photo_url, t.proof_gps_lat, t.proof_gps_lng,
        t.reviewed_by,
        reviewer.full_name AS reviewed_by_name,
        t.reviewed_at, t.rejection_reason,
        t.completed_at, t.created_at, t.updated_at
    FROM tasks t
    JOIN users assignee ON assignee.id = t.assigned_to
    LEFT JOIN users assigner ON assigner.id = t.assigned_by
    LEFT JOIN users reviewer ON reviewer.id = t.reviewed_by
"""


def _row_to_response(row) -> TaskResponse:
    # pending_review is deliberately excluded alongside done/cancelled -
    # the task is out of the officer's hands once submitted, so it
    # shouldn't be flagged overdue even if due_date has passed while it
    # sits waiting for a manager to review it.
    is_overdue = row.status not in ("done", "cancelled", "pending_review") and row.due_date < company_today()
    return TaskResponse(
        id=row.id,
        title=row.title,
        description=row.description,
        assigned_to=row.assigned_to,
        assigned_to_name=row.assigned_to_name,
        assigned_by=row.assigned_by,
        assigned_by_name=row.assigned_by_name,
        due_date=row.due_date,
        status=row.status,
        is_overdue=is_overdue,
        related_type=row.related_type,
        related_id=row.related_id,
        proof_photo_url=row.proof_photo_url,
        proof_gps_lat=row.proof_gps_lat,
        proof_gps_lng=row.proof_gps_lng,
        reviewed_by=row.reviewed_by,
        reviewed_by_name=row.reviewed_by_name,
        reviewed_at=row.reviewed_at,
        rejection_reason=row.rejection_reason,
        completed_at=row.completed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: TaskCreateRequest,
    current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> TaskResponse:
    assignee_check = await session.execute(
        text("SELECT id, full_name FROM users WHERE id = :id").bindparams(id=payload.assigned_to)
    )
    assignee_row = assignee_check.first()
    if not assignee_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assigned officer not found.")

    # Rule (a): a manager acts only within their own reporting line.
    # require_role(ADMIN, MANAGER) on the decorator checks the role string
    # and nothing else, so any manager could act on any officer's task in
    # the company.
    if not is_admin(current_user) and not await can_supervise_officer(
        session, current_user, payload.assigned_to
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only assign tasks to officers in your own team.",
        )

    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    await session.execute(
        text("""
            INSERT INTO tasks (id, title, description, assigned_to, assigned_by, due_date, status, related_type, related_id, created_at, updated_at)
            VALUES (:id, :title, :description, :assigned_to, :assigned_by, :due_date, 'assigned', :related_type, :related_id, :now, :now)
        """).bindparams(
            id=task_id,
            title=payload.title,
            description=payload.description,
            assigned_to=payload.assigned_to,
            assigned_by=current_user.user_id,
            due_date=payload.due_date,
            related_type=payload.related_type,
            related_id=payload.related_id,
            now=now,
        )
    )
    await session.commit()

    await notification_repo.add(
        Notification(
            user_id=payload.assigned_to,
            title="New task assigned",
            message=f'You have a new task: "{payload.title}" — due {payload.due_date.isoformat()}.',
            type="task_assigned",
        )
    )

    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    return _row_to_response(result.first())


@router.get("", response_model=list[TaskResponse])
async def list_tasks(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    assigned_to: Optional[uuid.UUID] = None,
    status_filter: Optional[str] = None,
) -> list[TaskResponse]:
    # RBAC, enforced server-side: `assigned_to` cannot be used to look at
    # somebody outside the caller's reporting line, whatever the frontend
    # sends - and omitting it must not mean "everybody".
    #
    # Applied as a filter rather than by overwriting the parameter. An
    # older version silently replaced `assigned_to` with the caller's own
    # id, so an officer asking for a colleague's tasks got their OWN tasks
    # back in a 200 - a wrong answer that looks like a right one.
    #
    # BOTH BRANCHES ARE LOAD-BEARING. Between 4 and 23 December the `else`
    # was lost in a merge, leaving the 403 below as the only guard. That
    # guard fires only when the caller NAMES someone outside their line;
    # with no parameter at all the query was unscoped and returned every
    # task in the company to anyone signed in. `restrict_to_ids` sat
    # imported and uncalled the whole time. tests/integration/
    # test_task_list_scope.py exists to make that impossible to repeat.
    allowed = await visible_officer_ids(session, current_user)
    if assigned_to is not None and allowed is not None and assigned_to not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This officer is not assigned to you, so you cannot view their tasks.",
        )

    query = _SELECT_TASK_SQL + " WHERE t.is_deleted = false"
    params: dict = {}
    if assigned_to is not None:
        query += " AND t.assigned_to = :assigned_to"
        params["assigned_to"] = assigned_to
    else:
        # `allowed` is None for admins and HR, and restrict_to_ids treats
        # that as unrestricted - so this does not scope them to nothing.
        query, params = restrict_to_ids(query, params, "t.assigned_to", allowed)
    if status_filter is not None:
        if status_filter not in _ALLOWED_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status filter. Must be one of {_ALLOWED_STATUSES}.")
        query += " AND t.status = :status_filter"
        params["status_filter"] = status_filter
    query += " ORDER BY t.due_date ASC, t.created_at DESC"

    # execute(text, params), NOT text(query).bindparams(**params): the
    # officer id list has to reach asyncpg as an array for `= ANY(...)`.
    # bindparams would send it as a scalar and the query would fail.
    result = await session.execute(text(query), params)
    return [_row_to_response(row) for row in result.all()]


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: uuid.UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TaskResponse:
    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    row = result.first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    if row.assigned_to is not None and not await can_view_officer(
        session, current_user, row.assigned_to
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only view your own tasks.")

    return _row_to_response(row)


@router.patch("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: uuid.UUID,
    payload: TaskUpdateRequest,
    current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> TaskResponse:
    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()
    if not existing_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    # Rule (a): a manager acts only within their own reporting line.
    # require_role(ADMIN, MANAGER) on the decorator checks the role string
    # and nothing else, so any manager could act on any officer's task in
    # the company.
    # The parameter was `_current_user`: the underscore said plainly that
    # the signed-in user was accepted and then ignored.
    if not is_admin(current_user) and not await can_supervise_officer(
        session, current_user, existing_row.assigned_to
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This task belongs to an officer outside your team.",
        )

    fields_to_update = payload.model_dump(exclude_unset=True)
    if not fields_to_update:
        return _row_to_response(existing_row)

    if "assigned_to" in fields_to_update:
        # Reassignment has to stay inside the line too, or rule (a) is
        # one PATCH away from being bypassed.
        if not is_admin(current_user) and not await can_supervise_officer(
            session, current_user, fields_to_update["assigned_to"]
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only reassign tasks to officers in your own team.",
            )
        assignee_check = await session.execute(
            text("SELECT id FROM users WHERE id = :id").bindparams(id=fields_to_update["assigned_to"])
        )
        if not assignee_check.first():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assigned officer not found.")

    set_clauses = ", ".join(f"{field} = :{field}" for field in fields_to_update)
    fields_to_update["id"] = task_id
    fields_to_update["updated_at"] = datetime.now(timezone.utc)
    await session.execute(
        text(f"UPDATE tasks SET {set_clauses}, updated_at = :updated_at WHERE id = :id").bindparams(**fields_to_update)
    )
    await session.commit()

    if "assigned_to" in payload.model_dump(exclude_unset=True):
        await notification_repo.add(
            Notification(
                user_id=fields_to_update["assigned_to"],
                title="Task reassigned to you",
                message=f'A task, "{existing_row.title}", has been reassigned to you.',
                type="task_assigned",
            )
        )

    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    return _row_to_response(result.first())


@router.patch("/{task_id}/status", response_model=TaskResponse)
async def update_task_status(
    task_id: uuid.UUID,
    payload: TaskStatusUpdateRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],

) -> TaskResponse:
    if payload.status not in _ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {_ALLOWED_STATUSES}.")

    # 'done' is only reachable via PATCH /tasks/{id}/review (admin/manager
    # approval) - a task doesn't count as done, and doesn't feed momentum,
    # until someone has reviewed the submitted proof. This keeps exactly
    # one code path responsible for setting status='done', rather than
    # this endpoint and /review both being able to, with different rules.
    if payload.status == "done":
        raise HTTPException(
            status_code=400,
            detail="Tasks can no longer be marked done directly. Submit for review "
                   "(status='pending_review'), then an admin/manager approves via "
                   "PATCH /tasks/{task_id}/review.",
        )

    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()
    if not existing_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    owns_it = existing_row.assigned_to == current_user.user_id
    # Rule (a): a ROLE is not a scope. `role in (admin, manager)` let any
    # manager move any task in the company, including other teams'.
    # can_supervise_officer's contract: "never on themselves - the
    # self-check lives at the call sites". Without the self-exclusion an
    # officer counted as their own supervisor, walked past the rule (b)
    # refusal, and was told a reason was required - which implies they
    # could cancel if they supplied one. They cannot.
    may_supervise = is_admin(current_user) or (
        existing_row.assigned_to != current_user.user_id
        and await can_supervise_officer(session, current_user, existing_row.assigned_to)
    )
    if not owns_it and not may_supervise:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This task belongs to an officer outside your team.",
        )

    if payload.status not in _OFFICER_SETTABLE_STATUSES and not may_supervise:
        # Rule (b): the officer owns the task but may not cancel it.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only your manager or an admin can cancel a task.",
        )

    # --- A closed task is closed (v4 item 3) ---
    #
    # 'cancelled' and 'done' are terminal. An officer must not be able to
    # quietly drag either back into play - a cancelled task reappearing as
    # 'in_progress', or an approved one being reopened and resubmitted,
    # changes what the record says happened. Reopening is a supervisory
    # act, and it leaves the cancellation fields cleared so a task is
    # never both open and carrying "cancelled because...".
    if existing_row.status in _TERMINAL_STATUSES:
        if not may_supervise:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"This task is {existing_row.status}. Only your manager or an "
                    "admin can reopen it."
                ),
            )
        if payload.status in _TERMINAL_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"This task is already {existing_row.status}. Reopen it first "
                    "if the work needs to restart."
                ),
            )

    reopening = (
        existing_row.status in _TERMINAL_STATUSES
        and payload.status not in _TERMINAL_STATUSES
    )

    if payload.status == "cancelled":
        reason = (payload.cancellation_reason or "").strip()
        if not reason:
            raise HTTPException(
                status_code=400,
                detail="A cancellation reason is required so the record says why the work stopped.",
            )

    # Photo proof required to submit a farmer/dealer task for review - a
    # general task has nothing to photograph, so it's not required there.
    # GPS proof stays optional either way (stored if sent, via the
    # existing COALESCE pattern below), matching the original request:
    # location corroborates the photo, it isn't required on its own.
    if payload.status == "pending_review" and existing_row.related_type in _PROOF_REQUIRED_RELATED_TYPES:
        if not payload.proof_photo_url:
            raise HTTPException(
                status_code=400,
                detail=f"A proof photo is required to submit a {existing_row.related_type} task for review.",
            )

    await session.execute(
        text("""
            UPDATE tasks
            SET status = :status, updated_at = :updated_at,
                proof_photo_url = COALESCE(:photo, proof_photo_url),
                proof_gps_lat = COALESCE(:lat, proof_gps_lat),
                proof_gps_lng = COALESCE(:lng, proof_gps_lng),
                cancelled_by = CASE WHEN :status = 'cancelled' THEN CAST(:actor AS uuid)
                                    WHEN :reopening THEN NULL
                                    ELSE cancelled_by END,
                cancellation_reason = CASE WHEN :status = 'cancelled' THEN :cancel_reason
                                           WHEN :reopening THEN NULL
                                           ELSE cancellation_reason END
            WHERE id = :id
        """).bindparams(
            status=payload.status,
            updated_at=datetime.now(timezone.utc),
            photo=payload.proof_photo_url,
            lat=payload.proof_gps_lat,
            lng=payload.proof_gps_lng,
            actor=current_user.user_id,
            reopening=reopening,
            cancel_reason=(payload.cancellation_reason or "").strip() or None,
            id=task_id,
        )
    )
    await session.commit()

    if payload.status == "pending_review" and existing_row.assigned_by:
        await notification_repo.add(
            Notification(
                user_id=existing_row.assigned_by,
                title="Task submitted for review",
                message=f'{existing_row.assigned_to_name} submitted "{existing_row.title}" for your review.',
                type="task_submitted_for_review",
            )
        )

    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    return _row_to_response(result.first())


@router.patch("/{task_id}/review", response_model=TaskResponse)
async def review_task(
    task_id: uuid.UUID,
    payload: TaskReviewRequest,
    current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> TaskResponse:
    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()
    if not existing_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    # Rule (a): approving another team's work is still acting on it.
    #
    # And nobody signs off their own work (v4 item 3). A manager with a
    # task assigned to themselves would otherwise submit it for review
    # and approve it in the next request - can_supervise_officer returns
    # True for self, so the self-check has to be here, as its docstring
    # says. An admin is the stated exception.
    if not is_admin(current_user):
        if existing_row.assigned_to == current_user.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You cannot approve your own task. An admin must review it.",
            )
        if not await can_supervise_officer(session, current_user, existing_row.assigned_to):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This task belongs to an officer outside your team.",
            )

    if existing_row.status != "pending_review":
        raise HTTPException(
            status_code=400,
            detail=f"Task is not awaiting review (current status: '{existing_row.status}').",
        )

    now = datetime.now(timezone.utc)

    if payload.approve:
        await session.execute(
            text("""
                UPDATE tasks
                SET status = 'done', completed_at = :now,
                    reviewed_by = :reviewer, reviewed_at = :now,
                    rejection_reason = NULL, updated_at = :now
                WHERE id = :id
            """).bindparams(now=now, reviewer=current_user.user_id, id=task_id)
        )
        # Same call, same place in the transaction as the old
        # update_task_status path used to make it - just moved here,
        # since this is now the only path that can set status='done'.
        await check_momentum_milestones(session, existing_row.assigned_to, existing_row.related_type)
        await session.commit()

        await notification_repo.add(
            Notification(
                user_id=existing_row.assigned_to,
                title="Task approved",
                message=f'Your task "{existing_row.title}" was reviewed and marked done.',
                type="task_completed",
            )
        )
    else:
        await session.execute(
            text("""
                UPDATE tasks
                SET status = 'in_progress', completed_at = NULL,
                    reviewed_by = :reviewer, reviewed_at = :now,
                    rejection_reason = :reason, updated_at = :now
                WHERE id = :id
            """).bindparams(now=now, reviewer=current_user.user_id, reason=payload.rejection_reason, id=task_id)
        )
        await session.commit()

        await notification_repo.add(
            Notification(
                user_id=existing_row.assigned_to,
                title="Task sent back for rework",
                message=(
                    f'"{existing_row.title}" was not approved.'
                    + (f' Reason: {payload.rejection_reason}' if payload.rejection_reason else '')
                ),
                type="task_rejected",
            )
        )

    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    return _row_to_response(result.first())
