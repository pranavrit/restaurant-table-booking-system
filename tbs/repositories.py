"""
Data Access Layer (tbs/repositories.py).

This file contains the repository classes that run SQL queries against SQLite:
- SetupRepository: Restaurant settings, operating hours, dining tables, closures (D3)
- BookingRepository: Booking records, guest contact info, visit tracking (D1)
- AllocationRepository: Reserving tables and checking table conflict overlaps (D2)
- MessageRepository: Outgoing email queue and reminder scheduling (D4)
- AuditLog: System audit history for staff actions and manager overrides (D6)
- AccountRepository: Staff and manager login accounts and lockout tracking (D7)
"""
# Allow using type annotations before classes are defined
from __future__ import annotations

# Import cryptographic hashing library (SHA-256)
import hashlib
# Import HMAC library for secure link token creation
import hmac
# Import secrets module for cryptographically random references
import secrets
# Import SQLite database library
import sqlite3
# Import dataclass decorator to easily structure data models
from dataclasses import dataclass
# Import datetime and timedelta to manipulate timestamps
from datetime import datetime, timedelta

# Import domain models and helper formatting functions
from .domain import (
    DEFAULTS,
    DT_FMT,
    D_FMT,
    ServicePeriod,
    Setup,
    Status,
    Table,
    fmt_dt,
    parse_dt,
    to_dt,
)

# Character alphabet used to generate readable booking reference codes (e.g. TB-X7K9P2)
REF_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@dataclass
class Booking:
    """Represents a single customer booking stored in the database."""
    # Database unique row ID
    id: int
    # Customer booking code (e.g. TB-AB12CD)
    reference: str
    # Date of booking in YYYY-MM-DD
    booking_date: str
    # Start time in HH:MM
    start_time: str
    # Number of guests attending
    party_size: int
    # Current status: Confirmed, Arrived, Seated, Cancelled, or No-Show
    status: str
    # Whether cancellation was made after the allowed cutoff
    late_cancel: bool
    # Channel through which booking was made: Online, Phone, or Walk-in
    channel: str
    # Timestamp when guest clicked attendance confirmation link
    attendance_confirmed_at: str | None
    # Timestamp when host marked guest as arrived at door
    arrived_at: str | None
    # Whether party requires wheelchair / step-free table access
    step_free: bool
    # Guest dietary requirements or allergy notes
    dietary_note: str | None
    # Customer contact name
    guest_name: str | None
    # Customer contact email
    guest_email: str | None
    # Customer contact phone number
    guest_phone: str | None
    # Whether personal information has been removed for GDPR
    personal_removed: bool
    # Creation timestamp
    created_at: str
    # Last update timestamp
    updated_at: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Booking":
        """Convert a SQLite row into a strongly-typed Booking object."""
        return cls(
            id=r["id"], 
            reference=r["reference"], 
            booking_date=r["booking_date"], 
            start_time=r["start_time"],
            party_size=r["party_size"], 
            status=r["status"], 
            late_cancel=bool(r["late_cancel"]),
            channel=r["channel"], 
            attendance_confirmed_at=r["attendance_confirmed_at"],
            arrived_at=r["arrived_at"], 
            step_free=bool(r["step_free"]), 
            dietary_note=r["dietary_note"],
            guest_name=r["guest_name"], 
            guest_email=r["guest_email"], 
            guest_phone=r["guest_phone"],
            personal_removed=bool(r["personal_removed"]), 
            created_at=r["created_at"], 
            updated_at=r["updated_at"],
        )

    @property
    def start_dt(self) -> datetime:
        """Combine booking_date and start_time into a full Python datetime object."""
        return to_dt(self.booking_date, self.start_time)

    @property
    def is_active(self) -> bool:
        """Return True if booking is actively holding a table (Confirmed, Arrived, or Seated)."""
        return self.status in Status.ACTIVE


@dataclass
class Allocation:
    """Represents a specific dining table reserved for a period of time."""
    # Database unique row ID
    id: int
    # Booking ID this allocation belongs to (None for walk-ins)
    booking_id: int | None
    # Visit ID this allocation belongs to
    visit_id: int | None
    # Database ID of the dining table
    table_id: int
    # Human-readable table label (e.g. Table 1, Table 2)
    label: str
    # Start datetime of table reservation
    start_dt: datetime
    # End datetime of table reservation
    end_dt: datetime
    # State: 'active' or 'released'
    state: str


# ==================================================================
# D3: RESTAURANT SETUP REPOSITORY
# ==================================================================

class SetupRepository:
    """Handles database queries for restaurant settings, operating hours, and floor layout."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def load(self) -> Setup:
        """Load all restaurant configuration data into a Setup object."""
        c = self.conn
        # Read key-value pairs from settings table
        stored = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")}
        # Convert numeric settings to integers using defaults if missing
        values = {k: int(stored.get(k, d)) for k, d in DEFAULTS.items()}
        # Read restaurant identity info
        info = {
            "restaurant_name": stored.get("restaurant_name", "Our Restaurant"),
            "contact_phone": stored.get("contact_phone", ""),
            "time_zone": stored.get("time_zone", ""),
        }
        # Load all dining tables from dining_tables table
        tables = {
            r["id"]: Table(r["id"], r["label"], r["min_seats"], r["max_seats"])
            for r in c.execute("SELECT * FROM dining_tables")
        }
        # Load combinable table pairings
        for r in c.execute("SELECT table_id, other_id FROM table_combinations"):
            if r["table_id"] in tables:
                tables[r["table_id"]].combinable.add(r["other_id"])
        # Load operating meal service periods (e.g. Lunch, Dinner)
        periods = [
            ServicePeriod(
                r["id"], 
                r["name"], 
                {int(d) for d in r["days"].split(",") if d != ""},
                r["start_time"], 
                r["end_time"], 
                r["last_start"],
            )
            for r in c.execute("SELECT * FROM service_periods ORDER BY start_time, id")
        ]
        # Load ad-hoc closure dates
        closures = {r["day"] for r in c.execute("SELECT day FROM closure_dates")}
        # Return complete setup container
        return Setup(info, values, list(tables.values()), periods, closures)

    # ---------------- Settings Queries ----------------
    def save_settings(self, items: dict[str, str | int]) -> None:
        """Insert or update configuration key-value settings."""
        for k, v in items.items():
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, str(v)),
            )

    def get_meta(self, key: str) -> str | None:
        """Fetch a single configuration setting by its key."""
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    # ---------------- Dining Table Queries ----------------
    def insert_table(self, label: str, min_seats: int, max_seats: int) -> int:
        """Insert a new dining table into the database and return its new ID."""
        cur = self.conn.execute(
            "INSERT INTO dining_tables(label, min_seats, max_seats) VALUES(?,?,?)", 
            (label, min_seats, max_seats)
        )
        return cur.lastrowid

    def update_table(self, table_id: int, label: str, min_seats: int, max_seats: int) -> None:
        """Update the label and capacity of an existing table."""
        self.conn.execute(
            "UPDATE dining_tables SET label=?, min_seats=?, max_seats=? WHERE id=?",
            (label, min_seats, max_seats, table_id),
        )

    def set_combinable(self, table_id: int, others: set[int]) -> None:
        """Save combinable table relationships symmetrically (if A combines with B, B combines with A)."""
        # Clear existing combinations for this table
        self.conn.execute("DELETE FROM table_combinations WHERE table_id=? OR other_id=?", (table_id, table_id))
        # Re-insert both directions for all paired tables
        for o in others:
            if o != table_id:
                self.conn.execute("INSERT OR IGNORE INTO table_combinations VALUES(?,?)", (table_id, o))
                self.conn.execute("INSERT OR IGNORE INTO table_combinations VALUES(?,?)", (o, table_id))

    def delete_table(self, table_id: int) -> None:
        """Delete a dining table from the database."""
        self.conn.execute("DELETE FROM dining_tables WHERE id=?", (table_id,))

    # ---------------- Service Period Queries ----------------
    def insert_period(self, name, days, start, end, last_start) -> int:
        """Add a new operating service period (e.g. Dinner) and return its ID."""
        cur = self.conn.execute(
            "INSERT INTO service_periods(name, days, start_time, end_time, last_start) VALUES(?,?,?,?,?)",
            (name, ",".join(str(d) for d in sorted(days)), start, end, last_start),
        )
        return cur.lastrowid

    def update_period(self, pid, name, days, start, end, last_start) -> None:
        """Update an existing service period schedule."""
        self.conn.execute(
            "UPDATE service_periods SET name=?, days=?, start_time=?, end_time=?, last_start=? WHERE id=?",
            (name, ",".join(str(d) for d in sorted(days)), start, end, last_start, pid),
        )

    def delete_period(self, pid: int) -> None:
        """Delete a service period by its ID."""
        self.conn.execute("DELETE FROM service_periods WHERE id=?", (pid,))

    # ---------------- Closure Date Queries ----------------
    def add_closure(self, day: str) -> None:
        """Add a date when the restaurant is closed."""
        self.conn.execute("INSERT OR IGNORE INTO closure_dates(day) VALUES(?)", (day,))

    def remove_closure(self, day: str) -> None:
        """Remove a date from the closures list."""
        self.conn.execute("DELETE FROM closure_dates WHERE day=?", (day,))


# ==================================================================
# D1: BOOKINGS REPOSITORY
# ==================================================================

class BookingRepository:
    """Handles database queries for booking reservations, visits, and customer links."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def new_reference(self) -> str:
        """Generate a unique random booking reference code (e.g. TB-H7K9P2)."""
        # Try up to 20 times to find an unused reference
        for _ in range(20):
            ref = "TB-" + "".join(secrets.choice(REF_ALPHABET) for _ in range(6))
            if not self.conn.execute("SELECT 1 FROM bookings WHERE reference=?", (ref,)).fetchone():
                return ref
        raise RuntimeError("could not create a unique booking reference")

    def insert(self, *, reference, booking_date, start_time, party_size, channel, name, email, phone,
               step_free, dietary_note, now: datetime) -> Booking:
        """Insert a new booking record into the database."""
        ts = fmt_dt(now)
        cur = self.conn.execute(
            """INSERT INTO bookings(reference, booking_date, start_time, party_size, status, channel,
                   step_free, dietary_note, guest_name, guest_email, guest_phone, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (reference, booking_date, start_time, party_size, Status.CONFIRMED, channel,
             int(step_free), dietary_note or None, name, email or None, phone or None, ts, ts),
        )
        return self.get(cur.lastrowid)

    def get(self, booking_id: int) -> Booking | None:
        """Look up a booking by its database row ID."""
        r = self.conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        return Booking.from_row(r) if r else None

    def by_reference(self, ref: str) -> Booking | None:
        """Look up a booking by its customer reference code."""
        r = self.conn.execute("SELECT * FROM bookings WHERE reference=?", (ref.strip().upper(),)).fetchone()
        return Booking.from_row(r) if r else None

    def for_date(self, day: str) -> list[Booking]:
        """Fetch all bookings scheduled on a specific date."""
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE booking_date=? ORDER BY start_time, id", (day,)
        ).fetchall()
        return [Booking.from_row(r) for r in rows]

    def in_range(self, first: str, last: str) -> list[Booking]:
        """Fetch all bookings scheduled within a date range (for reports)."""
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE booking_date BETWEEN ? AND ? ORDER BY booking_date, start_time",
            (first, last),
        ).fetchall()
        return [Booking.from_row(r) for r in rows]

    def active_from(self, day: str) -> list[Booking]:
        """Fetch active bookings (Confirmed, Arrived, Seated) from a date onwards."""
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE booking_date>=? AND status IN ('Confirmed','Arrived','Seated')",
            (day,),
        ).fetchall()
        return [Booking.from_row(r) for r in rows]

    def update_details(self, b: Booking, *, booking_date, start_time, party_size, now: datetime) -> None:
        """Update booking date, start time, and party size."""
        self.conn.execute(
            "UPDATE bookings SET booking_date=?, start_time=?, party_size=?, updated_at=? WHERE id=?",
            (booking_date, start_time, party_size, fmt_dt(now), b.id),
        )

    def set_status(self, booking_id: int, status: str, now: datetime, *, late: bool | None = None,
                   arrived_at: datetime | None = None) -> None:
        """Update a booking's status (e.g. Arrived, Seated, Cancelled, No-Show)."""
        sets, args = ["status=?", "updated_at=?"], [status, fmt_dt(now)]
        if late is not None:
            sets.append("late_cancel=?")
            args.append(int(late))
        if arrived_at is not None:
            sets.append("arrived_at=?")
            args.append(fmt_dt(arrived_at))
        args.append(booking_id)
        self.conn.execute(f"UPDATE bookings SET {', '.join(sets)} WHERE id=?", args)

    def mark_attendance(self, booking_id: int, now: datetime) -> None:
        """Record timestamp when customer confirmed attendance via email link."""
        self.conn.execute(
            "UPDATE bookings SET attendance_confirmed_at=?, updated_at=? WHERE id=?",
            (fmt_dt(now), fmt_dt(now), booking_id),
        )

    def by_email(self, email: str) -> list[Booking]:
        """Find active customer bookings associated with an email address."""
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE guest_email=? AND personal_removed=0", (email.strip().lower(),)
        ).fetchall()
        return [Booking.from_row(r) for r in rows]

    def expired_personal(self, cutoff_day: str) -> list[Booking]:
        """Find bookings older than the retention cutoff that still contain personal customer data."""
        rows = self.conn.execute(
            "SELECT * FROM bookings WHERE personal_removed=0 AND booking_date < ?", (cutoff_day,)
        ).fetchall()
        return [Booking.from_row(r) for r in rows]

    def remove_personal(self, booking_id: int) -> None:
        """Permanently erase customer personal data for GDPR compliance while keeping non-personal stats."""
        # Set name, email, phone, and notes to NULL
        self.conn.execute(
            """UPDATE bookings SET guest_name=NULL, guest_email=NULL, guest_phone=NULL, dietary_note=NULL,
                   step_free=0, personal_removed=1 WHERE id=?""",
            (booking_id,),
        )
        # Delete associated email link security hashes
        self.conn.execute("DELETE FROM guest_links WHERE booking_id=?", (booking_id,))

    # ---------------- Guest Link Hashes ----------------
    def save_link(self, booking_id: int, purpose: str, token: str) -> None:
        """Save a SHA-256 hash of a guest link token (cancel, change, or attend)."""
        h = hashlib.sha256(token.encode()).hexdigest()
        self.conn.execute(
            "INSERT OR IGNORE INTO guest_links(booking_id, purpose, token_hash) VALUES(?,?,?)",
            (booking_id, purpose, h),
        )

    def find_by_token(self, token: str) -> tuple[Booking, str] | None:
        """Look up a booking and purpose using a submitted link token."""
        h = hashlib.sha256(token.encode()).hexdigest()
        row = self.conn.execute(
            """SELECT b.*, l.purpose AS link_purpose FROM guest_links l
               JOIN bookings b ON b.id = l.booking_id WHERE l.token_hash=?""",
            (h,),
        ).fetchone()
        if not row:
            return None
        return Booking.from_row(row), row["link_purpose"]

    # ---------------- Visit & Walk-in Records ----------------
    def create_visit(self, booking_id: int | None, arrival: datetime, party: int, table_ids: list[int]) -> int:
        """Record an arrival visit and link it to occupied dining tables."""
        cur = self.conn.execute(
            "INSERT INTO visits(booking_id, arrival, party_size) VALUES(?,?,?)", 
            (booking_id, fmt_dt(arrival), party)
        )
        for t in table_ids:
            self.conn.execute("INSERT INTO visit_tables VALUES(?,?)", (cur.lastrowid, t))
        return cur.lastrowid

    def visit_exists(self, booking_id: int) -> bool:
        """Check if an arrival visit has already been recorded for this booking."""
        return bool(self.conn.execute("SELECT 1 FROM visits WHERE booking_id=?", (booking_id,)).fetchone())

    def walkins_for_date(self, day: str):
        """Fetch all walk-in visits (visits without a booking ID) recorded on a specific date."""
        return self.conn.execute(
            """SELECT v.id, v.arrival, v.party_size,
                      (SELECT group_concat(t.label, ' + ') FROM visit_tables vt
                         JOIN dining_tables t ON t.id = vt.table_id WHERE vt.visit_id = v.id) AS tables
               FROM visits v WHERE v.booking_id IS NULL AND substr(v.arrival,1,10)=? ORDER BY v.arrival""",
            (day,),
        ).fetchall()


# ==================================================================
# D2: TABLE ALLOCATIONS REPOSITORY
# ==================================================================

@dataclass
class Conflict:
    """Represents a scheduling conflict where a table is already booked."""
    table_id: int
    label: str
    start: datetime
    end: datetime


class ConflictError(Exception):
    """Exception raised when attempting to double-book a table."""
    def __init__(self, conflict: Conflict):
        super().__init__("allocation conflict")
        self.conflict = conflict


class AllocationRepository:
    """Handles table reservation time blocks and detects double-booking overlaps."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def _rows_between(self, lo: datetime, hi: datetime, exclude_booking_id: int | None):
        """Query active table allocations that overlap the given time window."""
        sql = """SELECT a.*, t.label FROM allocations a JOIN dining_tables t ON t.id = a.table_id
                 WHERE a.state='active' AND a.start_dt < ? AND a.end_dt > ?"""
        args: list = [fmt_dt(hi), fmt_dt(lo)]
        if exclude_booking_id is not None:
            sql += " AND (a.booking_id IS NULL OR a.booking_id <> ?)"
            args.append(exclude_booking_id)
        return self.conn.execute(sql, args).fetchall()

    def conflicts(self, table_ids, start: datetime, end: datetime, buffer: int,
                  exclude_booking_id: int | None = None) -> list[Conflict]:
        """Find any existing table allocations that conflict with the requested time plus cleaning buffer."""
        ids = set(table_ids)
        pad = timedelta(minutes=buffer)
        out = []
        for r in self._rows_between(start - pad, end + pad, exclude_booking_id):
            if r["table_id"] in ids:
                out.append(Conflict(r["table_id"], r["label"], parse_dt(r["start_dt"]), parse_dt(r["end_dt"])))
        out.sort(key=lambda c: (c.start, c.label))
        return out

    def busy_table_ids(self, start, end, buffer, exclude_booking_id=None) -> dict[int, Conflict]:
        """Return a mapping of table IDs that are busy during the requested time window."""
        pad = timedelta(minutes=buffer)
        busy: dict[int, Conflict] = {}
        for r in self._rows_between(start - pad, end + pad, exclude_booking_id):
            busy.setdefault(
                r["table_id"], Conflict(r["table_id"], r["label"], parse_dt(r["start_dt"]), parse_dt(r["end_dt"]))
            )
        return busy

    def day_allocations(self, day: str, exclude_booking_id: int | None = None):
        """Fetch all active allocations touching a calendar day for availability calculation."""
        lo = datetime.strptime(day, D_FMT) - timedelta(days=1)
        hi = datetime.strptime(day, D_FMT) + timedelta(days=2)
        return [
            (r["table_id"], parse_dt(r["start_dt"]), parse_dt(r["end_dt"]))
            for r in self._rows_between(lo, hi, exclude_booking_id)
        ]

    def reserve(self, table_ids, start: datetime, end: datetime, buffer: int, *, booking_id=None,
                visit_id=None, exclude_booking_id=None) -> None:
        """Reserve tables atomically; raises ConflictError and writes nothing if overlapping."""
        found = self.conflicts(table_ids, start, end, buffer, exclude_booking_id)
        if found:
            raise ConflictError(found[0])
        for t in table_ids:
            try:
                self.conn.execute(
                    "INSERT INTO allocations(booking_id, visit_id, table_id, start_dt, end_dt, state) "
                    "VALUES(?,?,?,?,?,'active')",
                    (booking_id, visit_id, t, fmt_dt(start), fmt_dt(end)),
                )
            except sqlite3.IntegrityError as exc:
                label = self.conn.execute("SELECT label FROM dining_tables WHERE id=?", (t,)).fetchone()["label"]
                raise ConflictError(Conflict(t, label, start, end)) from exc

    def release_for_booking(self, booking_id: int) -> None:
        """Release table reservations when a booking is cancelled or modified."""
        self.conn.execute("UPDATE allocations SET state='released' WHERE booking_id=? AND state='active'", (booking_id,))

    def for_booking(self, booking_id: int, active_only: bool = False) -> list[Allocation]:
        """Fetch table allocations belonging to a specific booking."""
        sql = """SELECT a.*, t.label FROM allocations a JOIN dining_tables t ON t.id=a.table_id
                 WHERE a.booking_id=?"""
        if active_only:
            sql += " AND a.state='active'"
        return [self._alloc(r) for r in self.conn.execute(sql + " ORDER BY t.label", (booking_id,))]

    def reactivate_for_booking(self, booking_id: int, buffer: int) -> None:
        """Re-activate table reservations if a mistakenly cancelled booking is corrected."""
        mine = self.current_set(booking_id)
        for a in mine:
            found = self.conflicts([a.table_id], a.start_dt, a.end_dt, buffer, exclude_booking_id=booking_id)
            if found:
                raise ConflictError(found[0])
        for a in mine:
            try:
                self.conn.execute("UPDATE allocations SET state='active' WHERE id=?", (a.id,))
            except sqlite3.IntegrityError as exc:
                raise ConflictError(Conflict(a.table_id, a.label, a.start_dt, a.end_dt)) from exc

    @staticmethod
    def _alloc(r) -> Allocation:
        """Convert a database row into an Allocation object."""
        return Allocation(
            r["id"], 
            r["booking_id"], 
            r["visit_id"], 
            r["table_id"], 
            r["label"],
            parse_dt(r["start_dt"]), 
            parse_dt(r["end_dt"]), 
            r["state"]
        )

    def future_for_table(self, table_id: int, since: datetime) -> list[Allocation]:
        """Fetch upcoming active allocations for a specific table."""
        rows = self.conn.execute(
            """SELECT a.*, t.label FROM allocations a JOIN dining_tables t ON t.id=a.table_id
               WHERE a.table_id=? AND a.state='active' AND a.end_dt > ?""",
            (table_id, fmt_dt(since)),
        )
        return [self._alloc(r) for r in rows]

    def current_set(self, booking_id: int) -> list[Allocation]:
        """Get the latest group of table allocations for a booking."""
        rows = self.for_booking(booking_id)
        if not rows:
            return []
        newest = max(rows, key=lambda a: a.id)
        return [a for a in rows if a.start_dt == newest.start_dt and a.end_dt == newest.end_dt]

    def tables_label_for_booking(self, booking_id: int) -> str:
        """Return formatted string of assigned tables (e.g. 'Table 1 + Table 2')."""
        return " + ".join(a.label for a in self.current_set(booking_id))


# ==================================================================
# D4: MESSAGES REPOSITORY & D6: AUDIT LOG
# ==================================================================

class MessageRepository:
    """Manages the email notification queue and message delivery states."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def add(self, booking_id: int, mtype: str, scheduled_for: datetime, now: datetime) -> int:
        """Queue a new outgoing email message (e.g. confirmation, reminder, cancellation)."""
        cur = self.conn.execute(
            "INSERT INTO messages(booking_id, type, scheduled_for, state, attempts, last_change) "
            "VALUES(?,?,?,'Queued',0,?)",
            (booking_id, mtype, fmt_dt(scheduled_for), fmt_dt(now)),
        )
        return cur.lastrowid

    def get(self, mid: int):
        """Look up a queued message by its ID."""
        return self.conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()

    def due(self, now: datetime):
        """Fetch queued messages whose scheduled send time has arrived."""
        return self.conn.execute(
            "SELECT * FROM messages WHERE state='Queued' AND scheduled_for <= ? ORDER BY id", 
            (fmt_dt(now),)
        ).fetchall()

    def claim(self, mid: int, now: datetime, retry_gap_minutes: int = 5) -> bool:
        """Atomically claim a message for processing to prevent duplicate sending across worker threads."""
        cur = self.conn.execute(
            """UPDATE messages SET attempts = attempts + 1, scheduled_for = ?, last_change = ?
               WHERE id=? AND state='Queued' AND scheduled_for <= ?""",
            (fmt_dt(now + timedelta(minutes=retry_gap_minutes)), fmt_dt(now), mid, fmt_dt(now)),
        )
        return cur.rowcount == 1

    def set_state(self, mid: int, state: str, now: datetime) -> None:
        """Update message delivery state ('Sent' or 'Failed')."""
        self.conn.execute("UPDATE messages SET state=?, last_change=? WHERE id=?", (state, fmt_dt(now), mid))

    def delete_queued_reminders(self, booking_id: int) -> None:
        """Remove any pending reminder emails if booking is cancelled."""
        self.conn.execute(
            "DELETE FROM messages WHERE booking_id=? AND type='reminder' AND state='Queued'", 
            (booking_id,)
        )

    def delete(self, mid: int) -> None:
        """Delete a message record from the queue."""
        self.conn.execute("DELETE FROM messages WHERE id=?", (mid,))

    def sent_since(self, since: datetime) -> int:
        """Count emails sent since a given time to enforce hourly rate limits."""
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE state='Sent' AND last_change >= ?", 
            (fmt_dt(since),)
        ).fetchone()["n"]

    def has_type(self, booking_id: int, mtype: str) -> bool:
        """Check if an email of a specific type has already been queued or sent for a booking."""
        return bool(self.conn.execute(
            "SELECT 1 FROM messages WHERE booking_id=? AND type=?", (booking_id, mtype)).fetchone())

    def failed_booking_ids(self, booking_ids: list[int]) -> set[int]:
        """Return booking IDs that have failed email deliveries."""
        if not booking_ids:
            return set()
        marks = ",".join("?" * len(booking_ids))
        rows = self.conn.execute(
            f"SELECT DISTINCT booking_id FROM messages WHERE state='Failed' AND booking_id IN ({marks})", 
            booking_ids
        )
        return {r["booking_id"] for r in rows}

    def for_booking(self, booking_id: int):
        """Fetch all messages (queued, sent, or failed) for a booking."""
        return self.conn.execute("SELECT * FROM messages WHERE booking_id=? ORDER BY id", (booking_id,)).fetchall()


class AuditLog:
    """Records audit trail of staff actions, manager exceptions, and status changes."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def record(self, now: datetime, actor: str, action: str, reference: str | None, detail: str = "") -> None:
        """Write an event entry to the audit log table."""
        self.conn.execute(
            "INSERT INTO audit_log(at, actor, action, reference, detail) VALUES(?,?,?,?,?)",
            (fmt_dt(now), actor, action, reference, detail),
        )

    def between(self, first: datetime, last: datetime, action: str | None = None):
        """Query audit log entries within a datetime range."""
        sql = "SELECT * FROM audit_log WHERE at >= ? AND at < ?"
        args = [fmt_dt(first), fmt_dt(last)]
        if action:
            sql += " AND action=?"
            args.append(action)
        return self.conn.execute(sql + " ORDER BY at, id", args).fetchall()

    def purge_older_than(self, cutoff: datetime) -> int:
        """Delete old audit entries beyond the retention period."""
        return self.conn.execute("DELETE FROM audit_log WHERE at < ?", (fmt_dt(cutoff),)).rowcount


# ==================================================================
# D7: STAFF USER ACCOUNTS REPOSITORY
# ==================================================================

class AccountRepository:
    """Handles database queries for staff logins, passwords, roles, and failed login locks."""

    def __init__(self, conn: sqlite3.Connection):
        """Initialize with an open SQLite connection."""
        self.conn = conn

    def by_email(self, email: str):
        """Find a staff account by email address."""
        return self.conn.execute("SELECT * FROM staff_accounts WHERE email=?", (email.strip(),)).fetchone()

    def get(self, account_id: int):
        """Find a staff account by its ID."""
        return self.conn.execute("SELECT * FROM staff_accounts WHERE id=?", (account_id,)).fetchone()

    def all(self):
        """Fetch all staff accounts ordered alphabetically by name."""
        return self.conn.execute("SELECT * FROM staff_accounts ORDER BY name").fetchall()

    def insert(self, name: str, email: str, role: str, password_hash: str) -> int:
        """Create a new staff member account and return its ID."""
        cur = self.conn.execute(
            "INSERT INTO staff_accounts(name, email, role, password_hash) VALUES(?,?,?,?)",
            (name, email.strip(), role, password_hash),
        )
        return cur.lastrowid

    def set_active(self, account_id: int, active: bool) -> None:
        """Enable or disable a staff user account."""
        self.conn.execute("UPDATE staff_accounts SET active=? WHERE id=?", (int(active), account_id))

    def active_managers(self) -> int:
        """Count active manager accounts to ensure at least one manager remains active."""
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM staff_accounts WHERE role='Manager' AND active=1"
        ).fetchone()["n"]

    def record_failure(self, account_id: int, count: int, locked_until: datetime | None) -> None:
        """Record an incorrect password attempt and lock time if limit is exceeded."""
        self.conn.execute(
            "UPDATE staff_accounts SET failed_count=?, locked_until=? WHERE id=?",
            (count, fmt_dt(locked_until) if locked_until else None, account_id),
        )

    def reset_failures(self, account_id: int) -> None:
        """Reset failed login count upon successful password entry."""
        self.conn.execute("UPDATE staff_accounts SET failed_count=0, locked_until=NULL WHERE id=?", (account_id,))


def make_token(secret: str, reference: str, purpose: str) -> str:
    """
    Generate a secure 40-character guest link token using HMAC-SHA256.
    
    Derived from the server secret key, booking reference, and link purpose (cancel/change/attend).
    """
    return hmac.new(secret.encode(), f"{reference}|{purpose}".encode(), hashlib.sha256).hexdigest()[:40]