"""Officer hierarchy and delegated monitoring: the access boundary.

WHAT THESE TESTS ARE FOR
------------------------
The feature is an access-control change, so the tests that matter are the
ones that prove somebody CANNOT see something. A test that a supervisor can
read their own team's data passes just as happily when the scope filter is
missing altogether - it is the refusals that pin the behaviour down.

So every "can see" assertion here is paired with a "cannot see" assertion
against a deliberately-built outsider: an officer who exists, has data, and
reports to nobody in the supervisor's line. If a scope filter is removed,
the outsider's rows appear and these fail.

THE HIERARCHY UNDER TEST
------------------------
    supervisor (role: field_officer - deliberately NOT "manager")
      +- officer_a
      +- officer_b
           +- officer_c      (a second level, to test the whole subtree)

    outsider                 (reports to nobody; must never be visible)

`supervisor` is a field_officer on purpose. The rule being replaced keyed
on the role name, so a supervising officer saw nothing of their own team. If
these tests used a "manager" they would pass against the old code too and
prove nothing.

This matters more since the October role merge: the old sales_officer role
was folded into field_officer, so a senior officer running a territory now
holds exactly the same role string as the newest recruit. No role means
"supervisor" any more, which is why the reporting line is the only thing
that can answer the question.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.security.bcrypt_password_hasher import BcryptPasswordHasher
from app.main import app

PASSWORD = "Password123!"


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def hierarchy(db_session: AsyncSession):
    """Build the tree above, and tear it down afterwards.

    Users are created with a REAL bcrypt hash rather than the literal
    string "hash" that some other fixtures use, because these tests sign in
    as these people - the whole point is to exercise the live
    authorization path through a real token, not to call the scope helper
    directly. A helper tested in isolation would not have caught a router
    that forgot to call it.
    """
    hasher = BcryptPasswordHasher()
    hashed = hasher.hash(PASSWORD)
    suffix = uuid.uuid4().hex[:8]

    people: dict[str, uuid.UUID] = {
        name: uuid.uuid4()
        for name in (
            "supervisor", "officer_a", "officer_b", "officer_c", "outsider", "hr", "admin",
        )
    }
    roles = {
        "admin": "admin",
        "supervisor": "field_officer",
        "officer_a": "field_officer",
        "officer_b": "field_officer",
        "officer_c": "field_officer",
        "outsider": "field_officer",
        "hr": "hr",
    }

    for index, (name, user_id) in enumerate(people.items()):
        await db_session.execute(
            text(
                """
                INSERT INTO users
                    (id, email, hashed_password, full_name, role, is_active,
                     is_deleted, employee_id, created_at, updated_at)
                VALUES
                    (:id, :email, :pw, :full_name, :role, true, false,
                     :employee_id, now(), now())
                """
            ),
            {
                "id": user_id,
                "email": f"{name}_{suffix}@hierarchy.test",
                "pw": hashed,
                "full_name": f"Test {name}",
                "role": roles[name],
                # employee_id is UNIQUE. Indexed rather than sliced from the
                # name: "officer_a"[:3] and "officer_b"[:3] are both "off".
                "employee_id": f"HT-{suffix[:4]}-{index}",
            },
        )

    await db_session.execute(
        text("UPDATE users SET manager_id = :sup WHERE id = ANY(:ids)"),
        {"sup": people["supervisor"], "ids": [people["officer_a"], people["officer_b"]]},
    )
    await db_session.execute(
        text("UPDATE users SET manager_id = :mid WHERE id = :cid"),
        {"mid": people["officer_b"], "cid": people["officer_c"]},
    )
    # officer_a is given a REAL device binding and a failed-login count.
    # Without this the redaction tests below would pass against unredacted
    # code, because the columns default to NULL and 0 - which is exactly
    # what redaction produces. The test has to have something to lose.
    await db_session.execute(
        text(
            "UPDATE users SET device_id = :dev, failed_logins = 7, "
            "password_changed_by = :by WHERE id = :id"
        ),
        {
            "dev": f"DEVICE-{suffix}",
            "by": people["supervisor"],
            "id": people["officer_a"],
        },
    )
    await db_session.commit()

    yield {"ids": people, "email": lambda n: f"{n}_{suffix}@hierarchy.test"}

    ids = list(people.values())
    # Children first: leave_approval_history -> leave_requests -> users, and
    # manager_id cleared before the users go so the self-FK cannot block.
    await db_session.execute(
        text(
            "DELETE FROM leave_approval_history WHERE leave_request_id IN "
            "(SELECT id FROM leave_requests WHERE officer_id = ANY(:ids))"
        ),
        {"ids": ids},
    )
    await db_session.execute(
        text("DELETE FROM leave_approval_history WHERE decided_by = ANY(:ids)"),
        {"ids": ids},
    )
    await db_session.execute(
        text("DELETE FROM leave_requests WHERE officer_id = ANY(:ids)"), {"ids": ids}
    )
    await db_session.execute(
        text("DELETE FROM notifications WHERE user_id = ANY(:ids)"), {"ids": ids}
    )
    await db_session.execute(
        text("DELETE FROM attendance WHERE user_id = ANY(:ids)"), {"ids": ids}
    )
    await db_session.execute(
        text("UPDATE users SET manager_id = NULL WHERE id = ANY(:ids)"), {"ids": ids}
    )
    await db_session.execute(text("DELETE FROM users WHERE id = ANY(:ids)"), {"ids": ids})
    await db_session.commit()


async def _token(client: AsyncClient, email: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert resp.status_code == 200, f"login failed for {email}: {resp.text}"
    return resp.json()["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _reason(resp) -> str:
    """The human-readable reason from either error envelope.

    This app has two. A FastAPI `HTTPException` serialises as
    `{"detail": ...}`, while a `DomainException` subclass goes through the
    error-handler middleware and comes out as
    `{"code", "message", "request_id"}`. Both shapes appear in these tests
    because the reporting-cycle rule is a domain rule and the scope
    refusals are raised in the routers, so asserting on one key alone gives
    a KeyError that looks like a routing bug.
    """
    body = resp.json()
    return str(body.get("detail") or body.get("message") or body)


async def _submit_leave(db_session: AsyncSession, officer_id: uuid.UUID) -> uuid.UUID:
    """Insert a pending leave request directly.

    Going through POST /leave would also exercise the notice-period rule
    ("planned leave needs 2 days") which is not what these tests are
    about; a row inserted here keeps each test aimed at one rule.
    """
    leave_id = uuid.uuid4()
    start = dt.date.today() + dt.timedelta(days=10)
    await db_session.execute(
        text(
            """
            INSERT INTO leave_requests
                (id, officer_id, leave_type, start_date, end_date, reason,
                 status, created_at, updated_at)
            VALUES (:id, :officer_id, 'planned', :start, :end, 'Test leave',
                    'pending', now(), now())
            """
        ),
        {"id": leave_id, "officer_id": officer_id, "start": start, "end": start},
    )
    await db_session.commit()
    return leave_id


# --------------------------------------------------------------------------
# Leave visibility
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_supervisor_sees_their_team_and_not_an_outsider(
    client, db_session, hierarchy
):
    """The central refusal. If the scope filter on GET /leave is removed,
    the outsider's request appears here and this fails."""
    ids = hierarchy["ids"]
    own = await _submit_leave(db_session, ids["supervisor"])
    team = await _submit_leave(db_session, ids["officer_a"])
    deep = await _submit_leave(db_session, ids["officer_c"])
    outsider = await _submit_leave(db_session, ids["outsider"])

    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.get("/api/v1/leave", headers=_auth(token))
    assert resp.status_code == 200

    visible = {r["id"] for r in resp.json()}
    assert str(own) in visible, "a supervisor must still see their own leave"
    assert str(team) in visible, "a direct report's leave must be visible"
    assert str(deep) in visible, "the whole subtree is visible, not just direct reports"
    assert str(outsider) not in visible, (
        "an officer outside the supervisor's reporting line must NOT be visible - "
        "this is the leak the shared scope filter exists to prevent"
    )


@pytest.mark.asyncio
async def test_a_plain_officer_sees_only_their_own_leave(client, db_session, hierarchy):
    """officer_a supervises nobody, so their team is exactly themselves."""
    ids = hierarchy["ids"]
    own = await _submit_leave(db_session, ids["officer_a"])
    sibling = await _submit_leave(db_session, ids["officer_b"])
    boss = await _submit_leave(db_session, ids["supervisor"])

    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get("/api/v1/leave", headers=_auth(token))
    assert resp.status_code == 200

    visible = {r["id"] for r in resp.json()}
    assert visible == {str(own)}, (
        "an officer with no team sees their own leave and nothing else; "
        f"also saw: {visible - {str(own)}} (sibling={sibling}, boss={boss})"
    )


# --------------------------------------------------------------------------
# Leave decisions
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_supervisor_decides_their_own_officers_leave_with_remarks(
    client, db_session, hierarchy
):
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["officer_a"])

    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(token),
        json={"approve": True, "decision_notes": "Cover arranged with officer_b."},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"

    history = await client.get(f"/api/v1/leave/{leave_id}/history", headers=_auth(token))
    assert history.status_code == 200
    entries = history.json()
    assert len(entries) == 1
    entry = entries[0]
    # The four things the requirement asks an approval history to record.
    assert entry["status"] == "approved"
    assert entry["decided_by"] == str(ids["supervisor"])
    assert entry["remarks"] == "Cover arranged with officer_b."
    assert entry["decided_at"] is not None
    assert entry["is_override"] is False


@pytest.mark.asyncio
async def test_a_supervisor_cannot_decide_an_outsiders_leave(
    client, db_session, hierarchy
):
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["outsider"])

    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(token),
        json={"approve": True},
    )
    assert resp.status_code == 403, resp.text

    # And it really is still pending - a 403 that had already written the
    # row would be worse than no check at all.
    row = await db_session.execute(
        text("SELECT status FROM leave_requests WHERE id = :id"), {"id": leave_id}
    )
    assert row.scalar() == "pending"


@pytest.mark.asyncio
async def test_nobody_approves_their_own_leave(client, db_session, hierarchy):
    """A supervisor is inside their own team scope, so the scope check alone
    would let them sign off their own leave. This is the one case where
    being in scope is not enough."""
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["supervisor"])

    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(token),
        json={"approve": True},
    )
    assert resp.status_code == 403, resp.text
    assert "your own" in _reason(resp).lower()


@pytest.mark.asyncio
async def test_a_supervisor_cannot_reverse_a_decision_but_an_admin_can(
    client, db_session, hierarchy
):
    """Admin override, and the audit trail that makes it reviewable.

    The decision columns on leave_requests hold only the latest decision,
    so without the history table the override would erase the record of the
    rejection it overrode. The final assertion is what proves it did not.
    """
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["officer_a"])

    sup_token = await _token(client, hierarchy["email"]("supervisor"))
    first = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(sup_token),
        json={"approve": False, "decision_notes": "Peak season, cannot spare."},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "rejected"

    # The supervisor cannot think better of it.
    second = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(sup_token),
        json={"approve": True},
    )
    assert second.status_code == 400
    assert "administrator" in _reason(second).lower()

    # The admin can.
    admin_token = await _token(client, "admin@vishakan.com")
    override = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(admin_token),
        json={"approve": True, "decision_notes": "Family emergency, granted."},
    )
    assert override.status_code == 200, override.text
    assert override.json()["status"] == "approved"

    history = await client.get(
        f"/api/v1/leave/{leave_id}/history", headers=_auth(admin_token)
    )
    entries = history.json()
    assert len(entries) == 2, (
        "both decisions must survive; one row means the override overwrote "
        "the decision it was overriding"
    )
    newest, oldest = entries[0], entries[1]
    assert newest["status"] == "approved"
    assert newest["is_override"] is True
    assert newest["remarks"] == "Family emergency, granted."
    assert oldest["status"] == "rejected"
    assert oldest["is_override"] is False
    assert oldest["remarks"] == "Peak season, cannot spare."
    assert oldest["decided_by"] == str(ids["supervisor"])


@pytest.mark.asyncio
async def test_an_officer_can_read_the_history_of_their_own_leave(
    client, db_session, hierarchy
):
    """The remarks are the reason they were refused, so they must be able to
    read them."""
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["officer_a"])

    sup_token = await _token(client, hierarchy["email"]("supervisor"))
    await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(sup_token),
        json={"approve": False, "decision_notes": "Try the following week."},
    )

    own_token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get(f"/api/v1/leave/{leave_id}/history", headers=_auth(own_token))
    assert resp.status_code == 200
    assert resp.json()[0]["remarks"] == "Try the following week."

    # But not somebody else's.
    outsider_leave = await _submit_leave(db_session, ids["outsider"])
    denied = await client.get(
        f"/api/v1/leave/{outsider_leave}/history", headers=_auth(own_token)
    )
    assert denied.status_code == 403


# --------------------------------------------------------------------------
# Assigned officers
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assigned_officers_lists_direct_reports_only(client, hierarchy):
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.get("/api/v1/users/me/assigned-officers", headers=_auth(token))
    assert resp.status_code == 200

    returned = {r["id"] for r in resp.json()}
    assert returned == {str(ids["officer_a"]), str(ids["officer_b"])}, (
        "the Assigned Officers list is who the admin assigned directly - "
        "officer_c reports to officer_b, not to the supervisor"
    )

    # officer_b supervises officer_c, so the UI can show the layer below.
    by_id = {r["id"]: r for r in resp.json()}
    assert by_id[str(ids["officer_b"])]["supervises_others"] is True
    assert by_id[str(ids["officer_a"])]["supervises_others"] is False


@pytest.mark.asyncio
async def test_an_officer_with_no_team_gets_an_empty_list_not_an_error(
    client, hierarchy
):
    """An empty list is the correct, complete answer. A 403 here would make
    the web app unable to decide whether to render the section without
    guessing from the role."""
    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get("/api/v1/users/me/assigned-officers", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_the_assigned_officers_list_does_not_leak_device_ids(
    client, db_session, hierarchy
):
    """Attendance check-in is bound to device_id, which is why GET /users is
    admin-only. This endpoint must not be a way around that."""
    ids = hierarchy["ids"]
    await db_session.execute(
        text("UPDATE users SET device_id = 'secret-device-uuid' WHERE id = :id"),
        {"id": ids["officer_a"]},
    )
    await db_session.commit()

    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.get("/api/v1/users/me/assigned-officers", headers=_auth(token))
    body = resp.text
    assert "secret-device-uuid" not in body
    assert "device_id" not in body


# --------------------------------------------------------------------------
# Reporting cycles
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reporting_cycle_is_refused(client, db_session, hierarchy):
    """Assigning the supervisor under their own officer would make each the
    other's "team" - each could read the other's data and neither would
    have anybody above them."""
    ids = hierarchy["ids"]
    admin_token = await _token(client, "admin@vishakan.com")

    resp = await client.post(
        f"/api/v1/users/{ids['supervisor']}/assignments",
        headers=_auth(admin_token),
        json={
            "manager_id": str(ids["officer_c"]),
            "device_id": None,
            "territory_ids": [],
        },
    )
    assert resp.status_code == 400, resp.text
    assert "loop" in _reason(resp).lower()

    # Nothing was written.
    row = await db_session.execute(
        text("SELECT manager_id FROM users WHERE id = :id"), {"id": ids["supervisor"]}
    )
    assert row.scalar() is None


@pytest.mark.asyncio
async def test_reporting_to_yourself_is_refused(client, hierarchy):
    ids = hierarchy["ids"]
    admin_token = await _token(client, "admin@vishakan.com")
    resp = await client.post(
        f"/api/v1/users/{ids['officer_a']}/assignments",
        headers=_auth(admin_token),
        json={
            "manager_id": str(ids["officer_a"]),
            "device_id": None,
            "territory_ids": [],
        },
    )
    assert resp.status_code == 400
    assert "themselves" in _reason(resp).lower()


# --------------------------------------------------------------------------
# The other monitoring surfaces
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attendance_history_follows_the_reporting_line(
    client, db_session, hierarchy
):
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("supervisor"))

    allowed = await client.get(
        f"/api/v1/attendance/officer/{ids['officer_c']}", headers=_auth(token)
    )
    assert allowed.status_code == 200, allowed.text

    refused = await client.get(
        f"/api/v1/attendance/officer/{ids['outsider']}", headers=_auth(token)
    )
    assert refused.status_code == 403, refused.text


@pytest.mark.asyncio
async def test_a_supervisor_can_open_the_team_screens_and_a_lone_officer_cannot(
    client, hierarchy
):
    """The admission half of the rule.

    A supervising officer's role is "field_officer", so under the old
    `require_role(ADMIN, MANAGER)` gate they were refused their own team's
    screens entirely. An officer with no team is still refused - admission
    is "do you supervise anybody", not "are you signed in".
    """
    sup_token = await _token(client, hierarchy["email"]("supervisor"))
    lone_token = await _token(client, hierarchy["email"]("officer_a"))

    for path in ("/api/v1/attendance/roster-status", "/api/v1/location/active"):
        assert (
            await client.get(path, headers=_auth(sup_token))
        ).status_code == 200, f"a supervisor must reach {path}"
        assert (
            await client.get(path, headers=_auth(lone_token))
        ).status_code == 403, f"an officer with no team must not reach {path}"


@pytest.mark.asyncio
async def test_asking_for_another_officers_tasks_is_refused_not_silently_rescoped(
    client, hierarchy
):
    """The old code replaced `assigned_to` with the caller's own id, so an
    officer asking for a colleague's tasks got their OWN tasks back in a
    200 - a wrong answer dressed as a right one."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get(
        f"/api/v1/tasks?assigned_to={ids['outsider']}", headers=_auth(token)
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_an_admin_sees_everybody(client, db_session, hierarchy):
    """The other side of the boundary: scoping must not have narrowed the
    admin's view, which the requirements keep complete."""
    ids = hierarchy["ids"]
    outsider_leave = await _submit_leave(db_session, ids["outsider"])
    team_leave = await _submit_leave(db_session, ids["officer_c"])

    admin_token = await _token(client, "admin@vishakan.com")
    resp = await client.get("/api/v1/leave", headers=_auth(admin_token))
    assert resp.status_code == 200
    visible = {r["id"] for r in resp.json()}
    assert str(outsider_leave) in visible
    assert str(team_leave) in visible


# --------------------------------------------------------------------------
# HR: reads everything, commands nothing
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hr_sees_every_officers_leave(client, db_session, hierarchy):
    """HR monitors the whole company, so the reporting line does not apply."""
    ids = hierarchy["ids"]
    inside = await _submit_leave(db_session, ids["officer_c"])
    outside = await _submit_leave(db_session, ids["outsider"])

    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.get("/api/v1/leave", headers=_auth(token))
    assert resp.status_code == 200
    visible = {r["id"] for r in resp.json()}
    assert str(inside) in visible
    assert str(outside) in visible, "HR is company-wide by design"


@pytest.mark.asyncio
async def test_hr_cannot_decide_anybodys_leave(client, db_session, hierarchy):
    """The trap this role creates, pinned down.

    `can_view_officer` returns True for HR against every officer, and the
    leave decision endpoint used to ask exactly that question. Had HR been
    added without splitting viewing from authority, HR would have been able
    to approve any leave request in the company - an escalation granted by
    accident.
    """
    ids = hierarchy["ids"]
    leave_id = await _submit_leave(db_session, ids["officer_a"])

    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.patch(
        f"/api/v1/leave/{leave_id}/decision",
        headers=_auth(token),
        json={"approve": True, "decision_notes": "HR should not be able to do this."},
    )
    assert resp.status_code == 403, resp.text

    row = await db_session.execute(
        text("SELECT status FROM leave_requests WHERE id = :id"), {"id": leave_id}
    )
    assert row.scalar() == "pending", "the request must be untouched"


@pytest.mark.asyncio
async def test_hr_can_open_the_monitoring_screens(client, hierarchy):
    """Attendance roster and the live map are HR's actual job."""
    token = await _token(client, hierarchy["email"]("hr"))
    for path in ("/api/v1/attendance/roster-status", "/api/v1/location/active"):
        resp = await client.get(path, headers=_auth(token))
        assert resp.status_code == 200, f"HR must reach {path}: {resp.text}"


@pytest.mark.asyncio
async def test_hr_cannot_change_assignments(client, hierarchy):
    """Monitoring, not administration: HR must not restructure the hierarchy."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.post(
        f"/api/v1/users/{ids['officer_a']}/assignments",
        headers=_auth(token),
        json={"manager_id": str(ids["outsider"]), "device_id": None, "territory_ids": []},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_hr_cannot_give_kudos(client, hierarchy):
    """Kudos feed the momentum score, so only a supervisor may award them."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.post(
        "/api/v1/momentum/kudos",
        headers=_auth(token),
        json={"to_user_id": str(ids["officer_a"]), "message": "Well done"},
    )
    assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# GET /users/{id} - the Officer 360 profile
#
# Two separate questions, and the old code answered both with one role-name
# check: WHO may open a profile, and WHAT a profile shows. Widening the
# first must not widen the second, so each of these tests pins one of them.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supervisor_can_open_their_own_officers_profile(client, hierarchy):
    """The whole subtree, not just direct reports.

    Previously 403: the check was `role in (admin, manager)` and a
    supervising field_officer matched neither, so the Officer 360 page was
    dead for exactly the person who needed it.
    """
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("supervisor"))
    for name in ("officer_a", "officer_b", "officer_c"):
        resp = await client.get(f"/api/v1/users/{ids[name]}", headers=_auth(token))
        assert resp.status_code == 200, f"{name}: {resp.text}"


@pytest.mark.asyncio
async def test_supervisor_cannot_open_an_outsiders_profile(client, hierarchy):
    """The paired refusal. Without this the test above proves nothing."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.get(f"/api/v1/users/{ids['outsider']}", headers=_auth(token))
    assert resp.status_code == 403, _reason(resp)


@pytest.mark.asyncio
async def test_officer_cannot_open_their_supervisors_profile(client, hierarchy):
    """Visibility runs downwards only."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get(f"/api/v1/users/{ids['supervisor']}", headers=_auth(token))
    assert resp.status_code == 403, _reason(resp)

    own = await client.get(f"/api/v1/users/{ids['officer_a']}", headers=_auth(token))
    assert own.status_code == 200, "an officer must still read their own record"


@pytest.mark.asyncio
async def test_hr_can_open_any_officers_profile(client, hierarchy):
    """HR monitors the whole company, so every profile is in read scope."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("hr"))
    for name in ("supervisor", "officer_a", "officer_c", "outsider"):
        resp = await client.get(f"/api/v1/users/{ids[name]}", headers=_auth(token))
        assert resp.status_code == 200, f"{name}: {resp.text}"


@pytest.mark.asyncio
async def test_device_id_is_hidden_from_hr_and_supervisors(client, hierarchy):
    """The device binding must not travel with the widened access.

    Attendance check-in is bound to `device_id`. Anybody holding another
    officer's device id can impersonate their check-in, which is why
    `GET /users` is admin-only and why the Assigned Officers list uses a
    lean schema instead of `UserResponse`. Opening a profile is a
    monitoring action; it must not hand out the credential that attendance
    integrity rests on.
    """
    ids = hierarchy["ids"]
    for who in ("supervisor", "hr"):
        token = await _token(client, hierarchy["email"](who))
        resp = await client.get(f"/api/v1/users/{ids['officer_a']}", headers=_auth(token))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["device_id"] is None, (
            f"{who} received officer_a's device id ({body['device_id']!r}). "
            "That is the attendance credential."
        )
        assert body["failed_logins"] == 0, f"{who} received the login-failure count"
        assert body["password_changed_by"] is None, (
            f"{who} received the password-change audit trail"
        )
        # The fields the screen actually needs must still arrive, or the
        # redaction has just broken the page it was protecting.
        assert body["full_name"] == "Test officer_a"
        assert body["employee_id"]
        assert body["role"] == "field_officer"


@pytest.mark.asyncio
async def test_admin_still_sees_the_device_binding(client, hierarchy):
    """Redaction must not blind the one role that administers devices.

    Admin assigns and clears device bindings from this same screen. If this
    fails, the redaction above was written as a blanket filter rather than
    a non-admin one.
    """
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("admin"))
    resp = await client.get(f"/api/v1/users/{ids['officer_a']}", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["device_id"] is not None, "admin lost the device binding"
    assert body["device_id"].startswith("DEVICE-")
    assert body["failed_logins"] == 7, "admin lost the login-failure count"
    assert body["password_changed_by"] is not None, "admin lost the password audit"


@pytest.mark.asyncio
async def test_officer_still_sees_their_own_device_binding(client, hierarchy):
    """Your own record is not redacted - you already know your own device."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get(f"/api/v1/users/{ids['officer_a']}", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_id"] is not None


# ---------------------------------------------------------------------------
# The device id must not leak through ATTENDANCE either.
#
# `AttendanceResponse` carries `check_in_device_id`, and both cross-officer
# attendance readers are open to supervisors and to HR. Redacting the
# profile alone would have been theatre - the same value sat one screen
# away on the Attendance tab.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def attendance_row(db_session: AsyncSession, hierarchy):
    """One real attendance row for officer_a, with a real device id."""
    ids = hierarchy["ids"]
    device = f"PHONE-{uuid.uuid4().hex[:8]}"
    await db_session.execute(
        text(
            """
            INSERT INTO attendance
                (id, user_id, date, check_in_time, check_in_location,
                 check_in_device_id, is_fake_gps, is_gps_disabled,
                 created_at, updated_at)
            VALUES
                (:id, :uid, :d, now(),
                 ST_SetSRID(ST_MakePoint(78.146, 11.664), 4326)::geography,
                 :dev, false, false, now(), now())
            """
        ),
        {
            "id": uuid.uuid4(),
            "uid": ids["officer_a"],
            "d": dt.date.today(),
            "dev": device,
        },
    )
    await db_session.commit()
    # The hierarchy fixture deletes attendance for these users on teardown.
    return device


@pytest.mark.asyncio
async def test_attendance_history_hides_the_device_id(client, hierarchy, attendance_row):
    """Officer 360's Attendance tab must not carry the check-in credential."""
    ids = hierarchy["ids"]
    for who in ("supervisor", "hr"):
        token = await _token(client, hierarchy["email"](who))
        resp = await client.get(
            f"/api/v1/attendance/officer/{ids['officer_a']}", headers=_auth(token)
        )
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        assert rows, "the attendance row must still be returned"
        for row in rows:
            assert row["check_in_device_id"] != attendance_row, (
                f"{who} received officer_a's check-in device id. Attendance "
                "check-in is bound to it."
            )
            assert row["check_in_device_id"] == "[hidden]"


@pytest.mark.asyncio
async def test_daily_attendance_list_hides_the_device_id(client, hierarchy, attendance_row):
    """The same for the day-roster list, which HR uses for date filters."""
    today = dt.date.today().isoformat()
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.get(f"/api/v1/attendance?date={today}", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    mine = [r for r in resp.json() if r["user_id"] == str(hierarchy["ids"]["officer_a"])]
    assert mine, "officer_a's row must be present for HR"
    for row in mine:
        assert row["check_in_device_id"] != attendance_row
        assert row["check_in_device_id"] == "[hidden]"


@pytest.mark.asyncio
async def test_admin_still_sees_the_check_in_device_id(client, hierarchy, attendance_row):
    """Admin investigates attendance disputes and needs the real value."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("admin"))
    resp = await client.get(
        f"/api/v1/attendance/officer/{ids['officer_a']}", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert rows
    assert rows[0]["check_in_device_id"] == attendance_row, "admin lost the device id"


@pytest.mark.asyncio
async def test_officer_still_sees_their_own_check_in_device_id(client, hierarchy, attendance_row):
    """You already know your own phone; redacting it would be pointless."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("officer_a"))
    resp = await client.get(
        f"/api/v1/attendance/officer/{ids['officer_a']}", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert rows
    assert rows[0]["check_in_device_id"] == attendance_row


# ---------------------------------------------------------------------------
# GET /attendance/monthly-summary - the HR dashboard's month filter
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def november_month(db_session: AsyncSession, hierarchy):
    """A fixed past month with known attendance and one approved leave.

    November 2026 is used because it is over: a month still running would
    make `working_days_elapsed` move with the clock and the assertions
    would decay into a time bomb like test_location_flow's.

    officer_a: checked in on Mon 2 Nov (08:30, on time, closed after 8h)
               and Tue 3 Nov (09:45, late, never closed).
    officer_a: approved leave Sat 7 Nov - Mon 9 Nov. That range spans
               Sunday 8 Nov, so it must count as TWO leave days, not three.
    outsider:  one attendance row, so the scope assertions have something
               to catch.
    """
    ids = hierarchy["ids"]

    async def att(uid, day, check_in, check_out):
        await db_session.execute(
            text(
                """
                INSERT INTO attendance
                    (id, user_id, date, check_in_time, check_out_time,
                     check_in_location, check_in_device_id,
                     is_fake_gps, is_gps_disabled, created_at, updated_at)
                VALUES
                    (:id, :uid, :d, :ci, :co,
                     ST_SetSRID(ST_MakePoint(78.146, 11.664), 4326)::geography,
                     'FIXTURE-DEVICE', false, false, now(), now())
                """
            ),
            {
                "id": uuid.uuid4(),
                "uid": uid,
                "d": day,
                "ci": check_in,
                "co": check_out,
            },
        )

    # Times are written as IST, which is what the officer's phone reported
    # and what the "late after 09:00" rule is expressed in.
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    await att(
        ids["officer_a"], dt.date(2026, 11, 2),
        dt.datetime(2026, 11, 2, 8, 30, tzinfo=ist),
        dt.datetime(2026, 11, 2, 16, 30, tzinfo=ist),
    )
    await att(
        ids["officer_a"], dt.date(2026, 11, 3),
        dt.datetime(2026, 11, 3, 9, 45, tzinfo=ist),
        None,
    )
    await att(
        ids["outsider"], dt.date(2026, 11, 2),
        dt.datetime(2026, 11, 2, 8, 0, tzinfo=ist),
        dt.datetime(2026, 11, 2, 17, 0, tzinfo=ist),
    )
    await db_session.execute(
        text(
            """
            INSERT INTO leave_requests
                (id, officer_id, leave_type, start_date, end_date, reason,
                 status, created_at, updated_at, is_deleted)
            VALUES
                (:id, :uid, 'planned', :a, :b, 'Fixture leave',
                 'approved', now(), now(), false)
            """
        ),
        {
            "id": uuid.uuid4(),
            "uid": ids["officer_a"],
            "a": dt.date(2026, 11, 7),
            "b": dt.date(2026, 11, 9),
        },
    )
    await db_session.commit()
    yield
    # hierarchy's teardown removes attendance and leave_requests for these ids.


def _officer(summary: dict, officer_id) -> dict:
    match = [o for o in summary["officers"] if o["officer_id"] == str(officer_id)]
    assert match, f"{officer_id} missing from the summary"
    return match[0]


@pytest.mark.asyncio
async def test_monthly_summary_counts_are_measured_not_assumed(
    client, hierarchy, november_month
):
    """Present, late, closed and worked hours must match the real rows."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.get(
        "/api/v1/attendance/monthly-summary?month=2026-11", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    summary = resp.json()

    a = _officer(summary, ids["officer_a"])
    assert a["present_days"] == 2, a
    assert a["late_days"] == 1, "only the 09:45 check-in is late"
    assert a["closed_days"] == 1, "only 2 Nov was checked out"
    # 08:30 -> 16:30 is 8 hours. The unclosed day contributes nothing
    # rather than an assumed shift length.
    assert a["worked_hours"] == 8.0, a

    # An officer with no rows at all reports zeros, which is the true
    # answer - not an absence of the row.
    c = _officer(summary, ids["officer_c"])
    assert c["present_days"] == 0 and c["worked_hours"] == 0.0


@pytest.mark.asyncio
async def test_monthly_summary_counts_leave_only_on_working_days(
    client, hierarchy, november_month
):
    """7-9 Nov 2026 spans a Sunday, so it is two leave days, not three.

    If this returns 3 the leave count is being taken from the raw date
    range, and present + leave can then exceed the working days in the
    month - which is how an attendance screen starts contradicting itself.
    """
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.get(
        "/api/v1/attendance/monthly-summary?month=2026-11", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    assert _officer(resp.json(), ids["officer_a"])["leave_days"] == 2


@pytest.mark.asyncio
async def test_monthly_summary_working_days_exclude_sundays(
    client, hierarchy, november_month
):
    """November 2026 has 30 days and 5 Sundays (1, 8, 15, 22, 29) -> 25.

    Computed from the company's own Mon-Sat-minus-holiday_calendar rule,
    so this also fails if a holiday row is added without the query
    honouring it.
    """
    token = await _token(client, hierarchy["email"]("hr"))
    resp = await client.get(
        "/api/v1/attendance/monthly-summary?month=2026-11", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["working_days"] == 25, body["working_days"]
    assert body["month_start"] == "2026-11-01"
    assert body["month_end"] == "2026-11-30"
    # The missing per-officer expected-days field must be declared, not
    # quietly replaced by a plausible percentage.
    assert any(
        u["field"] == "expected_working_days_per_officer" for u in body["unavailable"]
    )
    assert not any("percent" in k for o in body["officers"] for k in o)


@pytest.mark.asyncio
async def test_monthly_summary_is_scoped_to_the_callers_team(
    client, hierarchy, november_month
):
    """A supervisor's month view is their own subtree, never the company."""
    ids = hierarchy["ids"]
    token = await _token(client, hierarchy["email"]("supervisor"))
    resp = await client.get(
        "/api/v1/attendance/monthly-summary?month=2026-11", headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    returned = {o["officer_id"] for o in resp.json()["officers"]}
    assert str(ids["officer_a"]) in returned
    assert str(ids["officer_c"]) in returned, "the whole subtree, not just direct reports"
    assert str(ids["outsider"]) not in returned, (
        "the outsider has attendance rows in this month and must not appear"
    )


@pytest.mark.asyncio
async def test_monthly_summary_rejects_a_malformed_month(client, hierarchy):
    """A bad month must be a 400, not a 500."""
    token = await _token(client, hierarchy["email"]("hr"))
    for bad in ("2026", "November", "2026-13-01", ""):
        resp = await client.get(
            f"/api/v1/attendance/monthly-summary?month={bad}", headers=_auth(token)
        )
        assert resp.status_code in (400, 422), f"{bad!r} gave {resp.status_code}"


@pytest.mark.asyncio
async def test_monthly_summary_refuses_an_ordinary_officer(client, hierarchy):
    """It is a supervisory screen: TeamAccess, not any signed-in user."""
    token = await _token(client, hierarchy["email"]("officer_c"))
    resp = await client.get(
        "/api/v1/attendance/monthly-summary?month=2026-11", headers=_auth(token)
    )
    assert resp.status_code == 403, _reason(resp)
