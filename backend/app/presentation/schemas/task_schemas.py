from pydantic import BaseModel, Field, field_validator, model_validator
from app.presentation.schemas.date_validators import validate_not_past
from typing import Optional
from datetime import date, datetime, time
import uuid


# --- Input guards (phase 1 v2) ---------------------------------------
#
# Bad input used to surface as a 409 from a database constraint or a
# 500 from asyncpg. An API should say what is wrong with the request,
# so these turn each case into a 422 with a reason.

#: Postgres numeric(12,2): anything at or above 10^10 overflows the
#: column and used to reach the client as a 500.
_MAX_QUANTITY = 10 ** 10


def _blank_to_error(v, field: str):
    if v is not None and not str(v).strip():
        raise ValueError(f"{field} cannot be blank.")
    return v


def _naive_time(v, field: str = "due_time"):
    """due_time is a wall-clock time in Asia/Kolkata.

    A value carrying an offset ("09:00+05:30") is a different kind of
    thing and would be silently truncated into the column, so it is
    refused rather than half-honoured.
    """
    if v is not None and getattr(v, "tzinfo", None) is not None:
        raise ValueError(
            f"{field} is a wall-clock time in company time; remove the timezone offset."
        )
    return v


class TaskItemInput(BaseModel):
    """A line on an order-placement task.

    product_id links to the single product master. If it is omitted the
    server tries to match item_name against an active product (case and
    spacing ignored) and links it automatically; an unmatched name is
    kept as free text rather than blocking the user.
    """
    item_name: str
    product_id: Optional[uuid.UUID] = None
    quantity: Optional[float] = Field(default=None, gt=0, lt=_MAX_QUANTITY)
    unit: Optional[str] = None

    @field_validator("item_name", mode="after")
    @classmethod
    def _name_not_blank(cls, v):
        if not str(v).strip():
            raise ValueError("item_name cannot be blank.")
        return v


class TaskCreateRequest(BaseModel):
    title: str
    description: Optional[str] = None
    assigned_to: uuid.UUID
    due_date: date
    # --- phase 1; every one optional, so the current phone app's
    # --- payload is still a valid request and behaves exactly as before.
    task_type: Optional[str] = None       # general | order_placement | document | diary
    priority: Optional[str] = None        # low | normal | high | urgent
    due_time: Optional[time] = None       # wall clock, Asia/Kolkata

    @field_validator("title", mode="after")
    @classmethod
    def _title_not_blank(cls, v):
        return _blank_to_error(v, "title")

    @field_validator("due_time", mode="after")
    @classmethod
    def _due_time_naive(cls, v):
        return _naive_time(v)
    requires_review: Optional[bool] = None
    dealer_id: Optional[uuid.UUID] = None
    supplier_name: Optional[str] = None
    is_private: Optional[bool] = None
    items: Optional[list[TaskItemInput]] = None
    watchers: Optional[list[uuid.UUID]] = None
    client_request_id: Optional[str] = None

    @field_validator("due_date", mode="after")
    @classmethod
    def check_due_date(cls, v):
        return validate_not_past(v)

    related_type: Optional[str] = None  # "farmer" | "dealer" | "crop_issue" | "general"
    related_id: Optional[uuid.UUID] = None


class TaskUpdateRequest(BaseModel):
    """Admin/manager edit of a task's core fields (not status — see TaskStatusUpdateRequest)."""
    title: Optional[str] = None
    description: Optional[str] = None
    assigned_to: Optional[uuid.UUID] = None
    due_date: Optional[date] = None
    due_time: Optional[time] = None
    priority: Optional[str] = None
    is_private: Optional[bool] = None
    supplier_name: Optional[str] = None

    @field_validator("due_date", mode="after")
    @classmethod
    def check_due_date(cls, v):
        return validate_not_past(v)

    @field_validator("due_time", mode="after")
    @classmethod
    def _due_time_naive(cls, v):
        return _naive_time(v)

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_nulls(cls, data):
        """`{"title": null}` is a mistake, not an instruction.

        These columns are NOT NULL, so a null used to travel all the way
        to the database and come back as a 409 or a 500. due_time is
        deliberately absent from this list: clearing it is meaningful,
        and `{"due_time": null}` must keep working.
        """
        if isinstance(data, dict):
            for field in ("title", "due_date", "is_private", "assigned_to", "priority"):
                if field in data and data[field] is None:
                    raise ValueError(f"{field} cannot be null.")
            if "title" in data and data["title"] is not None and not str(data["title"]).strip():
                raise ValueError("title cannot be blank.")
        return data


class TaskStatusUpdateRequest(BaseModel):
    status: str  # "assigned" | "in_progress" | "pending_review" | "cancelled" - NOT "done", see TaskReviewRequest
    proof_photo_url: Optional[str] = None
    proof_gps_lat: Optional[float] = None
    proof_gps_lng: Optional[float] = None
    #: Required when status == "cancelled" (rule b). Enforced in the
    #: router rather than here, because it depends on another field's
    #: value and the router already owns the who-may-cancel decision.
    cancellation_reason: Optional[str] = None


class TaskReviewRequest(BaseModel):
    """Admin/manager approval or rejection of a task currently in
    pending_review. Only valid transition target for status='done' -
    officers can't set that directly via TaskStatusUpdateRequest."""
    approve: bool
    rejection_reason: Optional[str] = None


class TaskResponse(BaseModel):
    id: uuid.UUID
    title: str
    description: Optional[str] = None
    assigned_to: uuid.UUID
    assigned_to_name: str
    assigned_by: Optional[uuid.UUID] = None
    assigned_by_name: Optional[str] = None
    due_date: date
    status: str
    is_overdue: bool
    related_type: Optional[str] = None
    related_id: Optional[uuid.UUID] = None
    proof_photo_url: Optional[str] = None
    proof_gps_lat: Optional[float] = None
    proof_gps_lng: Optional[float] = None
    reviewed_by: Optional[uuid.UUID] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    # --- phase 1. Defaulted so a response built from an old row, or by
    # --- any code that has not been updated, is still valid.
    task_type: str = "general"
    priority: str = "normal"
    due_time: Optional[time] = None
    requires_review: bool = True
    is_private: bool = False
    dealer_id: Optional[uuid.UUID] = None
    supplier_name: Optional[str] = None


class TaskDetailResponse(TaskResponse):
    """GET /tasks/{id}: the task plus its items, watchers and history."""
    items: list[dict] = []
    watchers: list[dict] = []
    history: list[dict] = []


class TaskNoteRequest(BaseModel):
    note: str


class TaskWatcherRequest(BaseModel):
    user_id: uuid.UUID


class DiaryNoteCreateRequest(BaseModel):
    """A line the MD would otherwise write in a paper diary.

    With a `due_date` this becomes a private task straight away. Without
    one it stays an open note until a date is added and it is converted.
    """
    text: str
    due_date: Optional[date] = None
    due_time: Optional[time] = None
    priority: Optional[str] = None
    task_type: Optional[str] = None
    assigned_to: Optional[uuid.UUID] = None
    watchers: Optional[list[uuid.UUID]] = None
    client_request_id: Optional[str] = None

    @field_validator("due_date", mode="after")
    @classmethod
    def check_due_date(cls, v):
        # Same rule as TaskCreateRequest: a note dated in the past would
        # become a task that is overdue the moment it exists.
        return v if v is None else validate_not_past(v)

    @field_validator("due_time", mode="after")
    @classmethod
    def _due_time_naive(cls, v):
        return _naive_time(v)


class DiaryNoteUpdateRequest(BaseModel):
    text: Optional[str] = None


class DiaryNoteConvertRequest(BaseModel):
    due_date: date
    due_time: Optional[time] = None

    @field_validator("due_date", mode="after")
    @classmethod
    def check_due_date(cls, v):
        return validate_not_past(v)

    @field_validator("due_time", mode="after")
    @classmethod
    def _due_time_naive(cls, v):
        return _naive_time(v)
    priority: Optional[str] = None
    assigned_to: Optional[uuid.UUID] = None
    watchers: Optional[list[uuid.UUID]] = None
    client_request_id: Optional[str] = None
