"""Process 1.0 Maintain Restaurant Setup (FR-021 to FR-030).

This file handles everything to do with setting up the restaurant:
tables, service periods, opening/closing dates, and general settings.
All changes are saved to the database in one go so nothing is half-saved.
"""
from __future__ import annotations  # lets us use type hints like 'str | None' in older Python

import sqlite3  # the database library
from datetime import datetime  # used to parse and format dates and times

from ..db import transaction  # a helper that wraps database changes so they all succeed or all fail
from ..domain import (
    D_FMT,                    # the standard date format string: YYYY-MM-DD
    T_FMT,                    # the standard time format string: HH:MM
    Status,                   # booking status constants like CONFIRMED, CANCELLED
    validate_restaurant_info, # checks that restaurant info fields are valid
    validate_settings,        # checks that setting values are within allowed ranges
)
from ..repositories import AllocationRepository, BookingRepository, SetupRepository  # database access classes
from .common import Result  # a simple object that holds success/failure plus a message


def _hhmm(text: str) -> str | None:
    """Convert a time string like '18:00' into a standard HH:MM format.

    Returns None if the text is not a valid time — used to catch typos in time fields.
    """
    try:
        return datetime.strptime(text.strip(), T_FMT).strftime(T_FMT)  # parse the text then reformat it cleanly
    except ValueError:
        return None  # if the text isn't a valid time, return nothing


class SetupService:
    """Handles all restaurant configuration actions done by staff (FR-021 to FR-030).

    Covers adding/editing tables, service periods, closures, and general settings
    like grace period, reminder timing, and party size limits.
    """

    def __init__(self, conn: sqlite3.Connection, clock):
        """Set up the service with a database connection and a clock for getting the current time."""
        self.conn = conn                          # the live database connection
        self.clock = clock                        # used to get the current date and time
        self.setup = SetupRepository(conn)        # reads and writes restaurant configuration
        self.bookings = BookingRepository(conn)   # reads booking records
        self.allocs = AllocationRepository(conn)  # reads table allocation records

    def _now(self) -> datetime:
        """Return the current local time using the restaurant's own timezone."""
        return self.clock.now(self.setup.load().tz)  # load the timezone from settings, then ask the clock for the time

    # FR-024, FR-025, FR-026, FR-023, FR-030: one submission is saved whole or not at all
    def save_settings(self, raw: dict[str, str]) -> Result:
        """Validate and save general restaurant settings (grace period, slot size, etc.).

        If any value is invalid, nothing is saved and the errors are returned.
        """
        values, errors = validate_settings(raw)  # check all the submitted values against the allowed ranges
        if errors:
            return Result.fail("Nothing was saved. Fix the values marked below.", errors)  # stop and report what's wrong
        with transaction(self.conn):
            self.setup.save_settings(values)  # write the validated values to the database
        return Result.success("Settings saved. They apply to bookings made or changed from now on.")  # all done

    def save_info(self, raw: dict[str, str]) -> Result:
        """Validate and save the restaurant's public info (name, phone, address, etc.).

        If any value is invalid, nothing is saved.
        """
        info, errors = validate_restaurant_info(raw)  # check the submitted info fields
        if errors:
            return Result.fail("Nothing was saved. Fix the values marked below.", errors)  # stop and report errors
        with transaction(self.conn):
            self.setup.save_settings(info)  # save the validated info to the database
        return Result.success("Restaurant details saved.")  # all done

    # FR-021
    def save_table(self, raw: dict, table_id: int | None = None) -> Result:
        """Add a new table or update an existing one.

        Checks that the label is unique, seat numbers are valid, and any
        combinable table links point to real tables.
        If table_id is None a new table is created; otherwise the existing one is updated.
        """
        errors: dict[str, str] = {}  # collect any validation problems here
        label = (raw.get("label") or "").strip()  # get the table name, remove extra spaces
        if not 1 <= len(label) <= 20:
            errors["label"] = "Label must be 1 to 20 characters."  # label is too short or too long
        try:
            low, high = int(raw.get("min_seats", "")), int(raw.get("max_seats", ""))  # parse the seat count fields
        except ValueError:
            errors["max_seats"] = "Seat numbers must be whole numbers."  # something that isn't a number was entered
            low = high = 0  # set safe defaults so we don't crash later
        if not errors:
            if low < 1:
                errors["min_seats"] = "Minimum seats must be at least 1."  # zero or negative seats not allowed
            elif high < low:
                errors["max_seats"] = "Maximum seats must not be below the minimum."  # max can't be less than min
            elif high > 50:
                errors["max_seats"] = "Maximum seats must be 50 or fewer."  # cap at 50
        with transaction(self.conn):
            setup = self.setup.load()  # load the current restaurant config to check existing tables
            if label and any(t.label.lower() == label.lower() and t.id != table_id for t in setup.tables):
                errors["label"] = f"A table labelled {label} already exists."  # duplicate label check (case-insensitive)
            others: set[int] = set()  # will hold IDs of tables this one can be combined with
            for value in raw.get("combinable", []) or []:  # loop through the submitted list of combinable table IDs
                try:
                    other = int(value)  # convert the submitted value to an integer
                except ValueError:
                    continue  # skip anything that isn't a valid number
                if setup.table(other) is not None and other != table_id:
                    others.add(other)  # only add it if the table actually exists and it isn't this same table
            if errors:
                return Result.fail("Nothing was saved. Fix the values marked below.", errors)  # stop if there are any errors
            if table_id is None:
                table_id = self.setup.insert_table(label, low, high)  # create a brand new table record
            else:
                self.setup.update_table(table_id, label, low, high)  # update the existing table record
            self.setup.set_combinable(table_id, others)  # save which tables this one can be joined with
        return Result.success(f"Table {label} saved.")  # all done

    # FR-029
    def remove_table(self, table_id: int) -> Result:
        """Remove a table from the system.

        Refuses to delete the table if it has any upcoming bookings or walk-ins,
        because removing it would break those reservations.
        """
        with transaction(self.conn):
            now = self._now()  # get the current time so we can check for future allocations
            future = self.allocs.future_for_table(table_id, now)  # find any upcoming allocations for this table
            if future:
                refs = sorted({self.bookings.get(a.booking_id).reference for a in future if a.booking_id})  # collect booking references
                walkins = any(a.visit_id for a in future)  # check if any are walk-ins (no booking reference)
                detail = ", ".join(refs) + (" and a walk-in" if walkins and refs else "walk-in" if walkins else "")  # build a readable list
                return Result.fail(f"The table is in use by future bookings, so it was not removed: {detail}.",
                                   affected=refs)  # refuse to delete and explain why
            self.setup.delete_table(table_id)  # safe to delete — no upcoming use
        return Result.success("Table removed.")  # all done

    # FR-022
    def save_period(self, raw: dict, period_id: int | None = None) -> Result:
        """Add a new service period or update an existing one.

        A service period defines which days and times the restaurant takes bookings
        (e.g. 'Dinner: Tuesday–Sunday, 18:00–23:00, last booking 22:00').
        If period_id is None a new period is created; otherwise the existing one is updated.
        """
        errors: dict[str, str] = {}  # collect validation problems here
        name = (raw.get("name") or "").strip()  # get the period name, strip extra whitespace
        if not 1 <= len(name) <= 60:
            errors["name"] = "Name must be 1 to 60 characters."  # name is blank or too long
        days = set()  # will hold which weekday numbers (0=Mon … 6=Sun) this period runs on
        for d in raw.get("days", []) or []:  # loop through the submitted day checkboxes
            if str(d) in {"0", "1", "2", "3", "4", "5", "6"}:
                days.add(int(d))  # only accept valid weekday numbers
        if not days:
            errors["days"] = "Choose at least one day."  # at least one day must be selected
        start, end, last = _hhmm(raw.get("start", "")), _hhmm(raw.get("end", "")), _hhmm(raw.get("last_start", ""))  # parse the three time fields
        for key, val in (("start", start), ("end", end), ("last_start", last)):
            if val is None:
                errors[key] = "Enter a time such as 18:00."  # one of the time fields wasn't a valid time
        if not errors:
            if end <= start:
                errors["end"] = "End time must be after the start time."  # period can't end before it starts
            elif not start <= last <= end:
                errors["last_start"] = "Last bookable start must be between the start and the end time."  # last booking must fall within the period
        if errors:
            return Result.fail("Nothing was saved. Fix the values marked below.", errors)  # stop if anything is wrong
        with transaction(self.conn):
            if period_id is None:
                self.setup.insert_period(name, days, start, end, last)  # create a new service period
            else:
                self.setup.update_period(period_id, name, days, start, end, last)  # update the existing one
        return Result.success(f"Service period {name} saved.")  # all done

    def remove_period(self, period_id: int) -> Result:
        """Remove a service period.

        Refuses if any future confirmed bookings fall only within this period —
        deleting it would leave those bookings with no valid time slot.
        """
        with transaction(self.conn):
            setup = self.setup.load()  # load current restaurant config
            now = self.clock.now(setup.tz)  # get the current time in the restaurant's timezone
            period = next((p for p in setup.periods if p.id == period_id), None)  # find the period by ID
            if period is None:
                return Result.fail("That service period does not exist.")  # nothing to delete
            affected = []  # will hold references of bookings that would be left without a valid period
            for b in self.bookings.active_from(now.strftime(D_FMT)):  # loop through all future active bookings
                others = [p for p in setup.periods if p.id != period_id and p.runs_on(b.start_dt.date())
                          and p.accepts(b.start_time)]  # find other periods that also cover this booking's time
                if period.runs_on(b.start_dt.date()) and period.accepts(b.start_time) and not others:
                    affected.append(b.reference)  # this booking would have no valid period if we delete this one
            if affected:
                return Result.fail("The period has future bookings, so it was not removed: "
                                   + ", ".join(sorted(affected)) + ".", affected=affected)  # refuse and list affected bookings
            self.setup.delete_period(period_id)  # safe to delete
        return Result.success("Service period removed.")  # all done

    # FR-027
    def add_closure(self, day: str) -> Result:
        """Mark a specific date as closed so no new bookings can be made for that day.

        Any confirmed bookings already on that date are kept — staff must contact those guests manually.
        Returns how many existing confirmed bookings were on the closed date.
        """
        try:
            parsed = datetime.strptime(day.strip(), D_FMT)  # parse the submitted date string
        except ValueError:
            return Result.fail("Enter the date as YYYY-MM-DD.", {"day": "Enter the date as YYYY-MM-DD."})  # bad date format
        key = parsed.strftime(D_FMT)  # reformat the date to make sure it's clean and consistent
        with transaction(self.conn):
            self.setup.add_closure(key)  # mark the date as closed in the database
            existing = [b for b in self.bookings.for_date(key) if b.status == Status.CONFIRMED]  # find confirmed bookings already on that date
        note = ""  # will hold a warning message if there are existing bookings
        if existing:
            note = f" {len(existing)} confirmed booking(s) on that date were kept; contact those guests."  # remind staff to reach out
        return Result.success(f"{key} marked closed.{note}", existing=len(existing))  # return success with count of existing bookings

    def remove_closure(self, day: str) -> Result:
        """Re-open a date that was previously marked as closed."""
        with transaction(self.conn):
            self.setup.remove_closure(day)  # remove the closure record from the database
        return Result.success("Closure removed.")  # all done