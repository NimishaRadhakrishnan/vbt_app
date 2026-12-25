"""
Role value object defining user permissions.
"""

from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    ADMIN = "admin"
    # Company-wide monitoring, no administrative power. HR reads every
    # officer's attendance, location and performance; it cannot approve
    # leave, change assignments or edit anybody's record. The split is
    # enforced in officer_scope: `sees_all_officers` includes HR,
    # `is_admin` and `can_supervise_officer` do not.
    HR = "hr"
    MANAGER = "manager"
    FIELD_OFFICER = "field_officer"
    DEALER = "dealer"
    FARMER = "farmer"

    @classmethod
    def default(cls) -> Role:
        return cls.FIELD_OFFICER
