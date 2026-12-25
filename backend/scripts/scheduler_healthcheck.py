#!/usr/bin/env python3
"""Container healthcheck for the scheduler service.

Exits 0 when the scheduler is alive and not wedged, 1 otherwise, so
`docker compose ps` shows the scheduler as unhealthy instead of showing a
cheerfully "running" container that stopped doing anything hours ago.

Checks, in order:
  1. The heartbeat is fresh. The loop beats once a minute; more than five
     minutes of silence means the process is gone, hung, or cut off from
     the database.
  2. No job has been "started" for more than two hours without finishing.
     The heartbeat keeps beating during a stuck job, so it cannot catch
     this on its own.

Worth being plain about: an unhealthy container is a SIGNAL, not a cure.
Plain `docker compose` does not restart a container for failing its
healthcheck - it only reports it. Someone still has to look.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text  # noqa: E402

from app.infrastructure.database.session import AsyncSessionLocal  # noqa: E402

HEARTBEAT_MAX_AGE = timedelta(minutes=5)
JOB_MAX_RUNTIME = timedelta(hours=2)


async def check() -> list[str]:
    problems: list[str] = []
    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as s:
        row = (await s.execute(text("SELECT beat_at FROM scheduler_heartbeat WHERE id = 1"))).first()
        if row is None:
            problems.append("no heartbeat row")
        else:
            age = now - row[0]
            if age > HEARTBEAT_MAX_AGE:
                problems.append(f"heartbeat stale by {age}")

        stuck = (
            await s.execute(
                text(
                    "SELECT job, last_started_at FROM scheduler_job_run "
                    "WHERE last_started_at IS NOT NULL "
                    "  AND last_started_at > last_finished_at "
                    "  AND last_started_at < now() - CAST(:max_runtime AS interval)"
                ),
                # A timedelta, not a string: asyncpg types this parameter as
                # an interval from the cast and rejects '7200 seconds'.
                {"max_runtime": JOB_MAX_RUNTIME},
            )
        ).all()
        for job, started in stuck:
            problems.append(f"job {job} running since {started.isoformat()}")

    return problems


if __name__ == "__main__":
    try:
        found = asyncio.run(check())
    except Exception as exc:  # noqa: BLE001 - any failure here is unhealthy
        print(f"healthcheck failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    if found:
        for problem in found:
            print(problem, file=sys.stderr)
        sys.exit(1)
    print("scheduler ok")
