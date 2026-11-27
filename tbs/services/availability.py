"""
Checks table availability for online booking.
It filters out closed dates, full hours, and times that are outside opening shifts,
and returns the available time slots or up to 3 alternative times.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Helper classes to hold structured data
from dataclasses import dataclass, field
# Date and time calculation tools
from datetime import datetime, timedelta

# Import date formatting and setup tools from domain
from ..domain import D_FMT, T_FMT, Setup, minutes, to_dt
# Import database access for table allocations
from ..repositories import AllocationRepository
# Import the table picker logic
from .selection import TableSelector


@dataclass
class Availability:
    """Holds the search results, including free times and any warning message."""
    times: list[str] = field(default_factory=list)  # List of free time strings (e.g. ['18:00', '18:30'])
    message: str = ""                               # Explanation message if no times are available
    reason: str = ""                                # Short status code (ok, full, closed, past, etc.)
    phone: str = ""                                 # Restaurant phone number shown for large parties


class AvailabilityService:
    """Calculates which start times have free tables for a given party size."""

    def __init__(self, conn: sqlite3.Connection):
        """Saves the database connection and prepares the allocation repository."""
        self.allocs = AllocationRepository(conn)

    def search(self, day_str: str, party_raw, setup: Setup, now: datetime) -> Availability:
        """
        Validates the guest search form and returns all free booking times.
        Checks for closed days, past dates, booking horizon, and large group limits.
        """
        # If restaurant setup is missing tables, hours, or phone, stop early
        if not setup.complete:
            return Availability(message="Online booking is not available yet. Please try again later.",
                                reason="unavailable")
        try:
            # Convert party text to integer and parse the date string
            party = int(party_raw)
            day = datetime.strptime(day_str, D_FMT).date()
        except (TypeError, ValueError):
            # Return an error message if the date or party size was invalid
            return Availability(message="Enter a date and a party size.", reason="invalid")
            
        # Get restaurant contact phone number
        phone = setup.info.get("contact_phone", "")
        # Get maximum group size allowed to book online
        limit = setup.values["online_max_party"]
        
        # Party size cannot be zero or negative
        if party < 1:
            return Availability(message="Party size must be at least 1.", reason="invalid")
            
        # Large parties must call the restaurant directly instead of booking online
        if party > limit:
            return Availability(
                message=f"For parties of more than {limit}, please phone the restaurant on {phone}.",
                reason="large_party", phone=phone)
                
        # Cannot search dates in the past
        if day < now.date():
            return Availability(message="That date has passed.", reason="past")
            
        # Cannot search beyond the booking horizon (e.g. 60 days ahead)
        if day > (now + timedelta(days=setup.values["horizon_days"])).date():
            return Availability(message=f"We take bookings up to {setup.values['horizon_days']} days ahead.",
                                reason="horizon")
                                
        # Check if the restaurant is marked closed on this specific date
        if day.strftime(D_FMT) in setup.closures:
            return Availability(message="The restaurant is closed on that date.", reason="closed")
            
        # Find all available start times on this day
        times = self.start_times(setup, day_str, party, now)
        
        # If no times have free tables, tell the user the restaurant is fully booked
        if not times:
            return Availability(message="No tables are free on that date for your party size.", reason="full")
            
        # Return the list of free booking slots
        return Availability(times=times, reason="ok", phone=phone)

    def start_times(self, setup: Setup, day_str: str, party: int, now: datetime, *, online: bool = True,
                    exclude_booking_id: int | None = None) -> list[str]:
        """
        Loops through the operating hours and finds every free time slot
        where a suitable table is available for the required dining duration.
        """
        # Parse the target day
        day = datetime.strptime(day_str, D_FMT)
        # Fetch all existing table bookings on that day from the database
        allocations = self.allocs.day_allocations(day_str, exclude_booking_id)
        # Get grid spacing (15 or 30 minutes)
        slot = setup.values["slot_minutes"]
        # Look up expected dining duration based on party size
        duration = minutes(setup.duration_for(party))
        # Look up cleaning buffer between bookings
        pad = minutes(setup.values["buffer_minutes"])
        # Online bookings require minimum advance notice (lead time); staff bookings do not
        earliest = now + minutes(setup.values["lead_minutes"]) if online else now
        # Keep track of unique start times
        seen: set[str] = set()
        
        # Check every opening period (e.g. Lunch and Dinner)
        for period in setup.periods:
            # Skip this period if it does not run on this day of the week
            if not period.runs_on(day.date()):
                continue
            # Get the opening time of the shift
            first = to_dt(day_str, period.start)
            # Align first slot to the nearest slot grid interval
            offset = (first.hour * 60 + first.minute) % slot
            if offset:
                first += minutes(slot - offset)
            # Get the last allowed start time for this shift
            last = to_dt(day_str, period.last_start)
            
            # Step forward through time slot by slot
            t = first
            while t <= last:
                # If slot is in the future and has a free table, add it
                if t >= earliest and self._can_seat(setup, party, t, t + duration, pad, allocations):
                    seen.add(t.strftime(T_FMT))
                # Advance to next slot
                t += minutes(slot)
                
        # Return sorted list of available times (e.g. ['18:00', '18:15', '18:30'])
        return sorted(seen)

    @staticmethod
    def _can_seat(setup: Setup, party: int, start: datetime, end: datetime, pad: timedelta, allocations) -> bool:
        """Helper that checks if at least one table can seat the party during this time window."""
        # Find which table IDs are already occupied by another booking during this window
        busy = {tid for tid, s, e in allocations if s < end + pad and e > start - pad}
        # Filter down to only tables that are completely free
        free = [t for t in setup.tables if t.id not in busy]
        # Check if the TableSelector can find a matching table or combination
        return TableSelector.select(party, free) is not None

    def alternatives_near(self, setup: Setup, day_str: str, start: str, party: int, now: datetime, *,
                          count: int = 3, online: bool = True, exclude_booking_id: int | None = None) -> list[str]:
        """Returns up to 3 closest available alternative start times when a chosen time is full."""
        try:
            # Parse requested start time
            wanted = to_dt(day_str, start)
        except ValueError:
            return []
            
        # Get all free times on that date, excluding the time that was full
        options = [t for t in self.start_times(setup, day_str, party, now, online=online,
                                               exclude_booking_id=exclude_booking_id) if t != start]
        # Sort options by how close they are to the user's requested time
        options.sort(key=lambda t: (abs((to_dt(day_str, t) - wanted).total_seconds()), t))
        # Return up to 3 closest options in chronological order
        return sorted(options[:count])