"""Who is REFUSED, under the approved access rules.

Rules (a)-(d) from 25 December, plus the three endpoints the audit had
not flagged. Written as refusals on purpose: every one of these
endpoints already returned 200 to the wrong person, so a test that only
checks the right person still works would have passed throughout.

The shape of the December bugs was always the same - a ROLE check where
a SCOPE check belonged. `role in ("admin","manager")` is true for a
manager on the other side of the company.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import date, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

logging.disable(logging.CRITICAL)

DB_URL = (
    f"postgresql+psycopg2://{os.getenv('POSTGRES_USER','vbt')}:{os.getenv('POSTGRES_PASSWORD','vbt')}"
    f"@{os.getenv('POSTGRES_HOST','127.0.0.1')}:{os.getenv('POSTGRES_PORT','5433')}/{os.getenv('POSTGRES_DB','vbt')}"
)

ADMIN = uuid.UUID("aaaa0000-0000-0000-0000-00000000000a")
MGR_A = uuid.UUID("aaaa0000-0000-0000-0000-00000000000b")
OFF_A = uuid.UUID("aaaa0000-0000-0000-0000-00000000000c")
MGR_B = uuid.UUID("aaaa0000-0000-0000-0000-00000000000d")
OFF_B = uuid.UUID("aaaa0000-0000-0000-0000-00000000000e")
HR = uuid.UUID("aaaa0000-0000-0000-0000-00000000000f")

TASK_A = uuid.UUID("aaaa1111-0000-0000-0000-00000000000a")
DEALER_A = uuid.UUID("aaaa2222-0000-0000-0000-00000000000a")
ORDER_A = uuid.UUID("aaaa3333-0000-0000-0000-00000000000a")
EXT_A = uuid.UUID("aaaa4444-0000-0000-0000-00000000000a")
EXT_MGRA = uuid.UUID("aaaa4444-0000-0000-0000-00000000000b")

USERS = (ADMIN, MGR_A, OFF_A, MGR_B, OFF_B, HR)


@pytest.fixture(scope="module")
def engine():
    return create_engine(DB_URL)


@pytest.fixture(autouse=True)
def world(engine):
    """Two unrelated teams, plus one dealer/order/task/extension on team A."""
    from app.infrastructure.database.session import engine as app_engine

    def dispose():
        try:
            asyncio.run(app_engine.dispose())
        except Exception:
            pass

    dispose()
    with engine.begin() as c:
        c.execute(text("DELETE FROM dealer_payment_deadline_history WHERE id IN (:a,:b)")
                  .bindparams(a=EXT_A, b=EXT_MGRA))
        c.execute(text("DELETE FROM dealer_payments WHERE dealer_order_id = :o").bindparams(o=ORDER_A))
        c.execute(text("DELETE FROM dealer_orders WHERE id = :o").bindparams(o=ORDER_A))
        c.execute(text("DELETE FROM dealers WHERE id = :d").bindparams(d=DEALER_A))
        c.execute(text("DELETE FROM tasks WHERE id = :t").bindparams(t=TASK_A))
        for u in USERS:
            c.execute(text("DELETE FROM tasks WHERE assigned_to = :u OR assigned_by = :u").bindparams(u=u))
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))

        def add(uid, email, role, manager=None):
            c.execute(text(
                "INSERT INTO users (id,email,full_name,role,hashed_password,is_active,is_deleted,manager_id)"
                " VALUES (:i,:e,:n,:r,'x',true,false,:m)"
            ).bindparams(i=uid, e=email, n=email.split("@")[0], r=role, m=manager))

        add(ADMIN, "ar_admin@t.local", "admin")
        add(HR, "ar_hr@t.local", "hr")
        add(MGR_A, "ar_mgra@t.local", "manager")
        add(MGR_B, "ar_mgrb@t.local", "manager")
        add(OFF_A, "ar_offa@t.local", "field_officer", manager=MGR_A)
        add(OFF_B, "ar_offb@t.local", "field_officer", manager=MGR_B)

        due = date.today() + timedelta(days=5)
        c.execute(text(
            "INSERT INTO tasks (id,title,description,assigned_to,assigned_by,due_date,status,is_deleted)"
            " VALUES (:i,'A task','x',:o,:m,:d,'assigned',false)"
        ).bindparams(i=TASK_A, o=OFF_A, m=MGR_A, d=due))

        c.execute(text(
            "INSERT INTO dealers (id,name,phone,district,assigned_sales_officer_id,is_deleted)"
            " VALUES (:i,'Scope Dealer','9000000001','Coimbatore',:o,false)"
        ).bindparams(i=DEALER_A, o=OFF_A))
        c.execute(text(
            "INSERT INTO dealer_orders (id,dealer_id,created_by,total_amount,payment_deadline,created_at)"
            " VALUES (:i,:d,:o,1000,:dl,now())"
        ).bindparams(i=ORDER_A, d=DEALER_A, o=OFF_A, dl=due))
        c.execute(text(
            "INSERT INTO dealer_payment_deadline_history"
            " (id,dealer_order_id,old_deadline,new_deadline,reason,requested_by,approved_by,created_at)"
            " VALUES (:i,:o,:old,:new,'needs more time',:by,NULL,now())"
        ).bindparams(i=EXT_A, o=ORDER_A, old=due, new=due + timedelta(days=10), by=OFF_A))
        c.execute(text(
            "INSERT INTO dealer_payment_deadline_history"
            " (id,dealer_order_id,old_deadline,new_deadline,reason,requested_by,approved_by,created_at)"
            " VALUES (:i,:o,:old,:new,'my own request',:by,NULL,now())"
        ).bindparams(i=EXT_MGRA, o=ORDER_A, old=due, new=due + timedelta(days=20), by=MGR_A))
    yield
    with engine.begin() as c:
        c.execute(text("DELETE FROM dealer_payment_deadline_history WHERE dealer_order_id = :o").bindparams(o=ORDER_A))
        c.execute(text("DELETE FROM dealer_payments WHERE dealer_order_id = :o").bindparams(o=ORDER_A))
        c.execute(text("DELETE FROM dealer_orders WHERE id = :o").bindparams(o=ORDER_A))
        c.execute(text("DELETE FROM dealers WHERE id = :d").bindparams(d=DEALER_A))
        c.execute(text("DELETE FROM tasks WHERE id = :t").bindparams(t=TASK_A))
        for u in USERS:
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))
    dispose()


ROLE_OF = {ADMIN: "admin", HR: "hr", MGR_A: "manager", MGR_B: "manager",
           OFF_A: "field_officer", OFF_B: "field_officer"}


def call(user_id, method: str, path: str, json=None):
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


# --------------------------------------------------------------------------
# Rule (a) - a manager acts only within their own reporting line
# --------------------------------------------------------------------------

def test_a_manager_cannot_assign_a_task_to_another_teams_officer(world):
    r = call(MGR_B, "POST", "/api/v1/tasks", json={
        "title": "Cross-team task", "description": "x",
        "assigned_to": str(OFF_A), "due_date": str(date.today() + timedelta(days=3)),
    })
    assert r.status_code == 403, r.text


def test_a_manager_cannot_edit_another_teams_task(world):
    r = call(MGR_B, "PATCH", f"/api/v1/tasks/{TASK_A}", json={"title": "Hijacked"})
    assert r.status_code == 403, r.text


def test_a_manager_cannot_change_status_on_another_teams_task(world):
    r = call(MGR_B, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "in_progress"})
    assert r.status_code == 403, r.text


def test_a_manager_cannot_review_another_teams_task(world):
    r = call(MGR_B, "PATCH", f"/api/v1/tasks/{TASK_A}/review", json={"approve": True})
    assert r.status_code == 403, r.text


def test_a_manager_cannot_reassign_a_task_out_to_another_team(world):
    """Rule (a) would be one PATCH away from bypass without this."""
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}", json={"assigned_to": str(OFF_B)})
    assert r.status_code == 403, r.text


def test_the_officers_own_manager_can_still_act(world):
    """The rule must not lock out the person it is meant to empower."""
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}", json={"title": "Retitled by own manager"})
    assert r.status_code == 200, r.text


def test_hr_cannot_write_tasks(world):
    """HR reads the company and acts on nothing."""
    r = call(HR, "PATCH", f"/api/v1/tasks/{TASK_A}", json={"title": "HR edit"})
    assert r.status_code in (401, 403), r.text


# --------------------------------------------------------------------------
# Rule (b) - an officer cannot cancel; a cancellation needs a reason
# --------------------------------------------------------------------------

def test_an_officer_cannot_cancel_their_own_task(world):
    r = call(OFF_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "cancelled"})
    assert r.status_code == 403, r.text
    assert "manager" in r.text.lower() or "admin" in r.text.lower()


def test_a_manager_cancelling_without_a_reason_is_refused(world):
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "cancelled"})
    assert r.status_code == 400, r.text


def test_a_manager_cancelling_with_a_reason_is_recorded(world, engine):
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status",
             json={"status": "cancelled", "cancellation_reason": "Dealer closed the account"})
    assert r.status_code == 200, r.text
    with engine.begin() as c:
        row = c.execute(text(
            "SELECT status, cancelled_by, cancellation_reason FROM tasks WHERE id = :t"
        ).bindparams(t=TASK_A)).first()
    assert row.status == "cancelled"
    assert row.cancelled_by == MGR_A, "the record must say who cancelled it"
    assert "Dealer closed" in row.cancellation_reason


def test_an_officer_can_still_progress_their_own_task(world):
    r = call(OFF_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "in_progress"})
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------
# Rule (c) and the unflagged dealer endpoints
# --------------------------------------------------------------------------

def test_an_officer_cannot_read_another_officers_order_payments(world):
    r = call(OFF_B, "GET", f"/api/v1/dealers/orders/{ORDER_A}/payments")
    assert r.status_code == 403, r.text


def test_an_officer_cannot_record_a_payment_on_an_order_they_cannot_see(world):
    r = call(OFF_B, "POST", f"/api/v1/dealers/orders/{ORDER_A}/payments",
             json={"collection_status": "collected", "amount": 500, "method": "cash"})
    assert r.status_code == 403, r.text


def test_the_owning_officer_can_record_a_payment(world):
    r = call(OFF_A, "POST", f"/api/v1/dealers/orders/{ORDER_A}/payments",
             json={"collection_status": "collected", "amount": 100, "method": "cash"})
    assert r.status_code in (200, 201), r.text


def test_an_unassigned_officer_sees_only_the_orders_they_raised(world):
    """Rule 1: narrow, do not refuse.

    OFF_B is not assigned to this dealer and raised none of its orders,
    so the list is empty - but it is a 200 with an empty list, not a
    403. A 403 here would also hide an officer's OWN orders from them
    whenever the dealer belongs to someone else, which is the common
    case for admin-registered dealers.
    """
    r = call(OFF_B, "GET", f"/api/v1/dealers/{DEALER_A}/orders")
    assert r.status_code == 200, r.text
    assert r.json() == []


def test_the_owning_officer_can_list_their_dealers_orders(world):
    r = call(OFF_A, "GET", f"/api/v1/dealers/{DEALER_A}/orders")
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------
# Rule (d) - nobody approves their own extension; deadline moves on approval
# --------------------------------------------------------------------------

def test_a_manager_cannot_approve_their_own_extension_request(world):
    r = call(MGR_A, "PATCH", f"/api/v1/dealers/orders/deadline-extensions/{EXT_MGRA}/approve")
    assert r.status_code == 403, r.text
    assert "own" in r.text.lower()


def test_a_manager_cannot_approve_another_teams_request(world):
    r = call(MGR_B, "PATCH", f"/api/v1/dealers/orders/deadline-extensions/{EXT_A}/approve")
    assert r.status_code == 403, r.text


def test_the_requesters_own_manager_can_approve(world):
    r = call(MGR_A, "PATCH", f"/api/v1/dealers/orders/deadline-extensions/{EXT_A}/approve")
    assert r.status_code == 200, r.text


def test_an_admin_can_approve_their_own_request(world, engine):
    """The one stated exception."""
    ext = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO dealer_payment_deadline_history"
            " (id,dealer_order_id,old_deadline,new_deadline,reason,requested_by,approved_by,created_at)"
            " VALUES (:i,:o,:old,:new,'admin request',:by,NULL,now())"
        ).bindparams(i=ext, o=ORDER_A, old=date.today(), new=date.today() + timedelta(days=30), by=ADMIN))
    r = call(ADMIN, "PATCH", f"/api/v1/dealers/orders/deadline-extensions/{ext}/approve")
    assert r.status_code == 200, r.text


def test_requesting_an_extension_does_not_move_the_deadline(world, engine):
    """The deadline changes only after approval - even for a manager.

    Before this, a manager's request approved itself on the way in and
    moved dealer_orders.payment_deadline immediately.
    """
    with engine.begin() as c:
        before = c.execute(text("SELECT payment_deadline FROM dealer_orders WHERE id = :o")
                           .bindparams(o=ORDER_A)).scalar()

    r = call(MGR_A, "POST", f"/api/v1/dealers/orders/{ORDER_A}/deadline-extension",
             json={"new_deadline": str(date.today() + timedelta(days=60)), "reason": "supplier delay"})
    assert r.status_code in (200, 201), r.text

    with engine.begin() as c:
        after = c.execute(text("SELECT payment_deadline FROM dealer_orders WHERE id = :o")
                          .bindparams(o=ORDER_A)).scalar()
    assert after == before, "a request must not move the deadline; only approval does"


# --------------------------------------------------------------------------
# Custom field answers - the endpoint the audit had not flagged
# --------------------------------------------------------------------------

def test_an_officer_cannot_overwrite_another_officers_custom_answers(world):
    """The INSERT is ON CONFLICT DO UPDATE, so this was a silent rewrite."""
    r = call(OFF_B, "POST", f"/api/v1/custom-fields/day_closure/{uuid.uuid4()}/answers",
             json={"answers": {"note": "tampered"}})
    assert r.status_code == 403, r.text


def test_an_officer_cannot_read_another_records_custom_answers(world):
    r = call(OFF_B, "GET", f"/api/v1/custom-fields/day_closure/{uuid.uuid4()}/answers")
    assert r.status_code == 403, r.text


def test_an_unknown_form_key_fails_closed_for_non_admins(world):
    r = call(OFF_A, "GET", f"/api/v1/custom-fields/not_a_real_form/{uuid.uuid4()}/answers")
    assert r.status_code == 403, r.text


# ==========================================================================
# v4 item 1 - one shared rule for order access
# ==========================================================================
#
# The bug: the payments guard used
# COALESCE(assigned_sales_officer_id, created_by), which only falls back
# to the creator when the dealer has NOBODY assigned. A dealer registered
# by an admin is assigned to that admin, so an officer who placed an
# order against one saw it in /orders/mine and got 403 from the payments
# endpoint. Admin-registered dealers are the normal case, so this would
# have been common rather than rare.

ADMIN_DEALER = uuid.UUID("aaaa2222-0000-0000-0000-00000000000b")
OFF_A_ORDER_ON_ADMIN_DEALER = uuid.UUID("aaaa3333-0000-0000-0000-00000000000b")


@pytest.fixture
def admin_registered_dealer(engine, world):
    """A dealer assigned to the ADMIN, with an order raised by OFF_A."""
    due = date.today() + timedelta(days=5)
    with engine.begin() as c:
        c.execute(text("DELETE FROM dealer_orders WHERE id = :o")
                  .bindparams(o=OFF_A_ORDER_ON_ADMIN_DEALER))
        c.execute(text("DELETE FROM dealers WHERE id = :d").bindparams(d=ADMIN_DEALER))
        c.execute(text(
            "INSERT INTO dealers (id,name,phone,district,assigned_sales_officer_id,is_deleted)"
            " VALUES (:i,'Admin Registered Dealer','9000000002','Coimbatore',:a,false)"
        ).bindparams(i=ADMIN_DEALER, a=ADMIN))
        c.execute(text(
            "INSERT INTO dealer_orders (id,dealer_id,created_by,total_amount,payment_deadline,created_at)"
            " VALUES (:i,:d,:o,2000,:dl,now())"
        ).bindparams(i=OFF_A_ORDER_ON_ADMIN_DEALER, d=ADMIN_DEALER, o=OFF_A, dl=due))
    yield
    with engine.begin() as c:
        c.execute(text("DELETE FROM dealer_payments WHERE dealer_order_id = :o")
                  .bindparams(o=OFF_A_ORDER_ON_ADMIN_DEALER))
        c.execute(text("DELETE FROM dealer_orders WHERE id = :o")
                  .bindparams(o=OFF_A_ORDER_ON_ADMIN_DEALER))
        c.execute(text("DELETE FROM dealers WHERE id = :d").bindparams(d=ADMIN_DEALER))


def test_the_creator_sees_their_order_on_someone_elses_dealer(admin_registered_dealer):
    r = call(OFF_A, "GET", "/api/v1/dealers/orders/mine")
    assert r.status_code == 200, r.text
    assert str(OFF_A_ORDER_ON_ADMIN_DEALER) in {o["id"] for o in r.json()}


def test_the_creator_can_record_a_payment_on_it(admin_registered_dealer):
    """THE bug. Visible in /mine, 403 from payments - the two disagreed."""
    r = call(OFF_A, "POST", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments",
             json={"collection_status": "collected", "amount": 250, "method": "cash"})
    assert r.status_code in (200, 201), r.text


def test_the_creator_can_read_its_payment_history(admin_registered_dealer):
    r = call(OFF_A, "GET", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments")
    assert r.status_code == 200, r.text


def test_the_creator_can_request_an_extension_on_it(admin_registered_dealer):
    r = call(OFF_A, "POST",
             f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/deadline-extension",
             json={"new_deadline": str(date.today() + timedelta(days=40)), "reason": "x"})
    assert r.status_code in (200, 201), r.text


def test_an_unrelated_officer_still_cannot_touch_that_order(admin_registered_dealer):
    """Widening for the creator must not widen for everyone."""
    assert call(OFF_B, "GET",
                f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments").status_code == 403
    assert call(OFF_B, "POST", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments",
                json={"collection_status": "collected", "amount": 1, "method": "cash"}).status_code == 403


def test_the_creators_manager_can_see_it(admin_registered_dealer):
    """Manager: either of the two people is in their line."""
    r = call(MGR_A, "GET", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments")
    assert r.status_code == 200, r.text


def test_another_teams_manager_cannot(admin_registered_dealer):
    r = call(MGR_B, "GET", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments")
    assert r.status_code == 403, r.text


def test_hr_can_read_payments_but_not_record_one(admin_registered_dealer):
    """HR: read only, stated as two assertions because that is the rule."""
    assert call(HR, "GET",
                f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments").status_code == 200
    w = call(HR, "POST", f"/api/v1/dealers/orders/{OFF_A_ORDER_ON_ADMIN_DEALER}/payments",
             json={"collection_status": "collected", "amount": 5, "method": "cash"})
    # 403 is the whole assertion. HR is refused twice over - the route's
    # require_role(ADMIN, MANAGER, FIELD_OFFICER) rejects it before
    # assert_may_act_on_order is reached - so asserting on the message
    # would pin which guard happens to fire first rather than the rule.
    assert w.status_code == 403, w.text


def test_an_officer_listing_a_dealers_orders_sees_their_own(admin_registered_dealer):
    """Not assigned to this dealer, but raised this order - so they see it."""
    r = call(OFF_A, "GET", f"/api/v1/dealers/{ADMIN_DEALER}/orders")
    assert r.status_code == 200, r.text
    assert {o["id"] for o in r.json()} == {str(OFF_A_ORDER_ON_ADMIN_DEALER)}


# ==========================================================================
# v4 item 2 - a canceller can be deleted; the reason survives
# ==========================================================================

def test_a_user_who_cancelled_a_task_can_be_permanently_deleted(world, engine):
    """The constraint and the foreign key contradicted each other.

    FK says ON DELETE SET NULL; the first constraint demanded both
    cancelled_by and cancellation_reason or neither. Deleting the
    canceller NULLed one and left the other, so the delete was refused
    and anyone who had ever cancelled a task became undeletable.
    """
    canceller = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO users (id,email,full_name,role,hashed_password,is_active,is_deleted)"
            " VALUES (:i,'ar_canceller@t.local','Canceller','manager','x',true,false)"
        ).bindparams(i=canceller))
        c.execute(text(
            "UPDATE tasks SET status='cancelled', cancelled_by=:u,"
            " cancellation_reason='dealer closed the account' WHERE id=:t"
        ).bindparams(u=canceller, t=TASK_A))

        # The delete itself is the assertion: this raised IntegrityError.
        c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=canceller))

        row = c.execute(text(
            "SELECT cancelled_by, cancellation_reason FROM tasks WHERE id = :t"
        ).bindparams(t=TASK_A)).first()

    assert row.cancelled_by is None, "the FK should have nulled the canceller"
    assert row.cancellation_reason == "dealer closed the account", (
        "the reason must survive the person - it is the only record of why "
        "the work stopped"
    )


def test_a_canceller_without_a_reason_is_still_rejected(world, engine):
    """The constraint was loosened in one direction only."""
    import sqlalchemy.exc

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        with engine.begin() as c:
            c.execute(text(
                "UPDATE tasks SET cancelled_by = :u, cancellation_reason = NULL WHERE id = :t"
            ).bindparams(u=MGR_A, t=TASK_A))


# ==========================================================================
# v4 item 3 - a closed task stays closed
# ==========================================================================

def _cancel(engine, reason="closed for the season"):
    with engine.begin() as c:
        c.execute(text(
            "UPDATE tasks SET status='cancelled', cancelled_by=:m, cancellation_reason=:r WHERE id=:t"
        ).bindparams(m=MGR_A, r=reason, t=TASK_A))


def _mark_done(engine):
    with engine.begin() as c:
        c.execute(text("UPDATE tasks SET status='done' WHERE id=:t").bindparams(t=TASK_A))


def test_an_officer_cannot_change_a_cancelled_task(world, engine):
    _cancel(engine)
    r = call(OFF_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "in_progress"})
    assert r.status_code == 403, r.text
    assert "reopen" in r.text.lower()


def test_an_officer_cannot_change_a_done_task(world, engine):
    _mark_done(engine)
    r = call(OFF_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "in_progress"})
    assert r.status_code == 403, r.text


def test_their_manager_can_reopen_and_the_cancellation_is_cleared(world, engine):
    _cancel(engine, reason="cancelled by mistake")
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "assigned"})
    assert r.status_code == 200, r.text
    with engine.begin() as c:
        row = c.execute(text(
            "SELECT status, cancelled_by, cancellation_reason FROM tasks WHERE id=:t"
        ).bindparams(t=TASK_A)).first()
    assert row.status == "assigned"
    assert row.cancelled_by is None and row.cancellation_reason is None, (
        "an open task must not still carry 'cancelled because...'"
    )


def test_another_teams_manager_cannot_reopen(world, engine):
    _cancel(engine)
    r = call(MGR_B, "PATCH", f"/api/v1/tasks/{TASK_A}/status", json={"status": "assigned"})
    assert r.status_code == 403, r.text


def test_a_cancelled_task_cannot_be_cancelled_again(world, engine):
    _cancel(engine)
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{TASK_A}/status",
             json={"status": "cancelled", "cancellation_reason": "again"})
    assert r.status_code == 400, r.text


def test_a_manager_cannot_approve_their_own_task(world, engine):
    """Nobody signs off their own work; an admin is the exception."""
    own = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO tasks (id,title,description,assigned_to,assigned_by,due_date,status,is_deleted)"
            " VALUES (:i,'Managers own task','x',:m,:m,:d,'pending_review',false)"
        ).bindparams(i=own, m=MGR_A, d=date.today() + timedelta(days=2)))
    r = call(MGR_A, "PATCH", f"/api/v1/tasks/{own}/review", json={"approve": True})
    with engine.begin() as c:
        c.execute(text("DELETE FROM tasks WHERE id = :i").bindparams(i=own))
    assert r.status_code == 403, r.text
    assert "own task" in r.text.lower()


def test_an_admin_can_approve_their_own_task(world, engine):
    own = uuid.uuid4()
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO tasks (id,title,description,assigned_to,assigned_by,due_date,status,is_deleted)"
            " VALUES (:i,'Admins own task','x',:a,:a,:d,'pending_review',false)"
        ).bindparams(i=own, a=ADMIN, d=date.today() + timedelta(days=2)))
    r = call(ADMIN, "PATCH", f"/api/v1/tasks/{own}/review", json={"approve": True})
    with engine.begin() as c:
        c.execute(text("DELETE FROM tasks WHERE id = :i").bindparams(i=own))
    assert r.status_code == 200, r.text
