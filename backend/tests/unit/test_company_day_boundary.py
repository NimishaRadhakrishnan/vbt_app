"""The company day, not the server's UTC day.

Between midnight and 5:30am IST the server's UTC date is still yesterday.
Every "is this overdue?", "has today's report been filed?" and "which day
is this attendance row?" decision made with date.today() was wrong for
those five and a half hours, and no test noticed because the suite never
runs at 2am IST.

These tests do not depend on the wall clock. The first pins the one thing
that actually prevents the whole class of bug coming back; the rest prove
the check-out fallback, which is new behaviour and therefore has to be
demonstrated rather than asserted in a comment.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest

from app.application.use_cases.attendance_use_case import AttendanceUseCase
from app.domain.entities.attendance import Attendance
from app.domain.exceptions.domain_exceptions import BusinessRuleViolationException
from app.domain.repositories.attendance_repository import AttendanceRepository

APP_ROOT = Path(__file__).resolve().parents[2] / "app"

# `date.today()` and `dt.date.today()`, but not `date.today` inside a longer
# attribute chain and not the `company_today()` that replaced them.
NAIVE_TODAY = re.compile(r"\b(?:dt\.)?date(?:time)?\.today\(\)")


def test_no_module_resolves_today_from_the_server_clock():
    """The guard that keeps all 18 sites fixed.

    Reintroduce `date.today()` anywhere under app/ and this fails. That is
    the point: the individual call sites are not interesting, the habit is.
    """
    offenders = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            if NAIVE_TODAY.search(line):
                rel = path.relative_to(APP_ROOT.parent)
                offenders.append(f"{rel}:{lineno}: {line.strip()}")

    assert not offenders, (
        "These use the server's clock instead of company_today(). A server "
        "running UTC is five and a half hours behind the company, so each of "
        "these is wrong between midnight and 05:30 IST:\n  "
        + "\n  ".join(offenders)
    )


class _StubAttendanceRepository(AttendanceRepository):
    """Holds rows by (user, date); only what check_out touches is real."""

    def __init__(self, rows: Optional[list[Attendance]] = None) -> None:
        self.rows = list(rows or [])
        self.updated: list[Attendance] = []

    async def get_by_user_and_date(self, user_id: uuid.UUID, date_val: date) -> Optional[Attendance]:
        for row in self.rows:
            if row.user_id == user_id and row.date == date_val:
                return row
        return None

    async def update(self, attendance: Attendance) -> Attendance:
        self.updated.append(attendance)
        return attendance

    async def add(self, attendance: Attendance) -> Attendance:  # pragma: no cover
        self.rows.append(attendance)
        return attendance

    async def get_by_id(self, attendance_id: uuid.UUID):  # pragma: no cover
        raise NotImplementedError

    async def list_by_user(self, user_id, *, limit=50, offset=0):  # pragma: no cover
        raise NotImplementedError

    async def list_by_date(self, date_val, *, limit=50, offset=0):  # pragma: no cover
        raise NotImplementedError


def _session(user_id: uuid.UUID, day: date, *, closed: bool) -> Attendance:
    return Attendance(
        user_id=user_id,
        date=day,
        check_in_time=datetime(day.year, day.month, day.day, 3, 30, tzinfo=timezone.utc),
        check_in_location_lat=11.0,
        check_in_location_lng=77.0,
        check_in_device_id="device-1",
        check_out_time=(
            datetime(day.year, day.month, day.day, 13, 0, tzinfo=timezone.utc) if closed else None
        ),
    )


def _use_case(repo: _StubAttendanceRepository, monkeypatch, today: date) -> AttendanceUseCase:
    # The router binds company_today by name at import, so the module under
    # test is the one that has to be patched.
    monkeypatch.setattr(
        "app.application.use_cases.attendance_use_case.company_today", lambda: today
    )
    return AttendanceUseCase(repo, user_repository=None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_check_out_closes_todays_session(monkeypatch):
    user_id = uuid.uuid4()
    today = date(2026, 12, 22)
    repo = _StubAttendanceRepository([_session(user_id, today, closed=False)])

    result = await (_use_case(repo, monkeypatch, today)).check_out(user_id, 11.0, 77.0)

    assert result.date == today
    assert result.check_out_time is not None


@pytest.mark.asyncio
async def test_check_out_after_midnight_closes_yesterdays_open_session(monkeypatch):
    """00:30 IST: the shift being closed belongs to the previous company day.

    The old code reached this row only by accident - the server's UTC date
    still read as yesterday until 05:30 IST, and after that the officer
    simply could not check out at all.
    """
    user_id = uuid.uuid4()
    today = date(2026, 12, 22)
    yesterday = today - timedelta(days=1)
    repo = _StubAttendanceRepository([_session(user_id, yesterday, closed=False)])

    result = await (_use_case(repo, monkeypatch, today)).check_out(user_id, 11.0, 77.0)

    assert result.date == yesterday
    assert result.check_out_time is not None


@pytest.mark.asyncio
async def test_check_out_does_not_reopen_a_closed_previous_day(monkeypatch):
    """The fallback must not reach back to a shift already closed."""
    user_id = uuid.uuid4()
    today = date(2026, 12, 22)
    repo = _StubAttendanceRepository([_session(user_id, today - timedelta(days=1), closed=True)])

    with pytest.raises(BusinessRuleViolationException):
        await (_use_case(repo, monkeypatch, today)).check_out(user_id, 11.0, 77.0)


@pytest.mark.asyncio
async def test_check_out_with_no_session_at_all_is_refused(monkeypatch):
    user_id = uuid.uuid4()
    today = date(2026, 12, 22)
    repo = _StubAttendanceRepository([])

    with pytest.raises(BusinessRuleViolationException):
        await (_use_case(repo, monkeypatch, today)).check_out(user_id, 11.0, 77.0)
