"""Process 5.0 Send Guest Messages (FR-031 to FR-036, IF-003, IF-004, CON-002).

This file handles sending emails to guests: confirmation emails when a booking is made,
reminder emails before the booking, and cancellation emails when a booking is cancelled.
Failed sends are retried up to 3 times before being marked as permanently failed.
"""
from __future__ import annotations  # lets us use type hints like 'str | None' in older Python

import logging    # used to write warning/error messages to the application log
import sqlite3    # the database library
import threading  # used to send emails in the background without slowing down the web request
from datetime import datetime, timedelta  # for working with dates and time intervals

from ..db import connect, transaction  # database helpers: open a connection, wrap changes in a transaction
from ..domain import MsgState, MsgType, Setup, LinkPurpose  # constants: message states, types, and link purposes
from ..repositories import Booking, BookingRepository, MessageRepository, SetupRepository, make_token  # database access classes and token helper
from .mail import EmailGateway, OutboundMessage  # the email sending interface and the outbound message data class

log = logging.getLogger("tbs.notify")  # logger for this module — messages appear tagged as 'tbs.notify'
MAX_ATTEMPTS = 4  # the first try plus 3 retries, 5 minutes apart (FR-036)


class NotificationService:
    """Sends emails to guests and manages the message queue (FR-031 to FR-036).

    Creates message records when bookings are confirmed or cancelled,
    schedules reminder messages, and processes the queue by trying to send each message.
    """

    def __init__(self, conn: sqlite3.Connection, rt):
        """Set up the service with a database connection and the runtime config object."""
        self.conn = conn                          # the live database connection
        self.rt = rt                              # runtime config: gateway, clock, limits, URLs, etc.
        self.messages = MessageRepository(conn)   # reads and writes message queue records
        self.bookings = BookingRepository(conn)   # reads booking records
        self.setup = SetupRepository(conn)        # reads restaurant settings

    # --- creating message records (inside the caller's transaction)
    def link(self, reference: str, purpose: str) -> str:
        """Build a one-time secure link for a guest action (cancel, change, confirm attendance).

        The link contains a hashed token so it can't be guessed or forged.
        """
        return f"{self.rt.base_url.rstrip('/')}/{purpose}/{make_token(self.rt.secret, reference, purpose)}"  # build the full URL with a secure token

    def on_confirmed(self, booking: Booking, setup: Setup, now: datetime) -> list[int]:
        """Queue a confirmation email and schedule a reminder for a newly confirmed booking.

        Returns the list of message IDs that were created (empty if the guest has no email).
        """
        if not booking.guest_email:  # FR-031.2: no e-mail, no message
            return []  # skip — can't send an email without an address
        ids = [self.messages.add(booking.id, MsgType.CONFIRMATION, now, now)]  # queue a confirmation message for immediate sending
        self._schedule_reminder(booking, setup, now)  # also schedule a reminder for later (if there's enough lead time)
        return ids  # return the IDs so the caller can trigger sending

    def reschedule_reminder(self, booking: Booking, setup: Setup, now: datetime) -> None:
        """Cancel any existing queued reminder and create a new one based on the updated booking time.

        Called when a booking is changed so the reminder fires at the right time.
        """
        self.messages.delete_queued_reminders(booking.id)  # remove the old reminder (if any)
        if booking.guest_email:
            self._schedule_reminder(booking, setup, now)  # create a fresh reminder for the new booking time

    def _schedule_reminder(self, booking: Booking, setup: Setup, now: datetime) -> None:
        """Add a reminder message to the queue, timed to send 'reminder_hours' before the booking.

        If the booking is too soon (the reminder time has already passed), no reminder is created.
        """
        remind_at = booking.start_dt - timedelta(hours=setup.values["reminder_hours"])  # calculate when to send the reminder
        if remind_at >= now:  # FR-033: booked too late for a reminder, so none is created
            self.messages.add(booking.id, MsgType.REMINDER, remind_at, now)  # queue the reminder for the future send time

    def on_cancelled(self, booking: Booking, now: datetime) -> list[int]:
        """Queue a cancellation email and remove any pending reminder for this booking.

        Returns the list of message IDs created (empty if the guest has no email).
        """
        self.messages.delete_queued_reminders(booking.id)  # remove the reminder — no point sending it for a cancelled booking
        if not booking.guest_email:
            return []  # skip — can't send an email without an address
        return [self.messages.add(booking.id, MsgType.CANCELLATION, now, now)]  # queue a cancellation email for immediate sending

    # --- sending (call outside a transaction)
    def dispatch(self, ids: list[int]) -> None:
        """Hand new messages to the email service after the booking transaction has committed (NFR-005).

        If async email is enabled, sends in a background thread so the web response isn't delayed.
        """
        if not ids:
            return  # nothing to send
        if self.rt.async_email:
            threading.Thread(target=_dispatch_job, args=(self.rt, list(ids)), daemon=True).start()  # send in the background
        else:
            for mid in ids:
                self.send_one(mid)  # send each message immediately (used in tests and simple setups)

    def process_due(self) -> int:
        """Find all messages that are due to be sent now and attempt to send each one.

        Returns the number of messages that were successfully sent.
        Used by the background worker that runs on a schedule.
        """
        now = self.rt.clock.now(self.setup.load().tz)  # get the current time in the restaurant's timezone
        count = 0  # track how many succeeded
        for row in self.messages.due(now):  # get all queued messages whose scheduled time has arrived
            if self.send_one(row["id"]):
                count += 1  # count each successful send
        return count  # return the total number sent

    def send_one(self, mid: int) -> bool:
        """Attempt to send a single queued message.

        Skips the message if it isn't ready, the booking is gone, or the hourly limit is reached.
        On failure: state stays 'Queued' and the message will be retried in 5 minutes.
        After 4 total attempts (1 + 3 retries): state is set to 'Failed' permanently.
        Returns True if the message was sent successfully, False otherwise.
        """
        tz = self.setup.load().tz  # get the restaurant's timezone for timestamping
        now = self.rt.clock.now(tz)  # get the current time
        with transaction(self.conn):
            row = self.messages.get(mid)  # load the message record from the database
            if row is None or row["state"] != MsgState.QUEUED or row["scheduled_for"] > now.strftime("%Y-%m-%d %H:%M:%S"):
                return False  # message doesn't exist, isn't queued, or isn't due yet — skip it
            booking = self.bookings.get(row["booking_id"])  # load the booking this message belongs to
            if booking is None or not booking.guest_email:
                self.messages.delete(mid)  # booking is gone or has no email — delete the message
                return False
            if row["type"] == MsgType.REMINDER and booking.status != "Confirmed":
                self.messages.delete(mid)  # FR-033: no reminder for a booking that is not Confirmed
                return False
            limit = self.rt.hourly_limit  # check if we're allowed to send more emails this hour
            if limit and self.messages.sent_since(now - timedelta(hours=1)) >= limit:
                return False  # CON-002: wait for the limit to allow it, oldest first
            if not self.messages.claim(mid, now):
                return False  # another worker already claimed this message — skip it
            setup = self.setup.load()  # load settings needed to build the email body
            outbound = self._build(booking, row["type"], setup)  # build the email content
            attempts = row["attempts"] + 1  # count this as one more attempt
        state = self.rt.gateway.send(outbound)  # actually send the email (outside the transaction)
        done = self.rt.clock.now(tz)  # note the time the send finished
        with transaction(self.conn):
            if state == MsgState.SENT:
                self.messages.set_state(mid, MsgState.SENT, done)  # mark as sent — no more retries needed
            elif attempts >= MAX_ATTEMPTS:
                self.messages.set_state(mid, MsgState.FAILED, done)  # too many failures — give up permanently
            # if failed but under the retry limit: state stays 'Queued' so the worker will try again in 5 minutes
        return state == MsgState.SENT  # tell the caller whether this send worked

    # --- message text (plain text, English, 24-hour times; NFR-024)
    def _build(self, b: Booking, mtype: str, setup: Setup) -> OutboundMessage:
        """Build the email subject and body for a given booking and message type.

        Returns an OutboundMessage ready to hand to the email gateway.
        All emails are plain text, in English, using 24-hour times (NFR-024).
        """
        name = setup.info.get("restaurant_name", "the restaurant")  # get the restaurant name, fall back to a generic label
        when = f"{b.start_dt.strftime('%A %d %B %Y')} at {b.start_time}"  # format the booking date and time nicely
        details = (f"Booking reference: {b.reference}\nRestaurant: {name}\nWhen: {when}\n"
                   f"Party size: {b.party_size}\n")  # core booking details included in every email
        rules = (f"Grace period: we hold your table for {setup.values['grace_minutes']} minutes after the start time.\n"
                 f"Cancellation cutoff: you can cancel online until {setup.values['cutoff_minutes']} minutes "
                 f"before the start time; after that please phone {setup.info.get('contact_phone', '')}.\n")  # house rules included in every email
        if mtype == MsgType.CONFIRMATION:
            subject = f"Your booking at {name} is confirmed ({b.reference})"  # subject line for confirmation emails
            body = (f"Hello {b.guest_name},\n\nYour table is booked.\n\n{details}\n{rules}\n"
                    f"Cancel: {self.link(b.reference, LinkPurpose.CANCEL)}\n"
                    f"Change: {self.link(b.reference, LinkPurpose.CHANGE)}\n")  # confirmation body with cancel and change links
        elif mtype == MsgType.REMINDER:
            subject = f"Reminder: your table at {name} ({b.reference})"  # subject line for reminder emails
            body = (f"Hello {b.guest_name},\n\nThis is a reminder of your booking.\n\n{details}\n{rules}\n"
                    f"Confirm you are coming: {self.link(b.reference, LinkPurpose.ATTEND)}\n"
                    f"Cancel: {self.link(b.reference, LinkPurpose.CANCEL)}\n")  # reminder body with attendance confirm and cancel links
        else:
            subject = f"Your booking at {name} is cancelled ({b.reference})"  # subject line for cancellation emails
            body = f"Hello {b.guest_name},\n\nYour booking has been cancelled.\n\n{details}"  # cancellation body — no action links needed
        return OutboundMessage(to=b.guest_email, subject=subject, body=body, sender=self.rt.sender)  # wrap it all up ready to send


def _dispatch_job(rt, ids: list[int]) -> None:
    """Background thread target: open a fresh database connection and send each queued message.

    Runs in its own thread so the web response isn't held up waiting for the email server.
    If anything goes wrong, the error is logged and the messages stay queued for the next retry.
    """
    conn = connect(rt.db_path)  # open a new database connection for this background thread
    try:
        service = NotificationService(conn, rt)  # create a fresh service instance using this thread's connection
        for mid in ids:
            service.send_one(mid)  # attempt to send each message
    except Exception:  # background job: the message stays queued and the worker retries it
        log.exception("background send failed")  # log the full error so it can be investigated
    finally:
        conn.close()  # always close the connection when done, even if something went wrong