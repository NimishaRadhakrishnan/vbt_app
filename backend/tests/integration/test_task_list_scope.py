"""GET /tasks must not hand an officer the whole company's work.

Found on 23 December by diffing for lines LOST rather than lines added.
`list_tasks` had the 403 for "you named someone outside your line" but
had lost the `else` branch that scopes the query when no officer is named
at all - so the guard fired only when an attacker said who they were
after, and did nothing when they asked for everything.

`restrict_to_ids` was still imported and never called. Imported-but-unused
is the tell, and no test existed to notice.

These tests go at the endpoint, not at the helper. A unit test of
restrict_to_ids would have passed throughout: the helper was never
broken, it just was not called.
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

# Two officers with no relationship to each other, and the manager of one.
OFFICER_A = uuid.UUID("dddddddd-0000-0000-0000-00000000000a")
OFFICER_B = uuid.UUID("dddddddd-0000-0000-0000-00000000000b")
MANAGER_A = uuid.UUID("dddddddd-0000-0000-0000-00000000000c")
ADMIN = uuid.UUID("dddddddd-0000-0000-0000-00000000000d")

TASK_A = uuid.UUID("dddddddd-1111-0000-0000-00000000000a")
TASK_B = uuid.UUID("dddddddd-1111-0000-0000-00000000000b")


@pytest.fixture(scope="module")
def engine():
    return create_engine(DB_URL)


@pytest.fixture(autouse=True)
def setup(engine):
    from app.infrastructure.database.session import engine as app_engine

    def dispose():
        try:
            asyncio.run(app_engine.dispose())
        except Exception:
            pass

    dispose()
    users = (OFFICER_A, OFFICER_B, MANAGER_A, ADMIN)
    with engine.begin() as c:
        for t in (TASK_A, TASK_B):
            c.execute(text("DELETE FROM tasks WHERE id = :t").bindparams(t=t))
        for u in users:
            c.execute(text("DELETE FROM tasks WHERE assigned_to = :u OR assigned_by = :u").bindparams(u=u))
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))

        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active)
                          VALUES (:i,'scope_mgr@t.local','Scope Manager','manager','x',true)""")
                  .bindparams(i=MANAGER_A))
        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active)
                          VALUES (:i,'scope_admin@t.local','Scope Admin','admin','x',true)""")
                  .bindparams(i=ADMIN))
        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active,manager_id)
                          VALUES (:i,'scope_a@t.local','Scope A','field_officer','x',true,:m)""")
                  .bindparams(i=OFFICER_A, m=MANAGER_A))
        c.execute(text("""INSERT INTO users (id,email,full_name,role,hashed_password,is_active)
                          VALUES (:i,'scope_b@t.local','Scope B','field_officer','x',true)""")
                  .bindparams(i=OFFICER_B))

        due = date.today() + timedelta(days=3)
        for tid, owner, title in ((TASK_A, OFFICER_A, "A private task"),
                                  (TASK_B, OFFICER_B, "B private task")):
            c.execute(text("""INSERT INTO tasks (id,title,description,assigned_to,assigned_by,
                                                 due_date,status,is_deleted)
                              VALUES (:i,:t,'x',:o,:by,:d,'assigned',false)""")
                      .bindparams(i=tid, t=title, o=owner, by=MANAGER_A, d=due))
    yield
    with engine.begin() as c:
        for t in (TASK_A, TASK_B):
            c.execute(text("DELETE FROM tasks WHERE id = :t").bindparams(t=t))
        for u in users:
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))
    dispose()


def _list_tasks(user_id, role, query: str = ""):
    from app.application.dto.auth_dto import CurrentUserOutput
    from app.infrastructure.database.session import engine as app_engine
    from app.main import app
    from app.presentation.api.v1.dependencies import get_current_user

    app.dependency_overrides[get_current_user] = lambda: CurrentUserOutput(
        user_id=user_id, email="t@t", full_name="T", role=role, is_active=True, employee_id="E"
    )
    try:
        asyncio.run(app_engine.dispose())
    except Exception:
        pass

    async def go():
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                return await c.get(f"/api/v1/tasks{query}")
        finally:
            app.dependency_overrides.clear()
            await app_engine.dispose()

    return asyncio.run(go())


def _titles(response):
    return {t["title"] for t in response.json()}


def test_an_officer_listing_tasks_does_not_see_another_officers(setup):
    """The hole, stated plainly.

    No `assigned_to` parameter. Officer A asks for tasks. Before the fix
    this returned every task in the database, B's included.
    """
    r = _list_tasks(OFFICER_A, "field_officer")

    assert r.status_code == 200, r.text
    titles = _titles(r)
    assert "A private task" in titles, "an officer must still see their own tasks"
    assert "B private task" not in titles, (
        "GET /tasks with no assigned_to returned another officer's tasks - "
        "the scope filter is not being applied"
    )


def test_the_unfiltered_list_is_not_simply_everything(setup, engine):
    """Guards against a fix that returns an empty list and looks correct."""
    with engine.begin() as c:
        total = c.execute(text("SELECT count(*) FROM tasks WHERE is_deleted = false")).scalar()

    r = _list_tasks(OFFICER_A, "field_officer")
    returned = len(r.json())

    assert returned >= 1, "the officer's own task should be there"
    assert returned < total, (
        f"returned {returned} of {total} tasks - that is the whole table, not a scoped view"
    )


def test_a_manager_sees_their_own_officers_tasks(setup):
    r = _list_tasks(MANAGER_A, "manager")

    assert r.status_code == 200
    titles = _titles(r)
    assert "A private task" in titles, "a manager must see tasks of officers reporting to them"
    assert "B private task" not in titles, "a manager must not see an unrelated officer's tasks"


def test_an_admin_sees_everything(setup):
    """None means unrestricted. The fix must not scope admins to nothing."""
    r = _list_tasks(ADMIN, "admin")

    assert r.status_code == 200
    titles = _titles(r)
    assert {"A private task", "B private task"} <= titles


def test_naming_an_officer_outside_your_line_is_still_refused(setup):
    """The guard that did work must keep working."""
    r = _list_tasks(OFFICER_A, "field_officer", f"?assigned_to={OFFICER_B}")

    assert r.status_code == 403


def test_naming_your_own_id_still_works(setup):
    r = _list_tasks(OFFICER_A, "field_officer", f"?assigned_to={OFFICER_A}")

    assert r.status_code == 200
    assert _titles(r) == {"A private task"}


def test_a_status_filter_does_not_drop_the_scope(setup):
    """Both conditions have to survive being combined.

    restrict_to_ids appends to the end of the query string, so a filter
    added afterwards must not land between it and its WHERE.
    """
    r = _list_tasks(OFFICER_A, "field_officer", "?status_filter=assigned")

    assert r.status_code == 200, r.text
    assert "B private task" not in _titles(r)


def test_restrict_to_ids_is_actually_called(setup):
    """Imported-but-never-called was the tell. Pin it.

    A behavioural test can be satisfied by a different implementation, so
    this is deliberately structural: if someone scopes the query another
    way, delete this test on purpose rather than discovering the import
    rotted again.
    """
    from pathlib import Path

    source = Path(__file__).resolve().parents[2] / "app/presentation/api/v1/routers/task_router.py"
    text_ = source.read_text()
    calls = text_.count("restrict_to_ids(")
    assert calls >= 1, "restrict_to_ids is imported but never called - the scope filter is missing"


def test_no_router_imports_the_scope_filter_without_using_it():
    """The class of bug, not the two instances.

    Both December regressions looked identical from the outside:
    `restrict_to_ids` sitting in the import list of a router that never
    called it, because a merge dropped the call and kept the import.
    Python does not complain about that, linters treat it as a used name
    if anything else in the module mentions it, and no behavioural test
    noticed because the endpoints still returned 200.

    If a router genuinely stops needing the filter, remove the import in
    the same change. That is the whole contract.
    """
    import re
    from pathlib import Path

    routers = Path(__file__).resolve().parents[2] / "app/presentation/api/v1/routers"
    offenders = []
    for path in sorted(routers.glob("*.py")):
        source = path.read_text()
        imported = re.search(r"^\s*restrict_to_ids,\s*$|import restrict_to_ids", source, re.M)
        if not imported:
            continue
        called = re.search(r"restrict_to_ids\s*\(", source)
        if not called:
            offenders.append(path.name)

    assert not offenders, (
        "These routers import the officer scope filter and never call it, which "
        "is what made GET /tasks return the whole company in December: "
        + ", ".join(offenders)
    )
