"""Diary notes: the paper diary, in the system.

The problem this solves, in the MD's words: meeting points go into a
diary and are missed until the diary is opened again.

A note with a date becomes a task straight away. A note without one
stays a note until a date is added and it is converted. Either way it is
private - only the owner sees their notes, and the task a note becomes
is created private too.

Admins and managers only. An officer, HR, a dealer or a farmer gets 403.
Not because officers do not keep notes, but because this is one person's
private workspace and widening it later is easier than narrowing it.

Idempotency: both create and convert take a client_request_id, because
the thing people do with a diary on a phone with one bar of signal is
tap twice. A repeat returns what the first call produced. Convert takes
a row lock as well, so two taps that arrive at the same instant cannot
both pass the "has this been converted?" check.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services import task_rules
from app.application.services.task_access import assert_may_assign_to, validate_watcher
from app.infrastructure.repositories import task_detail_repository as task_repo
from app.domain.entities.notification import Notification
from app.domain.repositories.notification_repository import NotificationRepository
from app.core.container import get_notification_repository
from app.presentation.api.v1.dependencies import CurrentUser, get_db_session
from app.presentation.schemas.task_schemas import (
    DiaryNoteConvertRequest,
    DiaryNoteCreateRequest,
    DiaryNoteUpdateRequest,
)

router = APIRouter(prefix="/diary-notes", tags=["diary-notes"])

#: Who keeps a diary here.
_DIARY_ROLES = ("admin", "manager")


def _require_diary_role(current_user) -> None:
    if str(current_user.role) not in _DIARY_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Diary notes are available to admins and managers.",
        )


def _own_note_or_404(row, current_user):
    """A note belonging to someone else does not exist, as far as you know.

    404 rather than 403, for the same reason private tasks answer 404:
    a 403 would confirm the note exists.
    """
    if row is None or row.owner_id != current_user.user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found.")
    return row


async def _create_task_from_note(
    session: AsyncSession,
    *,
    current_user,
    owner_id: uuid.UUID,
    note_text: str,
    due_date,
    due_time,
    priority: Optional[str],
    task_type: Optional[str],
    assigned_to: Optional[uuid.UUID],
    watchers: Optional[list[uuid.UUID]],
) -> uuid.UUID:
    """The private task a dated note becomes.

    Always private: a diary entry turned into a task is still the
    owner's. If they want someone else to see it they add a watcher, or
    assign it - the assignee can always see their own work.
    """
    resolved_type = task_type or "diary"
    if resolved_type not in task_rules.TASK_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid task_type. One of {task_rules.TASK_TYPES}.")
    resolved_priority = priority or task_rules.default_priority(resolved_type)
    if resolved_priority not in task_rules.PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Invalid priority. One of {task_rules.PRIORITIES}.")

    target = assigned_to or owner_id
    # The SAME rule as POST /tasks. This path had no check at all, so a
    # manager could put work on another team's officer, or on the MD,
    # by going through the diary instead of the task endpoint.
    await assert_may_assign_to(session, current_user, target)

    # The note's text is the whole point, so it becomes the title,
    # trimmed to something a list can show, with the full text kept in
    # the description.
    title = note_text.strip().splitlines()[0][:200] or "Diary note"

    task_id = uuid.uuid4()
    await task_repo.insert_task(
        session,
        task_id=task_id,
        title=title,
        description=note_text,
        assigned_to=target,
        assigned_by=owner_id,
        due_date=due_date,
        due_time=due_time,
        task_type=resolved_type,
        priority=resolved_priority,
        requires_review=task_rules.resolve_requires_review(resolved_type, None),
        is_private=True,
        dealer_id=None,
        supplier_name=None,
        client_request_id=None,
    )
    for watcher_id in (watchers or []):
        problem = await validate_watcher(session, watcher_id)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        await task_repo.add_watcher(session, task_id, watcher_id, owner_id)

    await task_repo.record_event(
        session, task_id, "created", owner_id, new_value="from diary note"
    )
    return task_id, target


async def _notify_assignee(notification_repo, *, assigned_to, actor_id, title, due_date) -> None:
    """The same "New task assigned" notification POST /tasks sends.

    A task created from a diary note for somebody else used to reach
    them with no notification at all - it simply appeared. And nobody
    is told about work they gave themselves, which is the common case
    here: the MD's diary is mostly her own.
    """
    if assigned_to == actor_id:
        return
    await notification_repo.add(
        Notification(
            user_id=assigned_to,
            title="New task assigned",
            message=f'You have a new task: "{title}" — due {due_date.isoformat()}.',
            type="task_assigned",
        )
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_diary_note(
    payload: DiaryNoteCreateRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> dict:
    _require_diary_role(current_user)

    body = (payload.text or "").strip()
    if not body:
        raise HTTPException(status_code=400, detail="A note cannot be empty.")

    # A repeat of the same request returns the first result rather than
    # a second note - and, if it became a task, the same task.
    if payload.client_request_id:
        existing = await task_repo.find_note_by_client_request(
            session, current_user.user_id, payload.client_request_id
        )
        if existing is not None:
            return {
                "id": str(existing["id"]),
                "status": existing["status"],
                "task_id": str(existing["task_id"]) if existing["task_id"] else None,
                "idempotent_replay": True,
            }

    task_id = None
    assigned_user = None
    try:
        note_id = await task_repo.create_diary_note(
            session, current_user.user_id, body, payload.client_request_id
        )

        if payload.due_date is not None:
            task_id, assigned_user = await _create_task_from_note(
                session,
                current_user=current_user,
                owner_id=current_user.user_id,
                note_text=body,
                due_date=payload.due_date,
                due_time=payload.due_time,
                priority=payload.priority,
                task_type=payload.task_type,
                assigned_to=payload.assigned_to,
                watchers=payload.watchers,
            )
            await task_repo.set_note_status(session, note_id, "converted", task_id)

        await session.commit()
    except IntegrityError as exc:
        # Concurrent taps: the unique index keeps it to one note, and
        # the losers return the winner's row instead of a 409. The try
        # starts at the INSERT, not at the commit - asyncpg executes
        # immediately, so that is where the violation surfaces for a
        # caller arriving after the winner committed.
        await session.rollback()
        if payload.client_request_id and "client_request" in str(getattr(exc, "orig", exc)).lower():
            winner = await task_repo.find_note_by_client_request(
                session, current_user.user_id, payload.client_request_id
            )
            if winner is not None:
                return {
                    "id": str(winner["id"]),
                    "status": winner["status"],
                    "task_id": str(winner["task_id"]) if winner["task_id"] else None,
                    "idempotent_replay": True,
                }
        raise

    if task_id is not None:
        await _notify_assignee(
            notification_repo, assigned_to=assigned_user,
            actor_id=current_user.user_id,
            title=body.strip().splitlines()[0][:200] or "Diary note",
            due_date=payload.due_date,
        )
    return {
        "id": str(note_id),
        "status": "converted" if task_id else "open",
        "task_id": str(task_id) if task_id else None,
        "idempotent_replay": False,
    }


@router.get("")
async def list_diary_notes(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status_filter: Optional[str] = None,
) -> list[dict]:
    """Only ever the caller's own notes. There is no parameter that
    widens this, deliberately - not for an admin, not for HR."""
    _require_diary_role(current_user)
    if status_filter is not None and status_filter not in ("open", "converted", "dismissed"):
        raise HTTPException(status_code=400, detail="status must be open, converted or dismissed.")
    return await task_repo.list_notes(session, current_user.user_id, status_filter)


@router.patch("/{note_id}")
async def update_diary_note(
    note_id: uuid.UUID,
    payload: DiaryNoteUpdateRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    _require_diary_role(current_user)
    row = _own_note_or_404(await task_repo.get_note(session, note_id), current_user)

    if payload.text is not None:
        body = payload.text.strip()
        if not body:
            raise HTTPException(status_code=400, detail="A note cannot be empty.")
        await task_repo.update_note_text(session, note_id, body)
        await session.commit()

    updated = await task_repo.get_note(session, note_id)
    return {"id": str(updated.id), "text": updated.text, "status": updated.status,
            "task_id": str(updated.task_id) if updated.task_id else None}


@router.post("/{note_id}/convert")
async def convert_diary_note(
    note_id: uuid.UUID,
    payload: DiaryNoteConvertRequest,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> dict:
    """Turn an open note into a private task, exactly once.

    The row is locked before the check. Two taps arriving together would
    otherwise both read status='open' and both create a task; the second
    now waits, sees 'converted', and returns the first task's id.
    """
    _require_diary_role(current_user)

    row = _own_note_or_404(
        await task_repo.get_note(session, note_id, for_update=True), current_user
    )

    if row.status == "converted" and row.task_id is not None:
        await session.commit()
        return {"id": str(note_id), "status": "converted", "task_id": str(row.task_id),
                "idempotent_replay": True}
    if row.status == "dismissed":
        raise HTTPException(status_code=400, detail="This note was dismissed.")

    task_id, assigned_user = await _create_task_from_note(
        session,
        current_user=current_user,
        owner_id=current_user.user_id,
        note_text=row.text,
        due_date=payload.due_date,
        due_time=payload.due_time,
        priority=payload.priority,
        task_type=None,
        assigned_to=payload.assigned_to,
        watchers=payload.watchers,
    )
    await task_repo.set_note_status(session, note_id, "converted", task_id)
    await session.commit()
    await _notify_assignee(
        notification_repo, assigned_to=assigned_user, actor_id=current_user.user_id,
        title=row.text.strip().splitlines()[0][:200] or "Diary note",
        due_date=payload.due_date,
    )
    return {"id": str(note_id), "status": "converted", "task_id": str(task_id),
            "idempotent_replay": False}


@router.post("/{note_id}/dismiss")
async def dismiss_diary_note(
    note_id: uuid.UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    _require_diary_role(current_user)
    row = _own_note_or_404(await task_repo.get_note(session, note_id), current_user)
    if row.status == "converted":
        raise HTTPException(
            status_code=400,
            detail="This note is already a task. Cancel the task instead.",
        )
    await task_repo.set_note_status(session, note_id, "dismissed")
    await session.commit()
    return {"id": str(note_id), "status": "dismissed"}
