"""
Handles restaurant configuration updates.
Allows managers to save restaurant info, adjust rule settings, add/edit dining tables,
define opening service periods, and mark closed holiday dates.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Date and time parsing tools
from datetime import datetime

# Database transaction context manager
from ..db import transaction
# Settings specs, validators, and date formatting helpers
from ..domain import (
    D_FMT,
    T_FMT,
    validate_restaurant_info,
    validate_settings,
)
# Repositories for database interactions
from ..repositories import AllocationRepository, BookingRepository, SetupRepository
# Result helper
from .common import Result


class SetupService:
    """Service providing configuration management for the manager."""

    def __init__(self, conn: sqlite3.Connection, clock):
        """Initializes database repositories and saves system clock."""
        self.conn = conn                                      # SQLite database connection
        self.clock = clock                                    # System clock abstraction
        self.setup_repo = SetupRepository(conn)               # Repository for settings, tables, and periods
        self.bookings = BookingRepository(conn)               # Repository for checking future bookings
        self.allocs = AllocationRepository(conn)              # Repository for checking future table allocations

    def save_info(self, raw: dict[str, str]) -> Result:
        """Validates and saves restaurant name, contact phone, and timezone."""
        info, errors = validate_restaurant_info(raw)
        if errors:
            return Result.fail("Please fix the errors below.", errors)
        with transaction(self.conn):
            self.setup_repo.save_settings(info)
        return Result.success("Restaurant details saved.")

    def save_settings(self, raw: dict[str, str]) -> Result:
        """Validates and saves numeric booking rule settings (SRS FR-024 to FR-026)."""
        values, errors = validate_settings(raw)
        if errors:
            return Result.fail("Please fix the errors below.", errors)
        with transaction(self.conn):
            self.setup_repo.save_settings(values)
        return Result.success("Settings saved.")

    def save_table(self, raw: dict[str, str | list[str]], table_id: int | None = None) -> Result:
        """Creates a new table or updates an existing table with seat capacities and combinable pairs."""
        errors: dict[str, str] = {}
        label = str(raw.get("label", "")).strip()
        # Table label is required and must be 1 to 20 characters
        if not 1 <= len(label) <= 20:
            errors["label"] = "Table label must be 1 to 20 characters."
        try:
            # Parse min and max seating numbers
            min_seats = int(str(raw.get("min_seats", "")).strip())
            max_seats = int(str(raw.get("max_seats", "")).strip())
            if min_seats < 1:
                errors["min_seats"] = "Minimum seats must be at least 1."
            if max_seats < min_seats or max_seats > 50:
                errors["max_seats"] = "Maximum seats must be between minimum seats and 50."
        except ValueError:
            errors["min_seats"] = "Enter whole numbers for seating."
        if errors:
            return Result.fail("Please fix the errors below.", errors)
        with transaction(self.conn):
            # Check for duplicate table labels
            setup = self.setup_repo.load()
            clash = next((t for t in setup.tables if t.label.lower() == label.lower() and t.id != table_id), None)
            if clash:
                return Result.fail("A table with this label already exists.", {"label": "Label already used."})
            # Insert new table or update existing one
            if table_id is None:
                tid = self.setup_repo.insert_table(label, min_seats, max_seats)
            else:
                tid = table_id
                self.setup_repo.update_table(tid, label, min_seats, max_seats)
            # Update symmetric combinable table relationships
            combinable_ids = {int(x) for x in raw.get("combinable", []) if str(x).isdigit()}
            self.setup_repo.set_combinable(tid, combinable_ids)
        return Result.success(f"Table {label} saved.")

    def remove_table(self, table_id: int) -> Result:
        """Removes a dining table if it has no future bookings (SRS FR-029)."""
        setup = self.setup_repo.load()
        now = self.clock.now(setup.tz)
        with transaction(self.conn):
            # Check if this table has any upcoming reservations
            future = self.allocs.future_for_table(table_id, now)
            if future:
                return Result.fail(f"Cannot remove table: it has {len(future)} upcoming booking allocation(s).")
            # Safe to delete
            self.setup_repo.delete_table(table_id)
        return Result.success("Table removed.")

    def save_period(self, raw: dict[str, str | list[str]], period_id: int | None = None) -> Result:
        """Creates or updates a service opening period (e.g. Lunch 12:00-15:00)."""
        errors: dict[str, str] = {}
        name = str(raw.get("name", "")).strip()
        if not 1 <= len(name) <= 50:
            errors["name"] = "Name must be 1 to 50 characters."
        # Parse selected days of the week
        days = {int(d) for d in raw.get("days", []) if str(d).isdigit() and 0 <= int(d) <= 6}
        if not days:
            errors["days"] = "Select at least one day of the week."
        start, end = str(raw.get("start", "")).strip(), str(raw.get("end", "")).strip()
        last_start = str(raw.get("last_start", "")).strip()
        # Verify time formats
        for field_name, val in (("start", start), ("end", end), ("last_start", last_start)):
            try:
                datetime.strptime(val, T_FMT)
            except ValueError:
                errors[field_name] = "Enter a valid time in HH:MM format."
        # Ensure start is before end, and last booking is not after closing
        if "start" not in errors and "end" not in errors and start >= end:
            errors["end"] = "Closing time must be after opening time."
        if "start" not in errors and "last_start" not in errors and "end" not in errors:
            if not (start <= last_start <= end):
                errors["last_start"] = "Last booking time must be between opening and closing time."
        if errors:
            return Result.fail("Please fix the errors below.", errors)
        with transaction(self.conn):
            if period_id is None:
                self.setup_repo.insert_period(name, days, start, end, last_start)
            else:
                self.setup_repo.update_period(period_id, name, days, start, end, last_start)
        return Result.success(f"Service period '{name}' saved.")

    def remove_period(self, period_id: int) -> Result:
        """Removes an opening service period."""
        with transaction(self.conn):
            self.setup_repo.delete_period(period_id)
        return Result.success("Service period removed.")

    def add_closure(self, day: str) -> Result:
        """Marks a calendar date as closed for private events or holidays (SRS FR-027)."""
        day = (day or "").strip()
        try:
            datetime.strptime(day, D_FMT)
        except ValueError:
            return Result.fail("Enter a valid date in YYYY-MM-DD format.", {"day": "Invalid date."})
        with transaction(self.conn):
            self.setup_repo.add_closure(day)
            # Count any existing confirmed bookings on this day so the manager is informed
            count = len([b for b in self.bookings.for_date(day) if b.status == "Confirmed"])
        msg = f"{day} marked closed."
        if count:
            msg += f" Note: {count} existing confirmed booking(s) on that day are not cancelled automatically."
        return Result.success(msg)

    def remove_closure(self, day: str) -> Result:
        """Re-opens a previously closed calendar date."""
        with transaction(self.conn):
            self.setup_repo.remove_closure(day.strip())
        return Result.success(f"Closure for {day} removed.")