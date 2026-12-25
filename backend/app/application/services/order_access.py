"""One rule for who may see and act on a dealer order.

WHY THIS EXISTS

There were two different answers to "is this order yours?" and they
disagreed:

  GET /dealers/orders/mine
      o.created_by = :me OR d.assigned_sales_officer_id = :me

  the payments guard
      COALESCE(d.assigned_sales_officer_id, o.created_by)

COALESCE only reaches `created_by` when the dealer has NOBODY assigned.
A dealer registered by an admin is assigned to that admin, so an officer
who placed an order against such a dealer saw it in their own list and
was refused by the payments endpoint. Not a rare corner: admin-registered
dealers are the normal case.

THE RULE, stated once and used everywhere:

  officer   they created the order, OR the dealer is assigned to them
  manager   either of those two people is in their reporting line
  admin     everything
  HR        read only - never a write

`can_view_officer` already resolves self, reporting line, admin and HR,
so "visible to me" collapses to: can I view the creator, or can I view
the assigned officer? The write rule is the same minus HR.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.officer_scope import can_view_officer, sees_all_officers
from app.domain.value_objects.role import Role

_ORDER_PEOPLE_SQL = text(
    """
    SELECT o.created_by AS created_by,
           d.assigned_sales_officer_id AS assigned_to
    FROM dealer_orders o
    LEFT JOIN dealers d ON d.id = o.dealer_id
    WHERE o.id = :order_id
    """
)

#: SQL fragment: the orders an ordinary officer may see. Used for list
#: endpoints, where the answer is a filter rather than yes/no.
OFFICER_ORDER_FILTER = "(o.created_by = :scope_uid OR d.assigned_sales_officer_id = :scope_uid)"


def is_read_only_role(current_user) -> bool:
    """HR reads the whole company and changes nothing."""
    return str(getattr(current_user, "role", "")) == Role.HR.value


async def order_people(session: AsyncSession, order_id: uuid.UUID):
    """(created_by, assigned_to) for an order, or None if it does not exist."""
    row = (await session.execute(_ORDER_PEOPLE_SQL, {"order_id": order_id})).first()
    return None if row is None else (row.created_by, row.assigned_to)


async def can_see_order(session: AsyncSession, current_user, order_id: uuid.UUID) -> Optional[bool]:
    """True/False, or None if the order does not exist.

    None rather than False so callers can tell 404 from 403 - answering
    403 for an order that was never there leaks that ids exist.
    """
    people = await order_people(session, order_id)
    if people is None:
        return None
    created_by, assigned_to = people
    for who in (created_by, assigned_to):
        if who is not None and await can_view_officer(session, current_user, who):
            return True
    # An order with no creator AND no assigned officer cannot be placed in
    # anyone's line, so only the people who see everything may have it.
    if created_by is None and assigned_to is None:
        return bool(sees_all_officers(current_user))
    return False


async def assert_may_see_order(session: AsyncSession, current_user, order_id: uuid.UUID) -> None:
    allowed = await can_see_order(session, current_user, order_id)
    if allowed is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found.")
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This order is not yours and is not in your team.",
        )


async def assert_may_act_on_order(session: AsyncSession, current_user, order_id: uuid.UUID) -> None:
    """Same as seeing it, minus HR.

    HR monitors; it does not record money or move deadlines. Checked
    before the scope test so HR gets the honest reason rather than
    "not in your team".
    """
    if is_read_only_role(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="HR accounts have read-only access to orders.",
        )
    await assert_may_see_order(session, current_user, order_id)
