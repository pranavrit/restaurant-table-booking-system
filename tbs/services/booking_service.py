"""
Core booking service (Process 3.0).
Coordinates input validation, automatic table selection, atomic conflict checking,
booking record creation, and customer notification dispatching.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Data container helpers
from dataclasses import dataclass, field
# Date and time calculation tools
from datetime import datetime, timedelta

# Database transaction context manager (acquires write lock upfront)
from ..db import transaction
# Domain constants: audit actions, channels, date formats, statuses, and validators
from ..domain import (
    Audit,
    Channel,
    D_FMT,
    Setup,
    Status,
    T_FMT,
    fmt_dt,
    minutes,
    normalise_phone,
    to_dt,
    valid_email,
    valid_phone,
    LinkPurpose,
)
# Repositories and conflict models
from ..repositories import (
    AllocationRepository,
    AuditLog,
    Booking,
    BookingRepository,
    Conflict,
    ConflictError,
    SetupRepository,
    make_token,
)
# Availability service to suggest alternative times after a conflict
from .availability import AvailabilityService
# Standard response objects and actor identity
from .common import Actor, Decision
# Notification service to send confirmation emails
from .notification import NotificationService
# Table selector strategy
from .selection import TableSelector, set_fits

# Booking mode constants
ONLINE, STAFF, EXCEPTION = "online", "staff", "exception"
# Time window to detect rapid double-clicks as duplicate submissions (SRS AC-FR-001.2)
DUPLICATE_WINDOW_SECONDS = 5


@dataclass
class BookingRequest:
    """Carries submitted reservation form data from the web controller into the service."""
    date: str = ""                             # Target booking date string (YYYY-MM-DD)
    start: str = ""                            # Target start time string (HH:MM)
    party: str | int = ""                      # Number of guests requested
    name: str = ""                             # Lead guest name
    email: str = ""                            # Guest email address
    phone: str = ""                            # Guest phone number
    step_free: bool = False                    # True if wheelchair/step-free seating is requested
    dietary: str = ""                          # Dietary requirements note
    privacy_ack: bool = False                  # True if guest acknowledged privacy notice
    channel: str = Channel.WEBSITE             # Booking channel (website, phone, walk-in, etc.)
    table_ids: list[int] = field(default_factory=list)  # Specific tables manually selected by staff
    reason: str = ""                           # Manager justification reason for exception bookings


class Refusal(Exception):
    """Internal exception raised when a booking cannot be accommodated (capacity or conflict)."""
    def __init__(self, kind: str, message: str, conflict: Conflict | None = None):
        super().__init__(message)
        self.kind, self.message, self.conflict = kind, message, conflict


def describe_conflict(c: Conflict) -> str:
    """Formats a user-friendly conflict description string showing table label and overlapping time."""
    return f"table {c.label} is taken from {c.start.strftime(T_FMT)} to {c.end.strftime(T_FMT)} on " \
           f"{c.start.strftime(D_FMT)}"


class BookingService:
    """Main reservation orchestrator enforcing business rules BR-01, BR-02, and BR-03."""

    def __init__(self, conn: sqlite3.Connection, rt):
        """Initializes database connection, repositories, and sub-services."""
        self.conn = conn                                      # SQLite database connection
        self.rt = rt                                          # App runtime context
        self.setup_repo = SetupRepository(conn)               # Repository for loading restaurant rules
        self.bookings = BookingRepository(conn)               # Repository for booking records
        self.allocs = AllocationRepository(conn)              # Repository for table allocations
        self.audit = AuditLog(conn)                           # Repository for writing audit log
        self.availability = AvailabilityService(conn)         # Service for suggesting alternative times
        self.notifier = NotificationService(conn, rt)         # Service for dispatching emails

    def _when_errors(self, errors, setup: Setup, now: datetime, day: str, start: str, mode: str) -> datetime | None:
        """Helper that validates date and time rules (closed dates, past times, slot intervals)."""
        try:
            # Parse requested date and time
            dt = to_dt(day, start)
        except ValueError:
            if not _valid_date(day):
                errors["date"] = "Enter a valid date."
            if not _valid_time(start):
                errors["start"] = "Enter a valid start time such as 19:00."
            return None
        # Check if restaurant is closed on that date
        if day in setup.closures:
            errors["date"] = "The restaurant is closed on that date."
            return dt
        # Online bookings have lead time and advance horizon rules
        if mode == ONLINE:
            if dt < now + minutes(setup.values["lead_minutes"]):
                errors["start"] = "That time is too soon to book online."
            if dt.date() > (now + timedelta(days=setup.values["horizon_days"])).date():
                errors["date"] = f"Bookings open {setup.values['horizon_days']} days ahead at most."
        elif dt < now:
            # Staff bookings cannot be placed in the past
            errors["start"] = "The start time is in the past."
        # Verify that start time sits on the slot grid (e.g. every 15 or 30 minutes)
        slot = setup.values["slot_minutes"]
        if "start" not in errors:
            if (dt.hour * 60 + dt.minute) % slot:
                errors["start"] = f"Start times are every {slot} minutes."
            elif setup.period_for(dt.date(), dt.strftime(T_FMT)) is None:
                errors["start"] = "That time is outside the opening hours."
        return dt

    def validate(self, req: BookingRequest, setup: Setup, now: datetime, mode: str) -> dict[str, str]:
        """Validates all fields of a booking request and returns a dictionary of error messages."""
        errors: dict[str, str] = {}
        # Guest name validation (1 to 100 characters)
        name = req.name.strip()
        if not 1 <= len(name) <= 100:
            errors["name"] = "Enter the guest name (1 to 100 characters)."
        email, phone = req.email.strip(), req.phone.strip()
        # Online bookings require valid email and privacy acknowledgement
        if mode == ONLINE:
            if not valid_email(email):
                errors["email"] = "Enter a valid e-mail address."
            if not req.privacy_ack:
                errors["privacy"] = "Please confirm that you have read the privacy notice."
        else:
            # Staff bookings need at least one contact method (email or phone)
            if not email and not phone:
                errors["email"] = "Enter an e-mail address or a phone number."
            elif email and not valid_email(email):
                errors["email"] = "Enter a valid e-mail address."
            if phone and not valid_phone(phone):
                errors["phone"] = "Phone numbers have 7 to 15 digits, with an optional leading +."
            if req.channel not in Channel.STAFF:
                errors["channel"] = "Choose how the booking was made."
        # If online guest gave an optional phone number, validate its format
        if mode == ONLINE and phone and not valid_phone(phone):
            errors["phone"] = "Phone numbers have 7 to 15 digits, with an optional leading +."
        # Dietary note limit
        if len(req.dietary) > 300:
            errors["dietary"] = "Keep the note to 300 characters."
        # Party size validation (1 to 50 guests)
        try:
            party = int(str(req.party).strip())
            if not 1 <= party <= 50:
                raise ValueError
            # Parties above online maximum require manager exception booking
            if mode == STAFF and party > setup.values["online_max_party"]:
                errors["party"] = (f"Parties above {setup.values['online_max_party']} need a manager "
                                   "exception booking.")
        except ValueError:
            errors["party"] = "Party size must be a whole number from 1 to 50."
        # Manager exceptions require a justification reason of at least 5 characters (SRS FR-020)
        if mode == EXCEPTION and len(req.reason.strip()) < 5:
            errors["reason"] = "Give a reason of at least 5 characters."
        # Check date and time constraints
        self._when_errors(errors, setup, now, req.date, req.start, mode)
        return errors

    def _choose(self, setup: Setup, party: int, start: datetime, end: datetime, chosen_ids: list[int],
                exception: bool, exclude: int | None = None) -> list[int]:
        """Selects the best table(s) or verifies staff-selected tables for availability and capacity."""
        buffer = setup.values["buffer_minutes"]
        # Case A: Staff manually picked specific tables
        if chosen_ids:
            chosen = [setup.table(i) for i in chosen_ids]
            # Ensure tables exist and can physically seat the party size
            if any(t is None for t in chosen) or not set_fits(chosen, party, exception):
                raise Refusal("capacity", f"The chosen tables cannot seat a party of {party}.")
            # Check if any of these tables have overlapping reservations (BR-01)
            found = self.allocs.conflicts(chosen_ids, start, end, buffer, exclude)
            if found:
                raise Refusal("conflict", "Refused: " + describe_conflict(found[0]) + ".", found[0])
            return list(chosen_ids)
        # Case B: Automatic table assignment
        physical = TableSelector.select(party, setup.tables, exception)
        if physical is None:
            raise Refusal("capacity", f"No table or allowed combination can seat a party of {party}.")
        # Find which tables are already occupied during this time window
        busy = self.allocs.busy_table_ids(start, end, buffer, exclude)
        # Handle large exception bookings
        if exception and TableSelector.select(party, setup.tables) is None:
            sets = TableSelector.exception_sets(party, setup.tables)
            for option in sets:
                if not any(t.id in busy for t in option):
                    return [t.id for t in option]
            blocker = next(busy[t.id] for t in sets[0] if t.id in busy)
            raise Refusal("conflict", "Refused: " + describe_conflict(blocker) + ".", blocker)
        # Filter down to only free tables
        free = [t for t in setup.tables if t.id not in busy]
        # Choose the optimal free table or combination (SRS FR-017)
        pick = TableSelector.select(party, free, exception)
        if pick is None:
            found = self.allocs.conflicts([t.id for t in physical], start, end, buffer, exclude)
            first = found[0] if found else next(iter(busy.values()))
            raise Refusal("conflict", "Refused: " + describe_conflict(first) + ".", first)
        return [t.id for t in pick]

    def _refusal_decision(self, refusal: Refusal, setup: Setup, now: datetime, req_day: str, start: str,
                          party: int, mode: str, exclude: int | None = None) -> Decision:
        """Constructs a refusal decision, looking up up to 3 nearby alternative times if it was a conflict."""
        alternatives: list[str] = []
        if refusal.kind == "conflict":
            alternatives = self.availability.alternatives_near(
                setup, req_day, start, party, now, online=(mode == ONLINE), exclude_booking_id=exclude)
        return Decision("refused", reason=refusal.kind, message=refusal.message, conflict=refusal.conflict,
                        alternatives=alternatives)

    def _log_refusal(self, refusal: Refusal, actor: Actor, now: datetime) -> None:
        """Logs capacity conflict refusals into the audit log for manager reporting (SRS FR-050)."""
        if refusal.kind != "conflict" or refusal.conflict is None:
            return
        c = refusal.conflict
        with transaction(self.conn):
            self.audit.record(now, actor.name, Audit.REFUSED, None,
                              f"overlap on table {c.label} {c.start.strftime('%Y-%m-%d %H:%M')}"
                              f"-{c.end.strftime('%H:%M')}")

    def create(self, req: BookingRequest, actor: Actor, mode: str) -> Decision:
        """
        Creates a new reservation within an atomic transaction (SRS FR-018).
        Validates input, selects tables, reserves them, writes booking record, and dispatches confirmation.
        """
        refusal: Refusal | None = None
        decision: Decision | None = None
        setup = self.setup_repo.load()
        now = self.rt.clock.now(setup.tz)
        new_ids: list[int] = []
        try:
            # Begin atomic transaction (acquires write lock)
            with transaction(self.conn):
                setup = self.setup_repo.load()
                now = self.rt.clock.now(setup.tz)
                # Check if online booking is enabled and setup is complete
                if mode == ONLINE and not setup.complete:
                    return Decision("refused", reason="unavailable",
                                    message="Online booking is not available yet. Please try again later.")
                # Online large party limit check
                if mode == ONLINE:
                    try:
                        if int(str(req.party)) > setup.values["online_max_party"]:
                            return Decision("refused", reason="large_party", message=(
                                f"For parties of more than {setup.values['online_max_party']}, please phone "
                                f"the restaurant on {setup.info.get('contact_phone', '')}."))
                    except ValueError:
                        pass
                # Validate submitted form fields
                errors = self.validate(req, setup, now, mode)
                if errors:
                    return Decision("rejected", errors=errors)
                party = int(str(req.party).strip())
                email = req.email.strip().lower()
                phone = normalise_phone(req.phone)
                # Check for rapid double-click duplicate submissions
                duplicate = self._find_duplicate(req, party, email, phone, now)
                if duplicate:
                    return Decision("confirmed", booking=duplicate, duplicate=True,
                                    tables=self.allocs.tables_label_for_booking(duplicate.id))
                # Compute interval start and end times
                start = to_dt(req.date, req.start)
                end = start + minutes(setup.duration_for(party))
                # Select tables and check conflicts
                try:
                    table_ids = self._choose(setup, party, start, end, req.table_ids, mode == EXCEPTION)
                except Refusal as r:
                    refusal = r
                    raise
                # Insert the confirmed booking record
                booking = self.bookings.insert(
                    reference=self.bookings.new_reference(), booking_date=req.date, start_time=start.strftime(T_FMT),
                    party_size=party, channel=Channel.WEBSITE if mode == ONLINE else req.channel,
                    name=req.name.strip(), email=email, phone=phone, step_free=req.step_free,
                    dietary_note=req.dietary.strip(), now=now)
                # Reserve the table allocation (protected by DB trigger)
                self.allocs.reserve(table_ids, start, end, setup.values["buffer_minutes"], booking_id=booking.id)
                labels = " + ".join(setup.table(i).label for i in table_ids)
                # Record booking creation in audit log
                self.audit.record(now, actor.name, Audit.CREATED, booking.reference,
                                  f"channel {booking.channel}; tables {labels}")
                if mode == EXCEPTION:
                    self.audit.record(now, actor.name, Audit.EXCEPTION, booking.reference, req.reason.strip())
                # Generate and store cryptographic tokens for email action links
                if booking.guest_email:
                    for purpose in (LinkPurpose.CANCEL, LinkPurpose.CHANGE, LinkPurpose.ATTEND):
                        self.bookings.save_link(booking.id, purpose, make_token(self.rt.secret, booking.reference, purpose))
                # Queue confirmation and reminder emails
                new_ids = self.notifier.on_confirmed(booking, setup, now)
                decision = Decision("confirmed", booking=booking, tables=labels)
        except Refusal:
            pass
        except ConflictError as exc:
            # Another user booked the table at the exact same instant
            refusal = Refusal("conflict", "Refused: " + describe_conflict(exc.conflict) + ".", exc.conflict)
        # Handle refusal path outside transaction
        if refusal is not None:
            self._log_refusal(refusal, actor, now)
            try:
                party = int(str(req.party).strip())
            except ValueError:
                party = 1
            return self._refusal_decision(refusal, self.setup_repo.load(), now, req.date, req.start, party, mode)
        # Dispatch queued emails once transaction has committed
        if decision is not None and decision.ok:
            self.notifier.dispatch(new_ids)
        return decision  # type: ignore[return-value]

    def _find_duplicate(self, req: BookingRequest, party: int, email: str, phone: str, now: datetime) -> Booking | None:
        """Finds if an identical booking was submitted within the last 5 seconds to prevent double bookings."""
        since = fmt_dt(now - timedelta(seconds=DUPLICATE_WINDOW_SECONDS))
        row = self.conn.execute(
            """SELECT * FROM bookings WHERE created_at >= ? AND booking_date=? AND start_time=? AND party_size=?
               AND guest_name=? AND COALESCE(guest_email,'')=? AND COALESCE(guest_phone,'')=? AND status='Confirmed'""",
            (since, req.date, req.start, party, req.name.strip(), email, phone)).fetchone()
        return Booking.from_row(row) if row else None

    def change(self, booking_id: int, req: BookingRequest, actor: Actor, mode: str) -> Decision:
        """Modifies date, time, or party size of an existing booking, releasing old slots in the same step."""
        refusal: Refusal | None = None
        decision: Decision | None = None
        setup = self.setup_repo.load()
        now = self.rt.clock.now(setup.tz)
        try:
            with transaction(self.conn):
                setup = self.setup_repo.load()
                now = self.rt.clock.now(setup.tz)
                # Verify booking exists and is still Confirmed
                b = self.bookings.get(booking_id)
                if b is None or b.status != Status.CONFIRMED:
                    return Decision("refused", reason="state", message="Only a Confirmed booking can be changed.")
                # Prepare change request with existing guest details
                full = BookingRequest(
                    date=req.date, start=req.start, party=req.party, name=b.guest_name or "x",
                    email=b.guest_email or "", phone=b.guest_phone or "", privacy_ack=True,
                    channel=b.channel if b.channel != Channel.WEBSITE else Channel.PHONE,
                    table_ids=req.table_ids, reason=req.reason)
                # Validate changes
                errors = self.validate(full, setup, now, mode)
                errors.pop("name", None)
                if mode == ONLINE:
                    errors.pop("email", None)
                    try:
                        if int(str(req.party)) > setup.values["online_max_party"]:
                            errors["party"] = f"Online changes allow up to {setup.values['online_max_party']} guests."
                    except ValueError:
                        pass
                if errors:
                    return Decision("rejected", errors=errors, booking=b)
                party = int(str(req.party).strip())
                start = to_dt(req.date, req.start)
                end = start + minutes(setup.duration_for(party))
                # Find tables for the new time window (excluding current booking's own allocation)
                try:
                    table_ids = self._choose(setup, party, start, end, req.table_ids, mode == EXCEPTION,
                                             exclude=b.id)
                except Refusal as r:
                    refusal = r
                    raise
                old = f"{b.booking_date} {b.start_time} x{b.party_size}"
                # Release previous table allocation
                self.allocs.release_for_booking(b.id)
                # Reserve new table allocation
                self.allocs.reserve(table_ids, start, end, setup.values["buffer_minutes"], booking_id=b.id)
                # Update booking record details
                self.bookings.update_details(b, booking_date=req.date, start_time=start.strftime(T_FMT),
                                             party_size=party, now=now)
                updated = self.bookings.get(b.id)
                labels = " + ".join(setup.table(i).label for i in table_ids)
                # Record change in audit log
                self.audit.record(now, actor.name, Audit.CHANGED, b.reference,
                                  f"{old} -> {updated.booking_date} {updated.start_time} x{party}; tables {labels}")
                if mode == EXCEPTION:
                    self.audit.record(now, actor.name, Audit.EXCEPTION, b.reference, req.reason.strip())
                # Reschedule the reminder email for the new time
                self.notifier.reschedule_reminder(updated, setup, now)
                decision = Decision("confirmed", booking=updated, tables=labels)
        except Refusal:
            pass
        except ConflictError as exc:
            refusal = Refusal("conflict", "Refused: " + describe_conflict(exc.conflict) + ".", exc.conflict)
        if refusal is not None:
            self._log_refusal(refusal, actor, now)
            try:
                party = int(str(req.party).strip())
            except ValueError:
                party = 1
            return self._refusal_decision(refusal, self.setup_repo.load(), now, req.date, req.start, party,
                                          mode, exclude=booking_id)
        return decision  # type: ignore[return-value]

    def walk_in(self, party_raw, table_ids: list[int], actor: Actor) -> Decision:
        """Seats an unexpected walk-in party immediately, creating a visit and locking tables (SRS FR-004)."""
        refusal: Refusal | None = None
        setup = self.setup_repo.load()
        now = self.rt.clock.now(setup.tz)
        try:
            party = int(str(party_raw).strip())
            if not 1 <= party <= 50:
                raise ValueError
        except ValueError:
            return Decision("rejected", errors={"party": "Party size must be a whole number from 1 to 50."})
        decision: Decision | None = None
        try:
            with transaction(self.conn):
                setup = self.setup_repo.load()
                now = self.rt.clock.now(setup.tz)
                end = now + minutes(setup.duration_for(party))
                # Choose or verify free tables from right now until end of expected dining time
                try:
                    ids = self._choose(setup, party, now, end, table_ids, False)
                except Refusal as r:
                    refusal = r
                    raise
                # Create physical visit record
                visit_id = self.bookings.create_visit(None, now, party, ids)
                # Reserve table allocations linked to the visit
                self.allocs.reserve(ids, now, end, setup.values["buffer_minutes"], visit_id=visit_id)
                labels = " + ".join(setup.table(i).label for i in ids)
                # Record walk-in in audit log
                self.audit.record(now, actor.name, Audit.CREATED, None, f"walk-in of {party}; tables {labels}")
                decision = Decision("confirmed", tables=labels)
        except Refusal:
            pass
        except ConflictError as exc:
            refusal = Refusal("conflict", "Refused: " + describe_conflict(exc.conflict) + ".", exc.conflict)
        if refusal is not None:
            self._log_refusal(refusal, actor, now)
            return Decision("refused", reason=refusal.kind, message=refusal.message, conflict=refusal.conflict)
        return decision  # type: ignore[return-value]


def _valid_date(text: str) -> bool:
    """Helper that verifies if a string is a valid calendar date in YYYY-MM-DD format."""
    try:
        datetime.strptime(text, D_FMT)
        return True
    except ValueError:
        return False


def _valid_time(text: str) -> bool:
    """Helper that verifies if a string is a valid 24-hour time in HH:MM format."""
    try:
        datetime.strptime(text, T_FMT)
        return True
    except ValueError:
        return False