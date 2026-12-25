"""Who is this person allowed to see?

ONE DEFINITION, NOT TWENTY
--------------------------
Before this module existed, the answer was written out by hand in ten
routers, always as some variant of::

    is_privileged = current_user.role in (Role.ADMIN.value, Role.MANAGER.value)
    if officer_id != current_user.user_id and not is_privileged:
        raise HTTPException(403, ...)

Ten copies of an access rule is ten chances for them to drift. They already
had: `leave_router` had no team filter at all, so any manager could read the
whole company's leave requests, while `productivity_router` scoped a manager
to their own team. Same intent, two different answers, and nothing in the
test suite minded.

Worse for what the hierarchy is actually for: the rule is keyed on the
*role string*. An officer who has officers reporting to them is not called
"manager", so every one of those checks said no - a supervisor could be
given a team and still see nothing of it.

So visibility is defined here, once, in terms of the reporting line rather
than the role name, and every monitoring endpoint asks this module.

THE RULE
--------
* **Admin** sees everyone. `visible_officer_ids` returns ``None`` for an
  admin, meaning "do not filter" - distinct from an empty set, which means
  "filter to nothing". Collapsing those two is the classic way an
  authorization bug becomes a data leak, so they are different types.
* **Everyone else** sees themselves plus everyone beneath them in the
  reporting line, however deep. A supervisor with no subordinates therefore
  sees exactly themselves, which is the correct answer for a plain officer
  without needing a separate branch.

WHY THE WHOLE SUBTREE, NOT JUST DIRECT REPORTS
----------------------------------------------
If a manager supervises two supervisors who each supervise four officers,
the manager is accountable for all ten. Stopping at direct reports would
show them two rows and hide the eight people doing the work. "Officers
assigned to them" is read as the team they are above, which is what a
reporting line means.

CYCLES
------
`manager_id` is a self-referencing column with nothing stopping A from
reporting to B while B reports to A. The recursive query selects `id` alone
and uses `UNION`, not `UNION ALL`, so a repeated id is discarded and the
recursion terminates. (Carrying a depth column here would defeat that: the
row ``(id, depth)`` is new on every lap even when `id` is not, and the query
would never finish.) Cycles are also refused at assignment time - see
`assert_no_reporting_cycle` - but a query that hangs the database is not an
acceptable consequence of a bad row that got in some other way.
"""

from __future__ import annotations

import uuid
from typing import Iterable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions.domain_exceptions import BusinessRuleViolationException
from app.domain.value_objects.role import Role

# Deleted users are excluded everywhere. A soft-deleted officer's history
# stays in the database, but they are not part of anybody's live team view.
_TEAM_SQL = text(
    """
    WITH RECURSIVE team AS (
        SELECT id FROM users WHERE id = :root_id AND is_deleted = false
        UNION
        SELECT u.id
        FROM users u
        JOIN team t ON u.manager_id = t.id
        WHERE u.is_deleted = false
    )
    SELECT id FROM team
    """
)


def is_admin(current_user) -> bool:
    """Full authority: read everything AND act on everything.

    Deliberately NOT true for HR. HR reads the whole company (see
    `sees_all_officers`) but holds none of the admin powers - it cannot
    override a leave decision, change assignments or edit anybody's data.
    """
    return getattr(current_user, "role", None) == Role.ADMIN.value


def is_hr(current_user) -> bool:
    return getattr(current_user, "role", None) == Role.HR.value


def sees_all_officers(current_user) -> bool:
    """May this caller READ every officer's data, regardless of reporting line?

    True for an admin and for HR. HR's whole job here is company-wide
    monitoring - attendance, live location, monthly performance - so a
    reporting line would defeat the purpose.

    This is READ ONLY. It is the question `visible_officer_ids` and
    `can_view_officer` ask. It is NOT the question that decides who may
    approve leave or award kudos: see `can_supervise_officer`.
    """
    return is_admin(current_user) or is_hr(current_user)


async def team_ids(session: AsyncSession, root_id: uuid.UUID) -> set[uuid.UUID]:
    """`root_id` plus every user below them in the reporting line.

    Always contains `root_id` itself (unless that user is soft-deleted), so
    callers never need to add it back and cannot forget to.
    """
    rows = await session.execute(_TEAM_SQL, {"root_id": root_id})
    return {row.id for row in rows}


async def subordinate_ids(session: AsyncSession, supervisor_id: uuid.UUID) -> set[uuid.UUID]:
    """The team *without* the supervisor - "my assigned officers"."""
    return await team_ids(session, supervisor_id) - {supervisor_id}


async def direct_report_ids(session: AsyncSession, supervisor_id: uuid.UUID) -> list[uuid.UUID]:
    """Only the officers assigned straight to this supervisor.

    The Assigned Officers list shows these, because that is the set the
    admin actually chose. The wider subtree is for monitoring queries.
    """
    rows = await session.execute(
        text(
            "SELECT id FROM users "
            "WHERE manager_id = :supervisor_id AND is_deleted = false "
            "ORDER BY full_name"
        ),
        {"supervisor_id": supervisor_id},
    )
    return [row.id for row in rows]


_CHAIN_SQL = text(
    """
    WITH RECURSIVE chain AS (
        SELECT manager_id AS id FROM users
        WHERE id = :leaf_id AND manager_id IS NOT NULL
        UNION
        SELECT u.manager_id
        FROM users u
        JOIN chain c ON u.id = c.id
        WHERE u.manager_id IS NOT NULL
    )
    SELECT c.id FROM chain c
    JOIN users u ON u.id = c.id
    WHERE u.is_deleted = false AND u.is_active = true
    """
)


async def supervisor_chain_ids(
    session: AsyncSession, officer_id: uuid.UUID
) -> set[uuid.UUID]:
    """Everyone above this officer in the reporting line.

    Used to decide who to notify. A leave request used to notify every user
    whose *role* was admin or manager, which told the wrong people: a
    supervising officer got no notice that their own subordinate had
    requested leave, while a manager in an unrelated branch got one for
    somebody who does not report to them.

    `UNION` rather than `UNION ALL`, for the cycle reason in the module
    docstring. Inactive and deleted users are dropped - there is no point
    queueing a notification for an account nobody can sign in to.
    """
    rows = await session.execute(_CHAIN_SQL, {"leaf_id": officer_id})
    return {row.id for row in rows} - {officer_id}


async def visible_officer_ids(
    session: AsyncSession, current_user
) -> Optional[set[uuid.UUID]]:
    """The officers this caller may read, or ``None`` for "no restriction".

    ``None`` and ``set()`` mean opposite things. Read the module docstring
    before treating them as interchangeable.
    """
    if sees_all_officers(current_user):
        return None
    return await team_ids(session, current_user.user_id)


async def can_view_officer(
    session: AsyncSession, current_user, officer_id: uuid.UUID
) -> bool:
    """May this caller READ this one officer's data?

    Not an authority check. HR passes this for every officer, by design -
    HR monitors the whole company. Anything that decides whether somebody
    may ACT on an officer (approve their leave, award them kudos) must ask
    `can_supervise_officer` instead, or HR would quietly acquire powers
    nobody granted it.
    """
    if sees_all_officers(current_user):
        return True
    if officer_id == current_user.user_id:
        return True
    return officer_id in await team_ids(session, current_user.user_id)


async def can_supervise_officer(
    session: AsyncSession, current_user, officer_id: uuid.UUID
) -> bool:
    """May this caller ACT on this officer - decide their leave, give kudos?

    Narrower than `can_view_officer` in exactly one way: **HR is excluded.**

    The two were one function until the HR role arrived, which was fine
    while "can see" and "can act" had the same answer for everybody. They
    stop being the same the moment a role exists that reads everything and
    commands nothing. Had HR simply been added to the viewing rule, it
    would have inherited the authority to approve any officer's leave in
    the company - the sort of privilege that is granted by accident and
    noticed much later.

    An admin may act on anyone. Everybody else may act only on their own
    team, and never on themselves: the self-check lives at the call sites,
    which also need to explain *why* in their own error messages.
    """
    if is_admin(current_user):
        return True
    if is_hr(current_user):
        return False
    return officer_id in await team_ids(session, current_user.user_id)


async def is_supervisor(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Does anyone report to this user?

    This is what makes a supervisor a supervisor - having a team, not
    holding a particular role. It is how the UI decides whether to show the
    Assigned Officers section, and how an endpoint admits a supervisor who
    is not a "manager".
    """
    row = await session.execute(
        text(
            "SELECT 1 FROM users "
            "WHERE manager_id = :user_id AND is_deleted = false LIMIT 1"
        ),
        {"user_id": user_id},
    )
    return row.first() is not None


async def assert_no_reporting_cycle(
    session: AsyncSession, user_id: uuid.UUID, new_manager_id: Optional[uuid.UUID]
) -> None:
    """Refuse an assignment that would make the reporting line a loop.

    Two shapes to refuse. Reporting to yourself, which is obvious. And
    reporting to somebody already beneath you - assign the regional manager
    under one of their own officers and the "team" of each becomes the whole
    loop, so each can see the other's data and neither has a supervisor.
    That is not a view bug to be filtered around afterwards; the assignment
    itself is meaningless.

    Raises `BusinessRuleViolationException`, not a bare `ValueError` and not
    an HTTPException. A bare ValueError out of this layer has no handler and
    reaches the user as a 500 saying "An unexpected error occurred", which
    tells an admin nothing about what they did wrong - there is a source
    guard in the suite that fails the build over it, and it caught this
    function when it was first written. An HTTPException would be wrong in
    the other direction: the application layer does not import FastAPI.
    """
    if new_manager_id is None:
        return
    if new_manager_id == user_id:
        raise BusinessRuleViolationException("A user cannot report to themselves.")
    if new_manager_id in await team_ids(session, user_id):
        raise BusinessRuleViolationException(
            "That person already reports to this user, directly or through "
            "someone else. Assigning them as the supervisor would make the "
            "reporting line a loop. Move them out from under this user first."
        )


def restrict_to_ids(
    query: str, params: dict, column: str, allowed: Optional[Iterable[uuid.UUID]]
) -> tuple[str, dict]:
    """Add ``AND <column> = ANY(:visible_officer_ids)`` unless unrestricted.

    A helper so the raw-SQL routers apply the filter the same way, with the
    ``None``-means-everything convention handled in one place instead of at
    each call site.

    CALLER BEWARE: the text is appended to the END of the string, so the
    end of the string must be the clause you want it to extend - normally
    the outer WHERE. Hand it a query ending in ``LEFT JOIN x ON ...`` and
    the condition joins that ON clause instead, which is valid SQL that
    filters nothing (an ON condition cannot exclude the left-hand rows of
    an outer join). The result is a visibility filter that silently
    returns everybody. If the restriction belongs somewhere other than the
    end, build that fragment and call this on the fragment.
    """
    if allowed is None:
        return query, params
    query += f" AND {column} = ANY(:visible_officer_ids)"
    params = {**params, "visible_officer_ids": list(allowed)}
    return query, params
