"""Phase 1 v2: the twelve defects found by the independent probe.

One test per item, each written to fail on the code as it was and pass
after the fix. Items 1, 2 and 5 go through the real API because that is
where the holes were - a unit test on the helper would have agreed with
itself. Item 8 fires genuinely concurrent requests, because the whole
point is the race: five callers that all pass the pre-flight check
before any of them commits.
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

from tests.integration.test_phase1_tasks import (  # the same world, reused
    ADMIN2, HR, MD, MGR, OFF, OTHER, ROLE_OF, TOMORROW, call, engine, world,
)

logging.disable(logging.CRITICAL)

YESTERDAY = date.today() - timedelta(days=3)


def _task(actor, **over):
    body = {"title": "A task", "description": "d", "assigned_to": str(OFF),
            "due_date": str(TOMORROW)}
    body.update(over)
    return call(actor, "POST", "/api/v1/tasks", json=body)


def call_concurrent(user_id, method, path, json, times=5):
    """Fire `times` identical requests at once and return every response.

    Not a loop over `call`: these are awaited together, so all of them
    are inside the endpoint before any of them commits. That is the
    actual condition the unique index exists for, and the condition
    under which four of the five used to answer 409.
    """
    from app.application.dto.auth_dto import CurrentUserOutput
    from app.infrastructure.database.session import engine as app_engine
    from app.main import app
    from app.presentation.api.v1.dependencies import get_current_user

    app.dependency_overrides[get_current_user] = lambda: CurrentUserOutput(
        user_id=user_id, email="t@t", full_name="T", role=ROLE_OF[user_id],
        is_active=True, employee_id="E",
    )

    async def go():
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                return await asyncio.gather(
                    *[c.request(method, path, json=json) for _ in range(times)],
                    return_exceptions=True,
                )
        finally:
            app.dependency_overrides.clear()
            await app_engine.dispose()

    try:
        asyncio.run(app_engine.dispose())
    except Exception:
        pass
    return asyncio.run(go())


def _add_watcher(actor, task_id, user_id):
    return call(actor, "POST", f"/api/v1/tasks/{task_id}/watchers",
                json={"user_id": str(user_id)})


# ==========================================================================
# 1. A watcher may read and comment. A watcher may not move the task.
# ==========================================================================
#
# The refusal read `and not access.is_watcher`, which let a watcher
# through it rather than into it.

@pytest.mark.parametrize("new_status", ["in_progress", "pending_review", "assigned"])
def test_a_watcher_cannot_change_status(world, new_status):
    task_id = _task(MGR).json()["id"]
    assert _add_watcher(MGR, task_id, OTHER).status_code in (200, 201)

    r = call(OTHER, "PATCH", f"/api/v1/tasks/{task_id}/status",
             json={"status": new_status})
    assert r.status_code == 403, r.text


def test_a_watcher_cannot_complete_an_order_task(world):
    task_id = _task(MGR, task_type="order_placement", requires_review=False).json()["id"]
    assert _add_watcher(MGR, task_id, OTHER).status_code in (200, 201)

    r = call(OTHER, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 403, r.text


def test_a_watcher_may_still_read_and_add_a_note(world):
    """The other half of the rule: the fix must not lock watchers out."""
    task_id = _task(MGR).json()["id"]
    _add_watcher(MGR, task_id, OTHER)

    assert call(OTHER, "GET", f"/api/v1/tasks/{task_id}").status_code == 200
    r = call(OTHER, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "seen"})
    assert r.status_code in (200, 201), r.text


def test_an_assignee_who_is_also_a_watcher_can_still_move_their_task(world):
    task_id = _task(MGR, assigned_to=str(OFF)).json()["id"]
    _add_watcher(MGR, task_id, OFF)
    r = call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "in_progress"})
    assert r.status_code == 200, r.text


# ==========================================================================
# 2. The diary must obey the same assignment rule as POST /tasks
# ==========================================================================

def test_diary_create_cannot_assign_outside_the_managers_team(world):
    r = call(MGR, "POST", "/api/v1/diary-notes", json={
        "text": "Order the packaging", "due_date": str(TOMORROW),
        "assigned_to": str(OTHER),
    })
    assert r.status_code == 403, r.text


def test_diary_create_cannot_assign_to_the_md(world):
    r = call(MGR, "POST", "/api/v1/diary-notes", json={
        "text": "Approve the quote", "due_date": str(TOMORROW),
        "assigned_to": str(MD),
    })
    assert r.status_code == 403, r.text


def test_diary_convert_cannot_assign_outside_the_managers_team(world):
    note_id = call(MGR, "POST", "/api/v1/diary-notes",
                   json={"text": "Think about packaging"}).json()["id"]
    r = call(MGR, "POST", f"/api/v1/diary-notes/{note_id}/convert",
             json={"due_date": str(TOMORROW), "assigned_to": str(OTHER)})
    assert r.status_code == 403, r.text


def test_diary_assignment_still_works_inside_the_team(world):
    r = call(MGR, "POST", "/api/v1/diary-notes", json={
        "text": "Collect the samples", "due_date": str(TOMORROW),
        "assigned_to": str(OFF),
    })
    assert r.status_code == 201, r.text


def test_an_admin_may_still_assign_anywhere_from_the_diary(world):
    r = call(MD, "POST", "/api/v1/diary-notes", json={
        "text": "Place the order", "due_date": str(TOMORROW),
        "assigned_to": str(OTHER),
    })
    assert r.status_code == 201, r.text


# ==========================================================================
# 3. A task made from a diary note must notify the person who got it
# ==========================================================================

def _notifications_for(engine, user_id, kind="task_assigned"):
    with engine.begin() as c:
        return c.execute(text(
            "SELECT count(*) FROM notifications WHERE user_id = :u AND type = :t"
        ).bindparams(u=user_id, t=kind)).scalar_one()


def test_diary_create_notifies_the_assignee(world, engine):
    before = _notifications_for(engine, OFF)
    r = call(MGR, "POST", "/api/v1/diary-notes", json={
        "text": "Collect the samples", "due_date": str(TOMORROW),
        "assigned_to": str(OFF),
    })
    assert r.status_code == 201, r.text
    assert _notifications_for(engine, OFF) == before + 1


def test_diary_convert_notifies_the_assignee(world, engine):
    note_id = call(MGR, "POST", "/api/v1/diary-notes",
                   json={"text": "Chase the invoice"}).json()["id"]
    before = _notifications_for(engine, OFF)
    r = call(MGR, "POST", f"/api/v1/diary-notes/{note_id}/convert",
             json={"due_date": str(TOMORROW), "assigned_to": str(OFF)})
    assert r.status_code == 200, r.text
    assert _notifications_for(engine, OFF) == before + 1


def test_nobody_is_notified_about_work_they_gave_themselves(world, engine):
    before = _notifications_for(engine, MD)
    assert call(MD, "POST", "/api/v1/diary-notes", json={
        "text": "My own reminder", "due_date": str(TOMORROW),
    }).status_code == 201
    assert _task(MD, assigned_to=str(MD)).status_code == 201
    assert _notifications_for(engine, MD) == before


# ==========================================================================
# 4. ?watching=true - a separate list, never folded into the default one
# ==========================================================================

def test_a_watcher_can_find_the_task_with_watching_true(world):
    task_id = _task(MGR).json()["id"]
    _add_watcher(MGR, task_id, OTHER)

    r = call(OTHER, "GET", "/api/v1/tasks?watching=true")
    assert r.status_code == 200, r.text
    assert task_id in [t["id"] for t in r.json()]


def test_watching_true_includes_a_private_task(world):
    task_id = _task(MD, is_private=True).json()["id"]
    _add_watcher(MD, task_id, OTHER)

    r = call(OTHER, "GET", "/api/v1/tasks?watching=true")
    assert r.status_code == 200, r.text
    assert task_id in [t["id"] for t in r.json()]


def test_the_default_list_does_not_show_watched_tasks(world):
    """The installed app renders /tasks as the officer's own work."""
    task_id = _task(MGR).json()["id"]
    _add_watcher(MGR, task_id, OTHER)

    r = call(OTHER, "GET", "/api/v1/tasks")
    assert r.status_code == 200, r.text
    assert task_id not in [t["id"] for t in r.json()]


def test_watching_true_combines_with_the_other_filters(world):
    general = _task(MGR).json()["id"]
    order = _task(MGR, task_type="order_placement").json()["id"]
    _add_watcher(MGR, general, OTHER)
    _add_watcher(MGR, order, OTHER)

    r = call(OTHER, "GET", "/api/v1/tasks?watching=true&task_type=order_placement")
    assert r.status_code == 200, r.text
    ids = [t["id"] for t in r.json()]
    assert order in ids and general not in ids


def test_watching_true_shows_nothing_to_someone_watching_nothing(world):
    _task(MGR)
    r = call(OTHER, "GET", "/api/v1/tasks?watching=true")
    assert r.status_code == 200 and r.json() == []


# ==========================================================================
# 5. A private task assigned to its own creator must be finishable
# ==========================================================================

def test_a_private_task_for_oneself_needs_no_review(world):
    r = _task(MGR, assigned_to=str(MGR), is_private=True)
    assert r.status_code == 201, r.text
    assert r.json()["requires_review"] is False


def test_a_private_task_for_oneself_can_be_completed(world):
    """The dead end, end to end: created, then finished."""
    task_id = _task(MGR, assigned_to=str(MGR), is_private=True).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"


def test_switching_privacy_on_releases_the_review_requirement(world):
    task_id = _task(MGR, assigned_to=str(MGR)).json()["id"]
    assert call(MGR, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"is_private": True}).status_code == 200
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 200, r.text


def test_a_task_already_in_pending_review_can_still_be_finished(world):
    """The case that was truly stuck: already parked in pending_review."""
    task_id = _task(MGR, assigned_to=str(MGR)).json()["id"]
    assert call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status",
                json={"status": "pending_review"}).status_code == 200
    assert call(MGR, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"is_private": True}).status_code == 200

    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 200, r.text


def test_reassigning_a_private_task_to_its_creator_releases_review(world):
    task_id = _task(MD, assigned_to=str(OFF), is_private=True).json()["id"]
    assert call(MD, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"assigned_to": str(MD)}).status_code == 200
    r = call(MD, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "done"})
    assert r.status_code == 200, r.text


def test_a_private_task_for_someone_else_is_reviewed_by_its_creator(world):
    task_id = _task(MGR, assigned_to=str(OFF), is_private=True).json()["id"]
    assert call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status",
                json={"status": "pending_review"}).status_code == 200

    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/review", json={"approve": True})
    assert r.status_code == 200, r.text


def test_a_private_task_is_not_reviewed_by_the_assignees_new_manager(world, engine):
    """The assignee moving teams must not hand review to a stranger."""
    task_id = _task(MD, assigned_to=str(OFF), is_private=True).json()["id"]
    call(OFF, "PATCH", f"/api/v1/tasks/{task_id}/status", json={"status": "pending_review"})

    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}/review", json={"approve": True})
    assert r.status_code == 404, r.text


# ==========================================================================
# 6. A diary task is private by default
# ==========================================================================

def test_a_diary_task_is_private_by_default(world):
    r = _task(MD, task_type="diary", assigned_to=str(MD))
    assert r.status_code == 201, r.text
    assert r.json()["is_private"] is True


def test_a_diary_task_can_still_be_made_public_on_purpose(world):
    r = _task(MD, task_type="diary", assigned_to=str(MD), is_private=False)
    assert r.status_code == 201, r.text
    assert r.json()["is_private"] is False


def test_a_general_task_is_still_public_by_default(world):
    assert _task(MGR).json()["is_private"] is False


# ==========================================================================
# 7. The diary must refuse a date in the past
# ==========================================================================

def test_diary_create_refuses_a_past_due_date(world):
    r = call(MD, "POST", "/api/v1/diary-notes",
             json={"text": "Late", "due_date": str(YESTERDAY)})
    assert r.status_code == 422, r.text


def test_diary_convert_refuses_a_past_due_date(world):
    note_id = call(MD, "POST", "/api/v1/diary-notes", json={"text": "Later"}).json()["id"]
    r = call(MD, "POST", f"/api/v1/diary-notes/{note_id}/convert",
             json={"due_date": str(YESTERDAY)})
    assert r.status_code == 422, r.text


# ==========================================================================
# 8. A repeated client_request_id is a replay, not an error
# ==========================================================================

def test_five_simultaneous_task_creates_all_succeed(world, engine):
    rid = f"race-{uuid.uuid4()}"
    body = {"title": "Order packaging", "description": "d", "assigned_to": str(OFF),
            "due_date": str(TOMORROW), "client_request_id": rid}
    responses = call_concurrent(MGR, "POST", "/api/v1/tasks", body, times=5)

    codes = [getattr(r, "status_code", r) for r in responses]
    assert all(isinstance(c, int) and c < 400 for c in codes), codes

    ids = {r.json()["id"] for r in responses}
    assert len(ids) == 1, f"one row expected, got {ids}"

    with engine.begin() as c:
        rows = c.execute(text(
            "SELECT count(*) FROM tasks WHERE assigned_by = :u AND client_request_id = :r"
        ).bindparams(u=MGR, r=rid)).scalar_one()
    assert rows == 1


def test_five_simultaneous_diary_creates_all_succeed(world, engine):
    rid = f"race-{uuid.uuid4()}"
    body = {"text": "Order packaging", "client_request_id": rid}
    responses = call_concurrent(MD, "POST", "/api/v1/diary-notes", body, times=5)

    codes = [getattr(r, "status_code", r) for r in responses]
    assert all(isinstance(c, int) and c < 400 for c in codes), codes
    assert len({r.json()["id"] for r in responses}) == 1

    with engine.begin() as c:
        rows = c.execute(text(
            "SELECT count(*) FROM diary_notes WHERE owner_id = :u AND client_request_id = :r"
        ).bindparams(u=MD, r=rid)).scalar_one()
    assert rows == 1


def test_a_genuine_conflict_is_still_an_error(world):
    """The catch must not swallow unrelated constraint failures."""
    r = _task(MGR, assigned_to=str(uuid.uuid4()))
    assert r.status_code == 404, r.text


# ==========================================================================
# 9. HR is read-only unless deliberately brought in
# ==========================================================================

def test_hr_cannot_add_a_note_to_someone_elses_task(world):
    task_id = _task(MGR).json()["id"]
    r = call(HR, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "hr says"})
    assert r.status_code == 403, r.text


def test_hr_can_add_a_note_once_made_a_watcher(world):
    task_id = _task(MGR).json()["id"]
    assert _add_watcher(MGR, task_id, HR).status_code in (200, 201)
    r = call(HR, "POST", f"/api/v1/tasks/{task_id}/notes", json={"note": "hr says"})
    assert r.status_code in (200, 201), r.text


def test_hr_can_still_read_any_task(world):
    task_id = _task(MGR).json()["id"]
    assert call(HR, "GET", f"/api/v1/tasks/{task_id}").status_code == 200


# ==========================================================================
# 10. Bad input is a 400/422, never a 409 or a 500
# ==========================================================================

@pytest.mark.parametrize("field", ["title", "due_date", "is_private", "assigned_to"])
def test_patching_a_field_to_null_is_refused_cleanly(world, field):
    task_id = _task(MGR).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}", json={field: None})
    assert r.status_code in (400, 422), f"{field} gave {r.status_code}: {r.text}"


def test_patching_due_time_to_null_clears_it(world):
    """The deliberate exception: clearing the time is meaningful."""
    task_id = _task(MGR, due_time="09:30:00").json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}", json={"due_time": None})
    assert r.status_code == 200, r.text
    assert r.json()["due_time"] is None


def test_a_blank_title_is_refused_on_create(world):
    r = _task(MGR, title="   ")
    assert r.status_code in (400, 422), r.text


def test_a_blank_title_is_refused_on_update(world):
    task_id = _task(MGR).json()["id"]
    r = call(MGR, "PATCH", f"/api/v1/tasks/{task_id}", json={"title": "   "})
    assert r.status_code in (400, 422), r.text


def test_an_unknown_dealer_is_refused_cleanly(world):
    r = _task(MGR, dealer_id=str(uuid.uuid4()))
    assert r.status_code in (400, 422), r.text


def test_an_unknown_product_is_refused_cleanly(world):
    r = _task(MGR, items=[{"item_name": "Bag", "product_id": str(uuid.uuid4()),
                           "quantity": 2}])
    assert r.status_code in (400, 422), r.text


@pytest.mark.parametrize("quantity", [0, -5, 1e15])
def test_an_impossible_quantity_is_refused_cleanly(world, quantity):
    r = _task(MGR, items=[{"item_name": "Bag", "quantity": quantity}])
    assert r.status_code in (400, 422), f"{quantity} gave {r.status_code}: {r.text}"


def test_a_sensible_quantity_is_still_accepted(world):
    r = _task(MGR, items=[{"item_name": "Bag", "quantity": 25}])
    assert r.status_code == 201, r.text


def test_due_time_with_a_timezone_offset_is_refused(world):
    r = _task(MGR, due_time="09:30:00+05:30")
    assert r.status_code in (400, 422), r.text


def test_a_plain_wall_clock_due_time_is_accepted(world):
    r = _task(MGR, due_time="09:30:00")
    assert r.status_code == 201, r.text
    assert r.json()["due_time"].startswith("09:30")


# ==========================================================================
# 11. History must be readable, and survive the person being deleted
# ==========================================================================

def _events(engine, task_id, event_type):
    with engine.begin() as c:
        return c.execute(text(
            "SELECT old_value, new_value FROM task_events "
            "WHERE task_id = :t AND event_type = :e"
        ).bindparams(t=task_id, e=event_type)).all()


def test_a_reassignment_records_both_names(world, engine):
    task_id = _task(MD, assigned_to=str(OFF)).json()["id"]
    assert call(MD, "PATCH", f"/api/v1/tasks/{task_id}",
                json={"assigned_to": str(OTHER)}).status_code == 200

    rows = _events(engine, task_id, "assignee")
    assert rows, "no assignee event"
    old, new = rows[-1]
    assert "p1_off" in old, old
    assert "p1_other" in new, new


def test_adding_a_watcher_records_their_name(world, engine):
    task_id = _task(MGR).json()["id"]
    _add_watcher(MGR, task_id, OTHER)

    rows = _events(engine, task_id, "watcher_added")
    assert rows and "p1_other" in rows[-1][1], rows


def test_removing_a_watcher_records_their_name(world, engine):
    task_id = _task(MGR).json()["id"]
    _add_watcher(MGR, task_id, OTHER)
    assert call(MGR, "DELETE", f"/api/v1/tasks/{task_id}/watchers/{OTHER}").status_code in (200, 204)

    rows = _events(engine, task_id, "watcher_removed")
    assert rows and "p1_other" in rows[-1][0], rows


def test_the_name_in_history_outlives_the_account(world, engine):
    task_id = _task(MD, assigned_to=str(OFF)).json()["id"]
    call(MD, "PATCH", f"/api/v1/tasks/{task_id}", json={"assigned_to": str(OTHER)})

    with engine.begin() as c:
        c.execute(text("UPDATE users SET is_deleted = true WHERE id = :u").bindparams(u=OFF))

    rows = _events(engine, task_id, "assignee")
    assert "p1_off" in rows[-1][0], "the history lost the name"


# ==========================================================================
# 12. The migration must not point at a file that does not exist
# ==========================================================================

def test_the_migration_docstring_names_a_real_test_file():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    migration = root / "alembic/versions/202612260001_task_reminders_phase1.py"
    text_ = migration.read_text()

    for referenced in re.findall(r"tests/[\w/]+\.py", text_):
        assert (root / referenced).exists(), f"docstring points at missing {referenced}"
    assert "test_phase1" in text_, "the docstring should name the file that pins this"


# ==========================================================================
# 8, proved deterministically: the losing caller's own collision
# ==========================================================================
#
# Five simultaneous POSTs do not reliably collide - the pre-flight check
# catches most of them, and whether any two reach the INSERT together is
# a matter of timing. These two tests remove the timing: another
# connection holds an uncommitted row with the same client_request_id,
# so the request's pre-flight SELECT cannot see it, its INSERT blocks on
# the unique index, and the violation is certain the moment the other
# transaction commits. That is exactly the path that used to answer 409.

def _blocking_duplicate(engine, insert_sql, params, fire):
    """Hold a conflicting row uncommitted, fire the request, then commit."""
    import threading

    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute(insert_sql, params)          # held open, NOT committed

        box = {}
        caller = threading.Thread(target=lambda: box.update(response=fire()))
        caller.start()
        caller.join(timeout=3)                   # it blocks on the index
        raw.commit()                             # now the violation lands
        caller.join(timeout=25)
        return box.get("response")
    finally:
        raw.close()


def test_a_losing_diary_create_returns_the_existing_note(world, engine):
    rid = f"held-{uuid.uuid4()}"
    winner_id = uuid.uuid4()
    response = _blocking_duplicate(
        engine,
        "INSERT INTO diary_notes (id, owner_id, text, status, client_request_id) "
        "VALUES (%s, %s, %s, 'open', %s)",
        (str(winner_id), str(MD), "the winner", rid),
        lambda: call(MD, "POST", "/api/v1/diary-notes",
                     json={"text": "the loser", "client_request_id": rid}),
    )
    assert response is not None, "the request never came back"
    assert response.status_code < 400, response.text
    assert response.json()["id"] == str(winner_id), response.text

    with engine.begin() as c:
        assert c.execute(text(
            "SELECT count(*) FROM diary_notes WHERE owner_id = :u AND client_request_id = :r"
        ).bindparams(u=MD, r=rid)).scalar_one() == 1


def test_a_losing_task_create_returns_the_existing_task(world, engine):
    rid = f"held-{uuid.uuid4()}"
    winner_id = uuid.uuid4()
    response = _blocking_duplicate(
        engine,
        "INSERT INTO tasks (id, title, description, assigned_to, assigned_by, "
        "due_date, status, client_request_id) "
        "VALUES (%s, %s, 'd', %s, %s, %s, 'assigned', %s)",
        (str(winner_id), "the winner", str(OFF), str(MGR), str(TOMORROW), rid),
        lambda: call(MGR, "POST", "/api/v1/tasks",
                     json={"title": "the loser", "description": "d",
                           "assigned_to": str(OFF), "due_date": str(TOMORROW),
                           "client_request_id": rid}),
    )
    assert response is not None, "the request never came back"
    assert response.status_code < 400, response.text
    assert response.json()["id"] == str(winner_id), response.text

    with engine.begin() as c:
        assert c.execute(text(
            "SELECT count(*) FROM tasks WHERE assigned_by = :u AND client_request_id = :r"
        ).bindparams(u=MGR, r=rid)).scalar_one() == 1
