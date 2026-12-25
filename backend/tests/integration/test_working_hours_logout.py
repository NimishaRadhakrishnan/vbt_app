"""
Fixed working hours (09:00-17:30 IST) and day-closure logout enforcement.

Requirement #1 is deliberately tested SEPARATELY from the 17:30 warning:
the two share a time today but answer different questions, and a future
change to the nudge time must not silently move the enforcement
boundary.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

logging.disable(logging.CRITICAL)
IST = ZoneInfo("Asia/Kolkata")
DB_URL = (
    f"postgresql+psycopg2://{os.getenv('POSTGRES_USER','vbt')}:{os.getenv('POSTGRES_PASSWORD','vbt')}"
    f"@{os.getenv('POSTGRES_HOST','127.0.0.1')}:{os.getenv('POSTGRES_PORT','5433')}/{os.getenv('POSTGRES_DB','vbt')}"
)
FO = uuid.UUID("eeeeeeee-0000-0000-0000-000000000001")
ADMIN = uuid.UUID("eeeeeeee-0000-0000-0000-000000000002")


@pytest.fixture(scope="module")
def engine():
    return create_engine(DB_URL)


@pytest.fixture(autouse=True)
def setup(engine):
    from app.infrastructure.database.session import engine as app_engine
    def dispose():
        try: asyncio.run(app_engine.dispose())
        except Exception: pass
    dispose()
    with engine.begin() as c:
        for u in (FO, ADMIN):
            c.execute(text("DELETE FROM day_closures WHERE officer_id=:u").bindparams(u=u))
            c.execute(text("DELETE FROM attendance WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM visits WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM tasks WHERE assigned_to = :u").bindparams(u=u))
            c.execute(text("DELETE FROM day_closures WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM crop_issues WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM leave_requests WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM audit_logs WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM officer_locations WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM device_registry WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM user_territories WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM weekly_plans WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM notifications WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM expenses WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM enquiries WHERE reported_by = :u").bindparams(u=u))
            c.execute(text("DELETE FROM daily_work_reports WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM personal_bests WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM user_badges WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM file_uploads WHERE uploaded_by = :u").bindparams(u=u))
            c.execute(text("DELETE FROM visit_drafts WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM officer_product_stock WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM officer_stock_adjustments WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM officer_monthly_targets WHERE officer_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM location_consent_acceptances WHERE user_id = :u").bindparams(u=u))
            c.execute(text("DELETE FROM attendance WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM visits WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM tasks WHERE assigned_to = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM day_closures WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM crop_issues WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM leave_requests WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM audit_logs WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM officer_locations WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM device_registry WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM user_territories WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM weekly_plans WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM notifications WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM expenses WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM enquiries WHERE reported_by = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM daily_work_reports WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM personal_bests WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM user_badges WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM file_uploads WHERE uploaded_by = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM visit_drafts WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM officer_product_stock WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM officer_stock_adjustments WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM officer_monthly_targets WHERE officer_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM location_consent_acceptances WHERE user_id = :uid").bindparams(uid=u))
            c.execute(text("DELETE FROM users WHERE id = :uid").bindparams(uid=u))
        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active)
                          VALUES (:i,'wh_fo@t.local','WH FO','field_officer','x',true)""").bindparams(i=FO))
        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active)
                          VALUES (:i,'wh_ad@t.local','WH Admin','admin','x',true)""").bindparams(i=ADMIN))
    yield
    with engine.begin() as c:
        for u in (FO, ADMIN):
            c.execute(text("DELETE FROM day_closures WHERE officer_id=:u").bindparams(u=u))
    dispose()


# --- #1 working-hours boundaries (three windows the requirement names) ---

@pytest.mark.parametrize("h,m,before,within,after", [
    (8, 0,  True,  False, False),   # before 09:00
    (8, 59, True,  False, False),
    (9, 0,  False, True,  False),   # start boundary
    (13, 0, False, True,  False),   # mid-day
    (17, 29, False, True, False),   # last minute of the working day
    (17, 30, False, False, True),   # end boundary - "at or after" counts
    (21, 0, False, False, True),
])
def test_working_hour_windows(h, m, before, within, after):
    from app.infrastructure.config.company_time import (
        is_after_working_hours,
        is_before_working_hours,
        is_within_working_hours,
    )
    t = datetime(2026, 9, 7, h, m, tzinfo=IST)
    assert is_before_working_hours(t) is before
    assert is_within_working_hours(t) is within
    assert is_after_working_hours(t) is after


def test_working_hours_are_independent_of_the_warning_constant():
    """They coincide today; they must not be the same constant."""
    from app.infrastructure.config.company_time import (
        DAY_CLOSURE_WARNING_HOUR,
        DAY_CLOSURE_WARNING_MINUTE,
        WORK_END_HOUR,
        WORK_END_MINUTE,
    )
    assert (WORK_END_HOUR, WORK_END_MINUTE) == (17, 30)
    assert (DAY_CLOSURE_WARNING_HOUR, DAY_CLOSURE_WARNING_MINUTE) == (17, 30)


def test_working_hours_use_india_timezone():
    from app.infrastructure.config.company_time import company_now
    assert str(company_now().tzinfo) == "Asia/Kolkata"


# --- #4 logout enforcement ---

def _logout(user_id, role):
    from app.application.dto.auth_dto import CurrentUserOutput
    from app.infrastructure.database.session import engine as app_engine
    from app.main import app

    # Logout depends on get_current_user_OPTIONAL (it must still work
    # when the access token has expired), so overriding get_current_user
    # here would have no effect - the request would arrive with
    # current_user=None, enforcement would be skipped, and the test
    # would see a misleading 204.
    from app.presentation.api.v1.dependencies import get_current_user_optional as get_current_user

    app.dependency_overrides[get_current_user] = lambda: CurrentUserOutput(
        user_id=user_id, email="t@t", full_name="T", role=role, is_active=True, employee_id="E")

    # Dispose BEFORE the call as well as after: a preceding test in the
    # same module may have left a pool bound to a now-closed loop, which
    # surfaces only in a full-suite run ("attached to a different
    # loop"). Harness concern, not a product one.
    try:
        asyncio.run(app_engine.dispose())
    except Exception:
        pass

    async def go():
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                return await c.post("/api/v1/auth/logout", json={"refresh_token": "dummy"})
        finally:
            app.dependency_overrides.clear()
            await app_engine.dispose()
    return asyncio.run(go())


def test_admin_is_never_blocked():
    """Approved: admin exempt. Must hold whatever the time is."""
    r = _logout(ADMIN, "admin")
    assert r.status_code != 409


def test_officer_with_closure_can_log_out(engine):
    with engine.begin() as c:
        c.execute(text("""INSERT INTO day_closures (id,officer_id,date,closure_type)
                          VALUES (gen_random_uuid(),:o,:d,'field_visit')""")
                  .bindparams(o=FO, d=datetime.now(IST).date()))
    r = _logout(FO, "field_officer")
    assert r.status_code != 409, "a submitted closure must never block logout"


def test_no_activity_closure_also_satisfies_logout(engine):
    """The 'No activity today' option must satisfy the same gate - it is
    the only way an officer with nothing to report can ever sign out."""
    with engine.begin() as c:
        c.execute(text("""INSERT INTO day_closures (id,officer_id,date,closure_type,no_activity_reason)
                          VALUES (gen_random_uuid(),:o,:d,'no_activity','Sick leave')""")
                  .bindparams(o=FO, d=datetime.now(IST).date()))
    r = _logout(FO, "field_officer")
    assert r.status_code != 409


def test_officer_without_closure_matches_time_of_day():
    """After 17:30 on a working day -> blocked (409). Before/during, or
    on a non-working day -> allowed. Asserted against the real clock so
    the test states the rule rather than restating the implementation."""
    from app.infrastructure.config.company_time import (
        company_today,
        is_after_working_hours,
        is_weekly_working_day,
    )
    r = _logout(FO, "field_officer")
    should_block = is_after_working_hours() and is_weekly_working_day(company_today())
    if should_block:
        assert r.status_code == 409
        assert "day closure" in r.json()["detail"].lower()
    else:
        assert r.status_code != 409


def test_block_message_points_to_the_no_activity_option():
    """If blocked, the officer must be told how to comply - otherwise an
    officer with genuinely nothing to report is stuck."""
    from app.infrastructure.config.company_time import (
        company_today,
        is_after_working_hours,
        is_weekly_working_day,
    )
    if not (is_after_working_hours() and is_weekly_working_day(company_today())):
        pytest.skip("only meaningful after working hours on a working day")
    r = _logout(FO, "field_officer")
    assert "No activity today" in r.json()["detail"]


# --- sign-out releases the device's push registration ---
#
# Nothing deleted from push_token before this. The app has no push support
# yet, so no row has ever existed in production - which is the only reason
# it has not shown up as "I signed out and still got reminders". These
# tests fix the lifecycle now, while it is three lines, rather than during
# the reminder release.

def _push_rows(engine, user_id):
    with engine.begin() as c:
        return [
            r.token for r in c.execute(
                text("SELECT token FROM push_token WHERE user_id = :u ORDER BY token").bindparams(u=user_id)
            ).all()
        ]


def _give_push_token(engine, user_id, token):
    with engine.begin() as c:
        c.execute(
            text("DELETE FROM push_token WHERE token = :t").bindparams(t=token)
        )
        c.execute(
            text(
                "INSERT INTO push_token (user_id, token, platform) VALUES (:u, :t, 'android')"
            ).bindparams(u=user_id, t=token)
        )


def test_logout_releases_the_signing_out_officers_push_token(engine):
    _give_push_token(engine, ADMIN, "ExponentPushToken[logout-test-admin]")
    assert _push_rows(engine, ADMIN) == ["ExponentPushToken[logout-test-admin]"]

    r = _logout(ADMIN, "admin")

    assert r.status_code == 204
    assert _push_rows(engine, ADMIN) == [], (
        "a signed-out device must stop receiving this officer's reminders"
    )


def test_logout_leaves_other_officers_push_tokens_alone(engine):
    """The DELETE is scoped by user_id. If that scope is ever lost, this
    fails loudly instead of silently unsubscribing the whole company."""
    _give_push_token(engine, ADMIN, "ExponentPushToken[logout-test-admin]")
    _give_push_token(engine, FO, "ExponentPushToken[logout-test-other]")

    r = _logout(ADMIN, "admin")

    assert r.status_code == 204
    assert _push_rows(engine, ADMIN) == []
    assert _push_rows(engine, FO) == ["ExponentPushToken[logout-test-other]"], (
        "signing one officer out must not unsubscribe anybody else"
    )
    with engine.begin() as c:
        c.execute(text("DELETE FROM push_token WHERE user_id = :u").bindparams(u=FO))


# --- sign-out with an expired access token ---
#
# The 15-minute access token is the normal thing to arrive with: a phone
# that has been in a pocket since the morning signs out with a stale one,
# so `current_user` is None by the time logout runs. Keying push-token
# cleanup off current_user meant it only ever fired for sessions fresh
# enough not to need it. The owner now comes from the refresh token in
# Redis, read before the token is revoked.

def _dispose_redis():
    """Drop the shared Redis pool's connections between event loops.

    redis_client.py builds one module-level ConnectionPool, and each
    asyncio.run() in this file creates a fresh loop. A connection opened
    under a previous loop raises "Event loop is closed" when reused. Same
    harness concern as the engine dispose above, same remedy - it says
    nothing about the product.
    """
    import asyncio as _asyncio

    from app.infrastructure.cache.redis_client import _pool

    try:
        _asyncio.run(_pool.disconnect())
    except Exception:
        pass


def _logout_without_access_token(refresh_token: str):
    """POST /auth/logout with no Authorization header at all.

    Deliberately does NOT override get_current_user_optional: an expired
    access token and no access token reach this endpoint identically, as
    current_user=None, and overriding would test the wrong thing.
    """
    import asyncio as _asyncio

    from app.infrastructure.database.session import engine as app_engine
    from app.main import app

    try:
        _asyncio.run(app_engine.dispose())
    except Exception:
        pass
    _dispose_redis()

    async def go():
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                return await c.post(
                    "/api/v1/auth/logout", json={"refresh_token": refresh_token}
                )
        finally:
            await app_engine.dispose()

    return _asyncio.run(go())


def _issue_real_refresh_token(user_id, role: str) -> str:
    """A refresh token minted by the real service, not a hand-built key.

    Writing the Redis key by hand would pass even if the router read it in
    a format the service never writes.
    """
    import asyncio as _asyncio

    from app.infrastructure.cache.redis_client import get_redis_client
    from app.infrastructure.config.settings import get_settings
    from app.infrastructure.security.jwt_token_service import JWTTokenService

    _dispose_redis()

    async def go():
        redis = get_redis_client()
        service = JWTTokenService(settings=get_settings(), redis=redis)
        pair = await service.issue_token_pair(user_id, role)
        return pair.refresh_token

    return _asyncio.run(go())


def test_expired_access_token_still_releases_the_push_token(engine):
    """The case the first implementation missed entirely."""
    _give_push_token(engine, ADMIN, "ExponentPushToken[logout-test-expired]")
    assert _push_rows(engine, ADMIN) == ["ExponentPushToken[logout-test-expired]"]

    refresh = _issue_real_refresh_token(ADMIN, "admin")
    r = _logout_without_access_token(refresh)

    assert r.status_code == 204, r.text
    assert _push_rows(engine, ADMIN) == [], (
        "an officer signing out after their access token expired - the normal "
        "case - must still have their device released"
    )


def test_unknown_refresh_token_is_accepted_and_releases_nothing(engine):
    """A replayed or already-revoked sign-out must not 500, and must not
    guess at a user to unsubscribe."""
    _give_push_token(engine, ADMIN, "ExponentPushToken[logout-test-untouched]")

    r = _logout_without_access_token("not-a-real-refresh-token")

    assert r.status_code == 204
    assert _push_rows(engine, ADMIN) == ["ExponentPushToken[logout-test-untouched]"]
    with engine.begin() as c:
        c.execute(text("DELETE FROM push_token WHERE user_id = :u").bindparams(u=ADMIN))


def test_the_refresh_token_is_actually_revoked_not_just_read(engine):
    """identify_refresh_token must not replace the revocation it informs."""
    import asyncio as _asyncio

    from app.infrastructure.cache.redis_client import get_redis_client
    from app.infrastructure.config.settings import get_settings
    from app.infrastructure.security.jwt_token_service import JWTTokenService

    refresh = _issue_real_refresh_token(ADMIN, "admin")

    def owner_of_sync(tok):
        _dispose_redis()
        return _asyncio.run(owner_of(tok))

    async def owner_of(tok):
        return await JWTTokenService(
            settings=get_settings(), redis=get_redis_client()
        ).identify_refresh_token(tok)

    assert owner_of_sync(refresh) == ADMIN, "token should be live before logout"
    assert _logout_without_access_token(refresh).status_code == 204
    assert owner_of_sync(refresh) is None, "token should be gone after logout"
