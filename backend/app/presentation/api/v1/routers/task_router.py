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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.config.company_time import company_today
from app.infrastructure.momentum.detection import check_momentum_milestones
from app.domain.repositories.notification_repository import NotificationRepository
from app.domain.entities.notification import Notification
from app.core.container import get_notification_repository
from app.domain.value_objects.role import Role
from app.infrastructure.database.session import get_db_session
from app.application.services import task_rules
from app.application.services.task_access import (
    TASK_FORBIDDEN,
    assert_may_assign_to,
    review_needed,
    TASK_NOT_FOUND,
    load_task_access,
    validate_watcher,
    visible_tasks_filter,
)
from app.infrastructure.repositories import task_detail_repository as task_repo
from app.application.services.officer_scope import (
    can_supervise_officer,
    is_admin,
    can_view_officer,
    restrict_to_ids,
    visible_officer_ids,
)
from app.presentation.api.v1.dependencies import CurrentUser, TeamAccess, require_role
from app.presentation.schemas.task_schemas import (
    TaskDetailResponse,
    TaskNoteRequest,
    TaskWatcherRequest,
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
        t.due_date, t.due_time, t.status, t.related_type, t.related_id,
        t.task_type, t.priority, t.requires_review, t.is_private,
        t.dealer_id, t.supplier_name,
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
    # due_time makes a task late before midnight. Without one the rule
    # is unchanged: overdue only once the day has ended.
    is_overdue = row.status not in ("done", "cancelled", "pending_review") and task_rules.is_overdue(
        row.due_date, getattr(row, "due_time", None)
    )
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
        task_type=getattr(row, "task_type", "general"),
        priority=getattr(row, "priority", "normal"),
        due_time=getattr(row, "due_time", None),
        requires_review=getattr(row, "requires_review", True),
        is_private=getattr(row, "is_private", False),
        dealer_id=getattr(row, "dealer_id", None),
        supplier_name=getattr(row, "supplier_name", None),
    )


def _is_client_request_conflict(exc) -> bool:
    """True when the failure is the idempotency index, not some other one.

    Checked by name so a genuine conflict elsewhere - a duplicate email,
    say - still surfaces as an error instead of being swallowed and
    answered with somebody else's row.
    """
    return "client_request" in str(getattr(exc, "orig", exc)).lower()


def _apply_task_filters(query, params, task_type, priority, due_from, due_to,
                        overdue, status_filter):
    """The phase 1 filters, shared by the default list and ?watching=true
    so the two cannot answer differently."""
    if task_type is not None:
        if task_type not in task_rules.TASK_TYPES:
            raise HTTPException(status_code=400, detail=f"Invalid task_type. One of {task_rules.TASK_TYPES}.")
        query += " AND t.task_type = :task_type"
        params["task_type"] = task_type
    if priority is not None:
        if priority not in task_rules.PRIORITIES:
            raise HTTPException(status_code=400, detail=f"Invalid priority. One of {task_rules.PRIORITIES}.")
        query += " AND t.priority = :priority"
        params["priority"] = priority
    if due_from is not None:
        query += " AND t.due_date >= :due_from"
        params["due_from"] = due_from
    if due_to is not None:
        query += " AND t.due_date <= :due_to"
        params["due_to"] = due_to
    if status_filter is not None:
        if status_filter not in _ALLOWED_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status filter. Must be one of {_ALLOWED_STATUSES}.")
        query += " AND t.status = :status_filter"
        params["status_filter"] = status_filter
    if overdue:
        # Company-local now, passed in, so the database never has to
        # agree with the app about the timezone. A task already finished
        # or cancelled is not overdue however old its date.
        query += (" AND t.status NOT IN ('done','cancelled','pending_review') AND "
                  + task_rules.overdue_sql_condition())
        params.update(task_rules.overdue_params())
    return query, params


def _raise_if_denied(loaded) -> None:
    """Turn a task_access sentinel into the right HTTP answer.

    404 for a private task the caller may not see - a 403 would confirm
    it exists. 403 for the ordinary out-of-scope case, unchanged from
    before phase 1.
    """
    if loaded == TASK_NOT_FOUND:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    if loaded == TASK_FORBIDDEN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This task belongs to an officer outside your team.",
        )


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: TaskCreateRequest,
    current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> TaskResponse:
    # Idempotency: a retried create returns the first task rather than a
    # second one. Checked before anything is written.
    if payload.client_request_id:
        existing_id = await task_repo.find_task_by_client_request(
            session, current_user.user_id, payload.client_request_id
        )
        if existing_id is not None:
            found = await session.execute(
                text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=existing_id)
            )
            return _row_to_response(found.first())

    # One shared rule for who may be given work - the same function the
    # diary path uses, so neither doorway can drift from the other.
    await assert_may_assign_to(session, current_user, payload.assigned_to)
    assignee_check = await session.execute(
        text("SELECT id, full_name FROM users WHERE id = :id").bindparams(id=payload.assigned_to)
    )
    assignee_row = assignee_check.first()

    task_type = payload.task_type or "general"
    if task_type not in task_rules.TASK_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid task_type. One of {task_rules.TASK_TYPES}.")
    priority = payload.priority or task_rules.default_priority(task_type)
    if priority not in task_rules.PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority. One of {task_rules.PRIORITIES}.")
    if payload.requires_review is not None and not task_rules.review_override_allowed(task_type):
        raise HTTPException(
            status_code=400,
            detail="A diary task is never reviewed; requires_review cannot be set for it.",
        )
    # A diary entry is private unless the creator says otherwise. It is
    # a note to oneself; defaulting it to visible would publish the
    # contents of someone's diary.
    if payload.is_private is None:
        is_private = task_type == "diary"
    else:
        is_private = bool(payload.is_private)

    requires_review = review_needed(
        task_type, payload.requires_review,
        is_private=is_private,
        assignee_id=payload.assigned_to,
        creator_id=current_user.user_id,
    )

    # ITEM 10: an unknown dealer or product is a bad request, not a
    # database error. These are real foreign keys, so without the check
    # the client got a 409 from the constraint or a 500 from asyncpg.
    if payload.dealer_id is not None:
        exists = (await session.execute(
            text("SELECT 1 FROM dealers WHERE id = :d"), {"d": payload.dealer_id}
        )).first()
        if exists is None:
            raise HTTPException(status_code=400, detail="That dealer does not exist.")
    for item in (payload.items or []):
        if item.product_id is not None:
            exists = (await session.execute(
                text("SELECT 1 FROM products WHERE id = :p"), {"p": item.product_id}
            )).first()
            if exists is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"No product with id {item.product_id}.",
                )

    task_id = uuid.uuid4()
    try:
        await task_repo.insert_task(
            session,
            task_id=task_id,
            title=payload.title,
            description=payload.description,
            assigned_to=payload.assigned_to,
            assigned_by=current_user.user_id,
            due_date=payload.due_date,
            due_time=payload.due_time,
            task_type=task_type,
            priority=priority,
            requires_review=requires_review,
            is_private=is_private,
            dealer_id=payload.dealer_id,
            supplier_name=payload.supplier_name,
            client_request_id=payload.client_request_id,
        )
        # related_type/related_id are not part of insert_task's signature
        # because they predate phase 1; set them separately so the current
        # phone app's payload keeps working exactly as before.
        if payload.related_type or payload.related_id:
            await session.execute(
                text("UPDATE tasks SET related_type = :rt, related_id = :ri WHERE id = :id"),
                {"rt": payload.related_type, "ri": payload.related_id, "id": task_id},
            )

        if payload.items:
            await task_repo.add_items(session, task_id, payload.items)

        for watcher_id in (payload.watchers or []):
            problem = await validate_watcher(session, watcher_id)
            if problem:
                raise HTTPException(status_code=400, detail=problem)
            await task_repo.add_watcher(session, task_id, watcher_id, current_user.user_id)

        await task_repo.record_event(
            session, task_id, "created", current_user.user_id,
            new_value=f"{task_type}/{priority}, due {payload.due_date.isoformat()}",
        )
        await session.commit()
    except IntegrityError as exc:
        # Five taps at once. The pre-flight check above passes in all
        # five before any of them commits, so the unique index is what
        # actually keeps it to one row - correct, but the losers were
        # answering 409, and a retry is not an error.
        #
        # The try has to start at the INSERT, not at the commit: asyncpg
        # executes immediately, so the violation surfaces there for
        # whichever callers arrive after the winner has committed. With
        # the try around the commit alone, those still answered 409.
        await session.rollback()
        if payload.client_request_id and _is_client_request_conflict(exc):
            winner = await task_repo.find_task_by_client_request(
                session, current_user.user_id, payload.client_request_id
            )
            if winner is not None:
                found = await session.execute(
                    text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=winner)
                )
                return _row_to_response(found.first())
        raise

    # A private task's notifications go only to people who can see it -
    # which the assignee and watchers can, by definition.
    # Nobody needs telling about a task they just gave themselves.
    if payload.assigned_to != current_user.user_id:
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
    task_type: Optional[str] = None,
    priority: Optional[str] = None,
    due_from: Optional[date] = None,
    due_to: Optional[date] = None,
    overdue: Optional[bool] = None,
    watching: Optional[bool] = None,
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
    # ?watching=true is a SEPARATE list, deliberately.
    #
    # Watched tasks are NOT folded into the default list: the installed
    # phone app renders whatever /tasks returns as the officer's own
    # work, so adding other people's tasks to it would silently put
    # someone else's job on their screen. A caller that wants them has
    # to ask.
    if watching:
        query = _SELECT_TASK_SQL + (
            " WHERE t.is_deleted = false"
            " AND EXISTS (SELECT 1 FROM task_watchers w"
            "             WHERE w.task_id = t.id AND w.user_id = :me)"
        )
        params = {"me": current_user.user_id}
        # No privacy filter here on purpose: being a watcher IS the
        # permission, including for a private task.
        query, params = _apply_task_filters(
            query, params, task_type, priority, due_from, due_to, overdue, status_filter
        )
        query += " ORDER BY t.due_date ASC, t.created_at DESC"
        result = await session.execute(text(query), params)
        return [_row_to_response(row) for row in result.all()]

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

    # Privacy, applied here so no list, count or export has to remember:
    # a private task is absent for everyone but its creator, assignee and
    # watchers - other admins and HR included.
    privacy_sql, privacy_params = visible_tasks_filter(current_user)
    query += privacy_sql
    params.update(privacy_params)

    query, params = _apply_task_filters(
        query, params, task_type, priority, due_from, due_to, overdue, None
    )

    query += " ORDER BY t.due_date ASC, t.created_at DESC"

    # execute(text, params), NOT text(query).bindparams(**params): the
    # officer id list has to reach asyncpg as an array for `= ANY(...)`.
    # bindparams would send it as a scalar and the query would fail.
    result = await session.execute(text(query), params)
    return [_row_to_response(row) for row in result.all()]


@router.get("/{task_id}", response_model=TaskDetailResponse)
async def get_task(
    task_id: uuid.UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> TaskDetailResponse:
    """The task, plus its items, watchers and history.

    A private task someone may not see is a 404, not a 403 - a 403 would
    confirm the task exists and that something is being kept from them,
    which for a private diary entry is most of what is being kept.
    """
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)

    result = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    row = result.first()
    base = _row_to_response(row)
    return TaskDetailResponse(
        **base.model_dump(),
        items=await task_repo.list_items(session, task_id),
        watchers=await task_repo.list_watchers(session, task_id),
        history=await task_repo.list_events(session, task_id),
    )


@router.patch("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: uuid.UUID,
    payload: TaskUpdateRequest,
    current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> TaskResponse:
    # 404, not 403, for a private task this person may not see.
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)
    _row, access = loaded

    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()

    if not access.may_edit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This task belongs to an officer outside your team.",
        )

    fields_to_update = payload.model_dump(exclude_unset=True)
    if not fields_to_update:
        return _row_to_response(existing_row)

    # The deadline has its own rule: the creator or any admin, and the
    # assignee's manager unless an admin created the task. For a private
    # task, the creator alone.
    if ("due_date" in fields_to_update or "due_time" in fields_to_update) and not access.may_change_deadline:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the task's creator or an admin can change this deadline.",
        )

    # Privacy is the creator's to set. An admin turning someone's private
    # task public would defeat the whole feature.
    if "is_private" in fields_to_update and not access.may_toggle_privacy:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person who created this task can change whether it is private.",
        )

    if "priority" in fields_to_update and fields_to_update["priority"] not in task_rules.PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority. One of {task_rules.PRIORITIES}.")

    if "assigned_to" in fields_to_update:
        # Reassignment has to stay inside the line too, or rule (a) is
        # one PATCH away from being bypassed.
        # Same shared rule as create and the diary path.
        await assert_may_assign_to(session, current_user, fields_to_update["assigned_to"])

    # A private task assigned to its own creator can never be reviewed -
    # nobody else can see it. Recomputed here as well as on create,
    # because switching privacy on, or reassigning, can turn an ordinary
    # task into exactly that case and strand it unfinishable.
    if "is_private" in fields_to_update or "assigned_to" in fields_to_update:
        will_be_private = bool(fields_to_update.get("is_private", existing_row.is_private))
        will_be_assigned_to = fields_to_update.get("assigned_to", existing_row.assigned_to)
        if will_be_private and will_be_assigned_to == existing_row.assigned_by:
            fields_to_update["requires_review"] = False
        elif existing_row.requires_review is False and not will_be_private:
            # Leaving the private-to-self case: restore the type's own
            # default rather than silently keeping "no review".
            fields_to_update["requires_review"] = task_rules.resolve_requires_review(
                existing_row.task_type, None
            )

    set_clauses = ", ".join(f"{field} = :{field}" for field in fields_to_update)
    fields_to_update["id"] = task_id
    fields_to_update["updated_at"] = datetime.now(timezone.utc)
    await session.execute(
        text(f"UPDATE tasks SET {set_clauses}, updated_at = :updated_at WHERE id = :id").bindparams(**fields_to_update)
    )

    # Add-only history, with old and new, for the changes worth tracing.
    changed = payload.model_dump(exclude_unset=True)
    if "due_date" in changed or "due_time" in changed:
        await task_repo.record_event(
            session, task_id, "deadline", current_user.user_id,
            old_value=f"{existing_row.due_date} {existing_row.due_time or ''}".strip(),
            new_value=f"{changed.get('due_date', existing_row.due_date)} "
                      f"{changed.get('due_time', existing_row.due_time) or ''}".strip(),
        )
    if "assigned_to" in changed:
        await task_repo.record_event(
            session, task_id, "assignee", current_user.user_id,
            old_value=await task_repo.describe_user(session, existing_row.assigned_to),
            new_value=await task_repo.describe_user(session, changed["assigned_to"]),
        )
    if "priority" in changed:
        await task_repo.record_event(
            session, task_id, "priority", current_user.user_id,
            old_value=existing_row.priority, new_value=changed["priority"],
        )
    if "is_private" in changed:
        await task_repo.record_event(
            session, task_id, "privacy", current_user.user_id,
            old_value=str(existing_row.is_private), new_value=str(changed["is_private"]),
        )
    await session.commit()

    if ("assigned_to" in payload.model_dump(exclude_unset=True)
            and fields_to_update["assigned_to"] != current_user.user_id):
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
    # 404, not 403, for a private task this person may not see.
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)
    _row, access = loaded

    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()

    # Phase 1: a task that needs no review is finished when the assignee
    # says so - an order placed is placed, and routing it through a
    # review queue would leave real deadlines waiting on a manager.
    #
    # The installed phone app knows nothing about requires_review and
    # sends pending_review to mean "I have finished". For a no-review
    # task that is treated as done, so the old build keeps working
    # without an update.
    no_review = not existing_row.requires_review
    if no_review and payload.status == "pending_review":
        payload = payload.model_copy(update={"status": "done"})

    if payload.status == "done" and not no_review:
        raise HTTPException(
            status_code=400,
            detail="Tasks can no longer be marked done directly. Submit for review "
                   "(status='pending_review'), then an admin/manager approves via "
                   "PATCH /tasks/{task_id}/review.",
        )

    owns_it = existing_row.assigned_to == current_user.user_id
    # Rule (a): a ROLE is not a scope. `role in (admin, manager)` let any
    # manager move any task in the company, including other teams'.
    # can_supervise_officer's contract: "never on themselves - the
    # self-check lives at the call sites". Without the self-exclusion an
    # officer counted as their own supervisor, walked past the rule (b)
    # refusal, and was told a reason was required - which implies they
    # could cancel if they supplied one. They cannot.
    may_supervise = access.may_cancel
    # A watcher reads and comments. Nothing else.
    #
    # This condition said `and not access.is_watcher`, which let a
    # watcher PAST the refusal instead of into it - an officer from
    # another team, added as a watcher, could set in_progress,
    # pending_review and assigned, and complete an order_placement
    # task. The watcher clause is simply gone; being a watcher has no
    # bearing on who may move a task.
    if not owns_it and not may_supervise:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This task belongs to an officer outside your team.",
        )

    settable_by_assignee = set(_OFFICER_SETTABLE_STATUSES)
    if no_review:
        # The whole point of requires_review=false.
        settable_by_assignee.add("done")
    if payload.status not in settable_by_assignee and not may_supervise:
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
        if not reason and existing_row.task_type == "diary":
            # A diary entry is the creator's note to themselves. Making
            # them justify dropping their own reminder is friction for
            # nothing, but the column is still filled so the history
            # reads sensibly.
            reason = "No longer needed"
            payload = payload.model_copy(update={"cancellation_reason": reason})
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
                                           ELSE cancellation_reason END,
                -- A no-review task is complete when the assignee says so.
                -- reviewed_by stays NULL on purpose: nobody reviewed it,
                -- and recording a reviewer would be a lie in the record.
                completed_at = CASE WHEN :status = 'done' THEN now()
                                    WHEN :reopening THEN NULL
                                    ELSE completed_at END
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
    await task_repo.record_event(
        session, task_id, "status", current_user.user_id,
        old_value=existing_row.status, new_value=payload.status,
        note=("completed by assignee, no review needed"
              if (no_review and payload.status == "done") else None),
    )
    await session.commit()

    # Tell the creator their no-review task is finished - they asked for
    # it and nobody reviewed it, so this notification is the only signal
    # they get. Private tasks are safe here: the creator can see it by
    # definition.
    if (no_review and payload.status == "done" and existing_row.assigned_by
            and existing_row.assigned_by != current_user.user_id):
        await notification_repo.add(
            Notification(
                user_id=existing_row.assigned_by,
                title="Task completed",
                message=f'{existing_row.assigned_to_name} completed "{existing_row.title}".',
                type="task_completed",
            )
        )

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
    # Privacy first: reviewing is a way of reading, so a private task
    # this person may not see must be a 404 here too.
    _raise_if_denied(await load_task_access(session, current_user, task_id))

    existing = await session.execute(text(_SELECT_TASK_SQL + " WHERE t.id = :id").bindparams(id=task_id))
    existing_row = existing.first()
    if not existing_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    # A task that needs no review cannot be reviewed. Approving one
    # would invent an approver for work nobody checked.
    if not existing_row.requires_review:
        raise HTTPException(
            status_code=400,
            detail="This task does not need review; the assignee completes it directly.",
        )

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


# ---------------------------------------------------------------------
# Phase 1: notes and watchers
# ---------------------------------------------------------------------
#
# Every one of these answers 404 rather than 403 when the caller may not
# see a private task, and they all go through load_task_access so the
# rule lives in one place.


@router.post("/{task_id}/notes", status_code=status.HTTP_201_CREATED)
async def add_task_note(
    task_id: uuid.UUID,
    payload: TaskNoteRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Add a note to the task's history.

    Anyone who can see the task can add one - watchers included. That is
    the whole of a watcher's power: read, and comment.
    """
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)
    _row, access = loaded

    # HR reads the whole company and changes nothing - and a note is a
    # change: it goes into the task's permanent history. HR may comment
    # only where HR has been deliberately brought in as a watcher.
    if str(current_user.role) == Role.HR.value and not access.is_watcher:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="HR accounts are read-only unless added as a watcher of this task.",
        )

    note = (payload.note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="A note cannot be empty.")

    event_id = await task_repo.record_event(
        session, task_id, "note", current_user.user_id, note=note
    )
    await session.commit()
    return {"id": str(event_id), "note": note}


@router.post("/{task_id}/watchers", status_code=status.HTTP_201_CREATED)
async def add_task_watcher(
    task_id: uuid.UUID,
    payload: TaskWatcherRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)
    _row, access = loaded

    if not access.may_manage_watchers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the task's creator, an admin or the responsible manager can add watchers.",
        )

    problem = await validate_watcher(session, payload.user_id)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    added = await task_repo.add_watcher(session, task_id, payload.user_id, current_user.user_id)
    if added:
        await task_repo.record_event(
            session, task_id, "watcher_added", current_user.user_id,
            new_value=await task_repo.describe_user(session, payload.user_id),
        )
    await session.commit()
    return {"added": added, "watchers": await task_repo.list_watchers(session, task_id)}


@router.delete("/{task_id}/watchers/{user_id}", status_code=status.HTTP_200_OK)
async def remove_task_watcher(
    task_id: uuid.UUID,
    user_id: uuid.UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    loaded = await load_task_access(session, current_user, task_id)
    _raise_if_denied(loaded)
    _row, access = loaded

    # Anyone may take themselves off a task they are watching, whatever
    # their role - you do not need permission to stop being notified.
    removing_self = user_id == current_user.user_id
    if not removing_self and not access.may_manage_watchers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the task's creator, an admin or the responsible manager can remove watchers.",
        )

    removed = await task_repo.remove_watcher(session, task_id, user_id)
    if removed:
        await task_repo.record_event(
            session, task_id, "watcher_removed", current_user.user_id,
            old_value=await task_repo.describe_user(session, user_id),
        )
    await session.commit()
    return {"removed": removed, "watchers": await task_repo.list_watchers(session, task_id)}
