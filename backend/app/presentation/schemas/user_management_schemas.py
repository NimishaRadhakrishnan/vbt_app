"""Pydantic schemas for the user management endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional, List

import re

from pydantic import BaseModel, Field, EmailStr, field_validator


def _clean_phone(value: Optional[str]) -> Optional[str]:
    """Optional phone: spaces and dashes are dropped, 7-15 digits with an
    optional leading +. Blank means "no phone"."""
    if value is None:
        return None
    cleaned = re.sub(r"[\s\-()]", "", value)
    if not cleaned:
        return None
    if not re.fullmatch(r"\+?[0-9]{7,15}", cleaned):
        raise ValueError("Enter a valid phone number (7-15 digits).")
    return cleaned


class CreateUserRequest(BaseModel):
    # Email is no longer asked for: the Employee ID is the sign-in name. If an
    # email is still sent (older clients) it is used; otherwise the API
    # generates an internal placeholder.
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    password: str = Field(..., min_length=8)
    full_name: str = Field(..., min_length=1)
    role: str = Field(..., pattern="^(admin|hr|manager|field_officer|dealer|farmer)$")
    employee_id: str = Field(..., min_length=1, max_length=50)
    manager_id: Optional[uuid.UUID] = None
    device_id: Optional[str] = None
    # Omitted = keep the current mode (edit) / start as "both" (create).
    work_mode: Optional[str] = Field(default=None, pattern="^(field|sales|both)$")

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v):
        return _clean_phone(v)

    @field_validator("employee_id", mode="before")
    @classmethod
    def _employee_id(cls, v):
        return v.strip() if isinstance(v, str) else v


class EditUserRequest(BaseModel):
    # Omitted email = keep the account's current one.
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    full_name: str = Field(..., min_length=1)
    role: str = Field(..., pattern="^(admin|hr|manager|field_officer|dealer|farmer)$")
    employee_id: str = Field(..., min_length=1, max_length=50)
    manager_id: Optional[uuid.UUID] = None
    device_id: Optional[str] = None
    # Omitted = keep the current mode (edit) / start as "both" (create).
    work_mode: Optional[str] = Field(default=None, pattern="^(field|sales|both)$")

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v):
        return _clean_phone(v)

    @field_validator("employee_id", mode="before")
    @classmethod
    def _employee_id(cls, v):
        return v.strip() if isinstance(v, str) else v


class ResetPasswordRequest(BaseModel):
    password: str = Field(..., min_length=8)


class AssignUserDetailsRequest(BaseModel):
    territory_ids: Optional[List[uuid.UUID]] = None  # None = leave territories untouched
    districts: Optional[List[str]] = None  # None = leave untouched; [] = clear district assignment
    district: Optional[str] = None
    taluk: Optional[str] = None
    village: Optional[str] = None
    manager_id: Optional[uuid.UUID] = None
    device_id: Optional[str] = None


class BulkWorkModeRequest(BaseModel):
    user_ids: List[uuid.UUID] = Field(..., min_length=1, max_length=500)
    work_mode: str = Field(..., pattern="^(field|sales|both)$")


class UpdateUserStatusRequest(BaseModel):
    is_active: bool


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: str
    is_active: bool
    employee_id: Optional[str] = None
    phone: Optional[str] = None
    device_id: Optional[str] = None
    manager_id: Optional[uuid.UUID] = None
    last_login_at: Optional[datetime] = None
    password_changed_at: Optional[datetime] = None
    password_changed_by: Optional[uuid.UUID] = None
    password_changed_by_name: Optional[str] = None
    failed_logins: int = 0
    failed_logins_today: int = 0
    work_mode: str = "both"
    created_at: datetime
    updated_at: datetime


class AssignedOfficerResponse(BaseModel):
    """One officer in a supervisor's Assigned Officers list.

    Deliberately NOT `UserResponse`. That carries `device_id`, and
    attendance check-in is bound to the device id - handing it to every
    supervisor weakens the control attendance integrity rests on, which is
    the reason `GET /users` is admin-only in the first place. A supervisor
    needs to know who is on their team and whether the account is live;
    they do not need the device binding or the login-failure counters.
    """

    id: uuid.UUID
    full_name: str
    employee_id: Optional[str] = None
    role: str
    is_active: bool
    # Whether this officer in turn supervises others, so the UI can show
    # that the team has a layer below it rather than implying a flat list.
    supervises_others: bool = False
    pending_leave_count: int = 0


class UserListResponse(BaseModel):
    items: List[UserResponse]
    total: int
