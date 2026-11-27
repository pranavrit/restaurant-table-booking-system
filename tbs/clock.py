"""
Application Clock Service (tbs/clock.py).

Provides a single source of time for all restaurant rules:
- Converts system time to the restaurant's local timezone (e.g. Asia/Dubai)
- Allows tests and demo modes to freeze or simulate time
"""
# Allow using type hints before classes are defined
from __future__ import annotations

# Import datetime for handling dates and times
from datetime import datetime
# Import ZoneInfo to convert between real-world timezones
from zoneinfo import ZoneInfo


class Clock:
    """Manages current time across the application."""

    def __init__(self, fixed=None):
        """Initialize clock; 'fixed' allows freezing time for automated tests or demos."""
        # Store optional fixed time or time-generating function
        self.fixed = fixed

    def now(self, tz_name: str | None = None) -> datetime:
        """Return the current datetime converted to the restaurant's timezone."""
        # If running in simulation/test mode with a fixed time, return that fixed time
        if self.fixed is not None:
            return self.fixed() if callable(self.fixed) else self.fixed
        try:
            # Try loading the specified timezone (e.g. "Asia/Dubai"), default to UTC
            zone = ZoneInfo(tz_name) if tz_name else ZoneInfo("UTC")
        except Exception:
            # Fall back safely to UTC if the timezone name is invalid
            zone = ZoneInfo("UTC")
        # Return current time without timezone offset and microsecond clutter
        return datetime.now(zone).replace(tzinfo=None, microsecond=0)