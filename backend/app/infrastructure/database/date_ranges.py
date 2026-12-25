"""Turning a date the user picked into a range over a timestamp column.

WHY THIS EXISTS
---------------
`created_at` is `timestamptz` - stored as UTC. The person picking "Added
From 30/11/2026" in the browser means the 30th **in IST**, because that is
the day they worked. Building a naive `datetime.combine(date, time.min)` and
comparing it against a timestamptz makes Postgres read it as UTC, which puts
the window 5 hours 30 minutes out at both ends.

Measured on real rows:

    Filtering "30 November 2026" with the naive compare
      - DROPPED  a farmer registered 30 Nov 02:00 IST   (should be in)
      - INCLUDED a farmer registered 01 Dec 01:00 IST   (should be out)

For browsing that is a nuisance. For an export it is worse: a spreadsheet
headed "farmers registered in November" that quietly contains a December
registration and is missing a November one is exactly the kind of error
nobody catches, because the file looks complete.

HALF-OPEN, AND ON THE RAW COLUMN
--------------------------------
The range is `[start, end)` - inclusive at the bottom, exclusive at the top -
so the last instant of the day cannot be lost to rounding and the first
instant of the next day cannot leak in. The old `time.max` upper bound was
inclusive to .999999, which is a different way of saying "not quite the whole
day" and goes wrong on any column with more precision.

Both bounds are compared against the bare column, never
`created_at AT TIME ZONE ...`, so an index on `created_at` is still usable.
Wrapping the column in a function is how a filter like this quietly becomes a
sequential scan once the table is big.
"""

from __future__ import annotations

import datetime as dt
from typing import Optional

from app.infrastructure.config.company_time import company_tz


def day_start(day: dt.date) -> dt.datetime:
    """Midnight at the start of this day, in company time (IST)."""
    return dt.datetime.combine(day, dt.time.min, tzinfo=company_tz())


def day_after(day: dt.date) -> dt.datetime:
    """Midnight at the start of the NEXT day, in company time.

    This is the exclusive upper bound: `created_at < day_after(date_to)`
    includes everything that happened on `date_to` and nothing that happened
    after it.
    """
    return dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min, tzinfo=company_tz())


def apply_created_at_range(
    query,
    column,
    date_from: Optional[dt.date] = None,
    date_to: Optional[dt.date] = None,
):
    """Add the IST-correct `[from, to]` filter to a SQLAlchemy query.

    `date_to` is the last day the user wants INCLUDED, which is what the
    label "Added To" means to the person reading it.
    """
    if date_from:
        query = query.where(column >= day_start(date_from))
    if date_to:
        query = query.where(column < day_after(date_to))
    return query
