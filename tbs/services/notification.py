"""
Manages guest email notifications.
Creates and sends confirmation emails, schedules reminders 24h before dining,
sends cancellation notices, and automatically retries failed messages up to 3 times.
"""

# Allows modern Python typing
from __future__ import annotations

# Logging helper to record failures
import logging
# Database connection tool
import sqlite3
# Threading tool to send emails in the background without blocking the user
import threading
# Date and time calculation tools
from datetime import datetime, timedelta

# Database helpers for connecting and transactions
from ..db import connect, transaction
# Message states, message types, restaurant setup, and link purposes
from ..domain import MsgState, MsgType, Setup, LinkPurpose
# Repositories for interacting with database tables
from ..repositories import Booking, BookingRepository, MessageRepository, SetupRepository, make_token
# Email gateway interface and outbound message model
from .mail import EmailGateway, OutboundMessage

# Setup logger for notifications module
log = logging.getLogger("tbs.notify")
# Total delivery attempts: initial attempt + 3 retries (SRS FR-036)
MAX_ATTEMPTS = 4


class NotificationService:
    """Service that schedules, creates, and dispatches customer notification emails."""

    def __init__(self, conn: sqlite3.Connection, rt):
        """Initializes database repositories and stores application runtime context."""
        self.conn = conn                                      # SQLite database connection
        self.rt = rt                                          # Runtime context (secret key, base URL, clock)
        self.messages = MessageRepository(conn)               # Repository for messages table
        self.bookings = BookingRepository(conn)               # Repository for bookings table
        self.setup = SetupRepository(conn)                   # Repository for settings and restaurant info

    def link(self, reference: str, purpose: str) -> str:
        """Builds a secure, signed web link for guest self-service (cancel, change, attend)."""
        # Appends the derived HMAC token to the purpose endpoint URL
        return f"{self.rt.base_url.rstrip('/')}/{purpose}/{make_token(self.rt.secret, reference, purpose)}"

    def on_confirmed(self, booking: Booking, setup: Setup, now: datetime) -> list[int]:
        """Queues an immediate confirmation email and schedules a future reminder email (SRS FR-031)."""
        # If no email address was provided (e.g. phone-only booking), send nothing
        if not booking.guest_email:
            return []
        # Queue the confirmation email to be sent right now
        ids = [self.messages.add(booking.id, MsgType.CONFIRMATION, now, now)]
        # Schedule the automated reminder email
        self._schedule_reminder(booking, setup, now)
        # Return list of queued message IDs
        return ids

    def reschedule_reminder(self, booking: Booking, setup: Setup, now: datetime) -> None:
        """Deletes any old queued reminder and schedules a new one when booking time changes."""
        # Remove previously scheduled reminder from the queue
        self.messages.delete_queued_reminders(booking.id)
        # Schedule fresh reminder if guest has an email address
        if booking.guest_email:
            self._schedule_reminder(booking, setup, now)

    def _schedule_reminder(self, booking: Booking, setup: Setup, now: datetime) -> None:
        """Calculates reminder time (e.g. 24h prior) and queues the message if dining is still in the future."""
        # Calculate when the reminder should be sent
        remind_at = booking.start_dt - timedelta(hours=setup.values["reminder_hours"])
        # Only queue if the calculated reminder time is still in the future (SRS FR-033)
        if remind_at >= now:
            self.messages.add(booking.id, MsgType.REMINDER, remind_at, now)

    def on_cancelled(self, booking: Booking, now: datetime) -> list[int]:
        """Deletes any pending reminders and queues a cancellation email (SRS FR-035)."""
        # Cancel any scheduled reminder that hasn't gone out yet
        self.messages.delete_queued_reminders(booking.id)
        # If no email on file, return empty list
        if not booking.guest_email:
            return []
        # Queue the cancellation confirmation email
        return [self.messages.add(booking.id, MsgType.CANCELLATION, now, now)]

    def dispatch(self, ids: list[int]) -> None:
        """Sends newly queued messages immediately after the database transaction has committed."""
        if not ids:
            return
        # If background sending is enabled, spawn a background daemon thread
        if self.rt.async_email:
            threading.Thread(target=_dispatch_job, args=(self.rt, list(ids)), daemon=True).start()
        else:
            # Otherwise, send sequentially in the current thread
            for mid in ids:
                self.send_one(mid)

    def process_due(self) -> int:
        """Finds all queued reminders whose send time has arrived and sends them."""
        # Get current time in restaurant timezone
        now = self.rt.clock.now(self.setup.load().tz)
        count = 0
        # Iterate over all messages ready to be dispatched
        for row in self.messages.due(now):
            # Attempt to send message
            if self.send_one(row["id"]):
                count += 1
        return count

    def send_one(self, mid: int) -> bool:
        """Sends a single message by ID, checking hourly rate limits and scheduling retries if it fails."""
        # Determine current localized timestamp
        tz = self.setup.load().tz
        now = self.rt.clock.now(tz)
        # Lock database transaction to safely claim the message
        with transaction(self.conn):
            # Retrieve message record
            row = self.messages.get(mid)
            # Verify message is still queued and due to send
            if row is None or row["state"] != MsgState.QUEUED or row["scheduled_for"] > now.strftime("%Y-%m-%d %H:%M:%S"):
                return False
            # Fetch associated booking record
            booking = self.bookings.get(row["booking_id"])
            if booking is None or not booking.guest_email:
                self.messages.delete(mid)
                return False
            # If this is a reminder for a booking that was already cancelled, delete it (SRS FR-033)
            if row["type"] == MsgType.REMINDER and booking.status != "Confirmed":
                self.messages.delete(mid)
                return False
            # Check hourly sending quota (SRS CON-002)
            limit = self.rt.hourly_limit
            if limit and self.messages.sent_since(now - timedelta(hours=1)) >= limit:
                return False
            # Claim message lock and push retry timestamp forward 5 minutes (SRS FR-036)
            if not self.messages.claim(mid, now):
                return False
            setup = self.setup.load()
            # Build plain-text email message
            outbound = self._build(booking, row["type"], setup)
            attempts = row["attempts"] + 1
        # Hand off message to the configured email gateway
        state = self.rt.gateway.send(outbound)
        done = self.rt.clock.now(tz)
        # Update database with delivery result
        with transaction(self.conn):
            if state == MsgState.SENT:
                # Mark as Sent
                self.messages.set_state(mid, MsgState.SENT, done)
            elif attempts >= MAX_ATTEMPTS:
                # Mark as Failed after reaching maximum retry limit
                self.messages.set_state(mid, MsgState.FAILED, done)
        return state == MsgState.SENT

    def _build(self, b: Booking, mtype: str, setup: Setup) -> OutboundMessage:
        """Constructs plain-text email content, details, and self-service action links."""
        # Get restaurant name
        name = setup.info.get("restaurant_name", "the restaurant")
        # Format human-readable date and time
        when = f"{b.start_dt.strftime('%A %d %B %Y')} at {b.start_time}"
        # Build core reservation summary
        details = (f"Booking reference: {b.reference}\nRestaurant: {name}\nWhen: {when}\n"
                   f"Party size: {b.party_size}\n")
        # Build plain-English rules text
        rules = (f"Grace period: we hold your table for {setup.values['grace_minutes']} minutes after the start time.\n"
                 f"Cancellation cutoff: you can cancel online until {setup.values['cutoff_minutes']} minutes "
                 f"before the start time; after that please phone {setup.info.get('contact_phone', '')}.\n")
        
        # Build email templates based on message type
        if mtype == MsgType.CONFIRMATION:
            subject = f"Your booking at {name} is confirmed ({b.reference})"
            body = (f"Hello {b.guest_name},\n\nYour table is booked.\n\n{details}\n{rules}\n"
                    f"Cancel: {self.link(b.reference, LinkPurpose.CANCEL)}\n"
                    f"Change: {self.link(b.reference, LinkPurpose.CHANGE)}\n")
        elif mtype == MsgType.REMINDER:
            subject = f"Reminder: your table at {name} ({b.reference})"
            body = (f"Hello {b.guest_name},\n\nThis is a reminder of your booking.\n\n{details}\n{rules}\n"
                    f"Confirm you are coming: {self.link(b.reference, LinkPurpose.ATTEND)}\n"
                    f"Cancel: {self.link(b.reference, LinkPurpose.CANCEL)}\n")
        else:
            subject = f"Your booking at {name} is cancelled ({b.reference})"
            body = f"Hello {b.guest_name},\n\nYour booking has been cancelled.\n\n{details}"
        # Return outbound email container
        return OutboundMessage(to=b.guest_email, subject=subject, body=body, sender=self.rt.sender)


def _dispatch_job(rt, ids: list[int]) -> None:
    """Background worker function that sends emails asynchronously in a separate thread."""
    conn = connect(rt.db_path)
    try:
        service = NotificationService(conn, rt)
        for mid in ids:
            service.send_one(mid)
    except Exception:
        log.exception("background send failed")
    finally:
        conn.close()