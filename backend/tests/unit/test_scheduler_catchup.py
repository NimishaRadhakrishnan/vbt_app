"""The scheduler's scheduling decisions and its job runner.

v1 slept until the next scheduled minute, so a job due while the process
was down was skipped until the next day with nothing recorded. v2 added
catch-up. v3 added intervals, per-job time limits, concurrency and
catch-up windows.

Everything here is clock-independent: every `now` is explicit. A
scheduler tested against the real clock only tells you about the minute
the suite happened to run in.

The pure-function tests cover the decisions. The last section runs real
subprocesses, because a time limit that is never exercised against a
process that actually refuses to die is a comment, not a feature.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SCHEDULER_PATH = SCRIPTS / "retention_scheduler.py"


def _load_scheduler():
    spec = importlib.util.spec_from_file_location("retention_scheduler", SCHEDULER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


scheduler = _load_scheduler()
Job = scheduler.Job

# The retention purge: 20:30 UTC = 02:00 IST, no catch-up window.
PURGE = Job(
    name="gps_retention",
    script="scripts/gps_retention_job.py",
    at_utc=(20, 30),
    timeout=timedelta(minutes=30),
    catch_up_within=None,
)

# The morning goal message: 04:00 UTC = 09:30 IST, two-hour window.
NUDGE = Job(
    name="kpi_nudge",
    script="scripts/kpi_nudge_job.py",
    at_utc=(4, 0),
    timeout=timedelta(minutes=5),
    catch_up_within=timedelta(hours=2),
)

# The shape a reminder job will take. Not configured in JOBS yet.
EVERY_5 = Job(
    name="example_interval",
    script="scripts/kpi_nudge_job.py",
    every=timedelta(minutes=5),
    timeout=timedelta(minutes=2),
)


def _utc(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Job definition
# --------------------------------------------------------------------------

def test_a_job_must_be_either_daily_or_repeating():
    with pytest.raises(ValueError, match="exactly one"):
        Job(name="both", script="x.py", timeout=timedelta(minutes=1),
            at_utc=(4, 0), every=timedelta(minutes=5))
    with pytest.raises(ValueError, match="exactly one"):
        Job(name="neither", script="x.py", timeout=timedelta(minutes=1))


def test_a_job_must_have_a_positive_time_limit():
    """An unbounded job is how v2 let a hung process sit for hours."""
    with pytest.raises(ValueError, match="timeout must be positive"):
        Job(name="forever", script="x.py", at_utc=(4, 0), timeout=timedelta(0))


def test_an_impossible_clock_time_is_refused():
    with pytest.raises(ValueError, match="not a valid time"):
        Job(name="bad", script="x.py", at_utc=(25, 0), timeout=timedelta(minutes=1))


# --------------------------------------------------------------------------
# Daily jobs: slots and catch-up
# --------------------------------------------------------------------------

def test_previous_slot_is_today_once_the_hour_has_passed():
    assert scheduler.previous_scheduled_instant(PURGE, _utc(2026, 12, 22, 21, 0)) == \
        _utc(2026, 12, 22, 20, 30)


def test_previous_slot_is_yesterday_before_the_hour():
    assert scheduler.previous_scheduled_instant(PURGE, _utc(2026, 12, 22, 6, 0)) == \
        _utc(2026, 12, 21, 20, 30)


def test_a_job_missed_during_a_deploy_runs_when_the_process_returns():
    """The reason catch-up exists. 20:30 passed while the container rebuilt."""
    assert scheduler.due_state(PURGE, _utc(2026, 12, 22, 20, 52),
                               _utc(2026, 12, 21, 20, 30)) == "run"


def test_a_job_already_run_in_this_slot_is_not_run_again():
    assert scheduler.due_state(PURGE, _utc(2026, 12, 22, 21, 0),
                               _utc(2026, 12, 22, 20, 30)) == "wait"


def test_a_job_whose_slot_is_still_ahead_today_is_not_run_early():
    assert scheduler.due_state(PURGE, _utc(2026, 12, 22, 6, 0),
                               _utc(2026, 12, 21, 20, 31)) == "wait"


def test_two_days_down_still_means_one_run_not_two():
    now = _utc(2026, 12, 22, 21, 0)
    assert scheduler.due_state(PURGE, now, _utc(2026, 12, 19, 20, 31)) == "run"
    assert scheduler.due_state(PURGE, now, now) == "wait"


def test_a_freshly_seeded_job_does_not_fire_on_boot():
    now = _utc(2026, 12, 22, 21, 0)
    assert scheduler.due_state(PURGE, now, now) == "wait"


# --------------------------------------------------------------------------
# Catch-up windows
# --------------------------------------------------------------------------

def test_the_morning_message_is_caught_up_while_it_is_still_morning():
    """04:00 UTC slot, process back at 05:00 UTC - an hour late, still 10:30 IST."""
    assert scheduler.due_state(NUDGE, _utc(2026, 12, 22, 5, 0),
                               _utc(2026, 12, 21, 4, 0)) == "run"


def test_the_morning_message_is_skipped_not_sent_at_night():
    """The requirement in one test.

    Overnight outage, process back at 18:00 UTC = 23:30 IST. The 09:30
    slot is fourteen hours gone. Sending it now is worse than not sending
    it, so the slot is recorded as skipped.
    """
    assert scheduler.due_state(NUDGE, _utc(2026, 12, 22, 18, 0),
                               _utc(2026, 12, 21, 4, 0)) == "skip"


def test_the_window_boundary_is_inclusive():
    """Exactly at the limit still runs; a minute past does not."""
    slot = _utc(2026, 12, 22, 4, 0)
    yesterday = _utc(2026, 12, 21, 4, 0)
    assert scheduler.due_state(NUDGE, slot + timedelta(hours=2), yesterday) == "run"
    assert scheduler.due_state(NUDGE, slot + timedelta(hours=2, minutes=1), yesterday) == "skip"


def test_a_job_without_a_window_is_never_skipped():
    """The purge keeps a promise about deleting data. Late beats never."""
    assert scheduler.due_state(PURGE, _utc(2026, 12, 22, 20, 0),
                               _utc(2026, 12, 20, 20, 31)) == "run"


def test_the_configured_nudge_actually_has_a_window():
    """Guards the configuration, not just the mechanism."""
    nudge = next(j for j in scheduler.JOBS if j.name == "kpi_nudge")
    assert nudge.catch_up_within is not None, "the morning message must not be deliverable at night"
    assert nudge.catch_up_within <= timedelta(hours=4)


def test_the_configured_purge_has_no_window():
    purge = next(j for j in scheduler.JOBS if j.name == "gps_retention")
    assert purge.catch_up_within is None, "a retention purge must not be silently skipped"


# --------------------------------------------------------------------------
# Interval jobs
# --------------------------------------------------------------------------

def test_an_interval_job_runs_once_its_interval_has_elapsed():
    assert scheduler.due_state(EVERY_5, _utc(2026, 12, 22, 10, 5),
                               _utc(2026, 12, 22, 10, 0)) == "run"


def test_an_interval_job_waits_until_its_interval_has_elapsed():
    assert scheduler.due_state(EVERY_5, _utc(2026, 12, 22, 10, 3),
                               _utc(2026, 12, 22, 10, 0)) == "wait"


def test_an_interval_job_measures_from_the_end_of_the_previous_run():
    """So a slow run spreads the next one out instead of stacking up."""
    finished_late = _utc(2026, 12, 22, 10, 4)
    assert scheduler.due_state(EVERY_5, _utc(2026, 12, 22, 10, 6), finished_late) == "wait"
    assert scheduler.due_state(EVERY_5, _utc(2026, 12, 22, 10, 9), finished_late) == "run"


def test_an_interval_job_with_no_history_runs():
    assert scheduler.due_state(EVERY_5, _utc(2026, 12, 22, 10, 0), None) == "run"


def test_an_interval_job_down_for_hours_runs_once_not_once_per_missed_slot():
    now = _utc(2026, 12, 22, 14, 0)
    assert scheduler.due_state(EVERY_5, now, _utc(2026, 12, 22, 10, 0)) == "run"
    assert scheduler.due_state(EVERY_5, now, now) == "wait"


def test_an_interval_job_has_no_scheduled_instant():
    with pytest.raises(ValueError, match="interval job"):
        scheduler.previous_scheduled_instant(EVERY_5, _utc(2026, 12, 22, 10, 0))


# --------------------------------------------------------------------------
# Configuration sanity
# --------------------------------------------------------------------------

@pytest.mark.parametrize("job", scheduler.JOBS)
def test_every_configured_job_has_a_real_script(job):
    assert (SCRIPTS.parent / job.script).exists(), f"{job.name} points at a missing script"


@pytest.mark.parametrize("job", scheduler.JOBS)
def test_every_configured_job_has_a_time_limit(job):
    assert job.timeout > timedelta(0)


def test_job_names_are_unique():
    names = [j.name for j in scheduler.JOBS]
    assert len(names) == len(set(names)), "two jobs sharing a name would share one bookkeeping row"


def test_no_reminder_job_is_configured_yet():
    """Point 4 said prepare for it, not add it."""
    assert not any("remind" in j.name.lower() for j in scheduler.JOBS)


def test_tick_is_frequent_enough_to_notice_a_slot():
    assert scheduler.TICK_SECONDS <= 60


# --------------------------------------------------------------------------
# The runner: time limits and concurrency, against real processes
# --------------------------------------------------------------------------

@pytest.fixture
def job_scripts(tmp_path, monkeypatch):
    """Real scripts, and bookkeeping captured instead of written to the DB."""
    (tmp_path / "quick.py").write_text("print('quick done')\n")
    (tmp_path / "hangs.py").write_text("import time\ntime.sleep(300)\n")
    (tmp_path / "slow.py").write_text("import time\ntime.sleep(2)\nprint('slow done')\n")
    (tmp_path / "fails.py").write_text("import sys\nprint('bad')\nsys.exit(3)\n")
    (tmp_path / "ignores_sigterm.py").write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: None)\n"
        "print('ignoring', flush=True)\n"
        "time.sleep(300)\n"
    )

    recorded = []

    async def fake_started(job):
        recorded.append(("started", job.name))

    async def fake_finished(job, status, error):
        recorded.append(("finished", job.name, status, error))

    monkeypatch.setattr(scheduler, "_mark_started", fake_started)
    monkeypatch.setattr(scheduler, "_mark_finished", fake_finished)
    monkeypatch.setattr(scheduler, "TERMINATE_GRACE_SECONDS", 2)
    return tmp_path, recorded


def _job(tmp_path, script, timeout_seconds):
    return Job(
        name=script.replace(".py", ""),
        script=str(tmp_path / script),
        every=timedelta(minutes=5),
        timeout=timedelta(seconds=timeout_seconds),
    )


def test_a_successful_job_is_recorded_ok(job_scripts):
    tmp_path, recorded = job_scripts
    asyncio.run(scheduler._run(_job(tmp_path, "quick.py", 30)))
    assert ("finished", "quick", "ok", None) in recorded


def test_a_failing_job_records_its_exit_code(job_scripts):
    tmp_path, recorded = job_scripts
    asyncio.run(scheduler._run(_job(tmp_path, "fails.py", 30)))
    finished = [r for r in recorded if r[0] == "finished"][0]
    assert finished[2] == "failed"
    assert "exit 3" in finished[3]


def test_a_job_over_its_time_limit_is_stopped_and_recorded(job_scripts):
    """v2 would have waited 300 seconds. This gives up after one."""
    tmp_path, recorded = job_scripts
    started = datetime.now(timezone.utc)
    asyncio.run(scheduler._run(_job(tmp_path, "hangs.py", 1)))
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()

    finished = [r for r in recorded if r[0] == "finished"][0]
    assert finished[2] == "timeout"
    assert "exceeded" in finished[3]
    assert elapsed < 20, f"should have given up quickly, took {elapsed:.1f}s"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_job_that_ignores_sigterm_is_killed(job_scripts):
    """Terminate politely, then stop asking."""
    tmp_path, recorded = job_scripts
    started = datetime.now(timezone.utc)
    asyncio.run(scheduler._run(_job(tmp_path, "ignores_sigterm.py", 1)))
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()

    finished = [r for r in recorded if r[0] == "finished"][0]
    assert finished[2] == "timeout"
    assert elapsed < 20, f"SIGKILL should have ended it, took {elapsed:.1f}s"


# --------------------------------------------------------------------------
# The loop itself: a long job must not starve a frequent one
# --------------------------------------------------------------------------
#
# Testing _run concurrently would prove nothing - it was already awaitable
# in v2. What changed is the LOOP: v2 did `await _run(job)` inline, so a
# thirty-minute nightly job meant no five-minute job ran for thirty
# minutes. These drive schedule_loop and watch what it starts.


async def _until(predicate, timeout=5.0, interval=0.02):
    """Wait for a condition instead of sleeping a guessed duration.

    These loop tests originally slept a fixed 0.2s and asserted. That
    passed alone and failed under full-suite load, which is a flaky test,
    not a flaky scheduler - the loop had simply not ticked yet on a busy
    machine. Polling for the condition keeps the test honest (it still
    fails if the behaviour is wrong) and removes the dependence on how
    loaded the box is.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


@pytest.fixture
def fake_loop(monkeypatch):
    """schedule_loop with instant bookkeeping and scripted job durations."""
    events = []

    async def fake_ensure():
        return None

    async def fake_last_finished(job):
        return None  # everything always due

    def make_run(durations):
        async def fake_run(job):
            events.append(("start", job.name, asyncio.get_running_loop().time()))
            await asyncio.sleep(durations.get(job.name, 0))
            events.append(("end", job.name, asyncio.get_running_loop().time()))
        return fake_run

    monkeypatch.setattr(scheduler, "_ensure_rows_when_ready", fake_ensure)
    monkeypatch.setattr(scheduler, "_last_finished", fake_last_finished)
    monkeypatch.setattr(scheduler, "TICK_SECONDS", 0.05)
    return events, make_run, monkeypatch


def test_the_loop_starts_a_frequent_job_while_a_long_one_is_running(fake_loop):
    """The concurrency requirement, against the real loop."""
    events, make_run, monkeypatch = fake_loop
    long_job = Job(name="nightly", script="x.py", every=timedelta(minutes=5),
                   timeout=timedelta(minutes=60))
    short_job = Job(name="frequent", script="y.py", every=timedelta(seconds=0.001),
                    timeout=timedelta(minutes=1))
    monkeypatch.setattr(scheduler, "JOBS", [long_job, short_job])
    monkeypatch.setattr(scheduler, "_run", make_run({"nightly": 1.0, "frequent": 0.0}))

    async def go():
        task = asyncio.create_task(scheduler.schedule_loop())
        # Wait until the frequent job has completed at least once while
        # the long one is still running - that IS the assertion.
        await _until(lambda: any(e[:2] == ("end", "frequent") for e in events))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())

    nightly_start = next(e[2] for e in events if e[:2] == ("start", "nightly"))
    nightly_ends = [e for e in events if e[:2] == ("end", "nightly")]
    frequent_ends = [e for e in events if e[:2] == ("end", "frequent")]

    assert not nightly_ends, "the long job should still be running when we stopped"
    assert frequent_ends, "the frequent job never ran at all"
    assert any(e[2] > nightly_start for e in frequent_ends), \
        "the frequent job must complete WHILE the long one is still going"


def test_the_loop_never_starts_a_job_that_is_already_running(fake_loop):
    """Concurrency between jobs, not within one.

    Without this guard a slow job would be started again on every tick and
    pile up copies of itself against the same database.
    """
    events, make_run, monkeypatch = fake_loop
    slow = Job(name="slow", script="x.py", every=timedelta(seconds=0.001),
               timeout=timedelta(minutes=60))
    monkeypatch.setattr(scheduler, "JOBS", [slow])
    monkeypatch.setattr(scheduler, "_run", make_run({"slow": 1.0}))

    async def go():
        task = asyncio.create_task(scheduler.schedule_loop())
        await _until(lambda: any(e[:2] == ("start", "slow") for e in events))
        # Now give it many more ticks; a second start would be the bug.
        await asyncio.sleep(scheduler.TICK_SECONDS * 8)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())

    starts = [e for e in events if e[:2] == ("start", "slow")]
    assert len(starts) == 1, f"started {len(starts)} overlapping copies of one job"


def test_the_loop_records_a_skipped_slot_instead_of_reconsidering_it(fake_loop):
    """A skipped slot must be written down, or every tick re-evaluates it."""
    events, make_run, monkeypatch = fake_loop
    skipped = []

    async def fake_mark_skipped(job, slot):
        skipped.append((job.name, slot))

    # The slot has to be reliably OUTSIDE the window, and schedule_loop
    # reads the real clock - so it is derived from now, not hard-coded.
    # A fixed at_utc=(4, 0) made this test pass or fail depending on what
    # time of day the suite ran, which is precisely the bug these tests
    # exist to rule out.
    five_hours_ago = datetime.now(timezone.utc) - timedelta(hours=5)
    stale = Job(name="morning", script="x.py",
                at_utc=(five_hours_ago.hour, five_hours_ago.minute),
                timeout=timedelta(minutes=5), catch_up_within=timedelta(hours=1))
    monkeypatch.setattr(scheduler, "JOBS", [stale])
    monkeypatch.setattr(scheduler, "_run", make_run({}))
    monkeypatch.setattr(scheduler, "_mark_skipped", fake_mark_skipped)

    async def fake_last_finished(job):
        return datetime(2020, 1, 1, tzinfo=timezone.utc)  # ancient

    monkeypatch.setattr(scheduler, "_last_finished", fake_last_finished)

    async def go():
        task = asyncio.create_task(scheduler.schedule_loop())
        await _until(lambda: bool(skipped))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())

    assert skipped, "a slot outside its catch-up window must be recorded as skipped"
    assert not [e for e in events if e[0] == "start"], "a skipped slot must not run the job"
