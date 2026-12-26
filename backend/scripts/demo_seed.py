#!/usr/bin/env python3
"""Create the eight demo accounts the test suite expects.

WHY THIS FILE WAS WRITTEN ON 25 DECEMBER 2026

It did not exist. Six test files, `purge_demo_accounts.py`, migration
202608260021, README.md and PRODUCTION_READINESS.md all referred to
`scripts/demo_seed.py`, and several tests fail with the message "Seeded
admin login failed - run `python scripts/demo_seed.py` against this
database" - but the script was in neither the repository nor the server.
It had presumably been run once by hand and never committed.

The consequence: the suite could not be run against a fresh database at
all, which is the only way to tell a real failure from leftover rows in
a shared one.

WHAT IT CREATES

The eight addresses in `purge_demo_accounts.py::_DEMO_EMAILS`, which is
the only authoritative list of them anywhere, all with the password the
tests use.

ROLES ARE INFERRED, AND MAY BE WRONG. Only admin@ and dinesh@ still
exist in any database I can see (admin, field_officer). The other six
are inferred from their names. If any is wrong, correct the table below
rather than working around it - a test that depends on the role will
fail loudly, which is the intended behaviour.

NOT FOR PRODUCTION. It refuses to run when ENVIRONMENT=production.
These are well-known accounts with a published password; creating them
on a live server would be handing out admin. `purge_demo_accounts.py`
exists to remove them if they ever reach one.

Idempotent: run it as often as you like.

    python scripts/demo_seed.py
"""
import asyncio
import os
import sys
import uuid

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text  # noqa: E402

from app.infrastructure.config.settings import get_settings  # noqa: E402
from app.infrastructure.database.session import AsyncSessionLocal  # noqa: E402
from app.infrastructure.security.bcrypt_password_hasher import BcryptPasswordHasher  # noqa: E402

#: The password every test signs in with.
DEMO_PASSWORD = "Password123!"

#: email, full name, role, who they report to (email or None)
DEMO_ACCOUNTS = [
    ("admin@vishakan.com",    "Nimisha R",       "admin",          None),
    ("admin2@vishakan.com",   "Second Admin",    "admin",          None),
    ("manager@vishakan.com",  "Primary Manager", "manager",        None),
    ("manager2@vishakan.com", "Second Manager",  "manager",        None),
    ("karthik@vishakan.com",  "Karthik S",       "field_officer",  "manager@vishakan.com"),
    ("suresh@vishakan.com",   "Suresh K",        "field_officer",  "manager@vishakan.com"),
    ("dinesh@vishakan.com",   "Dinesh Prabhu",   "field_officer",  "manager@vishakan.com"),
    ("sales2@vishakan.com",   "Sales Officer 2", "field_officer",  "manager2@vishakan.com"),
]


async def main() -> None:
    settings = get_settings()
    if str(settings.environment).lower() == "production":
        print(
            "REFUSING: ENVIRONMENT=production.\n"
            "These are well-known accounts with a published password. Creating "
            "them on a live server would hand out admin access.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    hashed = BcryptPasswordHasher().hash(DEMO_PASSWORD)

    async with AsyncSessionLocal() as session:
        # Pass 1: the accounts. manager_id is set afterwards so the order
        # of the list above cannot matter.
        for email, full_name, role, _ in DEMO_ACCOUNTS:
            await session.execute(
                text(
                    """
                    INSERT INTO users (id, email, full_name, role, hashed_password,
                                       is_active, is_deleted)
                    VALUES (:id, :email, :full_name, :role, :pw, true, false)
                    ON CONFLICT (email) DO UPDATE
                       SET full_name = EXCLUDED.full_name,
                           role = EXCLUDED.role,
                           hashed_password = EXCLUDED.hashed_password,
                           is_active = true,
                           is_deleted = false
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "email": email,
                    "full_name": full_name,
                    "role": role,
                    "pw": hashed,
                },
            )

        # Pass 2: the reporting lines.
        for email, _, _, reports_to in DEMO_ACCOUNTS:
            await session.execute(
                text(
                    "UPDATE users SET manager_id = "
                    "  (SELECT id FROM users WHERE email = :mgr) "
                    "WHERE email = :email"
                ),
                {"mgr": reports_to, "email": email},
            )

        # A demo farmer. The suite assumes one exists - the knowledge
        # autofeed tests take "SELECT id FROM farmers LIMIT 1" as given -
        # and on a genuinely empty database there is none, so four tests
        # error in a full run and pass when run alone, because by then an
        # earlier run has left one behind. Seeding it makes the suite
        # independent of what ran before it.
        await session.execute(
            text(
                """
                INSERT INTO farmers (id, name, phone, village, taluk, district,
                                     crop, cents, created_by, is_deleted)
                SELECT :id, 'Demo Farmer', '9812345670', 'Demo Village', 'Demo Taluk',
                       'Coimbatore', 'Paddy', 100,
                       (SELECT id FROM users WHERE email = 'dinesh@vishakan.com'), false
                WHERE NOT EXISTS (SELECT 1 FROM farmers WHERE phone = '9812345670')
                """
            ),
            {"id": uuid.uuid4()},
        )

        await session.commit()

        rows = (
            await session.execute(
                text(
                    "SELECT u.email, u.role, "
                    "       COALESCE((SELECT m.email FROM users m WHERE m.id = u.manager_id), '-') AS mgr "
                    "FROM users u WHERE u.email = ANY(:emails) ORDER BY u.role, u.email"
                ),
                {"emails": [a[0] for a in DEMO_ACCOUNTS]},
            )
        ).all()

    print(f"{len(rows)} demo accounts ready (password: {DEMO_PASSWORD}), plus one demo farmer")
    for r in rows:
        print(f"  {r.email:24} {r.role:14} reports to {r.mgr}")


if __name__ == "__main__":
    asyncio.run(main())
