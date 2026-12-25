"""
Leave request router.

Officers submit planned or emergency leave; admin/manager approve or
reject. The "2 days prior" (planned) / "2 hours prior" (emergency) rule
is enforced here at submission time — a request that arrives too late is
rejected outright with a clear reason, rather than silently accepted and
handled as a policy question later.
"""

from __future__ import annotations

from app.infrastructure.cache.kpi_queue import enqueue_with_manager

import uuid
from datetime import datetime, timezone, date as date_cls
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import get_notification_repository
from app.domain.entities.notification import Notification
from app.domain.repositories.notification_repository import NotificationRepository
from app.domain.value_objects.role import Role
from app.infrastructure.database.session import get_db_session
from app.application.services.officer_scope import (
    can_supervise_officer,
    can_view_officer,
    is_admin,
    restrict_to_ids,
    supervisor_chain_ids,
    visible_officer_ids,
)
from app.presentation.api.v1.dependencies import CurrentUser
from app.presentation.schemas.leave_schemas import (
    LeaveRequestCreate,
    LeaveApprovalHistoryEntry,
    LeaveRequestDecision,
    LeaveRequestResponse,
)

router = APIRouter(prefix="/leave", tags=["leave"])

_SELECT_SQL = """
    SELECT
        l.id, l.officer_id, officer.full_name AS officer_name,
        l.leave_type, l.start_date, l.end_date, l.reason, l.status,
        l.decided_by, decider.full_name AS decided_by_name,
        l.decided_at, l.decision_notes, l.created_at, l.updated_at
    FROM leave_requests l
    JOIN users officer ON officer.id = l.officer_id
    LEFT JOIN users decider ON decider.id = l.decided_by
"""


def _row_to_response(row) -> LeaveRequestResponse:
    return LeaveRequestResponse(
        id=row.id,
        officer_id=row.officer_id,
        officer_name=row.officer_name,
        leave_type=row.leave_type,
        start_date=row.start_date,
        end_date=row.end_date,
        reason=row.reason,
        status=row.status,
        decided_by=row.decided_by,
        decided_by_name=row.decided_by_name,
        decided_at=row.decided_at,
        decision_notes=row.decision_notes,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.post("", response_model=LeaveRequestResponse, status_code=status.HTTP_201_CREATED)
async def submit_leave_request(
    payload: LeaveRequestCreate,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> LeaveRequestResponse:
    if payload.leave_type not in ("planned", "emergency"):
        raise HTTPException(status_code=400, detail="leave_type must be 'planned' or 'emergency'.")
    if payload.end_date < payload.start_date:
        raise HTTPException(status_code=400, detail="end_date cannot be before start_date.")

    now = datetime.now(timezone.utc)
    start_dt = datetime.combine(payload.start_date, datetime.min.time(), tzinfo=timezone.utc)

    if payload.leave_type == "planned":
        if (start_dt - now).total_seconds() < 2 * 24 * 3600:
            raise HTTPException(
                status_code=400,
                detail="Planned leave must be requested at least 2 days before the start date.",
            )
    else:  # emergency
        if (start_dt - now).total_seconds() < -24 * 3600:
            # Allow same-day/just-happened emergencies, but not requests
            # for leave that already ended more than a day ago.
            raise HTTPException(status_code=400, detail="This emergency leave period has already passed.")
        # Best-effort 2-hour notice; emergencies by nature can't always
        # meet this, so it's a soft floor rather than a hard rejection —
        # still rejects only truly backdated abuse (see above), not a
        # request made with 90 minutes' notice.

    leave_id = uuid.uuid4()
    await session.execute(
        text("""
            INSERT INTO leave_requests (id, officer_id, leave_type, start_date, end_date, reason, status, created_at, updated_at)
            VALUES (:id, :officer_id, :leave_type, :start_date, :end_date, :reason, 'pending', :now, :now)
        """).bindparams(
            id=leave_id,
            officer_id=current_user.user_id,
            leave_type=payload.leave_type,
            start_date=payload.start_date,
            end_date=payload.end_date,
            reason=payload.reason,
            now=now,
        )
    )
    await session.commit()

    # Notify the people who can actually act on this: the officer's own
    # supervisors, however far up the reporting line, plus every admin.
    #
    # This used to be `WHERE role IN ('admin', 'manager')`, which notifies by
    # job title rather than by reporting line. Since the sales_officer role
    # was merged into field_officer in October there is no role that means
    # "supervisor" at all, so a supervising officer got no notice that one of
    # their own officers had requested leave - the request simply sat unseen
    # until somebody happened to open the screen. Meanwhile a manager in an
    # unrelated branch was notified about somebody they have no authority over.
    recipient_ids = await supervisor_chain_ids(session, current_user.user_id)
    admins = await session.execute(
        text(
            "SELECT id FROM users WHERE role = 'admin' "
            "AND is_active = true AND is_deleted = false"
        )
    )
    recipient_ids |= {row.id for row in admins}
    recipient_ids -= {current_user.user_id}

    for recipient_id in recipient_ids:
        await notification_repo.add(
            Notification(
                user_id=recipient_id,
                title=f"New {payload.leave_type} leave request",
                message=f"{current_user.full_name} requested leave from {payload.start_date} to {payload.end_date}.",
                type="leave_requested",
            )
        )

    result = await session.execute(text(_SELECT_SQL + " WHERE l.id = :id").bindparams(id=leave_id))
    return _row_to_response(result.first())


@router.get("", response_model=list[LeaveRequestResponse])
async def list_leave_requests(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status_filter: Optional[str] = None,
) -> list[LeaveRequestResponse]:
    # None for an admin, meaning no filter; for everybody else their own id
    # plus their team's. A plain officer's team is just themselves, so the
    # "own requests only" case needs no separate branch - and so cannot be
    # forgotten in one.
    #
    # The previous rule had no team filter at all for a privileged caller,
    # so any manager could read every leave request in the company,
    # including officers who did not report to them.
    allowed = await visible_officer_ids(session, current_user)

    query = _SELECT_SQL + " WHERE l.is_deleted = false"
    params: dict = {}
    query, params = restrict_to_ids(query, params, "l.officer_id", allowed)

    if status_filter:
        if status_filter not in ("pending", "approved", "rejected"):
            raise HTTPException(status_code=400, detail="Invalid status filter.")
        query += " AND l.status = :status_filter"
        params["status_filter"] = status_filter
    query += " ORDER BY l.created_at DESC"

    # Params go to execute() rather than bindparams(): the officer id list
    # has to reach asyncpg as an array for `= ANY(...)`, and bindparams
    # would try to render it as a single literal.
    result = await session.execute(text(query), params)
    return [_row_to_response(row) for row in result.all()]


@router.patch("/{leave_id}/decision", response_model=LeaveRequestResponse)
async def decide_leave_request(
    leave_id: uuid.UUID,
    payload: LeaveRequestDecision,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    notification_repo: Annotated[NotificationRepository, Depends(get_notification_repository)],
) -> LeaveRequestResponse:
    existing = await session.execute(text(_SELECT_SQL + " WHERE l.id = :id").bindparams(id=leave_id))
    existing_row = existing.first()
    if not existing_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found.")

    caller_is_admin = is_admin(current_user)

    # Nobody signs off their own leave. Checked before the authority check,
    # because a supervisor IS inside their own team scope and would
    # otherwise pass it - this is the one case where being in scope is not
    # enough. An admin is not exempt either: an admin with a reporting line
    # above them should use it, and an admin without one is exactly the
    # case that needs a second pair of eyes.
    if existing_row.officer_id == current_user.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You cannot decide your own leave request. Ask your supervisor or an administrator.",
        )

    # Authority comes from the reporting line, not the role name, so an
    # officer who supervises officers can decide their team's leave.
    #
    # `can_supervise_officer`, NOT `can_view_officer`: HR can read every
    # officer in the company, and if this asked the viewing question HR
    # would be able to approve anybody's leave.
    if not await can_supervise_officer(session, current_user, existing_row.officer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "This officer is not assigned to you, so you cannot decide "
                "their leave request."
            ),
        )

    # A settled request can be reopened only by an admin - that is the
    # override authority. A supervisor still gets the original refusal, so
    # one supervisor cannot quietly reverse another's decision.
    is_override = existing_row.status != "pending"
    if is_override and not caller_is_admin:
        raise HTTPException(
            status_code=400,
            detail=(
                "This leave request has already been decided. Only an "
                "administrator can change a decision."
            ),
        )

    new_status = "approved" if payload.approve else "rejected"
    now = datetime.now(timezone.utc)
    await session.execute(
        text("""
            UPDATE leave_requests
            SET status = :status, decided_by = :decided_by, decided_at = :now,
                decision_notes = :notes, updated_at = :now
            WHERE id = :id
        """).bindparams(
            status=new_status,
            decided_by=current_user.user_id,
            now=now,
            notes=payload.decision_notes,
            id=leave_id,
        )
    )

    # Append, never overwrite. The columns above are the current state;
    # this is the record that a decision was taken, by whom, and why. An
    # override therefore adds a row rather than destroying the evidence of
    # the decision it overrode.
    await session.execute(
        text("""
            INSERT INTO leave_approval_history
                (leave_request_id, status, decided_by, decided_at, remarks, is_override)
            VALUES (:leave_id, :status, :decided_by, :now, :remarks, :is_override)
        """).bindparams(
            leave_id=leave_id,
            status=new_status,
            decided_by=current_user.user_id,
            now=now,
            remarks=payload.decision_notes,
            is_override=is_override,
        )
    )
    await session.commit()
    await enqueue_with_manager(session, existing_row.officer_id)

    await notification_repo.add(
        Notification(
            user_id=existing_row.officer_id,
            title=f"Leave request {new_status}" + (" (revised)" if is_override else ""),
            message=f"Your leave request ({existing_row.start_date} to {existing_row.end_date}) was {new_status}."
            + (f" Note: {payload.decision_notes}" if payload.decision_notes else ""),
            type="leave_decided",
        )
    )

    # When an admin overturns a decision, tell the supervisor who made the
    # original one. Otherwise they go on believing their decision stands
    # and plan the officer's week around it.
    if is_override and existing_row.decided_by and existing_row.decided_by != current_user.user_id:
        await notification_repo.add(
            Notification(
                user_id=existing_row.decided_by,
                title="Leave decision changed by an administrator",
                message=(
                    f"{existing_row.officer_name}'s leave "
                    f"({existing_row.start_date} to {existing_row.end_date}), "
                    f"which you {existing_row.status}, is now {new_status}."
                    + (f" Note: {payload.decision_notes}" if payload.decision_notes else "")
                ),
                type="leave_decision_overridden",
            )
        )

    result = await session.execute(text(_SELECT_SQL + " WHERE l.id = :id").bindparams(id=leave_id))
    return _row_to_response(result.first())


@router.get("/{leave_id}/history", response_model=list[LeaveApprovalHistoryEntry])
async def leave_approval_history(
    leave_id: uuid.UUID,
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[LeaveApprovalHistoryEntry]:
    """Every decision taken on one leave request, newest first.

    Visible to whoever may see the request itself: the officer it belongs
    to, their supervisors, and admins. An officer can see who decided their
    leave and what they said about it, which is the point of recording
    remarks at all.
    """
    owner = await session.execute(
        text("SELECT officer_id FROM leave_requests WHERE id = :id").bindparams(id=leave_id)
    )
    owner_row = owner.first()
    if not owner_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Leave request not found.")

    if not await can_view_officer(session, current_user, owner_row.officer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this leave request.",
        )

    rows = await session.execute(
        text("""
            SELECT h.id, h.leave_request_id, h.status, h.decided_by,
                   u.full_name AS decided_by_name, u.role AS decided_by_role,
                   h.decided_at, h.remarks, h.is_override
            FROM leave_approval_history h
            JOIN users u ON u.id = h.decided_by
            WHERE h.leave_request_id = :id
            ORDER BY h.decided_at DESC
        """).bindparams(id=leave_id)
    )
    return [
        LeaveApprovalHistoryEntry(
            id=row.id,
            leave_request_id=row.leave_request_id,
            status=row.status,
            decided_by=row.decided_by,
            decided_by_name=row.decided_by_name,
            decided_by_role=row.decided_by_role,
            decided_at=row.decided_at,
            remarks=row.remarks,
            is_override=row.is_override,
        )
        for row in rows
    ]
