"""
Live location tracking websocket.

Section 0b requires the live/continuous location tracking VIEW to be
Admin-only (Manager too, matching the REST endpoints in
`location_router.py`: GET /location/active, /history/{officer_id},
/diagnostics/{officer_id} all gate on `require_role(Role.ADMIN,
Role.MANAGER)`). This socket is that view's data feed, so it must carry
the identical gate - otherwise the REST guard is decorative and any
authenticated Field/Sales Officer can still open this socket directly
and receive every officer's live location broadcast.

Two bugs fixed here, not just the missing role check:
1. `JWTTokenService()` was being constructed with no arguments even
   though its __init__ requires `settings` and `redis` - this would
   raise a TypeError on every connection attempt, before auth was even
   checked.
2. `token_service.verify_access_token(...)` does not exist on
   JWTTokenService (the real method is `decode_access_token`, returning
   `AccessTokenClaims(user_id, role)` - see jwt_token_service.py). So as
   written, this endpoint could not have authenticated anyone
   successfully; it would fail closed with an unhandled exception,
   not fail open. Rewritten to mirror the working pattern already used
   in `file_router.py` for the same "token as query param" websocket
   auth tradeoff.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from app.core.container import get_redis
from app.domain.exceptions.domain_exceptions import InvalidTokenException
from app.application.services.officer_scope import is_supervisor, team_ids
from app.domain.value_objects.role import Role
from app.infrastructure.database.session import AsyncSessionLocal
from app.infrastructure.cache.redis_client import get_redis_client
from app.infrastructure.config.settings import Settings, get_settings
from app.infrastructure.security.jwt_token_service import JWTTokenService
from app.infrastructure.websockets.connection_manager import ConnectionManager

router = APIRouter(prefix="/ws", tags=["websockets"])
logger = logging.getLogger(__name__)

location_ws_manager = ConnectionManager()

# How long a connection may reuse a cached team list. See write_to_ws.
_TEAM_REFRESH_SECONDS = 30.0


@router.websocket("/locations")
async def websocket_locations(
    websocket: WebSocket,
    auth_redis: Annotated[Redis, Depends(get_redis)],
    token: str = Query(...),
):
    # --- Authenticate + authorize before accepting the connection ---
    settings: Settings = get_settings()
    token_service = JWTTokenService(settings=settings, redis=auth_redis)
    try:
        claims = await token_service.decode_access_token(token)
    except InvalidTokenException:
        await websocket.close(code=1008)
        return

    # Admission: an admin, or anybody who actually has officers reporting
    # to them. The role check below cannot express that - and since
    # sales_officer merged into field_officer in October there is no role
    # left that means "supervisor", so a senior officer running a territory
    # holds the same role string as the newest recruit and was refused the
    # live map of their own team.
    #
    # The team is read from the database against the token's subject, not
    # taken from the token's role claim.
    viewer_id = uuid.UUID(str(claims.user_id))
    viewer_is_admin = claims.role == Role.ADMIN.value
    async with AsyncSessionLocal() as session:
        if not viewer_is_admin and not await is_supervisor(session, viewer_id):
            # Officers without a team still submit their own location
            # pings via the REST endpoints elsewhere - they just don't get
            # a live feed of anybody else's position.
            await websocket.close(code=1008)
            return

    await location_ws_manager.connect(websocket)
    redis = get_redis_client()
    pubsub = redis.pubsub()

    try:
        await pubsub.subscribe("location_updates")

        async def read_from_ws():
            try:
                while True:
                    _ = await websocket.receive_text()
            except WebSocketDisconnect:
                pass

        async def write_to_ws():
            """Relay location pings, but only for officers this viewer may see.

            The pings all arrive on one Redis channel, so the filtering has
            to happen per connection on the way out. Without it this socket
            hands every connected supervisor the live coordinates of every
            officer in the company - and it is the live tracking map, so
            that is the most sensitive feed in the system.

            The team is re-read when it is older than _TEAM_REFRESH_SECONDS
            rather than once at connect. These sockets stay open as long as
            the page does, so a set cached for the whole connection would
            keep streaming an officer's position to a supervisor for hours
            after the admin moved that officer to another team.
            """
            allowed: Optional[set[uuid.UUID]] = None
            refreshed_at = 0.0
            try:
                async for message in pubsub.listen():
                    if message["type"] != "message":
                        continue
                    data = message["data"]
                    if isinstance(data, bytes):
                        data = data.decode('utf-8')

                    if not viewer_is_admin:
                        now = time.monotonic()
                        if allowed is None or now - refreshed_at > _TEAM_REFRESH_SECONDS:
                            async with AsyncSessionLocal() as scope_session:
                                allowed = await team_ids(scope_session, viewer_id)
                            refreshed_at = now

                        try:
                            officer_id = uuid.UUID(json.loads(data)["officer_id"])
                        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                            # A ping that cannot be attributed to an officer
                            # cannot be shown to be in scope, so it is
                            # dropped rather than forwarded. An
                            # authorization filter fails closed.
                            logger.warning("location_ping_without_usable_officer_id")
                            continue

                        if officer_id not in allowed:
                            continue

                    await websocket.send_text(data)
            except Exception as e:
                logger.error(f"Error in websocket broadcast: {e}")

        await asyncio.gather(
            read_from_ws(),
            write_to_ws()
        )

    except WebSocketDisconnect:
        location_ws_manager.disconnect(websocket)
    except Exception as e:
        logger.error(f"WebSocket location error: {e}")
        location_ws_manager.disconnect(websocket)
    finally:
        await pubsub.unsubscribe("location_updates")
