"""
TokenService interface (port).

Abstracts JWT issuance/validation and refresh-token lifecycle from the use
cases that need them. The concrete implementation
(app/infrastructure/security/jwt_token_service.py) owns the actual signing
algorithm, secret, and Redis-backed revocation store.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 0  # seconds, for the access token


@dataclass(frozen=True)
class AccessTokenClaims:
    user_id: uuid.UUID
    role: str


class TokenService(ABC):
    @abstractmethod
    async def issue_token_pair(self, user_id: uuid.UUID, role: str) -> TokenPair: ...

    @abstractmethod
    async def decode_access_token(self, token: str) -> AccessTokenClaims: ...

    @abstractmethod
    async def rotate_refresh_token(self, refresh_token: str) -> TokenPair: ...

    @abstractmethod
    async def revoke_refresh_token(self, refresh_token: str) -> None: ...

    @abstractmethod
    async def identify_refresh_token(self, refresh_token: str) -> Optional[uuid.UUID]:
        """Who does this refresh token belong to, without spending it?

        Sign-out has to know the user even when the 15-minute access token
        has expired - which is the normal case, because a phone that has
        been in a pocket all morning signs out with a stale access token
        and `current_user` is None. Without this, the only thing the
        server could identify was a session that did not need cleaning up.

        Deliberately read-only: it must not rotate, revoke or extend the
        token, because it runs BEFORE the revocation it informs.

        Returns None if the token is unknown, expired or malformed. That
        is not an error - an unknown token is exactly what a replayed or
        already-revoked sign-out looks like.
        """
        ...
