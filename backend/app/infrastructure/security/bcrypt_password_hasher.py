"""
BcryptPasswordHasher.

Uses passlib's bcrypt scheme. Bcrypt is chosen over plain sha/md5-family
hashes because it is deliberately slow and includes a built-in per-hash
salt, which is the baseline expectation for credential storage. (argon2id
is a reasonable future upgrade; swapping it in only requires a new class
implementing the same PasswordHasher port.)
"""

from __future__ import annotations

import logging

from passlib.context import CryptContext
from passlib.exc import PasswordValueError, UnknownHashError

from app.application.interfaces.password_hasher import PasswordHasher

logger = logging.getLogger(__name__)

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


class BcryptPasswordHasher(PasswordHasher):
    def hash(self, plain_password: str) -> str:
        return _pwd_context.hash(plain_password)

    def verify(self, plain_password: str, hashed_password: str) -> bool:
        """False for a password that does not match — including when the
        stored hash is not a hash at all.

        passlib raises ``UnknownHashError`` when it cannot identify the stored
        value. Letting that escape turns one malformed row into a **500 on the
        login endpoint** rather than an ordinary "those credentials are wrong",
        and a 500 on sign-in reads to the user as the whole system being down.

        A row like that cannot be authenticated against by anyone, so refusing
        is the only correct answer; the point is to refuse cleanly. It is
        logged at error level because a stored credential that is not a hash
        means something wrote to the users table that should not have, and
        that is worth somebody looking at.
        """
        try:
            return _pwd_context.verify(plain_password, hashed_password)
        except (UnknownHashError, PasswordValueError, ValueError, TypeError):
            logger.error(
                "stored_password_is_not_a_valid_hash",
                extra={"hash_prefix": str(hashed_password)[:4]},
            )
            return False
