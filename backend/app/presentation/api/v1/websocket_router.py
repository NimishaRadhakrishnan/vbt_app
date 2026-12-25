"""FastAPI WebSocket router for streaming real-time alerts.

WHO RECEIVES WHAT, AND WHY IT CHANGED

Until 24 December this endpoint authenticated the token and then relayed
*every* message on the global `alerts` channel to whoever had connected.
`is_supervisor` and `team_ids` were imported and never called - the same
signature as the `GET /tasks` leak found the day before, from the same
merge.

Those alerts carry officer names, officer ids and territory-violation
events, so any signed-in officer could watch a live feed of the whole
company's tracking alerts.

The rules now:

  * admin and HR        - every alert. HR monitors the whole company.
  * a supervisor        - alerts for officers in their own team only.
  * an officer with no
    team                - refused at connect. There is nothing they may
                          see, so there is no point holding the socket
                          open.
  * an alert with no
    officer id          - admins only. It cannot be shown to be in
                          anybody's scope, and an authorization filter
                          fails closed. See the note on HR below.
  * deactivated/deleted - refused, and dropped mid-connection. A token
                          stays valid for its full lifetime after an
                          account is switched off, and these sockets stay
                          open for as long as the page does.

The team is re-read periodically rather than cached for the life of the
connection: a set read once at connect would keep streaming a moved
officer's alerts to their old supervisor for hours.

ONE RULE WORTH CONFIRMING: unattributed alerts go to admins only, which
excludes HR even though HR otherwise sees everything. That follows the
instruction literally. If HR should receive them too, it is one name on
one line - `_may_receive_unattributed`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from sqlalchemy import text

from app.application.interfaces.token_service import TokenService
from app.application.services.officer_scope import is_supervisor, team_ids
from app.core.container import get_redis, get_token_service, get_websocket_manager
from app.domain.exceptions.domain_exceptions import InvalidTokenException
from app.domain.value_objects.role import Role
from app.infrastructure.database.session import AsyncSessionLocal
from app.infrastructure.websockets.connection_manager import ConnectionManager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ws", tags=["websockets"])

#: How long a connection may reuse a cached team list and account status.
_TEAM_REFRESH_SECONDS = 30.0

_CLOSE_POLICY_VIOLATION = 1008


def _sees_every_alert(role: str) -> bool:
    """Admin and HR. HR's whole job here is company-wide monitoring."""
    return role in (Role.ADMIN.value, Role.HR.value)


def _may_receive_unattributed(role: str) -> bool:
    """An alert that names no officer cannot be scoped, so it fails closed.

    Admins only, per the stated rule - deliberately NOT HR, even though
    HR sees every attributed alert. Change this one predicate if that
    turns out to be wrong.
    """
    return role == Role.ADMIN.value


async def _account_is_usable(session, user_id: uuid.UUID) -> bool:
    """Still active, still not deleted.

    Checked at connect AND on every team refresh. A token outlives the
    account it was issued for - deactivating someone does not reach into
    a socket that is already open, so the socket has to ask.
    """
    row = (
        await session.execute(
            text(
                "SELECT is_active, is_deleted FROM users "
                "WHERE id = :user_id"
            ),
            {"user_id": user_id},
        )
    ).first()
    if row is None:
        return False
    return bool(row.is_active) and not bool(row.is_deleted)


@router.websocket("/alerts")
async def websocket_alerts_endpoint(
    websocket: WebSocket,
    manager: Annotated[ConnectionManager, Depends(get_websocket_manager)],
    redis: Annotated[Redis, Depends(get_redis)],
    token_service: Annotated[TokenService, Depends(get_token_service)],
    token: str = Query(...),
) -> None:
    # This used to build the service with no arguments and call a method that
    # does not exist, so every connection ended in a 500.
    try:
        claims = await token_service.decode_access_token(token)
    except InvalidTokenException:
        await websocket.close(code=_CLOSE_POLICY_VIOLATION)
        return

    viewer_id = uuid.UUID(str(claims.user_id))
    viewer_role = str(claims.role)
    sees_everything = _sees_every_alert(viewer_role)

    # Admission, all from the database against the token's subject - never
    # from the token's own claims, which were minted before any of this
    # could have changed.
    async with AsyncSessionLocal() as session:
        if not await _account_is_usable(session, viewer_id):
            await websocket.close(code=_CLOSE_POLICY_VIOLATION)
            return
        if not sees_everything and not await is_supervisor(session, viewer_id):
            # An officer with nobody reporting to them has no alerts they
            # are entitled to see. Refused rather than connected-and-silent,
            # so the client gets an answer instead of an empty feed.
            await websocket.close(code=_CLOSE_POLICY_VIOLATION)
            return

    await manager.connect(websocket)
    pubsub = redis.pubsub()
    await pubsub.subscribe("alerts")

    async def redis_listener() -> None:
        """Relay alerts, but only those this viewer is entitled to.

        Every alert arrives on one channel, so filtering happens per
        connection on the way out.
        """
        allowed: Optional[set[uuid.UUID]] = None
        refreshed_at = 0.0
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue

                raw = message["data"]
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    logger.warning("alert_payload_not_json")
                    continue

                officer_id = _officer_of(data)

                if officer_id is None:
                    # Unattributed: admins only, whatever else is true.
                    if _may_receive_unattributed(viewer_role):
                        await websocket.send_json(data)
                    continue

                if not sees_everything:
                    now = time.monotonic()
                    if allowed is None or now - refreshed_at > _TEAM_REFRESH_SECONDS:
                        async with AsyncSessionLocal() as scope_session:
                            # Re-check the account on the same cycle: a
                            # socket opened this morning must not keep
                            # feeding someone switched off at lunchtime.
                            if not await _account_is_usable(scope_session, viewer_id):
                                logger.info("alert_socket_closed_account_disabled")
                                await websocket.close(code=_CLOSE_POLICY_VIOLATION)
                                return
                            allowed = await team_ids(scope_session, viewer_id)
                        refreshed_at = now

                    if officer_id not in allowed:
                        continue

                await websocket.send_json(data)
        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.error("ws_redis_listener_error", extra={"error": str(e)})

    listener_task = asyncio.create_task(redis_listener())

    try:
        while True:
            # Maintain connection, ignore client uploads
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)
        listener_task.cancel()
        try:
            await pubsub.unsubscribe("alerts")
            await pubsub.close()
        except Exception:
            pass


def _officer_of(data: object) -> Optional[uuid.UUID]:
    """The officer an alert is about, or None if it names none usably.

    A malformed id counts as None rather than raising: the filter's job is
    to decide who may see this, and "cannot tell" resolves the same way as
    "nobody named".
    """
    if not isinstance(data, dict):
        return None
    raw = data.get("officer_id")
    if raw in (None, ""):
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        logger.warning("alert_with_unparseable_officer_id")
        return None
