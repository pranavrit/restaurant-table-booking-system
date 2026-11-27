"""
Handles booking cancellations and attendance confirmation.
Guests can cancel or confirm via email links before the cutoff deadline,
and staff can cancel bookings at any time with late cancellation tracking.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Date and time calculation tools
from datetime import datetime

# Database atomic transaction context manager
from ..db import transaction
# Domain constants for audit actions, link purposes, booking statuses, and time conversions
from ..domain import Audit, LinkPurpose, Status, minutes
# Repositories for interacting with the database tables
from ..repositories import AllocationRepository, AuditLog, Booking, BookingRepository, SetupRepository
# Common response containers and user identity
from .common import Actor, Result
# Notification service to send cancellation confirmation emails
from .notification import NotificationService

# Standard error message displayed when a link has expired, already been used, or is invalid
INVALID_LINK = "This link is not valid any more. If you need help, please contact the restaurant."


class CancellationService:
    """Service handling guest link actions and staff cancellations."""

    def __init__(self, conn: sqlite3.Connection, rt):
        """Initializes the service with database repositories and notification engine."""
        self.conn = conn                                      # SQLite database connection
        self.rt = rt                                          # App runtime holding clock and secret key
        self.setup_repo = SetupRepository(conn)               # Repository for loading restaurant rules
        self.bookings = BookingRepository(conn)               # Repository for reading/updating bookings
        self.allocs = AllocationRepository(conn)              # Repository for releasing table allocations
        self.audit = AuditLog(conn)                           # Repository for writing audit log entries
        self.notifier = NotificationService(conn, rt)         # Service for dispatching cancellation emails

    def resolve_link(self, token: str, purpose: str, now: datetime) -> Booking | None:
        """
        Validates a guest link token from an email (SRS FR-042).
        Returns the booking if valid, or None if the link is expired, used, or mismatched.
        """
        # Reject empty tokens or unusually long strings immediately
        if not token or len(token) > 80:
            return None
        # Look up the booking and token purpose by matching the token's cryptographic hash
        found = self.bookings.find_by_token(token)
        # If no matching link exists in the database, return None
        if found is None:
            return None
        # Unpack the found record
        booking, link_purpose = found
        # Token must match expected purpose, booking must still be Confirmed, and must not have already started
        if link_purpose != purpose or booking.status != Status.CONFIRMED or booking.start_dt <= now:
            return None
        # Link is valid, return the active booking
        return booking

    def _cancel(self, b: Booking, actor: Actor, late: bool, now: datetime) -> list[int]:
        """Internal helper that updates status to Cancelled, frees tables, logs the event, and queues email."""
        # Update the booking status to Cancelled and mark if it was after the cutoff deadline
        self.bookings.set_status(b.id, Status.CANCELLED, now, late=late)
        # Immediately release the table allocation so another party can book the slot
        self.allocs.release_for_booking(b.id)
        # Add an immutable entry to the audit log recording who cancelled the booking
        self.audit.record(now, actor.name, Audit.CANCELLED, b.reference, "late" if late else "")
        # Queue the cancellation confirmation email and return the new message ID
        return self.notifier.on_cancelled(b, now)

    def cancel_by_link(self, token: str) -> Result:
        """
        Allows a guest to cancel their own reservation using the link from their email (SRS FR-038).
        Only permitted at or before the cancellation cutoff deadline (e.g. 2 hours before).
        """
        # Container to track queued email IDs
        ids: list[int] = []
        # Run everything in an atomic database transaction
        with transaction(self.conn):
            # Load restaurant configuration and current local time
            setup = self.setup_repo.load()
            now = self.rt.clock.now(setup.tz)
            # Find and validate the booking associated with this cancellation token
            b = self.resolve_link(token, LinkPurpose.CANCEL, now)
            # If token is invalid or expired, reject
            if b is None:
                return Result.fail(INVALID_LINK, reason="invalid")
            # Calculate the cutoff timestamp (booking start time minus cancellation cutoff minutes)
            cutoff = b.start_dt - minutes(setup.values["cutoff_minutes"])
            # If the current time is past the cutoff, reject online cancellation (SRS FR-039)
            if now > cutoff:
                return Result.fail(
                    "It is too late to cancel online. Please phone the restaurant on "
                    f"{setup.info.get('contact_phone', '')}; late cancellations are made by phone.",
                    reason="late", phone=setup.info.get("contact_phone", ""))
            # Execute the cancellation (guest self-service, not late)
            ids = self._cancel(b, Actor(Actor.GUEST), False, now)
        # Send the queued cancellation email after database transaction commits cleanly
        self.notifier.dispatch(ids)
        # Return success confirmation
        return Result.success("Your booking is cancelled.", booking=b)

    def cancel_by_staff(self, reference: str, actor: Actor) -> Result:
        """
        Allows staff to cancel a reservation by reference code at any time (SRS FR-006, FR-040).
        Automatically tags the booking as a 'late cancellation' if past the cutoff deadline.
        """
        # Container to track queued email IDs
        ids: list[int] = []
        # Run within an atomic database transaction
        with transaction(self.conn):
            # Load restaurant configuration and current local time
            setup = self.setup_repo.load()
            now = self.rt.clock.now(setup.tz)
            # Look up the booking by its unique reference code (e.g., 'TB-A1B2C3')
            b = self.bookings.by_reference(reference)
            # Return error if booking does not exist
            if b is None:
                return Result.fail("Booking not found.")
            # Only active Confirmed bookings can be cancelled
            if b.status != Status.CONFIRMED:
                return Result.fail(f"A {b.status} booking cannot be cancelled.")
            # Check if this cancellation occurred after the cutoff deadline
            late = now > b.start_dt - minutes(setup.values["cutoff_minutes"])
            # Execute cancellation and record staff member's name in audit log
            ids = self._cancel(b, actor, late, now)
        # Send cancellation email to guest if an email address was on file
        self.notifier.dispatch(ids)
        # Return success message with late notation if applicable
        return Result.success("Booking cancelled" + (" (recorded as a late cancellation)." if late else "."),
                              late=late)

    def confirm_attendance(self, token: str) -> Result:
        """
        Records that a guest clicked 'I am coming' in their reminder email (SRS FR-034).
        Helps the restaurant host know in advance which guests have reaffirmed their arrival.
        """
        # Run within an atomic database transaction
        with transaction(self.conn):
            # Load restaurant configuration and current local time
            setup = self.setup_repo.load()
            now = self.rt.clock.now(setup.tz)
            # Find and validate the booking associated with this attendance token
            b = self.resolve_link(token, LinkPurpose.ATTEND, now)
            # Return error if link is invalid or expired
            if b is None:
                return Result.fail(INVALID_LINK, reason="invalid")
            # Stamp the current timestamp into attendance_confirmed_at
            self.bookings.mark_attendance(b.id, now)
        # Return friendly confirmation page message
        return Result.success("Thank you. We will see you then.", booking=b)