from __future__ import annotations

import os

# Settings are validated at import time (required fields: jwt_secret_key,
# postgres_password), so test-only defaults must exist before any app module
# is imported. This runs once per test session via pytest's collection of
# conftest.py before test modules.
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("POSTGRES_PASSWORD", "test-password")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("ODOMETER_REQUIRED", "false")


# --- Async connection-pool isolation between tests ---
#
# The app's async SQLAlchemy engine and the async Redis client each
# cache a connection pool bound to whichever event loop first used
# them. Tests that call the ASGI app via asyncio.run() get a NEW loop
# each time, so the second such test inherits a pool tied to a closed
# loop and fails with "attached to a different loop" / "Event loop is
# closed".
#
# The symptom is nasty because it is order-dependent: the tests pass
# individually and fail in a full run, which reads as flakiness rather
# than a harness defect.
#
# Disposing both around every test makes each one self-contained. This
# is a TEST concern only - production runs a single long-lived loop and
# benefits from pool reuse, so nothing here changes app behaviour.
import asyncio as _asyncio

import pytest as _pytest


import pytest_asyncio

async def _dispose_async_pools() -> None:
    try:
        from app.infrastructure.database.session import engine as _engine
        await _engine.dispose()
    except Exception:
        pass
    try:
        from app.infrastructure.cache import redis_client as _rc
        await _rc._pool.disconnect()
    except Exception:
        pass


@pytest_asyncio.fixture(autouse=True, loop_scope="function")
async def _isolate_async_pools():
    await _dispose_async_pools()
    yield
    await _dispose_async_pools()


# --- Async DB session for tests that exercise repository/service code ---
#
# The existing suite drives the app through HTTP. Some logic - the stock
# ledger's balance arithmetic and its database constraints in particular
# - is better tested directly against a session, because the thing under
# test is an invariant of the data, not the shape of a response.
#
# Function-scoped and rolled back at teardown so tests stay independent
# of each other and of the seeded demo data.
@pytest_asyncio.fixture(loop_scope="function")
async def db_session():
    from app.infrastructure.database.session import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.rollback()


# --- Officers must not leak between test modules ---
#
# Several modules create field officers and never remove them. The
# officers survive the module, and `POST /kpi/statements/close`
# correctly refuses to close a period while active officers have no
# sales figures - so test_kpi_statements::test_full_lifecycle fails, not
# because anything is broken, but because of who else ran first. The
# same pollution made four autofeed tests pass alone and fail in a full
# run.
#
# Fixing eight fixtures individually would fix it until the ninth is
# written. This retires every non-seed officer after each module
# instead, so a module can only ever see officers it created itself.
#
# Soft-deleted, not deleted: the rows are referenced by tasks, visits
# and orders those tests also created, and altering a foreign key to
# make a DELETE succeed is exactly the mistake that produced the v4
# cancellation bug. `is_deleted = true` is how the product retires a
# departed officer, and it is what the KPI close check filters on.
import pytest as _pytest_for_cleanup  # noqa: E402


def _retire_leftover_officers() -> None:
    import os as _os

    import psycopg2  # imported lazily: only the cleanup path needs it

    dsn = (
        f"host={_os.getenv('POSTGRES_HOST', '127.0.0.1')} "
        f"port={_os.getenv('POSTGRES_PORT', '5432')} "
        f"dbname={_os.getenv('POSTGRES_DB', 'vbt')} "
        f"user={_os.getenv('POSTGRES_USER', 'vbt')} "
        f"password={_os.getenv('POSTGRES_PASSWORD', 'test-password')}"
    )
    try:
        with psycopg2.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users SET is_deleted = true
                    WHERE is_deleted = false
                      AND role = 'field_officer'
                      AND email NOT LIKE '%@vishakan.com'
                    """
                )
    except Exception:
        # Cleanliness is best-effort. A failure here must not turn a
        # passing module into an error.
        pass


@_pytest_for_cleanup.fixture(scope="module", autouse=True)
def _retire_officers_after_module():
    yield
    _retire_leftover_officers()
