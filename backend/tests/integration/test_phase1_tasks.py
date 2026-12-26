"""Phase 1: task types, privacy, diary notes - and nothing else moved.

The two things this file exists to prove, above the feature itself:

  1. the phone app in officers' hands today keeps working unchanged
  2. adding no-review tasks does not move anybody's score

Everything else is who-is-refused. Private tasks answer 404 rather than
403 on every endpoint, so the tests assert 404 - a 403 would confirm the
task exists, which is most of what is being kept private.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import date, time, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

logging.disable(logging.CRITICAL)

DB_URL = (
    f"postgresql+psycopg2://{os.getenv('POSTGRES_USER','vbt')}:{os.getenv('POSTGRES_PASSWORD','vbt')}"
    f"@{os.getenv('POSTGRES_HOST','127.0.0.1')}:{os.getenv('POSTGRES_PORT','5433')}/{os.getenv('POSTGRES_DB','vbt')}"
)

MD = uuid.UUID("cccc0000-0000-0000-0000-00000000000a")        # admin, keeps the diary
ADMIN2 = uuid.UUID("cccc0000-0000-0000-0000-00000000000b")    # a different admin
HR = uuid.UUID("cccc0000-0000-0000-0000-00000000000c")
MGR = uuid.UUID("cccc0000-0000-0000-0000-00000000000d")
OFF = uuid.UUID("cccc0000-0000-0000-0000-00000000000e")       # reports to MGR
OTHER = uuid.UUID("cccc0000-0000-0000-0000-00000000000f")     # unrelated officer

USERS = (MD, ADMIN2, HR, MGR, OFF, OTHER)
ROLE_OF = {MD: "admin", ADMIN2: "admin", HR: "hr", MGR: "manager",
           OFF: "field_officer", OTHER: "field_officer"}

TOMORROW = date.today() + timedelta(days=2)


@pytest.fixture(scope="module")
def engine():
    return create_engine(DB_URL)


def _wipe(c):
    for u in USERS:
        c.execute(text("DELETE FROM diary_notes WHERE owner_id = :u").bindparams(u=u))
    c.execute(text(
        "DELETE FROM tasks WHERE assigned_to = ANY(:u) OR assigned_by = ANY(:u)"
    ).bindparams(u=list(USERS)))
    for u in USERS:
        c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))


@pytest.fixture(autouse=True)
def world(engine):
    from app.infrastructure.database.session import engine as app_engine

    def dispose():
        try:
            asyncio.run(app_engine.dispose())
        except Exception:
            pass

    dispose()
    with engine.begin() as c:
        _wipe(c)

        def add(uid, email, role, manager=None):
            c.execute(text(
                "INSERT INTO users (id,email,full_name,role,hashed_password,"
                "is_active,is_deleted,manager_id) "
                "VALUES (:i,:e,:n,:r,'x',true,false,:m)"
            ).bindparams(i=uid, e=email, n=email.split("@")[0], r=role, m=manager))

        add(MD, "p1_md@t.local", "admin")
        add(ADMIN2, "p1_admin2@t.local", "admin")
        add(HR, "p1_hr@t.local", "hr")
        add(MGR, "p1_mgr@t.local", "manager")
        add(OFF, "p1_off@t.local", "field_officer", manager=MGR)
        add(OTHER, "p1_other@t.local", "field_officer")
    yield
    with engine.begin() as c:
        _wipe(c)
    dispose()


def call(user_id, method, path, json=None):
    from app.application.dto.auth_dto import CurrentUserOutput
    from app.infrastructure.database.session import engine as app_engine
    from app.main import app
    from app.presentation.api.v1.dependencies import get_current_user

    app.dependency_overrides[get_current_user] = lambda: CurrentUserOutput(
        user_id=user_id, email="t@t", full_name="T", role=ROLE_OF[user_id],
        is_active=True, employee_id="E",
    )
    try:
        asyncio.run(app_engine.dispose())
    except Exception:
        pass

    async def go():
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                return await c.request(method, path, json=json)
        finally:
            app.dependency_overrides.clear()
            await app_engine.dispose()

    return asyncio.run(go())


def _make_task(actor, **over):
    body = {"title": "A task", "description": "d", "assigned_to": str(OFF),
            "due_date": str(TOMORROW)}
    body.update(over)
    return call(actor, "POST", "/api/v1/tasks", json=body)


# ==========================================================================
# The installed phone app must keep working, unchanged
# ==========================================================================
#
# These three requests are exactly what the build in officers' hands
# sends today: no task_type, no priority, no due_time, nothing new.

def test_the_old_apps_create_payload_still_works(world):
    r = _make_task(MGR)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["task_type"] == "general"
    assert body["priority"] == "normal"
    assert body["requires_review"] is True
    assert body["is_private"] is False


def test_the_old_apps_list_request_still_works(world):
    _make_task(MGR)
    r = call(OFF, "GET", "/api/v1/tasks")
    assert r.status_code == 200, r.text
    assert len(r.json()) >= 1


def test_the_old_apps_start_and_submit_still_work(world):
    task_id = _make_task(MGR).json()["id"]
    start = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "in_progress"})
    assert start.status_code == 200, start.text
    submit = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status",
                  json={"status": "pending_review"})
    assert submit.status_code == 200, submit.text
    # A review-required task still goes to pending_review, not done.
    assert submit.json()["status"] == "pending_review"


def test_a_review_required_task_still_cannot_be_marked_done_directly(world):
    task_id = _make_task(MGR).json()["id"]
    r = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 400, r.text


# ==========================================================================
# requires_review
# ==========================================================================

def test_an_order_placement_task_defaults_to_high_and_no_review(world):
    r = _make_task(MGR, task_type="order_placement", title="Place the urea order")
    assert r.status_code == 201, r.text
    assert r.json()["priority"] == "high"
    assert r.json()["requires_review"] is False


def test_the_assignee_completes_a_no_review_task_directly(world):
    task_id = _make_task(MGR, task_type="order_placement").json()["id"]
    r = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"
    assert r.json()["completed_at"] is not None
    assert r.json()["reviewed_by"] is None, "nobody reviewed it; the record must not say otherwise"


def test_the_old_app_sending_pending_review_on_a_no_review_task_means_done(world):
    """The installed build knows nothing about requires_review."""
    task_id = _make_task(MGR, task_type="document").json()["id"]
    r = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "pending_review"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"


def test_a_no_review_task_cannot_be_reviewed(world):
    task_id = _make_task(MGR, task_type="order_placement").json()["id"]
    call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/review", json={"approve": True})
    assert r.status_code == 400, r.text


def test_the_creator_may_override_review_on_an_order(world):
    r = _make_task(MGR, task_type="order_placement", requires_review=True)
    assert r.status_code == 201
    assert r.json()["requires_review"] is True


def test_a_diary_task_may_never_require_review(world):
    r = _make_task(MD, task_type="diary", requires_review=True)
    assert r.status_code == 400, r.text


# ==========================================================================
# Privacy: 404, not 403, everywhere
# ==========================================================================

def _private_task():
    return _make_task(MD, is_private=True, title="Board matter", assigned_to=str(MD)).json()["id"]


@pytest.mark.parametrize("who", [ADMIN2, HR, MGR, OTHER])
def test_a_private_task_is_invisible_in_detail(world, who):
    task_id = _private_task()
    r = call(who, "GET", f"/api/v1/tasks/{task_id}")
    assert r.status_code == 404, f"{ROLE_OF[who]} saw it: {r.text}"


@pytest.mark.parametrize("who", [ADMIN2, HR, MGR, OTHER])
def test_a_private_task_is_absent_from_lists(world, who):
    task_id = _private_task()
    r = call(who, "GET", "/api/v1/tasks")
    assert r.status_code == 200
    assert task_id not in {t["id"] for t in r.json()}


def test_another_admin_cannot_delete_a_private_task(world):
    task_id = _private_task()
    r = call(ADMIN2, "DELETE", f"/api/v1/admin/tasks/{task_id}")
    assert r.status_code == 404, r.text


def test_another_admin_cannot_note_on_a_private_task(world):
    task_id = _private_task()
    r = call(ADMIN2, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "hello"})
    assert r.status_code == 404, r.text


def test_another_admin_cannot_add_themselves_as_a_watcher(world):
    task_id = _private_task()
    r = call(ADMIN2, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(ADMIN2)})
    assert r.status_code == 404, r.text


def test_the_creator_sees_their_own_private_task(world):
    task_id = _private_task()
    assert call(MD, "GET", f"/api/v1/tasks/{task_id}").status_code == 200


def test_a_watcher_can_see_a_private_task_and_add_a_note(world):
    task_id = _private_task()
    added = call(MD, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(MGR)})
    assert added.status_code == 201, added.text

    assert call(MGR, "GET", f"/api/v1/tasks/{task_id}").status_code == 200
    note = call(MGR, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "noted"})
    assert note.status_code == 201, note.text


def test_a_watcher_cannot_edit_or_cancel(world):
    """Read and comment. That is the whole of a watcher's power."""
    task_id = _private_task()
    call(MD, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(MGR)})

    edit = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}", json={"title": "Changed"})
    assert edit.status_code == 403, edit.text
    cancel = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status",
                  json={"status": "cancelled", "cancellation_reason": "no"})
    assert cancel.status_code == 403, cancel.text


def test_a_watcher_can_remove_themselves(world):
    task_id = _private_task()
    call(MD, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(MGR)})
    r = call(MGR, "DELETE", f"/api/v1/tasks/{task_id}/watchers/{MGR}")
    assert r.status_code == 200, r.text
    assert call(MGR, "GET", f"/api/v1/tasks/{task_id}").status_code == 404


def test_only_the_creator_can_change_privacy(world):
    task_id = _make_task(MD, assigned_to=str(OFF)).json()["id"]
    assert call(ADMIN2, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"is_private": True}).status_code == 403
    assert call(MD, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"is_private": True}).status_code == 200


def test_a_dealer_or_farmer_cannot_be_a_watcher(world, engine):
    dealer_user = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO users (id,email,full_name,role,hashed_password,is_active,is_deleted)"
            " VALUES (:i,'p1_dealer@t.local','D','dealer','x',true,false)"
        ).bindparams(i=dealer_user))
    task_id = _make_task(MGR).json()["id"]
    r = call(MGR, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(dealer_user)})
    with engine.begin() as c:
        c.execute(text("DELETE FROM users WHERE id = :i").bindparams(i=dealer_user))
    assert r.status_code == 400, r.text


def test_an_inactive_user_cannot_be_assigned(world, engine):
    with engine.begin() as c:
        c.execute(text("UPDATE users SET is_active = false WHERE id = :u").bindparams(u=OTHER))
    r = _make_task(MD, assigned_to=str(OTHER))
    assert r.status_code == 400, r.text


# ==========================================================================
# Deadlines
# ==========================================================================

def test_the_assignees_manager_cannot_move_a_deadline_an_admin_set(world):
    task_id = _make_task(MD).json()["id"]           # created by an admin
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}",
             json={"due_date": str(TOMORROW + timedelta(days=5))})
    assert r.status_code == 403, r.text


def test_the_assignees_manager_can_move_a_deadline_they_set(world):
    task_id = _make_task(MGR).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}",
             json={"due_date": str(TOMORROW + timedelta(days=5))})
    assert r.status_code == 200, r.text


def test_a_deadline_change_is_recorded_with_old_and_new(world):
    task_id = _make_task(MGR).json()["id"]
    new_date = TOMORROW + timedelta(days=5)
    call(MGR, "PATCH", f"/api/v1/tasks/{task_id}", json={"due_date": str(new_date)})
    history = call(MGR, "GET", f"/api/v1/tasks/{task_id}").json()["history"]
    deadline_events = [e for e in history if e["event_type"] == "deadline"]
    assert deadline_events, "a deadline change must be in the history"
    assert str(TOMORROW) in deadline_events[0]["old_value"]
    assert str(new_date) in deadline_events[0]["new_value"]


def test_only_the_creator_can_move_a_private_tasks_deadline(world):
    task_id = _private_task()
    call(MD, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(MGR)})
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}",
             json={"due_date": str(TOMORROW + timedelta(days=3))})
    assert r.status_code == 403, r.text


def test_a_due_time_makes_a_task_overdue_before_midnight(world, engine):
    task_id = _make_task(MGR, due_time="00:01").json()["id"]
    with engine.begin() as c:
        c.execute(text("UPDATE tasks SET due_date = CURRENT_DATE WHERE id = :t")
                  .bindparams(t=uuid.UUID(task_id)))
    r = call(MGR, "GET", f"/api/v1/tasks/{task_id}")
    assert r.json()["is_overdue"] is True


def test_without_a_due_time_a_task_due_today_is_not_overdue(world, engine):
    """Unchanged behaviour: an existing task is late only after the day ends."""
    task_id = _make_task(MGR).json()["id"]
    with engine.begin() as c:
        c.execute(text("UPDATE tasks SET due_date = CURRENT_DATE WHERE id = :t")
                  .bindparams(t=uuid.UUID(task_id)))
    assert call(MGR, "GET", f"/api/v1/tasks/{task_id}").json()["is_overdue"] is False


# ==========================================================================
# The creator can always cancel their own task
# ==========================================================================

def test_a_manager_can_cancel_their_own_diary_task_without_a_reason(world):
    """v4 let only an admin act on their own task, which would have left
    a manager unable to drop their own diary entry."""
    task_id = _make_task(MGR, task_type="diary", assigned_to=str(MGR)).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "cancelled"})
    assert r.status_code == 200, r.text


def test_that_cancellation_records_the_default_reason(world, engine):
    task_id = _make_task(MGR, task_type="diary", assigned_to=str(MGR)).json()["id"]
    call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "cancelled"})
    with engine.begin() as c:
        row = c.execute(text("SELECT cancellation_reason FROM tasks WHERE id = :t")
                        .bindparams(t=uuid.UUID(task_id))).first()
    assert row.cancellation_reason == "No longer needed"


def test_a_non_diary_task_still_needs_a_real_reason(world):
    task_id = _make_task(MGR, assigned_to=str(MGR)).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "cancelled"})
    assert r.status_code == 400, r.text


# ==========================================================================
# Diary notes
# ==========================================================================

@pytest.mark.parametrize("who", [OFF, HR])
def test_officers_and_hr_cannot_use_the_diary(world, who):
    r = call(who, "POST", "/api/v1/diary-notes", json={"text": "mine"})
    assert r.status_code == 403, r.text
    assert call(who, "GET", "/api/v1/diary-notes").status_code == 403


def test_a_note_without_a_date_stays_an_open_note(world):
    r = call(MD, "POST", "/api/v1/diary-notes", json={"text": "Ask about the rate card"})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "open"
    assert r.json()["task_id"] is None


def test_a_note_with_a_date_becomes_a_private_task(world):
    r = call(MD, "POST", "/api/v1/diary-notes",
             json={"text": "Place the seed order", "due_date": str(TOMORROW)})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "converted"
    task_id = r.json()["task_id"]
    assert task_id

    detail = call(MD, "GET", f"/api/v1/tasks/{task_id}").json()
    assert detail["is_private"] is True
    assert detail["requires_review"] is False


def test_another_admin_cannot_see_the_mds_notes(world):
    call(MD, "POST", "/api/v1/diary-notes", json={"text": "private thought"})
    assert call(ADMIN2, "GET", "/api/v1/diary-notes").json() == []


def test_another_admin_cannot_read_a_note_by_id(world):
    note_id = call(MD, "POST", "/api/v1/diary-notes", json={"text": "x"}).json()["id"]
    r = call(ADMIN2, "PATCH", f"/api/v1/diary-notes/{note_id}", json={"text": "tampered"})
    assert r.status_code == 404, r.text


def test_creating_the_same_note_twice_makes_one_note(world):
    """The double tap."""
    body = {"text": "Call the supplier", "client_request_id": "tap-1"}
    first = call(MD, "POST", "/api/v1/diary-notes", json=body)
    second = call(MD, "POST", "/api/v1/diary-notes", json=body)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["idempotent_replay"] is True
    assert len(call(MD, "GET", "/api/v1/diary-notes").json()) == 1


def test_creating_a_dated_note_twice_makes_one_task(world):
    body = {"text": "Order urea", "due_date": str(TOMORROW), "client_request_id": "tap-2"}
    first = call(MD, "POST", "/api/v1/diary-notes", json=body)
    second = call(MD, "POST", "/api/v1/diary-notes", json=body)
    assert first.json()["task_id"] == second.json()["task_id"]


def test_converting_twice_makes_one_task(world):
    note_id = call(MD, "POST", "/api/v1/diary-notes", json={"text": "Follow up"}).json()["id"]
    body = {"due_date": str(TOMORROW)}
    first = call(MD, "POST", f"/api/v1/diary-notes/{note_id}/convert", json=body)
    second = call(MD, "POST", f"/api/v1/diary-notes/{note_id}/convert", json=body)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["task_id"] == second.json()["task_id"]
    assert second.json()["idempotent_replay"] is True


def test_a_dismissed_note_cannot_be_converted(world):
    note_id = call(MD, "POST", "/api/v1/diary-notes", json={"text": "never mind"}).json()["id"]
    call(MD, "POST", f"/api/v1/diary-notes/{note_id}/dismiss")
    r = call(MD, "POST", f"/api/v1/diary-notes/{note_id}/convert",
             json={"due_date": str(TOMORROW)})
    assert r.status_code == 400, r.text


# ==========================================================================
# Items
# ==========================================================================

def test_an_item_matching_a_product_links_itself(world, engine):
    product_id = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO products (id,name,category,sku_code,price,is_active) "
            "VALUES (:i,'Neem Oil','Bio','P1-NEEM',100,true)"
        ).bindparams(i=product_id))
    r = _make_task(MGR, task_type="order_placement",
                   items=[{"item_name": "  neem   OIL ", "quantity": 5, "unit": "Nos."}])
    task_id = r.json()["id"]
    items = call(MGR, "GET", f"/api/v1/tasks/{task_id}").json()["items"]
    with engine.begin() as c:
        c.execute(text("DELETE FROM products WHERE id = :i").bindparams(i=product_id))
    assert items[0]["product_id"] == str(product_id), "case and spacing should not stop the match"


def test_an_unknown_item_is_kept_as_free_text(world):
    r = _make_task(MGR, task_type="order_placement",
                   items=[{"item_name": "Supplier's own 40kg sack"}])
    items = call(MGR, "GET", f"/api/v1/tasks/{r.json()['id']}").json()["items"]
    assert items[0]["product_id"] is None
    assert items[0]["item_name"] == "Supplier's own 40kg sack"


# ==========================================================================
# Scores must not move
# ==========================================================================

def _task_score_inputs(engine, officer):
    """Exactly what the scoring queries count, read the same way."""
    with engine.begin() as c:
        return c.execute(text(
            "SELECT count(*) FROM tasks "
            "WHERE assigned_to = :u AND status = 'done' "
            "  AND requires_review = true AND is_private = false"
        ).bindparams(u=officer)).scalar()


def test_no_review_tasks_do_not_count_toward_scores(world, engine):
    before = _task_score_inputs(engine, OFF)

    for task_type in ("order_placement", "document"):
        tid = _make_task(MGR, task_type=task_type).json()["id"]
        done = call(OFF, "PATCH", f"/api/v1/tasks/{tid}/status", json={"status": "done"})
        assert done.status_code == 200, done.text

    after = _task_score_inputs(engine, OFF)
    assert after == before, (
        "completing no-review tasks changed the scoring input - officers' "
        "momentum and badges would move for work that was never reviewed"
    )


def test_private_tasks_do_not_count_toward_scores(world, engine):
    before = _task_score_inputs(engine, OFF)
    tid = _make_task(MD, is_private=True, requires_review=True).json()["id"]
    call(OFF, "PATCH", f"/api/v1/tasks/{tid}/status", json={"status": "pending_review"})
    call(MD, "PATCH", f"/api/v1/tasks/{tid}/review", json={"approve": True})
    assert _task_score_inputs(engine, OFF) == before


def test_an_ordinary_reviewed_task_still_counts(world, engine):
    """The guard must not simply switch scoring off."""
    before = _task_score_inputs(engine, OFF)
    tid = _make_task(MGR).json()["id"]
    call(OFF, "PATCH", f"/api/v1/tasks/{tid}/status", json={"status": "pending_review"})
    approved = call(MGR, "PATCH", f"/api/v1/tasks/{tid}/review", json={"approve": True})
    assert approved.status_code == 200, approved.text
    assert _task_score_inputs(engine, OFF) == before + 1


def test_every_scoring_query_carries_the_guard():
    """Structural, so a new scoring query cannot quietly skip it."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "app"
    files = [
        root / "application/services/activity_aggregation_service.py",
        root / "infrastructure/momentum/detection.py",
        root / "presentation/api/v1/routers/momentum_router.py",
    ]
    for f in files:
        source = f.read_text()
        counts = source.count("FROM tasks")
        guards = source.count("requires_review = true AND is_private = false")
        assert guards >= counts, (
            f"{f.name}: {counts} queries read tasks but only {guards} carry the "
            "scoring guard"
        )


# ==========================================================================
# Deleting a user who did all of this must still work
# ==========================================================================

def test_a_user_who_created_watched_and_noted_can_be_deleted(world, engine):
    """v4 shipped a constraint that made a canceller undeletable. Every
    new foreign key is exercised here at once."""
    doomed = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO users (id,email,full_name,role,hashed_password,is_active,is_deleted)"
            " VALUES (:i,'p1_doomed@t.local','Doomed','manager','x',true,false)"
        ).bindparams(i=doomed))

    task_id = _make_task(MGR).json()["id"]
    call(MGR, "POST", f"/api/v1/tasks/{task_id}/watchers", json={"user_id": str(doomed)})
    call(MGR, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "before leaving"})
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO diary_notes (id, owner_id, text, status) VALUES (:i,:o,'theirs','open')"
        ).bindparams(i=uuid.uuid4(), o=doomed))
        c.execute(text(
            "INSERT INTO task_events (id, task_id, event_type, actor_id, actor_name, note) "
            "VALUES (:i,:t,'note',:a,'Doomed','their note')"
        ).bindparams(i=uuid.uuid4(), t=uuid.UUID(task_id), a=doomed))

        # The delete itself is the assertion.
        c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=doomed))

        surviving = c.execute(text(
            "SELECT actor_id, actor_name, note FROM task_events "
            "WHERE task_id = :t AND note = 'their note'"
        ).bindparams(t=uuid.UUID(task_id))).first()
        watchers_left = c.execute(text(
            "SELECT count(*) FROM task_watchers WHERE user_id = :u"
        ).bindparams(u=doomed)).scalar()

    assert surviving is not None, "history must outlive the person"
    assert surviving.actor_id is None
    assert surviving.actor_name == "Doomed", "the name is kept so the history still says who"
    assert watchers_left == 0, "a watcher row is meaningless without the person"
