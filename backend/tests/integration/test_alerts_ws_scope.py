"""/ws/alerts must not stream the whole company to whoever connects.

Until 24 December it did: token checked, then every message on the
global `alerts` channel forwarded to anyone. Those alerts carry officer
names, ids and territory-violation events.

These tests are written around who does NOT receive an alert, because
that is the half that was broken and the half a "does it work?" test
never covers. A delivery test passes on a completely unscoped socket.

The Redis pubsub listen() loop is replaced with a scripted sequence of
messages, and the socket with a recorder. What is under test is the
filtering decision, not Redis.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

import pytest
from sqlalchemy import create_engine, text

import os

logging.disable(logging.CRITICAL)

from app.presentation.api.v1 import websocket_router as wsr  # noqa: E402

DB_URL = (
    f"postgresql+psycopg2://{os.getenv('POSTGRES_USER','vbt')}:{os.getenv('POSTGRES_PASSWORD','vbt')}"
    f"@{os.getenv('POSTGRES_HOST','127.0.0.1')}:{os.getenv('POSTGRES_PORT','5433')}/{os.getenv('POSTGRES_DB','vbt')}"
)

ADMIN = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000a")
HR = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000b")
SUP_A = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000c")
OFFICER_A = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000d")
SUP_B = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000e")
OFFICER_B = uuid.UUID("eeeeeeee-0000-0000-0000-00000000000f")
LONE = uuid.UUID("eeeeeeee-0000-0000-0000-000000000010")
DISABLED_SUP = uuid.UUID("eeeeeeee-0000-0000-0000-000000000011")

ALL_USERS = (ADMIN, HR, SUP_A, OFFICER_A, SUP_B, OFFICER_B, LONE, DISABLED_SUP)


@pytest.fixture(scope="module")
def engine():
    return create_engine(DB_URL)


@pytest.fixture(autouse=True)
def people(engine):
    """Two separate teams, a lone officer, and a deactivated supervisor."""
    with engine.begin() as c:
        for u in ALL_USERS:
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))

        def add(uid, email, role, manager=None, active=True, deleted=False):
            c.execute(
                text(
                    "INSERT INTO users (id,email,full_name,role,hashed_password,"
                    "is_active,is_deleted,manager_id) "
                    "VALUES (:i,:e,:n,:r,'x',:a,:d,:m)"
                ).bindparams(i=uid, e=email, n=email.split("@")[0], r=role,
                             a=active, d=deleted, m=manager)
            )

        add(ADMIN, "ws_admin@t.local", "admin")
        add(HR, "ws_hr@t.local", "hr")
        add(SUP_A, "ws_supa@t.local", "manager")
        add(SUP_B, "ws_supb@t.local", "manager")
        add(OFFICER_A, "ws_offa@t.local", "field_officer", manager=SUP_A)
        add(OFFICER_B, "ws_offb@t.local", "field_officer", manager=SUP_B)
        add(LONE, "ws_lone@t.local", "field_officer")
        add(DISABLED_SUP, "ws_disabled@t.local", "manager", active=False)
        # The disabled supervisor must genuinely have a team, or the test
        # would pass for the wrong reason.
        c.execute(text("UPDATE users SET manager_id = :m WHERE id = :u")
                  .bindparams(m=DISABLED_SUP, u=OFFICER_B))
    yield
    with engine.begin() as c:
        c.execute(text("UPDATE users SET manager_id = NULL WHERE id = :u").bindparams(u=OFFICER_B))
        for u in ALL_USERS:
            c.execute(text("DELETE FROM users WHERE id = :u").bindparams(u=u))


class _Claims:
    def __init__(self, user_id, role):
        self.user_id = user_id
        self.role = role


class _RecordingSocket:
    """Captures what was sent and whether the socket was closed."""

    def __init__(self):
        self.sent = []
        self.close_code = None

    async def send_json(self, data):
        self.sent.append(data)

    async def send_text(self, data):
        self.sent.append(json.loads(data))

    async def receive_text(self):
        await asyncio.sleep(3600)

    async def close(self, code=None):
        self.close_code = code

    @property
    def officer_ids(self):
        return [m.get("officer_id") for m in self.sent]


class _ScriptedPubSub:
    def __init__(self, messages):
        self._messages = messages

    async def subscribe(self, _channel):
        return None

    async def unsubscribe(self, _channel):
        return None

    async def close(self):
        return None

    async def listen(self):
        for m in self._messages:
            yield {"type": "message", "data": json.dumps(m)}
            await asyncio.sleep(0)


class _FakeRedis:
    def __init__(self, messages):
        self._messages = messages

    def pubsub(self):
        return _ScriptedPubSub(self._messages)


class _FakeManager:
    async def connect(self, _ws):
        return None

    def disconnect(self, _ws):
        return None


class _FakeTokenService:
    def __init__(self, claims):
        self._claims = claims

    async def decode_access_token(self, _token):
        return self._claims


def _run_socket(viewer_id, role, messages, timeout=5.0):
    """Connect as this viewer, play these alerts, return what arrived."""
    socket = _RecordingSocket()

    async def go():
        task = asyncio.create_task(
            wsr.websocket_alerts_endpoint(
                websocket=socket,
                manager=_FakeManager(),
                redis=_FakeRedis(messages),
                token_service=_FakeTokenService(_Claims(viewer_id, role)),
                token="irrelevant",
            )
        )
        # Long enough for the scripted messages to drain, short enough
        # not to sit on the receive_text() that holds the socket open.
        await asyncio.sleep(0.4)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(asyncio.wait_for(go(), timeout))
    return socket


def _alert(officer_id, kind="territory_violation"):
    body = {"type": kind, "message": "something happened"}
    if officer_id is not None:
        body["officer_id"] = str(officer_id)
    return body


ALERTS = [_alert(OFFICER_A), _alert(OFFICER_B), _alert(None)]


# --------------------------------------------------------------------------
# Who does NOT receive
# --------------------------------------------------------------------------

def test_a_supervisor_does_not_receive_another_teams_alert(people):
    """The leak, stated as a negative."""
    socket = _run_socket(SUP_A, "manager", ALERTS)

    assert str(OFFICER_B) not in socket.officer_ids, (
        "a supervisor received an alert about an officer outside their team"
    )


def test_a_supervisor_does_not_receive_unattributed_alerts(people):
    socket = _run_socket(SUP_A, "manager", ALERTS)

    assert None not in socket.officer_ids, (
        "an alert naming no officer cannot be shown to be in scope and must "
        "not reach a supervisor"
    )


def test_an_officer_with_no_team_is_refused(people):
    socket = _run_socket(LONE, "field_officer", ALERTS)

    assert socket.close_code == 1008
    assert socket.sent == [], "an officer with no team received alerts"


def test_a_deactivated_supervisor_is_refused(people):
    """Their token is still valid; the account is not."""
    socket = _run_socket(DISABLED_SUP, "manager", ALERTS)

    assert socket.close_code == 1008
    assert socket.sent == [], "a deactivated user received alerts"


def test_a_deleted_user_is_refused(people, engine):
    with engine.begin() as c:
        c.execute(text("UPDATE users SET is_deleted = true WHERE id = :u").bindparams(u=SUP_A))

    socket = _run_socket(SUP_A, "manager", ALERTS)

    assert socket.close_code == 1008
    assert socket.sent == []


def test_a_user_who_no_longer_exists_is_refused(people):
    socket = _run_socket(uuid.uuid4(), "manager", ALERTS)

    assert socket.close_code == 1008
    assert socket.sent == []


def test_an_admin_role_claim_does_not_bypass_the_account_check(people, engine):
    """A disabled account cannot talk its way in with its own token.

    Admission reads the database against the token's subject. Claiming
    admin in a token minted before deactivation must not be enough.
    """
    with engine.begin() as c:
        c.execute(text("UPDATE users SET is_active = false WHERE id = :u").bindparams(u=ADMIN))

    socket = _run_socket(ADMIN, "admin", ALERTS)

    assert socket.close_code == 1008
    assert socket.sent == []


def test_a_malformed_officer_id_is_not_forwarded_to_a_supervisor(people):
    """Fails closed. An id that cannot be parsed cannot be scoped."""
    socket = _run_socket(SUP_A, "manager", [{"type": "x", "officer_id": "not-a-uuid"}])

    assert socket.sent == []


def test_a_non_json_payload_does_not_break_the_socket(people):
    """A bad message must not take the feed down for everyone on it."""
    socket = _run_socket(SUP_A, "manager", ALERTS)
    assert str(OFFICER_A) in socket.officer_ids


# --------------------------------------------------------------------------
# Who DOES receive - so the fix is not simply "send nothing"
# --------------------------------------------------------------------------

def test_a_supervisor_receives_their_own_teams_alert(people):
    socket = _run_socket(SUP_A, "manager", ALERTS)

    assert str(OFFICER_A) in socket.officer_ids, (
        "a supervisor must still receive alerts for their own officers"
    )


def test_an_admin_receives_every_alert_including_unattributed(people):
    socket = _run_socket(ADMIN, "admin", ALERTS)

    assert str(OFFICER_A) in socket.officer_ids
    assert str(OFFICER_B) in socket.officer_ids
    assert None in socket.officer_ids, "an admin must receive unattributed alerts"


def test_hr_receives_every_attributed_alert(people):
    socket = _run_socket(HR, "hr", ALERTS)

    assert str(OFFICER_A) in socket.officer_ids
    assert str(OFFICER_B) in socket.officer_ids


def test_hr_does_not_receive_unattributed_alerts(people):
    """Follows the stated rule - admins only - even though HR sees the rest.

    If this is wrong, it is one name on one line in
    websocket_router._may_receive_unattributed, and this test is the
    place to say so.
    """
    socket = _run_socket(HR, "hr", ALERTS)

    assert None not in socket.officer_ids
