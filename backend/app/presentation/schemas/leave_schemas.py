from pydantic import BaseModel
from typing import Optional
from datetime import date, datetime
import uuid


class LeaveRequestCreate(BaseModel):
    leave_type: str  # "planned" | "emergency"
    start_date: date
    end_date: date
    reason: str


class LeaveRequestDecision(BaseModel):
    approve: bool
    decision_notes: Optional[str] = None


class LeaveApprovalHistoryEntry(BaseModel):
    """One decision taken on a leave request.

    The requirement is an approval history "with approver ID, date, status
    and remarks", so all four are here. `decided_by_name` rides alongside
    the id because a screen showing a bare UUID as the approver is not an
    audit trail anybody can read.
    """

    id: uuid.UUID
    leave_request_id: uuid.UUID
    status: str
    decided_by: uuid.UUID
    decided_by_name: Optional[str] = None
    decided_by_role: Optional[str] = None
    decided_at: datetime
    remarks: Optional[str] = None
    is_override: bool = False


class LeaveRequestResponse(BaseModel):
    id: uuid.UUID
    officer_id: uuid.UUID
    officer_name: str
    leave_type: str
    start_date: date
    end_date: date
    reason: str
    status: str
    decided_by: Optional[uuid.UUID] = None
    decided_by_name: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime
