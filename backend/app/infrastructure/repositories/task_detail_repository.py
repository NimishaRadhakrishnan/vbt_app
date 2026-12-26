"""Reads and writes for the phase 1 task structure.

All the SQL for items, watchers, history and diary notes lives here so
the routers stay thin. Nothing in this module makes a permission
decision - that is task_access.py's job - and nothing here commits; the
caller owns the transaction, which is what lets convert lock a row and
create a task in one atomic step.
"""

from __future__ import annotations

import uuid
from datetime import date, time
from typing import Any, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


# --------------------------------------------------------------- items

async def list_items(session: AsyncSession, task_id: uuid.UUID) -> list[dict]:
    rows = (
        await session.execute(
            text(
                "SELECT i.id, i.product_id, i.item_name, i.quantity, i.unit, p.name AS product_name "
                "FROM task_items i LEFT JOIN products p ON p.id = i.product_id "
                "WHERE i.task_id = :t ORDER BY i.created_at, i.item_name"
            ),
            {"t": task_id},
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "product_id": str(r.product_id) if r.product_id else None,
            "product_name": r.product_name,
            "item_name": r.item_name,
            "quantity": float(r.quantity) if r.quantity is not None else None,
            "unit": r.unit,
        }
        for r in rows
    ]


async def resolve_product_id(session: AsyncSession, item_name: str) -> Optional[uuid.UUID]:
    """Link a free-text item to the product master when it plainly matches.

    Case-insensitive, and runs of whitespace collapse to one space, so
    "  neem  OIL " finds "Neem Oil". Only active products, and only an
    unambiguous single match - two products with the same name would
    make the link a guess, and a wrong link is worse than none.

    This is the compromise that keeps the single product master honest
    without blocking someone typing a supplier's own packaging name.
    """
    rows = (
        await session.execute(
            text(
                "SELECT id FROM products "
                "WHERE is_active = true "
                "  AND lower(regexp_replace(btrim(name), '\\s+', ' ', 'g')) "
                "      = lower(regexp_replace(btrim(:n), '\\s+', ' ', 'g')) "
                "LIMIT 2"
            ),
            {"n": item_name},
        )
    ).all()
    return rows[0].id if len(rows) == 1 else None


async def add_items(session: AsyncSession, task_id: uuid.UUID, items: Sequence[Any]) -> None:
    for item in items:
        name = (item.item_name or "").strip()
        if not name:
            continue
        product_id = item.product_id or await resolve_product_id(session, name)
        await session.execute(
            text(
                "INSERT INTO task_items (id, task_id, product_id, item_name, quantity, unit) "
                "VALUES (:id, :task_id, :product_id, :item_name, :quantity, :unit)"
            ),
            {
                "id": uuid.uuid4(),
                "task_id": task_id,
                "product_id": product_id,
                "item_name": name,
                "quantity": item.quantity,
                "unit": item.unit,
            },
        )


# ------------------------------------------------------------ watchers

async def list_watchers(session: AsyncSession, task_id: uuid.UUID) -> list[dict]:
    rows = (
        await session.execute(
            text(
                "SELECT w.user_id, u.full_name, u.role, w.added_at "
                "FROM task_watchers w JOIN users u ON u.id = w.user_id "
                "WHERE w.task_id = :t ORDER BY u.full_name"
            ),
            {"t": task_id},
        )
    ).all()
    return [
        {"user_id": str(r.user_id), "full_name": r.full_name, "role": r.role,
         "added_at": r.added_at.isoformat() if r.added_at else None}
        for r in rows
    ]


async def watcher_ids(session: AsyncSession, task_id: uuid.UUID) -> list[uuid.UUID]:
    rows = (
        await session.execute(
            text("SELECT user_id FROM task_watchers WHERE task_id = :t"), {"t": task_id}
        )
    ).all()
    return [r.user_id for r in rows]


async def add_watcher(session: AsyncSession, task_id: uuid.UUID, user_id: uuid.UUID,
                      added_by: uuid.UUID) -> bool:
    """True if added, False if already watching. Idempotent by design -
    two people adding the same watcher is not an error."""
    result = await session.execute(
        text(
            "INSERT INTO task_watchers (task_id, user_id, added_by) "
            "VALUES (:t, :u, :by) ON CONFLICT (task_id, user_id) DO NOTHING"
        ),
        {"t": task_id, "u": user_id, "by": added_by},
    )
    return result.rowcount > 0


async def remove_watcher(session: AsyncSession, task_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    result = await session.execute(
        text("DELETE FROM task_watchers WHERE task_id = :t AND user_id = :u"),
        {"t": task_id, "u": user_id},
    )
    return result.rowcount > 0


# ------------------------------------------------------------- history

async def name_of(session: AsyncSession, user_id) -> Optional[str]:
    """A person's name for the history, or None.

    assignee, watcher_added and watcher_removed used to store a bare
    UUID in old_value/new_value. Unreadable on screen, and meaningless
    once the account is deleted - the id points at nothing. The name is
    resolved at write time and kept, like actor_name.
    """
    if user_id is None:
        return None
    row = (
        await session.execute(
            text("SELECT full_name FROM users WHERE id = :uid"), {"uid": user_id}
        )
    ).first()
    return row.full_name if row else None


async def describe_user(session: AsyncSession, user_id) -> Optional[str]:
    """"Priya Nair (a1b2c3d4)" - readable, and still traceable."""
    if user_id is None:
        return None
    name = await name_of(session, user_id)
    short = str(user_id)[:8]
    return f"{name} ({short})" if name else str(user_id)


async def record_event(
    session: AsyncSession,
    task_id: uuid.UUID,
    event_type: str,
    actor_id: Optional[uuid.UUID],
    *,
    note: Optional[str] = None,
    old_value: Optional[str] = None,
    new_value: Optional[str] = None,
) -> uuid.UUID:
    """Append to the task's history. Add-only; nothing updates these rows.

    actor_name is copied in now rather than joined later, so the history
    still says who did it after the account is deleted and actor_id goes
    null.
    """
    event_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO task_events (id, task_id, event_type, actor_id, actor_name, "
            "                         note, old_value, new_value) "
            "VALUES (:id, :t, :et, :actor, "
            "        (SELECT full_name FROM users WHERE id = :actor), "
            "        :note, :old, :new)"
        ),
        {"id": event_id, "t": task_id, "et": event_type, "actor": actor_id,
         "note": note, "old": old_value, "new": new_value},
    )
    return event_id


async def list_events(session: AsyncSession, task_id: uuid.UUID) -> list[dict]:
    rows = (
        await session.execute(
            text(
                "SELECT id, event_type, actor_id, actor_name, note, old_value, new_value, created_at "
                "FROM task_events WHERE task_id = :t ORDER BY created_at, id"
            ),
            {"t": task_id},
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "event_type": r.event_type,
            "actor_id": str(r.actor_id) if r.actor_id else None,
            "actor_name": r.actor_name,
            "note": r.note,
            "old_value": r.old_value,
            "new_value": r.new_value,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


# --------------------------------------------------------- idempotency

async def find_task_by_client_request(
    session: AsyncSession, creator_id: uuid.UUID, client_request_id: str
) -> Optional[uuid.UUID]:
    row = (
        await session.execute(
            text(
                "SELECT id FROM tasks WHERE assigned_by = :c AND client_request_id = :r"
            ),
            {"c": creator_id, "r": client_request_id},
        )
    ).first()
    return row.id if row else None


# -------------------------------------------------------- diary notes

async def create_diary_note(
    session: AsyncSession, owner_id: uuid.UUID, text_body: str,
    client_request_id: Optional[str],
) -> uuid.UUID:
    note_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO diary_notes (id, owner_id, text, status, client_request_id) "
            "VALUES (:id, :o, :t, 'open', :r)"
        ),
        {"id": note_id, "o": owner_id, "t": text_body, "r": client_request_id},
    )
    return note_id


async def find_note_by_client_request(
    session: AsyncSession, owner_id: uuid.UUID, client_request_id: str
) -> Optional[dict]:
    row = (
        await session.execute(
            text(
                "SELECT id, task_id, status FROM diary_notes "
                "WHERE owner_id = :o AND client_request_id = :r"
            ),
            {"o": owner_id, "r": client_request_id},
        )
    ).first()
    return None if row is None else {"id": row.id, "task_id": row.task_id, "status": row.status}


async def get_note(session: AsyncSession, note_id: uuid.UUID, *, for_update: bool = False):
    """Read a note; `for_update` takes a row lock.

    Convert uses the lock so two taps on a slow connection cannot both
    pass the "has this been converted?" check and create two tasks. The
    second waits, sees status='converted', and returns the first task.
    """
    sql = (
        "SELECT id, owner_id, text, status, task_id, created_at, updated_at "
        "FROM diary_notes WHERE id = :id"
    )
    if for_update:
        sql += " FOR UPDATE"
    return (await session.execute(text(sql), {"id": note_id})).first()


async def list_notes(session: AsyncSession, owner_id: uuid.UUID, status: Optional[str]) -> list[dict]:
    sql = "SELECT id, text, status, task_id, created_at, updated_at FROM diary_notes WHERE owner_id = :o"
    params: dict = {"o": owner_id}
    if status:
        sql += " AND status = :s"
        params["s"] = status
    sql += " ORDER BY created_at DESC"
    rows = (await session.execute(text(sql), params)).all()
    return [
        {"id": str(r.id), "text": r.text, "status": r.status,
         "task_id": str(r.task_id) if r.task_id else None,
         "created_at": r.created_at.isoformat() if r.created_at else None,
         "updated_at": r.updated_at.isoformat() if r.updated_at else None}
        for r in rows
    ]


async def update_note_text(session: AsyncSession, note_id: uuid.UUID, text_body: str) -> None:
    await session.execute(
        text("UPDATE diary_notes SET text = :t, updated_at = now() WHERE id = :id"),
        {"t": text_body, "id": note_id},
    )


async def set_note_status(
    session: AsyncSession, note_id: uuid.UUID, status: str, task_id: Optional[uuid.UUID] = None
) -> None:
    await session.execute(
        text(
            "UPDATE diary_notes SET status = :s, task_id = COALESCE(:tid, task_id), "
            "updated_at = now() WHERE id = :id"
        ),
        {"s": status, "tid": task_id, "id": note_id},
    )


# ------------------------------------------------------- task creation

async def insert_task(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    title: str,
    description: str,
    assigned_to: uuid.UUID,
    assigned_by: uuid.UUID,
    due_date: date,
    due_time: Optional[time],
    task_type: str,
    priority: str,
    requires_review: bool,
    is_private: bool,
    dealer_id: Optional[uuid.UUID],
    supplier_name: Optional[str],
    client_request_id: Optional[str],
) -> None:
    await session.execute(
        text(
            """
            INSERT INTO tasks (id, title, description, assigned_to, assigned_by,
                               due_date, due_time, status, task_type, priority,
                               requires_review, is_private, dealer_id, supplier_name,
                               client_request_id, is_deleted)
            VALUES (:id, :title, :description, :assigned_to, :assigned_by,
                    :due_date, :due_time, 'assigned', :task_type, :priority,
                    :requires_review, :is_private, :dealer_id, :supplier_name,
                    :client_request_id, false)
            """
        ),
        {
            "id": task_id, "title": title, "description": description,
            "assigned_to": assigned_to, "assigned_by": assigned_by,
            "due_date": due_date, "due_time": due_time, "task_type": task_type,
            "priority": priority, "requires_review": requires_review,
            "is_private": is_private, "dealer_id": dealer_id,
            "supplier_name": supplier_name, "client_request_id": client_request_id,
        },
    )
