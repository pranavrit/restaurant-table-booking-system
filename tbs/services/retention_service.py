"""
Handles privacy and data retention (GDPR compliance).
Automatically removes guest personal data once the retention period passes,
and allows managers to delete personal data upon customer request.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Date and time calculation tools
from datetime import datetime, timedelta

# Database transaction context manager
from ..db import transaction
# Domain constants: date format, booking statuses, audit actions, and minute conversions
from ..domain import Audit, D_FMT, Status, minutes
# Repositories for interacting with database tables
from ..repositories import AllocationRepository, AuditLog, BookingRepository, SetupRepository
# User identity and result helpers
from .common import Actor, Result

# Number of days to keep audit log records before purging (12 months)
AUDIT_KEEP_DAYS = 365


class RetentionService:
    """Manages the deletion of guest personal data for privacy compliance."""

    def __init__(self, conn: sqlite3.Connection, clock):
        """Initializes repositories and saves system clock."""
        self.conn = conn                                      # SQLite database connection
        self.clock = clock                                    # System clock abstraction
        self.setup_repo = SetupRepository(conn)               # Repository for loading retention settings
        self.bookings = BookingRepository(conn)               # Repository for updating bookings
        self.allocs = AllocationRepository(conn)              # Repository for releasing table allocations
        self.audit = AuditLog(conn)                           # Repository for writing audit log entries

    def remove_expired(self) -> int:
        """
        Runs once daily to irreversibly wipe personal data from bookings
        older than the retention period (e.g. 30 days old).
        """
        with transaction(self.conn):
            # Load restaurant configuration and current time
            setup = self.setup_repo.load()
            now = self.clock.now(setup.tz)
            # Calculate the cutoff date (e.g., today minus 30 days)
            cutoff_day = (now - timedelta(days=setup.values["retention_days"])).strftime(D_FMT)
            # Find all bookings older than the cutoff date that still have personal data
            expired = self.bookings.expired_personal(cutoff_day)
            # Wipe personal fields from each expired booking
            for b in expired:
                self.bookings.remove_personal(b.id)
            # Delete audit log entries that are older than 12 months
            self.audit.purge_older_than(now - timedelta(days=AUDIT_KEEP_DAYS))
            # Record that daily maintenance was completed today
            self.setup_repo.save_settings({"last_maintenance": now.strftime(D_FMT)})
            # Return count of cleaned bookings
            return len(expired)

    def maintenance_due(self) -> bool:
        """Checks if daily maintenance has already run today."""
        setup = self.setup_repo.load()
        today = self.clock.now(setup.tz).strftime(D_FMT)
        # Returns True if last_maintenance recorded date is not today
        return self.setup_repo.get_meta("last_maintenance") != today

    def delete_for_email(self, email: str, actor: Actor, confirm_cancel: bool = False) -> Result:
        """
        Permanently deletes all personal data associated with a specific email address (SRS FR-063).
        If there are active future bookings, requires confirmation to cancel them first (SRS FR-064).
        """
        # Clean email string
        email = (email or "").strip().lower()
        if not email:
            return Result.fail("Enter an e-mail address.", {"email": "Enter an e-mail address."})
        with transaction(self.conn):
            setup = self.setup_repo.load()
            now = self.clock.now(setup.tz)
            # Find all bookings that share this guest email
            found = self.bookings.by_email(email)
            # Check if any of these bookings are in the future and still confirmed
            future = [b for b in found if b.status == Status.CONFIRMED and b.start_dt > now]
            # If future bookings exist and manager hasn't confirmed cancellation, ask first
            if future and not confirm_cancel:
                return Result.fail(
                    f"{len(future)} confirmed future booking(s) use this address. Deleting the data will "
                    "cancel them first.", needs_confirmation=True, future=len(future))
            # Cancel future bookings before wiping their contact info
            for b in future:
                late = now > b.start_dt - minutes(setup.values["cutoff_minutes"])
                self.bookings.set_status(b.id, Status.CANCELLED, now, late=late)
                self.allocs.release_for_booking(b.id)
                self.audit.record(now, actor.name, Audit.CANCELLED, b.reference, "cancelled before data removal")
            # Permanently wipe personal fields from all matching bookings
            for b in found:
                self.bookings.remove_personal(b.id)
            # Record personal data removal event in the audit log
            self.audit.record(now, actor.name, Audit.REMOVAL, None, f"email {email}; {len(found)} booking(s)")
        # Return success confirmation
        return Result.success(f"Personal data removed from {len(found)} booking(s).", count=len(found))