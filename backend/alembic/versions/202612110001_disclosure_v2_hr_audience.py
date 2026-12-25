"""Location disclosure v2: name HR in the "Who can see it" line.

The disclosure has told officers, since it was seeded in August:

    "Your manager and the company admin. Nobody outside the company."

The HR role added in December reads every officer's live position and
their movement history - `officer_scope.sees_all_officers` is true for
HR, and HR reaches /location/active, /attendance and the monitoring
screens through `TeamAccess`. So that sentence is now untrue, and it is
the sentence Android shows immediately before the location permission
prompt. It is also the sentence the consent log exists to pin down.

WHY A NEW VERSION RATHER THAN AN IN-PLACE EDIT
----------------------------------------------
The two migrations that previously touched this text - 202610070001 and
202610140002 - rewrote `points` with replace() and left `version`
untouched. That is why "version 1" has at different times meant 12
months, 90 days and 60 days of retention, and why a consent row saying
"accepted v1" cannot tell you what the officer actually read.

Retention wording is arguably a correction. Adding a whole department to
the list of people who can watch an officer's movements is not: it is a
material change to who sees their data, so it gets its own version and
officers are asked again. `consent_router` compares accepted_version to
required_version, so publishing v2 re-prompts every officer on their next
launch, and acceptance of a stale version is already rejected server-side.

Officers running the CURRENT installed build do not need a new app. The
app renders backend-served text and echoes back whatever version the
server says is required; only the offline first-run fallback is bundled,
and that is updated alongside this in src/constants/disclosure.ts.

The new text is derived from the live active row rather than written out
in full, so whatever wording and retention period are actually in the
database carry forward. Hardcoding it here would silently revert any
correction made since.
"""

from alembic import op
import sqlalchemy as sa


revision = "202612110001"
down_revision = "202612040001"
branch_labels = None
depends_on = None


_OLD_AUDIENCE = "Your manager and the company admin. Nobody outside the company."
_NEW_AUDIENCE = (
    "Your manager, the company admin, and the HR team. "
    "Nobody outside the company."
)


def upgrade() -> None:
    conn = op.get_bind()

    active = conn.execute(
        sa.text(
            "SELECT version, points::text AS points FROM location_disclosure_versions"
            " WHERE is_active"
        )
    ).first()
    if active is None:
        raise RuntimeError(
            "No active location disclosure to supersede. The table should always "
            "have exactly one active row (uq_location_disclosure_one_active)."
        )

    # Refuse to guess. If the audience sentence is not the one this
    # migration was written against, somebody has already reworded it and
    # a blind replace() would either do nothing at all - publishing a v2
    # identical to v1 and re-prompting every officer for no reason - or
    # clobber wording chosen deliberately.
    if _OLD_AUDIENCE not in active.points:
        raise RuntimeError(
            "The active disclosure does not contain the expected audience "
            f"sentence, so v{active.version} cannot be upgraded automatically. "
            "Expected to find: " + _OLD_AUDIENCE
        )

    # Order matters: uq_location_disclosure_one_active is a partial unique
    # index on is_active, checked per statement, so the old row has to stop
    # being active before the new one starts.
    conn.execute(
        sa.text("UPDATE location_disclosure_versions SET is_active = false WHERE is_active")
    )

    conn.execute(
        sa.text(
            """
            INSERT INTO location_disclosure_versions
                (version, title, points, footer, retention_months, is_active)
            SELECT (SELECT MAX(version) + 1 FROM location_disclosure_versions),
                   title,
                   replace(points::text, :old, :new)::jsonb,
                   footer,
                   retention_months,
                   true
            FROM location_disclosure_versions
            ORDER BY version DESC
            LIMIT 1
            """
        ),
        {"old": _OLD_AUDIENCE, "new": _NEW_AUDIENCE},
    )

    check = conn.execute(
        sa.text(
            "SELECT version, points::text AS points FROM location_disclosure_versions"
            " WHERE is_active"
        )
    ).first()
    if check is None or _NEW_AUDIENCE not in check.points:
        raise RuntimeError("The new disclosure version was not written correctly.")
    if check.version <= active.version:
        raise RuntimeError(
            f"Expected a version above {active.version}, got {check.version}."
        )


def downgrade() -> None:
    conn = op.get_bind()

    active = conn.execute(
        sa.text("SELECT version FROM location_disclosure_versions WHERE is_active")
    ).first()
    if active is None:
        raise RuntimeError("No active location disclosure to roll back.")

    previous = conn.execute(
        sa.text(
            "SELECT version FROM location_disclosure_versions"
            " WHERE version < :v ORDER BY version DESC LIMIT 1"
        ),
        {"v": active.version},
    ).first()
    if previous is None:
        raise RuntimeError(
            f"v{active.version} is the only disclosure version; removing it would "
            "leave the table empty and /consent/location returns 503 in that state."
        )

    conn.execute(
        sa.text("DELETE FROM location_disclosure_versions WHERE version = :v"),
        {"v": active.version},
    )
    conn.execute(
        sa.text(
            "UPDATE location_disclosure_versions SET is_active = true WHERE version = :v"
        ),
        {"v": previous.version},
    )

    # location_consent_acceptances rows naming the removed version are left
    # alone deliberately. There is no foreign key, and they are an audit
    # record of something that genuinely happened - deleting them to tidy up
    # would destroy the evidence the table exists to hold.
