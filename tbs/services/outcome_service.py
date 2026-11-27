"""
Handles staff day view and recording booking outcomes.
Allows hosts to view the daily schedule, mark guests Arrived or Seated,
mark No-shows once the grace period ends, and allows managers to correct mistakes.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Data container helper
from dataclasses import dataclass
# Date and time calculation tools
from datetime import datetime, timedelta

# Database transaction context manager
from ..db import transaction
# Domain constants: audit actions, date format, statuses, time format, and minute conversions
from ..domain import Audit, D_FMT, Status, T_FMT, minutes
# Database repositories and conflict exception
from ..repositories import (
    AllocationRepository,
    AuditLog,
    Booking,
    BookingRepository,
    ConflictError,
    MessageRepository,
    SetupRepository,
)
# User identity and standard result object
from .common import Actor, Result


@dataclass
class DayRow:
    """Represents a single row on the staff daily list screen (a booking or walk-in)."""
    kind: str                   # Type of row: 'booking' or 'walkin'
    start: str                  # Arrival or start time string (HH:MM)
    party: int                  # Number of guests in the party
    tables: str                 # Assigned table labels (e.g. 'T1' or 'T1 + T2')
    booking: Booking | None = None  # The Booking object (None for walk-ins)
    walkin_id: int | None = None    # The Visit ID (None for regular bookings)
    message_failed: bool = False    # True if an automated email delivery failed

    @property
    def no_email_mark(self) -> bool:
        """Returns True if the booking has no email, flagging staff to phone the guest if needed (SRS FR-037)."""
        return bool(self.booking and self.booking.status == Status.CONFIRMED and not self.booking.guest_email
                    and not self.booking.personal_removed)


class OutcomeService:
    """Service providing day list views and outcome tracking for restaurant staff."""

    def __init__(self, conn: sqlite3.Connection, clock):
        """Initializes database repositories and saves system clock."""
        self.conn = conn                                      # SQLite database connection
        self.clock = clock                                    # System clock abstraction
        self.setup_repo = SetupRepository(conn)               # Repository for restaurant rules
        self.bookings = BookingRepository(conn)               # Repository for bookings and visits
        self.allocs = AllocationRepository(conn)              # Repository for table allocations
        self.messages = MessageRepository(conn)               # Repository for email delivery states
        self.audit = AuditLog(conn)                           # Repository for audit log records

    def day_list(self, day: str) -> list[DayRow]:
        """Loads and sorts all bookings and walk-ins for a specific calendar date (SRS FR-043)."""
        # Fetch all bookings scheduled for this date
        bookings = self.bookings.for_date(day)
        # Find which bookings had failed email delivery attempts
        failed = self.messages.failed_booking_ids([b.id for b in bookings])
        # Build DayRow objects for all reservations
        rows = [DayRow("booking", b.start_time, b.party_size, self.allocs.tables_label_for_booking(b.id), booking=b,
                       message_failed=b.id in failed) for b in bookings]
        # Fetch all seated walk-in visits for this date and add them
        for w in self.bookings.walkins_for_date(day):
            rows.append(DayRow("walkin", w["arrival"][11:16], w["party_size"], w["tables"] or "", walkin_id=w["id"]))
        # Sort all rows chronologically by start time
        rows.sort(key=lambda r: (r.start, r.kind))
        return rows

    def outcome_missing(self) -> list[Booking]:
        """Finds bookings past their start time plus grace period that are still marked Confirmed (SRS FR-047)."""
        setup = self.setup_repo.load()
        now = self.clock.now(setup.tz)
        grace = minutes(setup.values["grace_minutes"])
        # Query confirmed bookings from today or earlier
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE status='Confirmed' AND booking_date <= ? ORDER BY booking_date, start_time",
            (now.strftime(D_FMT),)).fetchall()
        # Filter down to bookings where start time + grace period is already in the past
        return [b for b in map(Booking.from_row, rows) if b.start_dt + grace < now]

    def _load(self, reference: str):
        """Helper that loads setup, current time, and a booking by reference."""
        setup = self.setup_repo.load()
        now = self.clock.now(setup.tz)
        return setup, now, self.bookings.by_reference(reference)

    def mark_arrived(self, reference: str, actor: Actor) -> Result:
        """Marks a confirmed booking as Arrived when the guest enters the restaurant (SRS FR-044)."""
        with transaction(self.conn):
            setup, now, b = self._load(reference)
            if b is None:
                return Result.fail("Booking not found.")
            if b.status != Status.CONFIRMED:
                return Result.fail(f"A {b.status} booking cannot be marked Arrived.")
            # Record status change and arrival timestamp
            self.bookings.set_status(b.id, Status.ARRIVED, now, arrived_at=now)
            # Add audit entry
            self.audit.record(now, actor.name, Audit.STATUS, b.reference, "Confirmed -> Arrived")
        return Result.success("Marked Arrived.")

    def mark_seated(self, reference: str, actor: Actor) -> Result:
        """Marks a booking as Seated and creates a physical dining visit record (SRS FR-045)."""
        with transaction(self.conn):
            setup, now, b = self._load(reference)
            if b is None:
                return Result.fail("Booking not found.")
            if b.status not in (Status.CONFIRMED, Status.ARRIVED):
                return Result.fail(f"A {b.status} booking cannot be marked Seated.")
            # Create the physical visit entry linked to the assigned tables
            self._seat(b, now)
            # Update status to Seated
            self.bookings.set_status(b.id, Status.SEATED, now)
            # Add audit entry
            self.audit.record(now, actor.name, Audit.STATUS, b.reference, f"{b.status} -> Seated")
        return Result.success("Marked Seated.")

    def _seat(self, b: Booking, now: datetime) -> None:
        """Internal helper that records the visit in the visits table."""
        if not self.bookings.visit_exists(b.id):
            arrival = datetime.strptime(b.arrived_at, "%Y-%m-%d %H:%M:%S") if b.arrived_at else now
            tables = [a.table_id for a in self.allocs.current_set(b.id)]
            self.bookings.create_visit(b.id, arrival, b.party_size, tables)

    def mark_no_show(self, reference: str, actor: Actor) -> Result:
        """
        Marks a booking as No-show and releases the table for other guests (SRS FR-046).
        Enforces rule that a no-show can only be marked AFTER the grace period has elapsed.
        """
        with transaction(self.conn):
            setup, now, b = self._load(reference)
            if b is None:
                return Result.fail("Booking not found.")
            if b.status != Status.CONFIRMED:
                return Result.fail(f"A {b.status} booking cannot be marked No-show.")
            # Earliest allowed no-show time = start time + grace period (e.g. 15 mins)
            earliest = b.start_dt + minutes(setup.values["grace_minutes"])
            if now < earliest:
                return Result.fail("Too early for a no-show. The grace period ends at "
                                   f"{earliest.strftime(T_FMT)}.")
            # Set status to No-show
            self.bookings.set_status(b.id, Status.NO_SHOW, now)
            # Immediately release the table allocation so it can be re-used
            self.allocs.release_for_booking(b.id)
            # Record action in audit log
            self.audit.record(now, actor.name, Audit.STATUS, b.reference, "Confirmed -> No-show")
        return Result.success("Marked No-show. The table is free again.")

    def correct(self, reference: str, new_status: str, actor: Actor) -> Result:
        """
        Allows a manager to fix mistakes made during busy service periods (SRS FR-048).
        Only bookings from today or yesterday can be corrected, and re-allocates tables if still free.
        """
        if new_status not in Status.ALL:
            return Result.fail("Choose a valid status.")
        try:
            with transaction(self.conn):
                setup, now, b = self._load(reference)
                if b is None:
                    return Result.fail("Booking not found.")
                today = now.date()
                # Corrections are restricted to today or yesterday
                if b.start_dt.date() not in (today, today - timedelta(days=1)):
                    return Result.fail("Only bookings of today or yesterday can be corrected.")
                if new_status == b.status:
                    return Result.fail("The booking already has that status.")
                old = b.status
                # If restoring a cancelled or no-show booking back to active, verify tables are still free
                if new_status in Status.ACTIVE and old not in Status.ACTIVE:
                    self.allocs.reactivate_for_booking(b.id, setup.values["buffer_minutes"])
                # If changing from active to cancelled or no-show, release the tables
                if new_status in (Status.CANCELLED, Status.NO_SHOW):
                    self.allocs.release_for_booking(b.id)
                # If correcting to Seated, ensure the visit record exists
                if new_status == Status.SEATED:
                    self._seat(b, now)
                # Apply new status
                self.bookings.set_status(b.id, new_status, now, late=False if old == Status.CANCELLED else None)
                # Record manager correction in audit log
                self.audit.record(now, actor.name, Audit.CORRECTED, b.reference, f"{old} -> {new_status}")
        except ConflictError as exc:
            # If reactivating fails because someone else took the table in the meantime, refuse
            c = exc.conflict
            return Result.fail(f"Not corrected: table {c.label} is booked from {c.start.strftime(T_FMT)} to "
                               f"{c.end.strftime(T_FMT)}.")
        return Result.success(f"Status corrected to {new_status}.")