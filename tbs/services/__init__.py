"""
Service layer package initializer.

This file sets up the application settings (Runtime) and the main Services class,
which bundles all restaurant services together for each database connection.
"""
# Allow using type hints before classes are defined
from __future__ import annotations

# Import Python's built-in SQLite database library
import sqlite3
# Import dataclass decorator to easily store configuration data
from dataclasses import dataclass

# Import the Clock helper to get the current time
from ..clock import Clock
# Import repository to read and write restaurant settings
from ..repositories import SetupRepository
# Import account management service (login, staff creation)
from .account_service import AccountService
# Import table availability check service
from .availability import AvailabilityService
# Import reservation booking and modification service
from .booking_service import BookingService
# Import booking cancellation service
from .cancellation import CancellationService
# Import email sending gateway
from .mail import EmailGateway
# Import email notification service (confirmations, reminders)
from .notification import NotificationService
# Import attendance tracking service (arrived, no-show, departed)
from .outcome_service import OutcomeService
# Import report generation service
from .report_service import ReportService
# Import data retention and cleanup service
from .retention_service import RetentionService
# Import restaurant setup and operating hours service
from .setup_service import SetupService


@dataclass
class Runtime:
    """Stores app-wide settings needed across all services."""

    # Secret key used for signing cancellation tokens and cookies
    secret: str
    # Root website URL used when building email links
    base_url: str
    # 'From' email address for outgoing emails
    sender: str
    # Clock object providing current time
    clock: Clock
    # Email gateway used to send emails
    gateway: EmailGateway
    # File path to the SQLite database
    db_path: str
    # Whether emails are sent in the background thread
    async_email: bool = False
    # Max emails that can be sent per hour (0 means unlimited)
    hourly_limit: int = 0


class Services:
    """Central container that bundles all restaurant services for one database connection."""

    def __init__(self, conn: sqlite3.Connection, rt: Runtime):
        """Initialize all restaurant services and repositories with the current database connection."""
        # Store the active database connection and runtime settings
        self.conn, self.rt = conn, rt
        # Repository for reading restaurant configuration
        self.setup_repo = SetupRepository(conn)
        # Service for managing restaurant operating hours and seating rules
        self.setup = SetupService(conn, rt.clock)
        # Service for staff accounts and authentication
        self.accounts = AccountService(conn, rt.clock, lambda: self.setup_repo.load().tz)
        # Service for checking table availability
        self.availability = AvailabilityService(conn)
        # Service for creating, editing, and managing bookings
        self.bookings = BookingService(conn, rt)
        # Service for cancelling bookings and verifying cancel tokens
        self.cancellations = CancellationService(conn, rt)
        # Service for creating and dispatching email notifications
        self.notifications = NotificationService(conn, rt)
        # Service for recording attendance (seated, no-show, departed)
        self.outcomes = OutcomeService(conn, rt.clock)
        # Service for generating performance and booking reports
        self.reports = ReportService(conn, rt.clock)
        # Service for cleaning up expired and anonymized data
        self.retention = RetentionService(conn, rt.clock)

    def load_setup(self):
        """Fetch the current restaurant setup and configuration from the database."""
        # Query and return the setup record
        return self.setup_repo.load()

    def now(self, setup=None):
        """Get the current datetime converted to the restaurant's local timezone."""
        # Get current time in restaurant timezone (using provided setup or loading from database)
        return self.rt.clock.now((setup or self.load_setup()).tz)