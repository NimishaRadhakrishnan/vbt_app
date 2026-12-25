"""Field Network exports: the farmers and dealers on screen, as a spreadsheet.

THE RULE THIS FOLLOWS
---------------------
**The file must contain exactly the rows the screen is showing.** The same
filters, the same date window, the same order. An export that quietly differs
from what the person was looking at when they pressed the button is worse than
no export, because they will send it to somebody and act on it.

That is why these endpoints take the identical query parameters the list
screen sends, and run them through the same repository search. There is no
second copy of the filtering logic to drift out of step.

NO SILENT TRUNCATION
--------------------
The export that existed before this one called `search(limit=100)`. A company
with 140 farmers got a file with 100 rows in it, no warning, nothing on the
sheet to say so - and every count taken from that file was wrong. These
endpoints page through the whole result set and stop only when the source
stops, and the sheet records how many rows it holds so the number can be
checked against the screen.

A hard ceiling still exists (MAX_ROWS) because a request that would build a
million-row workbook in memory should fail loudly rather than take the server
down. If it is ever hit, the response says so instead of trimming quietly.
"""

from __future__ import annotations

import datetime as dt
import io
import re
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core.container import get_dealer_use_case, get_farmer_use_case
from app.application.use_cases.dealer_use_case import DealerUseCase
from app.application.use_cases.farmer_use_case import FarmerUseCase
from app.domain.value_objects.role import Role
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.config.company_time import company_now, company_tz
from app.infrastructure.database.session import get_db_session
from app.presentation.api.v1.dependencies import require_role

router = APIRouter(prefix="/field-network", tags=["field-network-export"])

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Rows fetched per round trip while paging the whole result set.
PAGE_SIZE = 500

# A refusal threshold, not a trim. See the module docstring.
MAX_ROWS = 50_000

_HEADER_FILL = PatternFill("solid", fgColor="9F1D1D")  # the company maroon
_HEADER_FONT = Font(bold=True, color="FFFFFF")


def _safe_filename_part(value: str) -> str:
    """Make a user-supplied word safe to put in a Content-Disposition header.

    District and crop come from a text box, so they can contain quotes,
    newlines or semicolons - all of which let a crafted value break out of the
    header and inject another one. Letters, digits, dash and underscore only.
    """
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-")
    return cleaned[:40]


def _filename(prefix: str, date_from: Optional[dt.date], date_to: Optional[dt.date], *extra: str) -> str:
    """A name that says what is in the file, so saved copies stay tellable apart."""
    parts = [prefix]
    parts.extend(_safe_filename_part(e) for e in extra if e)
    if date_from or date_to:
        parts.append(f"{date_from or 'start'}_to_{date_to or 'today'}")
    else:
        parts.append(company_now().strftime("%Y-%m-%d"))
    return "_".join(p for p in parts if p) + ".xlsx"


def _describe_filters(pairs: list[tuple[str, object]]) -> str:
    """The filters in words, for the line printed above the table."""
    active = [f"{label}: {value}" for label, value in pairs if value not in (None, "", [])]
    return "  ·  ".join(active) if active else "No filters — all records"


def _build_sheet(
    title: str,
    headers: list[str],
    rows: list[list],
    filter_line: str,
) -> io.BytesIO:
    """One sheet, with a header block that makes the file self-explaining.

    The filters and the row count go ON the sheet, not only in the filename.
    A spreadsheet gets renamed, forwarded and printed; whoever opens it three
    weeks later needs to be able to see what it is a list of without being
    told, and to check the count against what they expected.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title[:31]  # Excel's limit on a sheet name

    sheet.append([title])
    sheet["A1"].font = Font(bold=True, size=14)
    sheet.append([filter_line])
    sheet.append([
        f"{len(rows)} record(s)  ·  exported "
        f"{company_now().strftime('%d %b %Y, %I:%M %p')} IST"
    ])
    sheet.append([])

    header_row = sheet.max_row + 1
    sheet.append(headers)
    for column in range(1, len(headers) + 1):
        cell = sheet.cell(row=header_row, column=column)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")

    for row in rows:
        sheet.append(row)

    # Freeze under the header and switch on filter arrows, so a long list is
    # usable the moment it opens rather than after somebody sets it up.
    sheet.freeze_panes = sheet.cell(row=header_row + 1, column=1)
    if rows:
        sheet.auto_filter.ref = (
            f"A{header_row}:{get_column_letter(len(headers))}{header_row + len(rows)}"
        )

    for index, header in enumerate(headers, start=1):
        longest = max(
            [len(str(header))] + [len(str(r[index - 1])) for r in rows if r[index - 1] is not None]
            or [len(str(header))]
        )
        sheet.column_dimensions[get_column_letter(index)].width = min(max(longest + 3, 12), 45)

    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def _ist_date(value: Optional[dt.datetime]) -> str:
    """The date this record was created, as a person in IST would say it.

    `created_at` comes back from the database timezone-aware, but the entity
    dataclasses default to a naive `utcnow()`, so a row built in memory can be
    naive. A naive value is read as UTC rather than guessed at, which is what
    it is everywhere it is actually written.
    """
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(company_tz()).strftime("%d %b %Y")


async def _officer_names(session, ids: set) -> dict:
    """user id -> full name, for the "Registered By" column."""
    if not ids:
        return {}
    rows = (
        await session.execute(
            text("SELECT id, full_name FROM users WHERE id = ANY(:ids)"),
            {"ids": list(ids)},
        )
    ).all()
    return {row.id: row.full_name for row in rows}


def _too_many(count: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        detail=(
            f"That selection has more than {MAX_ROWS:,} records, which is too many "
            "for one spreadsheet. Narrow it with the date filter and export in "
            "parts — each file will then be complete for the range it covers."
        ),
    )


@router.get("/farmers/export")
async def export_farmers(
    _current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    use_case: Annotated[FarmerUseCase, Depends(get_farmer_use_case)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    district: Optional[str] = None,
    crop: Optional[str] = None,
    village: Optional[str] = None,
    taluk: Optional[str] = None,
    date_from: Optional[dt.date] = Query(default=None, description="First day to include (IST)."),
    date_to: Optional[dt.date] = Query(default=None, description="Last day to include (IST)."),
) -> StreamingResponse:
    """The farmer list, filtered exactly as the Field Network screen filters it."""
    farmers = []
    offset = 0
    while True:
        batch = await use_case.search_farmers(
            village=village, taluk=taluk, district=district, crop=crop,
            date_from=date_from, date_to=date_to,
            limit=PAGE_SIZE, offset=offset,
        )
        farmers.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
        if len(farmers) > MAX_ROWS:
            raise _too_many(len(farmers))

    # created_by is a UUID on the entity; the card on screen shows a name, so
    # the sheet must too. One query for the whole batch rather than a lookup
    # per row - a 2,000-row export should not be 2,000 round trips.
    names = await _officer_names(session, {f.created_by for f in farmers if f.created_by})

    headers = [
        "Name", "Phone", "Village", "Taluk", "District", "Crop",
        "Land (cents)", "Registered By", "Date Added",
    ]
    rows = [
        [
            f.name,
            f.phone,
            f.village,
            f.taluk,
            f.district,
            f.crop,
            f.cents,
            names.get(f.created_by, "—"),
            # Shown in IST, because the person reading it works in IST and
            # the date they filtered on was an IST date.
            _ist_date(f.created_at),
        ]
        for f in farmers
    ]

    buffer = _build_sheet(
        "Farmer Directory",
        headers,
        rows,
        _describe_filters([
            ("District", district), ("Crop", crop), ("Village", village),
            ("Taluk", taluk), ("Added from", date_from), ("Added to", date_to),
        ]),
    )
    filename = _filename("farmers", date_from, date_to, district or "", crop or "")
    return StreamingResponse(
        buffer,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/dealers/export")
async def export_dealers(
    _current_user: Annotated[object, Depends(require_role(Role.ADMIN, Role.MANAGER))],
    use_case: Annotated[DealerUseCase, Depends(get_dealer_use_case)],
    district: Optional[str] = None,
    status_filter: Optional[str] = None,
    date_from: Optional[dt.date] = Query(default=None, description="First day to include (IST)."),
    date_to: Optional[dt.date] = Query(default=None, description="Last day to include (IST)."),
) -> StreamingResponse:
    """The dealer list, filtered exactly as the Field Network screen filters it."""
    dealers = []
    offset = 0
    while True:
        batch = await use_case.search_dealers(
            district=district, status=status_filter,
            date_from=date_from, date_to=date_to,
            limit=PAGE_SIZE, offset=offset,
        )
        dealers.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
        if len(dealers) > MAX_ROWS:
            raise _too_many(len(dealers))

    headers = [
        "Shop Name", "Contact Person", "Phone", "Village", "Taluk", "District",
        "Status", "Date Added",
    ]
    rows = [
        [
            d.name,
            d.contact_person or "—",
            d.phone,
            d.village or "—",
            d.taluk or "—",
            d.district,
            d.status or "—",
            _ist_date(d.created_at),
        ]
        for d in dealers
    ]

    buffer = _build_sheet(
        "Dealer Directory",
        headers,
        rows,
        _describe_filters([
            ("District", district), ("Status", status_filter),
            ("Added from", date_from), ("Added to", date_to),
        ]),
    )
    filename = _filename("dealers", date_from, date_to, district or "", status_filter or "")
    return StreamingResponse(
        buffer,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
