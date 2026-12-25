"""
Attendance Router endpoints.
"""

from __future__ import annotations

import uuid
from typing import Optional, Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database.session import get_db_session

from app.application.use_cases.attendance_use_case import AttendanceUseCase
from app.core.container import get_attendance_use_case
from app.infrastructure.cache.location_cache import LocationCache
from app.infrastructure.cache.redis_client import get_redis_client
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.officer_scope import (
    can_view_officer,
    is_admin,
    restrict_to_ids,
    visible_officer_ids,
)
from app.infrastructure.database.session import get_db_session
from app.presentation.api.v1.dependencies import CurrentUser, TeamAccess
from app.presentation.api.v1.routers.consent_router import require_location_consent
from app.presentation.schemas.attendance_schemas import AttendanceResponse, CheckInRequest, CheckOutRequest

router = APIRouter(prefix="/attendance", tags=["attendance"])


async def _require_odometer(session, current_user, kind: str) -> None:
    """Officers must submit the speedometer photo + km first (setting
    odometer_required; admins are exempt)."""
    from app.infrastructure.config.settings import get_settings
    if not get_settings().odometer_required or current_user.role == "admin":
        return
    from sqlalchemy import text as _t
    from app.infrastructure.config.company_time import company_today as _today
    row = (await session.execute(
        _t("SELECT 1 FROM odometer_readings WHERE user_id = :u AND reading_date = :d AND kind = :k"),
        {"u": current_user.user_id, "d": _today(), "k": kind},
    )).first()
    if not row:
        when = "start-of-day" if kind == "check_in" else "end-of-day"
        raise HTTPException(
            status_code=status.HTTP_428_PRECONDITION_REQUIRED,
            detail=f"Upload the speedometer photo and enter the {when} km before you {'check in' if kind == 'check_in' else 'check out'}.",
        )


@router.post("/check-in", response_model=AttendanceResponse, status_code=status.HTTP_201_CREATED)
async def check_in(
    payload: CheckInRequest,
    current_user: CurrentUser,
    use_case: Annotated[AttendanceUseCase, Depends(get_attendance_use_case)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    _consent: Annotated[None, Depends(require_location_consent)] = None,
) -> AttendanceResponse:
    # Consent is enforced HERE, server-side, not only on the disclosure
    # screen. A client-side gate can be skipped by an older build, a
    # modified APK, or a plain bug - and the result would be a consent
    # log with holes in it and tracking running for some unknown subset
    # of officers. Gating the endpoint that starts tracking makes "we do
    # not track anyone who has not agreed" true by construction.
    #
    # Check-in ONLY. Check-out is deliberately never gated: an officer
    # who is already checked in and being tracked must always be able to
    # stop it, whatever their consent state. Gating check-out would trap
    # someone in exactly the situation the disclosure promises they can
    # leave.
    await _require_odometer(session, current_user, "check_in")
    result = await use_case.check_in(
        user_id=current_user.user_id,
        device_id=payload.device_id,
        lat=payload.latitude,
        lng=payload.longitude,
        phone=payload.phone,
        is_fake_gps=payload.is_fake_gps,
        is_gps_disabled=payload.is_gps_disabled,
    )
    # A new shift: tracking is allowed again.
    await LocationCache(get_redis_client()).clear_off_duty(str(current_user.user_id))
    return AttendanceResponse(
        id=result.id,
        user_id=result.user_id,
        date=result.date,
        check_in_time=result.check_in_time,
        check_in_location_lat=result.check_in_location_lat,
        check_in_location_lng=result.check_in_location_lng,
        check_in_device_id=result.check_in_device_id,
        check_out_time=result.check_out_time,
        check_out_location_lat=result.check_out_location_lat,
        check_out_location_lng=result.check_out_location_lng,
        is_fake_gps=result.is_fake_gps,
        is_gps_disabled=result.is_gps_disabled,
    )


@router.post("/check-out", response_model=AttendanceResponse)
async def check_out(
    payload: CheckOutRequest,
    current_user: CurrentUser,
    use_case: Annotated[AttendanceUseCase, Depends(get_attendance_use_case)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AttendanceResponse:
    await _require_odometer(session, current_user, "check_out")
    result = await use_case.check_out(
        user_id=current_user.user_id,
        lat=payload.latitude,
        lng=payload.longitude,
    )
    # Tracking ends with the shift: from here the server ignores this
    # officer's pings and their live position is removed from the map.
    cache = LocationCache(get_redis_client())
    await cache.mark_off_duty(str(current_user.user_id))
    await cache.clear_active_location(str(current_user.user_id))
    return AttendanceResponse(
        id=result.id,
        user_id=result.user_id,
        date=result.date,
        check_in_time=result.check_in_time,
        check_in_location_lat=result.check_in_location_lat,
        check_in_location_lng=result.check_in_location_lng,
        check_in_device_id=result.check_in_device_id,
        check_out_time=result.check_out_time,
        check_out_location_lat=result.check_out_location_lat,
        check_out_location_lng=result.check_out_location_lng,
        is_fake_gps=result.is_fake_gps,
        is_gps_disabled=result.is_gps_disabled,
    )


@router.get("/today", response_model=Optional[AttendanceResponse])
async def get_today(
    current_user: CurrentUser,
    use_case: Annotated[AttendanceUseCase, Depends(get_attendance_use_case)],
) -> Optional[AttendanceResponse]:
    result = await use_case.get_today_status(current_user.user_id)
    if not result:
        return None
    return AttendanceResponse(
        id=result.id,
        user_id=result.user_id,
        date=result.date,
        check_in_time=result.check_in_time,
        check_in_location_lat=result.check_in_location_lat,
        check_in_location_lng=result.check_in_location_lng,
        check_in_device_id=result.check_in_device_id,
        check_out_time=result.check_out_time,
        check_out_location_lat=result.check_out_location_lat,
        check_out_location_lng=result.check_out_location_lng,
        is_fake_gps=result.is_fake_gps,
        is_gps_disabled=result.is_gps_disabled,
    )


from datetime import date as date_type
from app.domain.repositories.user_repository import UserRepository
from app.core.container import get_user_repository

@router.get("", response_model=list[AttendanceResponse])
async def list_attendance(
    date: date_type,
    current_user: TeamAccess,
    use_case: Annotated[AttendanceUseCase, Depends(get_attendance_use_case)],
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[AttendanceResponse]:
    """One day's attendance for everybody the caller supervises.

    Two changes from `require_role(ADMIN, MANAGER)`. A supervising officer
    gets in at all - the gate asks whether they have a team, not what their
    role is called, which matters now that sales_officer and field_officer
    are the same role. And a supervisor sees their own team's rows rather
    than the whole company's: the gate decides admission, the filter below
    decides content, and both are needed.
    """
    allowed = await visible_officer_ids(session, current_user)
    records = await use_case.list_by_date(date)
    if allowed is not None:
        records = [r for r in records if r.user_id in allowed]
    response = []
    for r in records:
        user = await user_repo.get_by_id(r.user_id)
        response.append(
            AttendanceResponse(
                id=r.id,
                user_id=r.user_id,
                date=r.date,
                check_in_time=r.check_in_time,
                check_in_location_lat=r.check_in_location_lat,
                check_in_location_lng=r.check_in_location_lng,
                check_in_device_id=r.check_in_device_id,
                check_out_time=r.check_out_time,
                check_out_location_lat=r.check_out_location_lat,
                check_out_location_lng=r.check_out_location_lng,
                is_fake_gps=r.is_fake_gps,
                is_gps_disabled=r.is_gps_disabled,
                user_name=user.full_name if user else "Unknown",
                user_role=user.role.value if user else "Unknown",
                employee_id=user.employee_id if user else "Unknown",
            )
        )
    _redact_device(response, current_user)
    return response


@router.get("/officer/{officer_id}", response_model=list[AttendanceResponse])
async def get_officer_attendance_history(
    officer_id: uuid.UUID,
    current_user: CurrentUser,
    use_case: Annotated[AttendanceUseCase, Depends(get_attendance_use_case)],
    user_repo: Annotated[UserRepository, Depends(get_user_repository)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = 60,
    offset: int = 0,
) -> list[AttendanceResponse]:
    """One officer's attendance history over time — powers the Officer 360
    profile's Attendance tab. Self-serve for your own record; your
    supervisor or an admin for anyone else, enforced server-side same as
    list_tasks's assigned_to filter."""
    # Authority comes from the reporting line, not the role name. The
    # check here was `role in (ADMIN, MANAGER)`, which refused a supervising
    # officer their own team's attendance and allowed any manager anybody's.
    if not await can_view_officer(session, current_user, officer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This officer is not assigned to you, so you cannot view their attendance.",
        )
    records = await use_case.list_by_user(officer_id, limit=limit, offset=offset)
    user = await user_repo.get_by_id(officer_id)
    response = [
        AttendanceResponse(
            id=r.id,
            user_id=r.user_id,
            date=r.date,
            check_in_time=r.check_in_time,
            check_in_location_lat=r.check_in_location_lat,
            check_in_location_lng=r.check_in_location_lng,
            check_in_device_id=r.check_in_device_id,
            check_out_time=r.check_out_time,
            check_out_location_lat=r.check_out_location_lat,
            check_out_location_lng=r.check_out_location_lng,
            is_fake_gps=r.is_fake_gps,
            is_gps_disabled=r.is_gps_disabled,
            user_name=user.full_name if user else "Unknown",
            user_role=user.role.value if user else "Unknown",
            employee_id=user.employee_id if user else "Unknown",
        )
        for r in records
    ]
    _redact_device(response, current_user)
    return response


from datetime import datetime, timedelta, time as time_type
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.config.company_time import company_today, company_tz
from app.infrastructure.config.settings import get_settings
from app.infrastructure.database.session import get_db_session
from app.domain.value_objects.role import Role
from app.presentation.api.v1.dependencies import require_role


@router.get("/roster-status")
async def get_roster_status(
    current_user: TeamAccess,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict]:
    """
    Every field/sales officer for today, with whether they've checked in,
    whether that check-in was after 9:00 AM (late), and whether they've
    checked out — backs the "9AM login / 6PM monitoring window" dashboard
    view. Computed live from the attendance table rather than stored, so
    it's always accurate for "today" without a background job.
    """
    tz = company_tz()
    day_start = datetime.combine(company_today(), time_type.min, tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    
    # A supervisor's roster is their own team. Without this filter the
    # screen lists every officer in the company and the supervisor ends up
    # chasing people who do not report to them.
    allowed = await visible_officer_ids(session, current_user)
    query = """
        SELECT u.id AS officer_id, u.full_name, u.role,
               a.check_in_time, a.check_out_time
        FROM users u
        LEFT JOIN attendance a ON a.user_id = u.id
            AND a.check_in_time >= :day_start
            AND a.check_in_time < :day_end
        WHERE u.role IN ('field_officer') AND u.is_active = true AND u.is_deleted = false
    """
    params: dict = {"day_start": day_start, "day_end": day_end}
    query, params = restrict_to_ids(query, params, "u.id", allowed)
    query += " ORDER BY u.full_name"

    result = await session.execute(text(query), params)
    rows = result.all()
    roster = []
    for r in rows:
        checked_in = r.check_in_time is not None
        is_late = False
        if checked_in:
            local_time = r.check_in_time.astimezone(tz).time() if r.check_in_time.tzinfo else r.check_in_time.time()
            is_late = local_time > time_type(9, 0)
        roster.append({
            "officer_id": str(r.officer_id),
            "full_name": r.full_name,
            "role": r.role,
            "checked_in": checked_in,
            "check_in_time": r.check_in_time.isoformat() if r.check_in_time else None,
            "is_late": is_late,
            "checked_out": r.check_out_time is not None,
        })
    return roster

# The device id is the attendance credential: check-in is bound to it, so
# anybody holding another officer's device id can impersonate their
# check-in. It is why `GET /users` is admin-only and why the Officer 360
# profile redacts `device_id` for everyone but an admin.
#
# `AttendanceResponse` carries `check_in_device_id`, and the two
# cross-officer reads below are open to supervisors and to HR - so without
# this the profile redaction would be theatre: the same value was one
# screen away. Her own `report_use_case` already truncates this field to
# ten characters before it reaches an export, which is the same judgement.
#
# A visible placeholder rather than an empty string, because "" would read
# as "no device recorded" - and the column is NOT NULL, so that is never
# true. Both clients print this field as text, so neither needs a change.
DEVICE_ID_REDACTED = "[hidden]"


def _redact_device(records: list, current_user) -> None:
    """Blank the device id in place unless the caller is an admin, or it is
    the caller's own attendance row (you already know your own device)."""
    if is_admin(current_user):
        return
    for r in records:
        if r.user_id != current_user.user_id:
            r.check_in_device_id = DEVICE_ID_REDACTED

# --- Month-wise attendance summary -----------------------------------------

_MONTHLY_SUMMARY_SQL = """
WITH month_days AS (
    SELECT d::date AS day
    FROM generate_series(CAST(:month_start AS date), CAST(:month_end AS date), interval '1 day') AS d
),
working_days AS (
    -- The company's OWN definition, not one invented here: Mon-Sat are
    -- working days and Sunday is not, minus the holidays an admin
    -- maintains in holiday_calendar. Exactly what
    -- company_time.is_company_working_day() applies per-day, expressed
    -- set-wise so a month costs one query instead of thirty-one.
    SELECT day FROM month_days
    WHERE EXTRACT(ISODOW FROM day) <> 7
      AND NOT EXISTS (SELECT 1 FROM holiday_calendar h WHERE h.date = month_days.day)
),
officers AS (
    __OFFICERS__
),
att AS (
    SELECT a.user_id,
           COUNT(DISTINCT a.date) AS present_days,
           COUNT(DISTINCT a.date) FILTER (
               WHERE (a.check_in_time AT TIME ZONE :tz)::time > TIME '09:00'
           ) AS late_days,
           COUNT(*) FILTER (WHERE a.check_out_time IS NOT NULL) AS closed_days,
           COALESCE(SUM(
               EXTRACT(EPOCH FROM (a.check_out_time - a.check_in_time))
           ) FILTER (WHERE a.check_out_time IS NOT NULL), 0) AS worked_seconds
    FROM attendance a
    WHERE a.date >= :month_start AND a.date <= :month_end
    GROUP BY a.user_id
),
lv AS (
    -- Leave is counted only on working days: a Sunday inside an approved
    -- range is not a working day lost, and counting it would make the
    -- present + leave total exceed the working days in the month.
    SELECT l.officer_id, COUNT(DISTINCT wd.day) AS leave_days
    FROM leave_requests l
    JOIN working_days wd ON wd.day >= l.start_date AND wd.day <= l.end_date
    WHERE l.status = 'approved' AND l.is_deleted = false
    GROUP BY l.officer_id
)
SELECT o.id AS officer_id, o.full_name, o.employee_id,
       COALESCE(att.present_days, 0) AS present_days,
       COALESCE(att.late_days, 0) AS late_days,
       COALESCE(att.closed_days, 0) AS closed_days,
       COALESCE(att.worked_seconds, 0) AS worked_seconds,
       COALESCE(lv.leave_days, 0) AS leave_days
FROM officers o
LEFT JOIN att ON att.user_id = o.id
LEFT JOIN lv ON lv.officer_id = o.id
"""


@router.get("/monthly-summary")
async def get_monthly_attendance_summary(
    month: str,
    current_user: TeamAccess,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Month-wise attendance for everybody the caller may read.

    Backs the HR dashboard's month filter and the attendance half of the
    per-officer monthly view. One aggregate query rather than thirty-one
    calls to `GET /attendance?date=`, which is what a month view would
    otherwise cost.

    `month` is "YYYY-MM" in company-local terms.

    EVERY FIGURE HERE IS MEASURED, NONE IS ASSUMED
    ----------------------------------------------
    present/late/closed days and worked hours come from the attendance
    rows; leave days from approved leave_requests; working days from the
    company's existing Mon-Sat-minus-holiday_calendar rule. An officer
    with no attendance rows reports zeros, which is the true answer, not
    a gap to be filled in.

    What is deliberately NOT returned is an attendance *percentage* or an
    "absent days" count. Both would need a per-officer expected-days
    figure, and nothing records one: an officer who joined mid-month, or
    is assigned a six-day week against another's five, cannot be told
    apart from a defaulter by anything in the schema. `working_days` and
    `working_days_elapsed` are given so the UI can show "18 of 24
    working days" - a statement of fact - and the missing field is named
    in `unavailable` rather than papered over with a plausible number.
    """
    try:
        year_s, month_s = month.split("-")
        month_start = date_type(int(year_s), int(month_s), 1)
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="month must be in YYYY-MM format, for example 2026-12.",
        )
    if month_start.month == 12:
        month_end = date_type(month_start.year + 1, 1, 1) - timedelta(days=1)
    else:
        month_end = date_type(month_start.year, month_start.month + 1, 1) - timedelta(days=1)

    allowed = await visible_officer_ids(session, current_user)
    params: dict = {
        "month_start": month_start,
        "month_end": month_end,
        "tz": get_settings().company_timezone,
    }

    # The scope filter is applied INSIDE the officers CTE, not appended to
    # the finished query.
    #
    # `restrict_to_ids` appends " AND <col> = ANY(...)" to the end of the
    # string it is given. The outer SELECT below ends with
    # "LEFT JOIN lv ON lv.officer_id = o.id", so appending there produced
    # valid SQL that attached the condition to the JOIN's ON clause - and
    # an ON condition does not filter the left-hand side of a LEFT JOIN.
    # Every officer in the company came back, with the non-matching rows
    # merely null. No error, no empty result: a visibility filter that
    # silently did nothing, which is the worst possible failure for one.
    # Caught by test_monthly_summary_is_scoped_to_the_callers_team.
    officers_cte = (
        "SELECT u.id, u.full_name, u.employee_id FROM users u "
        "WHERE u.role IN ('field_officer') AND u.is_active = true "
        "AND u.is_deleted = false"
    )
    officers_cte, params = restrict_to_ids(officers_cte, params, "u.id", allowed)
    query = _MONTHLY_SUMMARY_SQL.replace("__OFFICERS__", officers_cte)
    assert "__OFFICERS__" not in query
    query += " ORDER BY o.full_name"
    rows = (await session.execute(text(query), params)).all()

    # Working days in the month, and how many have actually happened. A
    # month still running must not be judged against its full length.
    today = company_today()
    wd_rows = (
        await session.execute(
            text(
                """
                SELECT d::date AS day
                FROM generate_series(CAST(:a AS date), CAST(:b AS date), interval '1 day') AS d
                WHERE EXTRACT(ISODOW FROM d) <> 7
                  AND NOT EXISTS (SELECT 1 FROM holiday_calendar h WHERE h.date = d::date)
                """
            ),
            {"a": month_start, "b": month_end},
        )
    ).all()
    working_days = [r.day for r in wd_rows]
    elapsed = [d for d in working_days if d <= today]

    officers = [
        {
            "officer_id": str(r.officer_id),
            "full_name": r.full_name,
            "employee_id": r.employee_id,
            "present_days": int(r.present_days),
            "late_days": int(r.late_days),
            "closed_days": int(r.closed_days),
            "leave_days": int(r.leave_days),
            # Only from rows that have both a check-in and a check-out; a
            # day the officer never closed contributes no hours rather
            # than an assumed shift length.
            "worked_hours": round(float(r.worked_seconds) / 3600.0, 1),
        }
        for r in rows
    ]

    return {
        "month": month,
        "month_start": month_start.isoformat(),
        "month_end": month_end.isoformat(),
        "working_days": len(working_days),
        "working_days_elapsed": len(elapsed),
        "late_after": "09:00",
        "officers": officers,
        # Named, not silently defaulted. Her instruction was to identify a
        # missing field rather than invent it, so the UI can say what it
        # cannot show and an admin knows what to add.
        "unavailable": [
            {
                "field": "expected_working_days_per_officer",
                "why": (
                    "No per-officer work calendar or joining date is recorded, so "
                    "an attendance percentage or absent-day count cannot be "
                    "computed without guessing. Present, late and leave days are "
                    "exact; compare them against working_days_elapsed."
                ),
            }
        ],
    }
