"""
Pytest fixtures and test environment harness (tests/conftest.py).

Provides:
- World test harness: Isolated app instance, controllable clock, and email recorder
- Pre-seeded test restaurant with tables, dinner service, and settings
- Standard test fixtures (world, make_world) for unit and integration tests
"""
# Allow type annotations before classes are defined
from __future__ import annotations

# Import datetime and timedelta to simulate dates and times in tests
from datetime import datetime, timedelta

# Import pytest framework for testing
import pytest

# Import app factory from main package
from tbs import create_app
# Import Clock object to manipulate simulated time
from tbs.clock import Clock
# Import database connection helper
from tbs.db import connect
# Import domain constants for channels and roles
from tbs.domain import Channel, Role
# Import Services container
from tbs.services import Services
# Import booking request dataclass
from tbs.services.booking_service import BookingRequest
# Import Actor to identify who is performing test actions
from tbs.services.common import Actor
# Import mock email gateway that records sent emails in memory
from tbs.services.mail import RecordingEmailGateway

# Default simulated start time for tests (Tuesday, 1 December 2026 at 10:00 AM)
START = datetime(2026, 12, 1, 10, 0, 0)  # a Tuesday
# Standard booking date used across tests (Wednesday, 2 December 2026)
DAY = "2026-12-02"  # Wednesday, inside the horizon


class World:
    """One app with a controllable clock, a recording e-mail gateway and a seeded restaurant."""

    def __init__(self, tmp_path):
        """Set up an isolated test database and test application instance."""
        # Current simulated time
        self.now = START
        # In-memory email gateway to inspect sent emails
        self.gateway = RecordingEmailGateway()
        # Simulated clock returning the current self.now
        self.clock = Clock(fixed=lambda: self.now)
        # Create test Flask app with SQLite database in a temporary test directory
        self.app = create_app({"DATABASE": str(tmp_path / "tbs.sqlite3"), "TESTING": True, "CSRF_ENABLED": False,
                               "SECRET_KEY": "test-secret", "BASE_URL": "https://tbs.test"},
                              gateway=self.gateway, clock=self.clock)
        # Runtime settings object
        self.rt = self.app.extensions["tbs"]
        # Active services container for testing
        self.svc = self.new_services()
        # Simulated staff members
        self.host = Actor("Hana Host", Role.HOST)
        self.manager = Actor("Mo Manager", Role.MANAGER)

    def new_services(self) -> Services:
        """Create a fresh Services instance with a new database connection."""
        return Services(connect(self.app.config["DATABASE"]), self.rt)

    def seed(self, tables=None, buffer=0, durations=None):
        """Seed the test database with restaurant info, tables, service periods, and settings."""
        s = self.svc
        # Save restaurant name, contact phone, and timezone
        assert s.setup.save_info({"restaurant_name": "Test Bistro", "contact_phone": "+97140000000",
                                  "time_zone": "Asia/Dubai"}).ok
        # Save Dinner service period (18:00 to 23:00, last booking at 21:30, all 7 days)
        s.setup.save_period({"name": "Dinner", "days": list("0123456"), "start": "18:00", "end": "23:00",
                             "last_start": "21:30"})
        # Insert test tables (defaults to T1: 1-2 seats, T2: 2-4 seats, T3: 2-4 seats)
        for label, low, high in tables or [("T1", 1, 2), ("T2", 2, 4), ("T3", 2, 4)]:
            assert s.setup.save_table({"label": label, "min_seats": str(low), "max_seats": str(high)}).ok
        # Configure table buffer and dining duration settings
        settings = {"buffer_minutes": str(buffer)}
        settings.update({k: str(v) for k, v in (durations or {}).items()})
        from tbs.domain import DEFAULTS
        full = {k: str(v) for k, v in DEFAULTS.items()}
        full.update(settings)
        # Save settings and verify success
        assert s.setup.save_settings(full).ok
        return self

    def table_id(self, label):
        """Helper to find the database ID of a table by its label (e.g. 'T1')."""
        return next(t.id for t in self.svc.load_setup().tables if t.label == label)

    def req(self, **kw) -> BookingRequest:
        """Helper to build a valid sample BookingRequest with overridable fields."""
        base = dict(date=DAY, start="19:00", party="2", name="Alex Guest", email="alex@example.org",
                    phone="", channel=Channel.PHONE)
        base.update(kw)
        return BookingRequest(**base)

    def online(self, **kw):
        """Helper to simulate an online guest booking submission."""
        kw.setdefault("privacy_ack", True)
        kw.setdefault("channel", Channel.WEBSITE)
        return self.svc.bookings.create(self.req(**kw), Actor(Actor.GUEST), "online")

    def staff(self, **kw):
        """Helper to simulate a staff booking submission over the phone."""
        return self.svc.bookings.create(self.req(**kw), self.host, "staff")

    def at(self, text: str):
        """Fast-forward or rewind simulated clock to a specific timestamp."""
        self.now = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


@pytest.fixture
def world(tmp_path):
    """Pytest fixture providing a standard pre-seeded World test harness."""
    return World(tmp_path).seed()


@pytest.fixture
def make_world(tmp_path):
    """Pytest fixture factory providing uniquely named test World environments."""
    counter = iter(range(1000))

    def factory(**kw):
        # Create separate subfolder for each test database
        folder = tmp_path / f"w{next(counter)}"
        folder.mkdir()
        return World(folder).seed(**kw)

    return factory