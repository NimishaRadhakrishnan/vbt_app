"""FastAPI router for user management."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.interfaces.password_hasher import PasswordHasher
from app.domain.entities.user import User
from app.domain.repositories.user_repository import UserRepository
from app.domain.value_objects.email import Email
from app.domain.value_objects.role import Role
from app.core.container import get_user_repository, get_password_hasher
from app.infrastructure.database.session import get_db_session
from app.infrastructure.audit.audit_log import write_audit_log
from app.presentation.api.v1.dependencies import CurrentUser, require_role
from app.application.services.officer_scope import (
    assert_no_reporting_cycle,
    can_view_officer,
    is_admin,
    direct_report_ids,
)
from app.presentation.schemas.user_management_schemas import (
    AssignedOfficerResponse,
    CreateUserRequest,
    EditUserRequest,
    ResetPasswordRequest,
    AssignUserDetailsRequest,
    BulkWorkModeRequest,
    UpdateUserStatusRequest,
    UserListResponse,
    UserResponse,
)

router = APIRouter(prefix="/users", tags=["user-management"])

_AdminAccess = Annotated[object, Depends(require_role(Role.ADMIN))]


import re
from zoneinfo import ZoneInfo
from datetime import datetime, timezone

def _to_response(user: User) -> UserResponse:
    failed_logins_today = 0
    if user.failed_logins > 0 and user.last_failed_login_at:
        ist = ZoneInfo("Asia/Kolkata")
        # Ensure last_failed_login_at is UTC before converting
        dt_utc = user.last_failed_login_at
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        if dt_utc.astimezone(ist).date() == datetime.now(timezone.utc).astimezone(ist).date():
            failed_logins_today = user.failed_logins
            
    return UserResponse(
        id=user.id,
        email=str(user.email),
        full_name=user.full_name,
        role=user.role.value,
        is_active=user.is_active,
        employee_id=user.employee_id,
        phone=user.phone,
        device_id=user.device_id,
        manager_id=user.manager_id,
        last_login_at=user.last_login_at,
        password_changed_at=user.password_changed_at,
        password_changed_by=user.password_changed_by,
        failed_logins=user.failed_logins,
        failed_logins_today=failed_logins_today,
        work_mode=user.work_mode,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


@router.post("/work-mode/bulk", response_model=dict)
async def bulk_set_work_mode(
    payload: BulkWorkModeRequest,
    current_user: CurrentUser,
    _admin_access: _AdminAccess,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Set the work mode (field / sales / both) of several officers at once.

    Only officers are changed: an admin or manager has no day closure, so
    their mode would mean nothing. Anyone in the list who is not an officer
    (or is deleted) is skipped and counted, never an error, so a mixed
    selection on the Team page just works.
    """
    result = await session.execute(
        text(
            "UPDATE users SET work_mode = :mode, updated_at = now() "
            "WHERE id = ANY(:ids) AND role = 'field_officer' AND is_deleted = false "
            "RETURNING id"
        ).bindparams(mode=payload.work_mode, ids=list(payload.user_ids))
    )
    changed = [str(r.id) for r in result.all()]
    await write_audit_log(
        session,
        user_id=current_user.user_id,
        event_type="admin_work_mode_bulk",
        description=f"Admin set work mode '{payload.work_mode}' for {len(changed)} officer(s)",
        context_data={"work_mode": payload.work_mode, "user_ids": changed},
    )
    await session.commit()
    return {"updated": len(changed), "skipped": len(payload.user_ids) - len(changed), "work_mode": payload.work_mode}


@router.get("", response_model=UserListResponse)
async def list_users(
    _current_user: CurrentUser,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    archived: bool = Query(default=False),
) -> UserListResponse:
    users = await user_repo.list_all(limit=limit, offset=offset, include_deleted=archived)
    # The repo should filter by is_deleted == archived
    return UserListResponse(
        items=[_to_response(user) for user in users],
        total=len(users),
    )


_ASSIGNED_OFFICERS_SQL = text(
    """
    SELECT u.id, u.full_name, u.employee_id, u.role, u.is_active,
           EXISTS (
               SELECT 1 FROM users sub
               WHERE sub.manager_id = u.id AND sub.is_deleted = false
           ) AS supervises_others,
           (
               SELECT count(*) FROM leave_requests l
               WHERE l.officer_id = u.id
                 AND l.status = 'pending'
                 AND l.is_deleted = false
           ) AS pending_leave_count
    FROM users u
    WHERE u.id = ANY(:ids) AND u.is_deleted = false
    ORDER BY u.full_name
    """
)


async def _assigned_officers(
    session: AsyncSession, supervisor_id: uuid.UUID
) -> list[AssignedOfficerResponse]:
    """The team rows for one supervisor.

    Shared by the supervisor's own view and the admin's view of anybody's
    team. Two copies of this query would be two chances for the pending
    leave count on one screen to stop matching the other.
    """
    report_ids = await direct_report_ids(session, supervisor_id)
    if not report_ids:
        return []
    rows = await session.execute(_ASSIGNED_OFFICERS_SQL, {"ids": report_ids})
    return [
        AssignedOfficerResponse(
            id=row.id,
            full_name=row.full_name,
            employee_id=row.employee_id,
            role=row.role,
            is_active=row.is_active,
            supervises_others=row.supervises_others,
            pending_leave_count=row.pending_leave_count,
        )
        for row in rows
    ]


@router.get("/me/assigned-officers", response_model=list[AssignedOfficerResponse])
async def my_assigned_officers(
    current_user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[AssignedOfficerResponse]:
    """The officers assigned to the signed-in user.

    Registered BEFORE `GET /{user_id}` on purpose. FastAPI matches routes in
    declaration order, and `/users/me/...` would otherwise be tried against
    the `{user_id}` route first and fail UUID parsing with a 422.

    Open to any signed-in user, because the answer is derived from the
    caller's own id: an officer with nobody reporting to them gets an empty
    list, which is the correct and complete answer rather than a 403. That
    also lets the web app decide whether to render the Assigned Officers
    section from one call, without guessing from the role - which it could
    no longer do anyway, since sales_officer and field_officer became the
    same role in October.

    `GET /users` stays admin-only: a supervising officer gets their own team
    from here, and still cannot enumerate the company.
    """
    return await _assigned_officers(session, current_user.user_id)


@router.get("/{user_id}/assigned-officers", response_model=list[AssignedOfficerResponse])
async def assigned_officers_of(
    user_id: uuid.UUID,
    _admin_access: _AdminAccess,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[AssignedOfficerResponse]:
    """Who reports to this user - the admin's view of any supervisor's team.

    Admin only. This is the "complete visibility and control over all
    assignments" half of the requirement: the admin can inspect any
    supervisor's team without impersonating them.
    """
    return await _assigned_officers(session, user_id)


@router.get("/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: uuid.UUID,
    current_user: CurrentUser,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserResponse:
    """Single-officer detail — powers the Officer 360 profile's Overview tab.

    Your own record always; otherwise whoever may read that officer, which
    is their supervisor, an admin, or HR. The check was
    `role in (ADMIN, MANAGER)`, which refused both a supervising officer
    looking at their own team member and HR doing the monitoring job the
    role exists for.

    SENSITIVE FIELDS ARE REDACTED FOR EVERYONE BUT AN ADMIN
    -------------------------------------------------------
    `UserResponse` carries `device_id`, the login-failure counters and the
    password-change audit. Attendance check-in is bound to the device id,
    so handing it to every supervisor and to HR weakens the control
    attendance integrity rests on - and it is the reason `GET /users` is
    admin-only in the first place. Widening who may open a profile must not
    quietly widen what a profile shows.
    """
    if not await can_view_officer(session, current_user, user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This officer is not assigned to you, so you cannot view their profile.",
        )

    user = await user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    response = _to_response(user)
    if not is_admin(current_user) and user_id != current_user.user_id:
        response = response.model_copy(update={
            "device_id": None,
            "failed_logins": 0,
            "failed_logins_today": 0,
            "password_changed_by": None,
            "password_changed_by_name": None,
        })
    return response


PLACEHOLDER_EMAIL_DOMAIN = "noemail.vbt.local"


async def _placeholder_email(employee_id: str, user_repo: UserRepository) -> Email:
    """users.email is NOT NULL and unique, but accounts are now created from an
    Employee ID, not an email. Give such accounts a stable internal address
    derived from the Employee ID. It is never shown or mailed."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", employee_id.lower()).strip("-") or "user"
    candidate = Email(f"{slug}@{PLACEHOLDER_EMAIL_DOMAIN}")
    if await user_repo.exists_by_email(candidate):
        candidate = Email(f"{slug}-{uuid.uuid4().hex[:6]}@{PLACEHOLDER_EMAIL_DOMAIN}")
    return candidate


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: CreateUserRequest,
    _current_user: CurrentUser,
    _admin_access: _AdminAccess,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    hasher: Annotated[PasswordHasher, Depends(get_password_hasher)],
) -> UserResponse:
    if await user_repo.exists_by_employee_id(payload.employee_id):
        raise HTTPException(status_code=400, detail="Employee ID already registered")

    # The mobile number can be used to sign in, so it must identify one account.
    if payload.phone and await user_repo.find_by_phone(payload.phone):
        raise HTTPException(status_code=400, detail="Mobile number already registered")

    if payload.email:
        email_vo = Email(str(payload.email))
        if await user_repo.exists_by_email(email_vo):
            raise HTTPException(status_code=400, detail="Email already registered")
    else:
        email_vo = await _placeholder_email(payload.employee_id, user_repo)

    hashed_pw = hasher.hash(payload.password)
    user = User(
        email=email_vo,
        hashed_password=hashed_pw,
        full_name=payload.full_name,
        role=Role(payload.role),
        employee_id=payload.employee_id,
        phone=payload.phone,
        manager_id=payload.manager_id,
        device_id=payload.device_id,
        work_mode=payload.work_mode or "both",
    )
    result = await user_repo.add(user)
    return _to_response(result)


@router.put("/{user_id}", response_model=UserResponse)
async def edit_user(
    user_id: uuid.UUID,
    payload: EditUserRequest,
    _current_user: CurrentUser,
    _admin_access: _AdminAccess,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserResponse:
    user = await user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Edit writes manager_id too, so it needs the same cycle guard as the
    # assignments endpoint. Guarding only one of the two write paths is how
    # a rule gets bypassed by whichever screen the admin happens to use.
    await assert_no_reporting_cycle(session, user_id, payload.manager_id)
    
    # No email in the payload = leave the account's email exactly as it is.
    if payload.email:
        email_vo = Email(str(payload.email))
        if str(user.email) != str(email_vo) and await user_repo.exists_by_email(email_vo):
            raise HTTPException(status_code=400, detail="Email already registered")
        user.email = email_vo

    if user.employee_id != payload.employee_id and await user_repo.exists_by_employee_id(payload.employee_id):
        raise HTTPException(status_code=400, detail="Employee ID already registered")

    if payload.phone and payload.phone != user.phone:
        if any(u.id != user.id for u in await user_repo.find_by_phone(payload.phone)):
            raise HTTPException(status_code=400, detail="Mobile number already registered")

    user.full_name = payload.full_name
    user.role = Role(payload.role)
    user.employee_id = payload.employee_id
    user.phone = payload.phone
    user.manager_id = payload.manager_id
    user.device_id = payload.device_id
    if payload.work_mode:
        user.work_mode = payload.work_mode
    user.updated_by = _current_user.user_id

    result = await user_repo.update(user)
    return _to_response(result)


@router.post("/{user_id}/reset-password", response_model=UserResponse)
async def reset_password(
    user_id: uuid.UUID,
    payload: ResetPasswordRequest,
    _current_user: CurrentUser,
    _admin_access: _AdminAccess,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    hasher: Annotated[PasswordHasher, Depends(get_password_hasher)],
) -> UserResponse:
    user = await user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.change_password(hasher.hash(payload.password)); user.password_changed_by = _current_user.user_id
    user.updated_by = _current_user.user_id
    result = await user_repo.update(user)
    return _to_response(result)


@router.post("/{user_id}/status", response_model=UserResponse)
async def update_status(
    user_id: uuid.UUID,
    payload: UpdateUserStatusRequest,
    _current_user: CurrentUser,
    _admin_access: _AdminAccess,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
) -> UserResponse:
    user = await user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user_id == _current_user.user_id and not payload.is_active:
        raise HTTPException(status_code=400, detail="An administrator cannot deactivate their own account.")

    if not payload.is_active and user.role.value == "admin":
        from sqlalchemy import text
        from app.infrastructure.database.session import get_db_session
        # we can't easily inject session here, let's use user_repo to get active admins
        # Actually user_repo list_all is enough
        all_admins = await user_repo.list_all(limit=100)
        active_admins = [u for u in all_admins if u.role.value == "admin" and u.is_active and not u.is_deleted]
        if len(active_admins) <= 1:
            raise HTTPException(status_code=400, detail="Cannot disable the last active admin.")

    user.is_active = payload.is_active
    user.updated_by = _current_user.user_id
    result = await user_repo.update(user)
    return _to_response(result)


@router.get("/{user_id}/districts")
async def get_user_districts(
    user_id: uuid.UUID,
    _admin_access: _AdminAccess,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[str]:
    rows = await session.execute(
        text("""SELECT DISTINCT t.district FROM user_territories ut
                JOIN territories t ON t.id = ut.territory_id
                WHERE ut.user_id = :u AND t.district IS NOT NULL ORDER BY t.district"""),
        {"u": user_id},
    )
    return [r.district for r in rows.all()]


@router.post("/{user_id}/assignments", response_model=UserResponse)
async def assign_user_details(
    user_id: uuid.UUID,
    payload: AssignUserDetailsRequest,
    _current_user: CurrentUser,
    _admin_access: _AdminAccess,
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserResponse:
    user = await user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Refuse a reporting line that loops back on itself before writing
    # anything. Assigning a supervisor under one of their own officers makes
    # each the other's "team", so each can read the other's data and neither
    # has anybody above them. See assert_no_reporting_cycle.
    await assert_no_reporting_cycle(session, user_id, payload.manager_id)

    # 1. Update manager and device mapping on user
    user.manager_id = payload.manager_id
    user.device_id = payload.device_id
    user.updated_by = _current_user.user_id
    await user_repo.update(user)

    # 2. Explicit territory list replaces everything (legacy behaviour);
    #    omitted (None) leaves territories untouched.
    if payload.territory_ids is not None:
        await session.execute(
            text("DELETE FROM user_territories WHERE user_id = :user_id").bindparams(user_id=user_id)
        )
        for t_id in payload.territory_ids:
            await session.execute(
                text("INSERT INTO user_territories (user_id, territory_id) VALUES (:user_id, :t_id)")
                .bindparams(user_id=user_id, t_id=t_id)
            )

    # 3. District assignment: one district-level territory per district
    #    (created on first use); replaces only the district-level mappings.
    if payload.districts is not None:
        await session.execute(
            text("""DELETE FROM user_territories WHERE user_id = :u AND territory_id IN
                    (SELECT id FROM territories WHERE lower(name) = lower(district))""").bindparams(u=user_id)
        )
        seen: set[str] = set()
        for raw in payload.districts:
            name = (raw or "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            row = (await session.execute(
                text("SELECT id FROM territories WHERE lower(name) = lower(:n) AND lower(district) = lower(:n) LIMIT 1"),
                {"n": name},
            )).first()
            tid = row.id if row else uuid.uuid4()
            if not row:
                await session.execute(
                    text("INSERT INTO territories (id, name, district) VALUES (:id, :n, :n)"), {"id": tid, "n": name}
                )
            await session.execute(
                text("INSERT INTO user_territories (user_id, territory_id) VALUES (:u, :t) ON CONFLICT DO NOTHING"),
                {"u": user_id, "t": tid},
            )
    await session.commit()
    from app.application.services.geofence_service import invalidate_fence_cache
    invalidate_fence_cache()
    return _to_response(user)
