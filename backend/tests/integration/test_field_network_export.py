"""The Field Network export: the rows on screen, all of them, on the right days.

Two failures matter here, and both are silent — which is what makes them
worth a test rather than a careful look.

**Truncation.** The export this replaced called `search(limit=100)`. A
company with 253 farmers got a file with 100 rows, no warning on the sheet
and nothing in the filename to say so. Every count taken from that file was
wrong, and nobody would know.

**The day boundary.** `created_at` is `timestamptz` (UTC); the person picking
"Added From 30/11/2026" means the 30th in IST. Comparing a naive datetime
against that column put the window 5h30m out at both ends — dropping a farmer
registered at 2am IST and pulling in one registered at 1am the next day. On a
spreadsheet headed "registered in November" that is an error nobody catches,
because the file looks complete.
"""

from __future__ import annotations

import datetime as dt
import io
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from sqlalchemy import text

from app.infrastructure.database.session import AsyncSessionLocal
from app.main import app

_TAG = "ZZEXPORT"


def _rows(content: bytes) -> list[tuple]:
    """The data rows of the sheet, past the title/filter/count block."""
    sheet = load_workbook(io.BytesIO(content)).active
    all_rows = list(sheet.iter_rows(values_only=True))
    header = next(
        i for i, r in enumerate(all_rows) if r and r[0] in ("Name", "Shop Name")
    )
    return [r for r in all_rows[header + 1 :] if r and r[0]]


def _meta(content: bytes) -> dict:
    sheet = load_workbook(io.BytesIO(content)).active
    rows = list(sheet.iter_rows(values_only=True))
    return {"title": rows[0][0], "filters": rows[1][0], "count_line": rows[2][0]}


async def _admin_token(client: AsyncClient) -> str:
    async with AsyncSessionLocal() as session:
        email = (
            await session.execute(
                text(
                    "SELECT email FROM users WHERE role = 'admin' AND is_active = true "
                    "AND is_deleted = false ORDER BY created_at LIMIT 1"
                )
            )
        ).scalar_one_or_none()
    if not email:
        pytest.skip("An admin account is required")
    for password in ("Password123!", "Kv7mRx2qTw9L"):
        response = await client.post(
            "/api/v1/auth/login", json={"email": email, "password": password}
        )
        if response.status_code == 200:
            return response.json()["access_token"]
    pytest.skip("Could not sign in as the seeded admin")


async def _clean() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("DELETE FROM farmers WHERE name LIKE :p"), {"p": f"{_TAG}%"})
        await session.commit()


async def _add_farmer(name: str, created_at_ist: str, phone: str) -> None:
    """One farmer, created at a given IST wall-clock time."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO farmers (id, name, phone, village, taluk, district, crop, "
                "cents, created_at, is_deleted) VALUES (:id, :name, :phone, 'V', 'T', "
                f"'{_TAG}District', 'Cordamom', 10, TIMESTAMPTZ '{created_at_ist}', false)"
            ),
            {"id": uuid.uuid4(), "name": name, "phone": phone},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_the_export_is_not_truncated() -> None:
    """Every matching farmer, not the first hundred.

    250 rows, because the limit that used to be hardcoded was 100. A file
    short by 150 records, with nothing on it to say so, is worse than no file.
    """
    await _clean()
    async with AsyncSessionLocal() as session:
        for i in range(250):
            await session.execute(
                text(
                    "INSERT INTO farmers (id, name, phone, village, taluk, district, "
                    "crop, cents, created_at, is_deleted) VALUES (gen_random_uuid(), "
                    f":name, :phone, 'V', 'T', '{_TAG}District', 'Cordamom', 10, "
                    "TIMESTAMPTZ '2026-11-15 10:00:00+05:30', false)"
                ),
                {"name": f"{_TAG} Farmer {i:03d}", "phone": f"88{i:08d}"},
            )
        await session.commit()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            token = await _admin_token(client)
            response = await client.get(
                f"/api/v1/field-network/farmers/export?district={_TAG}District",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200, response.text
            rows = _rows(response.content)
            assert len(rows) == 250, (
                f"the export returned {len(rows)} of 250 farmers — it is truncating, "
                "and the sheet gives the reader no way to tell"
            )
            # The sheet states its own count, so a short file is detectable.
            assert "250 record(s)" in _meta(response.content)["count_line"]
    finally:
        await _clean()


@pytest.mark.asyncio
async def test_the_date_window_is_an_IST_day_at_both_ends() -> None:
    """The day the person picked is the day they worked.

    Registrations at 02:00 IST and 23:30 IST on the 30th belong to the 30th.
    One at 01:00 IST on the 1st does not. The naive-UTC compare got both
    edges wrong: it dropped the first and kept the last.
    """
    await _clean()
    await _add_farmer(f"{_TAG} Early 2am", "2026-11-30 02:00:00+05:30", "8710000001")
    await _add_farmer(f"{_TAG} Midday", "2026-11-30 12:00:00+05:30", "8710000002")
    await _add_farmer(f"{_TAG} Late 2330", "2026-11-30 23:30:00+05:30", "8710000003")
    await _add_farmer(f"{_TAG} NextDay 1am", "2026-12-01 01:00:00+05:30", "8710000004")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            token = await _admin_token(client)
            response = await client.get(
                f"/api/v1/field-network/farmers/export?district={_TAG}District"
                "&date_from=2026-11-30&date_to=2026-11-30",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200, response.text
            names = {r[0] for r in _rows(response.content)}

            assert f"{_TAG} Early 2am" in names, (
                "a farmer registered at 02:00 IST on the 30th was left out of the "
                "30th — the window is being read as UTC"
            )
            assert f"{_TAG} Late 2330" in names, (
                "a farmer registered at 23:30 IST on the 30th was left out of the 30th"
            )
            assert f"{_TAG} NextDay 1am" not in names, (
                "a farmer registered at 01:00 IST on 1 December was included in a "
                "30 November export"
            )
            assert len(names) == 3, names
    finally:
        await _clean()


@pytest.mark.asyncio
async def test_the_file_says_what_it_contains() -> None:
    """A spreadsheet gets renamed, forwarded and printed.

    Whoever opens it later has to be able to see which filters produced it and
    how many rows it should have, without being told.
    """
    await _clean()
    await _add_farmer(f"{_TAG} One", "2026-11-10 10:00:00+05:30", "8720000001")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            token = await _admin_token(client)
            response = await client.get(
                f"/api/v1/field-network/farmers/export?district={_TAG}District"
                "&crop=Cordamom&date_from=2026-11-01&date_to=2026-11-30",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200
            meta = _meta(response.content)
            assert meta["title"] == "Farmer Directory"
            for expected in (f"{_TAG}District", "Cordamom", "2026-11-01", "2026-11-30"):
                assert expected in meta["filters"], meta["filters"]
            assert "1 record(s)" in meta["count_line"]

            # The filename carries the window too, so saved copies stay apart.
            disposition = response.headers.get("content-disposition", "")
            assert "2026-11-01_to_2026-11-30" in disposition, disposition
            assert disposition.endswith('.xlsx"'), disposition
    finally:
        await _clean()


@pytest.mark.asyncio
async def test_a_text_filter_cannot_break_out_of_the_filename_header() -> None:
    """District and crop come from a text box.

    A value with a quote or a newline in it would otherwise end the
    Content-Disposition header early and let the rest be read as another one.
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        token = await _admin_token(client)
        response = await client.get(
            '/api/v1/field-network/farmers/export?district=a"b%0d%0aX-Injected:+yes',
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert "x-injected" not in {k.lower() for k in response.headers}
        disposition = response.headers["content-disposition"]
        assert "\n" not in disposition and "\r" not in disposition
        assert disposition.count('"') == 2, disposition


@pytest.mark.asyncio
async def test_only_admins_and_managers_may_export() -> None:
    """The file is the whole farmer and dealer list, with phone numbers in it."""
    async with AsyncSessionLocal() as session:
        email = (
            await session.execute(
                text(
                    # Only an account whose hash is a real bcrypt hash. Other
                    # suites create fixture officers with the literal string
                    # "hash" as a password, and picking one of those makes the
                    # login below raise UnknownHashError instead of answering.
                    "SELECT email FROM users WHERE role = 'field_officer' "
                    "AND is_active = true AND is_deleted = false "
                    "AND hashed_password LIKE '$2%' "
                    "ORDER BY created_at LIMIT 1"
                )
            )
        ).scalar_one_or_none()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in (
            "/api/v1/field-network/farmers/export",
            "/api/v1/field-network/dealers/export",
        ):
            assert (await client.get(path)).status_code == 401, (
                f"{path} answered an unauthenticated request"
            )

        if email:
            login = await client.post(
                "/api/v1/auth/login", json={"email": email, "password": "Password123!"}
            )
            if login.status_code == 200:
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                for path in (
                    "/api/v1/field-network/farmers/export",
                    "/api/v1/field-network/dealers/export",
                ):
                    assert (await client.get(path, headers=headers)).status_code == 403, (
                        f"a field officer exported {path}"
                    )


def test_the_day_bounds_are_timezone_aware_whatever_the_server_clock_says() -> None:
    """The guard that works on any machine.

    The HTTP test above only fails when the server process runs on UTC. That
    is the real deployment condition — a VPS and a Docker container both run
    UTC unless told otherwise — but it means the bug was INVISIBLE on a
    developer machine whose TZ is Asia/Calcutta, where asyncpg binds a naive
    datetime using the process's own timezone and the wrong code accidentally
    does the right thing.

    A filter whose correctness depends on an environment variable is worse
    than one that is plainly wrong: it passes every check on the laptop and
    quietly shifts every date window by 5h30m once deployed.

    So assert the property directly. Aware datetimes carry their offset to the
    database and mean the same instant everywhere, regardless of `TZ`.
    """
    import datetime as _dt

    from app.infrastructure.database.date_ranges import day_after, day_start

    day = _dt.date(2026, 11, 30)

    start = day_start(day)
    assert start.tzinfo is not None, (
        "day_start returned a naive datetime — asyncpg will bind it using the "
        "server's TZ, so the window silently moves when the app is deployed"
    )
    assert start.utcoffset() == _dt.timedelta(hours=5, minutes=30), start.utcoffset()
    assert (start.hour, start.minute) == (0, 0)

    end = day_after(day)
    assert end.tzinfo is not None, "day_after returned a naive datetime"
    assert end.date() == _dt.date(2026, 12, 1), "the upper bound is not the next day"
    assert (end.hour, end.minute) == (0, 0)

    # Half-open: exactly 24 hours, so the last second of the day cannot be
    # lost and the first second of the next cannot leak in.
    assert end - start == _dt.timedelta(days=1)

    # And the bounds that the QUERY actually receives, not just the helpers.
    # Checking the helpers alone leaves the caller free to regress: reverting
    # apply_created_at_range to a naive combine() while day_start stayed
    # correct slipped past an earlier version of this test.
    from sqlalchemy import Column, DateTime, MetaData, Table, select

    from app.infrastructure.database.date_ranges import apply_created_at_range

    table = Table("t", MetaData(), Column("created_at", DateTime(timezone=True)))
    query = apply_created_at_range(
        select(table.c.created_at), table.c.created_at, day, day
    )
    bound = [
        v for v in query.compile().params.values() if isinstance(v, _dt.datetime)
    ]
    assert len(bound) == 2, f"expected two date bounds, got {bound}"
    for value in bound:
        assert value.tzinfo is not None, (
            "apply_created_at_range put a NAIVE datetime into the query. asyncpg "
            "binds that using the server's TZ, so the window is correct on a "
            "machine set to IST and 5h30m out on a UTC server — which is what a "
            f"VPS runs. Bound values: {bound}"
        )
        assert value.utcoffset() == _dt.timedelta(hours=5, minutes=30)
