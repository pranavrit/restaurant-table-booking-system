"""
Generates restaurant business reports.
Calculates booking totals, no-show rates, outcome completion percentages,
and displays manager exceptions, without ranking or grading individual staff (BR-06).
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Data container helper
from dataclasses import dataclass, field
# Date and time calculation tools
from datetime import datetime, timedelta

# Domain constants: audit actions, date format, and statuses
from ..domain import Audit, D_FMT, Status
# Database repositories for audit logs, bookings, and restaurant settings
from ..repositories import AuditLog, BookingRepository, SetupRepository
# Standard result object
from .common import Result

# Maximum date range allowed for a single report (SRS FR-051)
MAX_RANGE_DAYS = 366


@dataclass
class Report:
    """Holds all aggregated metrics for a requested date range."""
    first: str                                  # Start date string of the report period (YYYY-MM-DD)
    last: str                                   # End date string of the report period (YYYY-MM-DD)
    counts: dict[str, int] = field(default_factory=dict)  # Breakdown of bookings by their final outcome
    refused_conflicts: int = 0                  # Total booking attempts rejected due to full capacity
    no_show_rate: str = "no data"               # Formatted no-show percentage string (e.g. '5.0 percent')
    no_show_detail: str = ""                    # Explanatory text showing exact counts used in the calculation
    outcome_share: str = "no data"              # Percentage of past bookings that received a final status


class ReportService:
    """Generates managerial statistics and views the exception log."""

    def __init__(self, conn: sqlite3.Connection, clock):
        """Initializes database repositories and saves system clock."""
        self.clock = clock                                    # System clock abstraction
        self.setup_repo = SetupRepository(conn)               # Repository for restaurant rules
        self.bookings = BookingRepository(conn)               # Repository for loading bookings
        self.audit = AuditLog(conn)                           # Repository for loading audit entries

    @staticmethod
    def _range(first: str, last: str):
        """Validates that dates are formatted properly, start is before end, and range is under 366 days."""
        try:
            # Parse both date strings
            a, b = datetime.strptime(first, D_FMT), datetime.strptime(last, D_FMT)
        except ValueError:
            return None, "Enter both dates as YYYY-MM-DD."
        # Ensure start date does not come after end date
        if b < a:
            return None, "The end date is before the start date."
        # Ensure span does not exceed 366 days (1 leap year)
        if (b - a).days + 1 > MAX_RANGE_DAYS:
            return None, f"The range is longer than {MAX_RANGE_DAYS} days."
        return (a, b), ""

    def summary(self, first: str, last: str) -> Result:
        """Calculates booking counts, refusal totals, and no-show rate for a date range (SRS FR-051 to FR-054)."""
        # Validate date range
        span, error = self._range(first, last)
        if span is None:
            return Result.fail(error)
        a, b = span
        # Load setup to determine current restaurant time
        setup = self.setup_repo.load()
        now = self.clock.now(setup.tz)
        # Fetch all bookings within the date range
        rows = self.bookings.in_range(first, last)
        # Initialize count buckets for each status
        counts = {
            "Seated": 0, "No-show": 0, "Cancelled before the cutoff": 0, "Cancelled late": 0,
            "Arrived, not yet seated": 0, "Confirmed without outcome": 0,
        }
        # Tally each booking into its corresponding category
        for r in rows:
            if r.status == Status.SEATED:
                counts["Seated"] += 1
            elif r.status == Status.NO_SHOW:
                counts["No-show"] += 1
            elif r.status == Status.CANCELLED:
                counts["Cancelled late" if r.late_cancel else "Cancelled before the cutoff"] += 1
            elif r.status == Status.ARRIVED:
                counts["Arrived, not yet seated"] += 1
            else:
                counts["Confirmed without outcome"] += 1
                
        # Initialize report container
        report = Report(first, last, counts)
        # Count total refused conflicts recorded in the audit log
        report.refused_conflicts = len(self.audit.between(a, b + timedelta(days=1), Audit.REFUSED))
        
        # Filter for qualifying bookings: start time has passed, excluding on-time cancellations
        reached = [r for r in rows if r.start_dt <= now and not (r.status == Status.CANCELLED and not r.late_cancel)]
        if reached:
            # Count how many of those became no-shows
            n = sum(1 for r in reached if r.status == Status.NO_SHOW)
            # Calculate no-show rate percentage
            report.no_show_rate = f"{100 * n / len(reached):.1f} percent"
            report.no_show_detail = f"{n} no-show out of {len(reached)} qualifying bookings"
            
        # Filter for all bookings whose scheduled time is now in the past
        past = [r for r in rows if r.start_dt < now]
        if past:
            # Calculate percentage of past bookings that received a final recorded outcome
            share = 100 * sum(1 for r in past if r.status != Status.CONFIRMED) / len(past)
            report.outcome_share = f"{share:.0f} percent"
            
        return Result.success(report=report)

    def exception_log(self, first: str, last: str) -> Result:
        """Retrieves manager override bookings with reasons and dates (SRS FR-056)."""
        span, error = self._range(first, last)
        if span is None:
            return Result.fail(error)
        a, b = span
        # Query audit log for all entries marked with action 'exception'
        rows = self.audit.between(a, b + timedelta(days=1), Audit.EXCEPTION)
        # Format entries into clean dictionary records
        return Result.success(entries=[
            {"date": r["at"][:10], "actor": r["actor"], "reason": r["detail"], "reference": r["reference"]}
            for r in rows])