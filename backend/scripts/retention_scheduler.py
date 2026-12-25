#!/usr/bin/env python3
"""Job scheduler: fixed daily times and repeating intervals.

HISTORY

v1 slept until the next scheduled minute. Any job whose minute passed
while this process was down was skipped until the following day, silently.

v2 (22 Dec) added `scheduler_job_run` as the scheduler's memory, so a job
missed during a deploy runs when the process returns.

v3 (this file) prepares for a job that runs every few minutes alongside
the nightly ones. Four things had to change:

  1. INTERVALS. A job is now defined by either a fixed daily time
     (`at_utc`) or a repeat interval (`every`), never both.

  2. TIME LIMITS. Every job carries a `timeout`. A job that exceeds it is
     terminated - SIGTERM, then SIGKILL if it ignores that - and recorded
     as `timeout`. Before this, a job that hung hung forever, held its
     bookkeeping row in "started", and the healthcheck only noticed after
     two hours.

  3. CONCURRENCY. Jobs no longer run one after another. The nightly KPI
     recalculation can take many minutes, and under v2 a five-minute job
     would simply not run during it. Each job now runs as its own task,
     and a job is never started while its own previous run is still going.

  4. CATCH-UP WINDOWS. Catch-up is right for a data purge and wrong for a
     "good morning, here is your goal" message. Each daily job declares
     how late is too late via `catch_up_within`; past that the slot is
     recorded as `skipped` and never fires. An outage must not deliver
     breakfast reminders at eleven at night.

UNCHANGED ON PURPOSE

  * No retry. A job that fails is recorded with its error and waits for
    its next ordinary slot. Retrying a broken job every tick turns one
    failure into a hammering loop. `consecutive_failures` is the signal.
  * Catch-up reaches the most recent slot only. Two days down is one run,
    not two.
  * The heartbeat proves this process is alive, not that jobs succeed.
    scheduler_healthcheck.py checks both.

NOT HERE YET

No reminder job is configured. The machinery for a five-minute job is in
place and tested; adding the job itself is a separate, deliberate step.
"""
import asyncio
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Literal, Optional, Tuple

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text  # noqa: E402

from app.infrastructure.database.session import AsyncSessionLocal  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("scheduler")

DueState = Literal["run", "skip", "wait"]


@dataclass(frozen=True)
class Job:
    name: str
    script: str
    timeout: timedelta
    #: Fixed daily time, (hour, minute) UTC. Mutually exclusive with `every`.
    at_utc: Optional[Tuple[int, int]] = None
    #: Repeat interval, measured from the END of the previous run, so a slow
    #: job spreads out rather than stacking up.
    every: Optional[timedelta] = None
    #: How late a missed daily slot may still be run. None means always.
    #: Ignored for interval jobs, where "late" has no meaning.
    catch_up_within: Optional[timedelta] = None

    def __post_init__(self) -> None:
        if (self.at_utc is None) == (self.every is None):
            raise ValueError(f"{self.name}: set exactly one of at_utc or every")
        if self.at_utc is not None:
            hour, minute = self.at_utc
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(f"{self.name}: at_utc {self.at_utc} is not a valid time")
        if self.every is not None and self.every <= timedelta(0):
            raise ValueError(f"{self.name}: every must be positive")
        if self.timeout <= timedelta(0):
            raise ValueError(f"{self.name}: timeout must be positive")

    @property
    def is_interval(self) -> bool:
        return self.every is not None


# Times are UTC. IST is UTC+5:30.
#   00:30 IST = 19:00 UTC  KPI nightly recalculation
#   01:30 IST = 20:00 UTC  data stages (archive, thin snapshots, shrink photos)
#   02:00 IST = 02:00 IST  retention purge      -> 20:30 UTC
#   09:30 IST = 04:00 UTC  friendly goal reminders
JOBS = [
    Job(
        name="kpi_nightly",
        script="scripts/kpi_nightly_job.py",
        at_utc=(19, 0),
        timeout=timedelta(minutes=30),
        # Recalculated figures are welcome whenever they arrive, but a run
        # that starts after the next night's would be pointless.
        catch_up_within=timedelta(hours=12),
    ),
    Job(
        name="kpi_stage",
        script="scripts/kpi_stage_job.py",
        at_utc=(20, 0),
        timeout=timedelta(minutes=30),
        catch_up_within=timedelta(hours=12),
    ),
    Job(
        name="gps_retention",
        script="scripts/gps_retention_job.py",
        at_utc=(20, 30),
        timeout=timedelta(minutes=30),
        # No window. Deleting location history we promised to delete is
        # worth doing late; skipping it quietly is a broken promise.
        catch_up_within=None,
    ),
    Job(
        name="kpi_nudge",
        script="scripts/kpi_nudge_job.py",
        at_utc=(4, 0),
        timeout=timedelta(minutes=5),
        # The whole point of the window. 09:30 IST is a morning message.
        # After a long outage it must be dropped, not delivered at night.
        catch_up_within=timedelta(hours=2),
    ),
]

TICK_SECONDS = 30
HEARTBEAT_SECONDS = 60
#: Grace between SIGTERM and SIGKILL for a job over its time limit.
TERMINATE_GRACE_SECONDS = 10


def previous_scheduled_instant(job: Job, now: datetime) -> datetime:
    """The most recent moment a daily job was due, at or before `now`."""
    if job.at_utc is None:
        raise ValueError(f"{job.name} is an interval job and has no scheduled instant")
    hour, minute = job.at_utc
    today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return today if today <= now else today - timedelta(days=1)


def due_state(job: Job, now: datetime, last_finished: Optional[datetime]) -> DueState:
    """run it, skip this slot, or wait.

    The whole scheduling decision, as a pure function, so it can be tested
    without a database, a subprocess or the wall clock.
    """
    if job.is_interval:
        assert job.every is not None
        if last_finished is None:
            return "run"
        return "run" if now - last_finished >= job.every else "wait"

    slot = previous_scheduled_instant(job, now)
    if last_finished is not None and last_finished >= slot:
        return "wait"
    if job.catch_up_within is not None and now - slot > job.catch_up_within:
        return "skip"
    return "run"


async def _ensure_rows() -> None:
    """Register each job, seeded as already run.

    Seeded with last_finished_at = now() so a new job or a fresh database
    does not look a day overdue and fire on boot.
    """
    async with AsyncSessionLocal() as s:
        for job in JOBS:
            await s.execute(
                text(
                    "INSERT INTO scheduler_job_run (job, last_finished_at) "
                    "VALUES (:job, now()) ON CONFLICT (job) DO NOTHING"
                ),
                {"job": job.name},
            )
        await s.commit()


async def _last_finished(job: Job) -> Optional[datetime]:
    async with AsyncSessionLocal() as s:
        row = (
            await s.execute(
                text("SELECT last_finished_at FROM scheduler_job_run WHERE job = :job"),
                {"job": job.name},
            )
        ).first()
    return row[0] if row else None


async def _mark_started(job: Job) -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(
            text("UPDATE scheduler_job_run SET last_started_at = now() WHERE job = :job"),
            {"job": job.name},
        )
        await s.commit()


async def _mark_finished(job: Job, status: str, error: Optional[str]) -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(
            text(
                "UPDATE scheduler_job_run SET last_finished_at = now(), "
                "last_status = :status, last_error = :error, "
                "consecutive_failures = CASE WHEN :ok THEN 0 "
                "  ELSE consecutive_failures + 1 END "
                "WHERE job = :job"
            ),
            {
                "job": job.name,
                "status": status,
                "error": error,
                "ok": status in ("ok", "skipped"),
            },
        )
        await s.commit()


async def _mark_skipped(job: Job, slot: datetime) -> None:
    """Record a slot deliberately not run, so it stops looking due.

    Without this the loop would re-evaluate the same stale slot on every
    tick for the rest of the day and log about it each time.
    """
    logger.warning(
        "job_slot_skipped name=%s slot=%s reason=outside catch_up_within=%s",
        job.name, slot.isoformat(), job.catch_up_within,
    )
    await _mark_finished(job, "skipped", f"slot {slot.isoformat()} missed by more than {job.catch_up_within}")


async def _terminate(proc: asyncio.subprocess.Process, job: Job) -> None:
    """SIGTERM, then SIGKILL if it is still there.

    A job given no chance to clean up can leave a half-written file or an
    open transaction, so it gets the grace period first.
    """
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_SECONDS)
        logger.warning("job_terminated name=%s signal=SIGTERM", job.name)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
            logger.error("job_killed name=%s signal=SIGKILL", job.name)
        except ProcessLookupError:
            pass
    except ProcessLookupError:
        pass


async def _run(job: Job) -> None:
    logger.info("job_start name=%s script=%s timeout=%s", job.name, job.script, job.timeout)
    await _mark_started(job)
    status, error = "failed", None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            job.script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(), timeout=job.timeout.total_seconds()
            )
        except asyncio.TimeoutError:
            await _terminate(proc, job)
            status = "timeout"
            error = f"exceeded {job.timeout} and was terminated"
            stdout = b""
        else:
            output = (stdout or b"").decode("utf-8", "replace").strip()
            if proc.returncode == 0:
                status = "ok"
            else:
                # Keep the tail: a traceback ends with its cause.
                error = f"exit {proc.returncode}: {output[-2000:]}"
            if output:
                logger.info("job_output name=%s\n%s", job.name, output)
    except Exception as exc:  # noqa: BLE001 - a job must never kill the loop
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            await _mark_finished(job, status, error)
        except Exception as exc:  # noqa: BLE001
            # Losing the bookkeeping makes the job look due again next tick.
            logger.error("job_bookkeeping_failed name=%s error=%s", job.name, exc)
    logger.info("job_end name=%s status=%s error=%s", job.name, status, error)


async def heartbeat_loop() -> None:
    while True:
        try:
            async with AsyncSessionLocal() as s:
                await s.execute(text("UPDATE scheduler_heartbeat SET beat_at = now() WHERE id = 1"))
                await s.commit()
        except Exception as exc:  # noqa: BLE001
            logger.error("heartbeat_failed error=%s", exc)
        await asyncio.sleep(HEARTBEAT_SECONDS)


async def _ensure_rows_when_ready() -> None:
    """Wait for the database and the migration rather than dying.

    Observed on the 23 Dec deploy: this container starts alongside the
    backend, the backend's start.sh is what applies migrations, and the
    scheduler got there first - `relation "scheduler_job_run" does not
    exist`, the loop raised, the process exited, and only the restart
    policy brought it back. It recovered, but a scheduler should not need
    rescuing because the table is thirty seconds late.
    """
    attempt = 0
    while True:
        try:
            await _ensure_rows()
            return
        except Exception as exc:  # noqa: BLE001
            attempt += 1
            delay = min(60, 2 ** min(attempt, 6))
            logger.warning(
                "scheduler_not_ready attempt=%d retry_in=%ss error=%s", attempt, delay, exc
            )
            await asyncio.sleep(delay)


async def schedule_loop() -> None:
    await _ensure_rows_when_ready()
    logger.info(
        "Scheduler started: %d jobs, catch-up windows, per-job time limits, concurrent runs.",
        len(JOBS),
    )
    running: Dict[str, asyncio.Task] = {}
    while True:
        now = datetime.now(timezone.utc)
        for job in JOBS:
            task = running.get(job.name)
            if task is not None and not task.done():
                # Still going. A slow job delays only itself - this is what
                # stops a long nightly run from starving a frequent one.
                continue
            if task is not None:
                running.pop(job.name, None)

            try:
                last = await _last_finished(job)
            except Exception as exc:  # noqa: BLE001
                logger.error("due_check_failed name=%s error=%s", job.name, exc)
                continue

            state = due_state(job, now, last)
            if state == "skip":
                await _mark_skipped(job, previous_scheduled_instant(job, now))
            elif state == "run":
                if not job.is_interval:
                    late = (now - previous_scheduled_instant(job, now)).total_seconds()
                    if late > 120:
                        logger.warning(
                            "job_catching_up name=%s late_seconds=%.0f", job.name, late
                        )
                running[job.name] = asyncio.create_task(_run(job))
        await asyncio.sleep(TICK_SECONDS)


async def main() -> None:
    await asyncio.gather(schedule_loop(), heartbeat_loop())


if __name__ == "__main__":
    asyncio.run(main())
