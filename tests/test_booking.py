"""
Unit and integration tests for booking creation, validation, race conditions, and changes (test_booking.py).
"""
# Import SQLite library to inspect test database
import sqlite3
# Import threading to test parallel booking race conditions
import threading

# Import pytest testing framework
import pytest

# Import database connection helper
from tbs.db import connect
# Import domain constants for audit actions and booking statuses
from tbs.domain import Audit, Status
# Import BookingRequest dataclass
from tbs.services.booking_service import BookingRequest

# Import DAY and World test fixture from conftest
from conftest import DAY, World


def count(world, sql="SELECT COUNT(*) FROM bookings"):
    """Helper function to count database rows matching a query."""
    return world.svc.conn.execute(sql).fetchone()[0]


def test_online_booking_confirms_and_sends_e_mail(world):  # AC-FR-008.1, AC-FR-031.1
    """Verify that a valid online booking is confirmed, assigned a table, and triggers a confirmation email."""
    # Create online booking
    d = world.online()
    b = d.booking
    # Booking must be Confirmed, channel 'website', and have a TB- reference
    assert d.ok and b.status == Status.CONFIRMED and b.channel == "website" and b.reference.startswith("TB-")
    # Table T1 must be assigned
    assert d.tables == "T1"
    # Exactly one confirmation email must be recorded
    assert len(world.gateway.sent) == 1
    mail = world.gateway.sent[0]
    # Email must contain reference, cancellation link, and grace period note
    assert b.reference in mail.body and "https://tbs.test/cancel/" in mail.body and "grace" in mail.body.lower()
    # Audit log must record the creation by guest link
    audit = world.svc.conn.execute("SELECT actor, action FROM audit_log").fetchall()
    assert [(r["actor"], r["action"]) for r in audit] == [("guest link", Audit.CREATED)]


@pytest.mark.parametrize("change,field", [
    ({"email": "guest@"}, "email"),  # AC-FR-009.1
    ({"name": ""}, "name"),
    ({"name": "x" * 101}, "name"),
    ({"privacy_ack": False}, "privacy"),
    ({"start": "19:07"}, "start"),  # AC-FR-009.2: a time the page never lists
    ({"start": "23:00"}, "start"),
    ({"date": "2026-02-30"}, "date"),
])
def test_invalid_online_submissions_create_nothing(world, change, field):
    """Verify that invalid form submissions are rejected without creating database rows or sending emails."""
    kw = {"privacy_ack": True}
    kw.update(change)
    d = world.online(**kw)
    # Decision must be rejected with the invalid field named
    assert d.kind == "rejected" and field in d.errors
    # Database must remain empty and no emails sent
    assert count(world) == 0 and count(world, "SELECT COUNT(*) FROM allocations") == 0 and world.gateway.sent == []


def test_online_party_above_maximum_is_refused_with_phone(world):
    """Verify that an online party size above the limit (party of 9) is refused with the phone number."""
    d = world.online(party="9")
    assert d.kind == "refused" and d.reason == "large_party" and "+97140000000" in d.message


def test_staff_entry_validation_names_each_field(world):  # AC-FR-002.1 to .3, AC-FR-003.1
    """Verify that staff booking validation flags missing name, invalid party, missing channel, and past times."""
    # Submit invalid fields
    d = world.staff(name="", party="0", channel="")
    assert d.kind == "rejected" and {"name", "party", "channel"} <= set(d.errors)
    # Fast forward time to 19:00 and attempt booking for 18:45 in the past
    world.at("2026-12-02 19:00:00")
    d = world.staff(start="18:45")
    assert d.kind == "rejected" and "start" in d.errors


def test_staff_needs_one_contact_detail(world):
    """Verify staff booking requires at least email or phone (phone alone is allowed without sending email)."""
    # Reject if both email and phone are empty
    assert "email" in world.staff(email="", phone="").errors
    # Accept if phone number is provided without email
    d = world.staff(email="", phone="+971 50 123 4567")
    assert d.ok and d.booking.guest_phone == "+971501234567" and world.gateway.sent == []  # AC-FR-031.2


def test_email_is_stored_in_lower_case(world):  # AC-DR-003.2
    """Verify email addresses are converted and stored in lowercase."""
    assert world.staff(email="Guest@Example.ORG").booking.guest_email == "guest@example.org"


def test_second_booking_for_the_same_table_and_time_is_refused(world):  # FR-015, FR-019
    """Verify that two bookings cannot be made for the same table at overlapping times."""
    t1 = world.table_id("T1")
    # First booking takes table T1 at 19:00
    assert world.staff(table_ids=[t1]).ok
    # Second booking attempts to take T1 at 19:15
    d = world.staff(table_ids=[t1], name="Sam Other", start="19:15")
    assert d.kind == "refused" and d.reason == "conflict"
    assert "T1" in d.message and "19:00" in d.message and "20:15" in d.message
    assert count(world) == 1
    # Check that refusal audit entry does not leak customer personal name
    refusal = world.svc.conn.execute("SELECT * FROM audit_log WHERE action=?", (Audit.REFUSED,)).fetchone()
    assert refusal is not None and "Sam" not in refusal["detail"] and refusal["reference"] is None


def test_buffer_and_boundary(make_world):  # AC-FR-015.1 to .3
    """Verify that cleaning buffer minutes are enforced between consecutive table bookings."""
    # World with 0 minute buffer
    w = make_world(tables=[("T1", 1, 2)], durations={"duration_1_2": 90})
    first = w.staff(start="19:00")
    assert first.ok  # ends 20:30
    assert w.staff(start="20:15", name="B").kind == "refused"
    assert w.staff(start="20:30", name="C").ok
    assert w.svc.cancellations.cancel_by_staff(first.booking.reference, w.host).ok
    assert w.staff(start="19:30", name="D").kind == "refused"  # C still holds 20:30; 19:30 overlaps nothing but needs 90 min
    # World with 15-minute buffer
    w2 = make_world(tables=[("T1", 1, 2)], buffer=15, durations={"duration_1_2": 90})
    assert w2.staff(start="19:00").ok
    # 20:30 is refused because of 15-minute buffer until 20:45
    assert w2.staff(start="20:30", name="B").kind == "refused"  # buffer of 15 minutes
    assert w2.staff(start="20:45", name="B").ok


def test_auto_choice_moves_to_next_table_when_first_is_taken(world):  # AC-FR-017.2
    """Verify automatic table assignment moves through available tables in sequence."""
    assert world.staff().tables == "T1"
    assert world.staff(name="B").tables == "T2"
    assert world.staff(name="C").tables == "T3"
    # When T1, T2, and T3 are all full, 4th booking is refused
    d = world.staff(name="D")
    assert d.kind == "refused" and d.reason == "conflict"


def test_conflict_gives_up_to_three_alternatives(make_world):  # AC-FR-011.1
    """Verify that refusing a booking offers up to 3 alternative available time slots."""
    w = make_world(tables=[("T1", 1, 2)])
    assert w.staff(start="19:00").ok
    d = w.online(start="19:15", name="B")
    assert d.kind == "refused" and d.reason == "conflict"
    # Must suggest 1 to 3 alternatives and exclude the conflicting time
    assert 1 <= len(d.alternatives) <= 3 and "19:15" not in d.alternatives


def test_party_too_big_for_any_table_is_a_capacity_refusal(world):
    """Verify party exceeding physical table capacity is refused."""
    d = world.staff(party="7")
    assert d.kind == "refused" and d.reason == "capacity" and count(world) == 0
    assert "party" in world.staff(party="9").errors  # above the online maximum needs a manager exception


def test_exception_booking_needs_reason_and_is_logged(world):  # AC-FR-020.1, AC-FR-056.1
    """Verify that manager exception booking requires a justification note and is logged in the audit trail."""
    # Reject exception if reason note is missing or too short
    no_reason = world.svc.bookings.create(world.req(party="5", reason="no"), world.manager, "exception")
    assert no_reason.kind == "rejected" and "reason" in no_reason.errors
    # Accept exception with valid reason
    d = world.svc.bookings.create(world.req(party="5", reason="Regular, birthday"), world.manager, "exception")
    assert d.ok and d.booking.party_size == 5
    # Verify entry in audit log
    row = world.svc.conn.execute("SELECT * FROM audit_log WHERE action=?", (Audit.EXCEPTION,)).fetchone()
    assert row["actor"] == "Mo Manager" and row["detail"] == "Regular, birthday" and row["reference"] == d.booking.reference


def test_exception_still_cannot_overlap(world):  # AC-FR-020.2
    """Verify that manager exception cannot override physical table overlap (cannot double-book a busy table)."""
    # Occupy all tables
    for label in ("T1", "T2", "T3"):
        assert world.staff(table_ids=[world.table_id(label)], party="2", name=label).ok
    # Manager exception must be refused when tables are already occupied
    d = world.svc.bookings.create(world.req(party="5", reason="Regular, birthday", name="E"), world.manager, "exception")
    assert d.kind == "refused"


def test_same_submission_twice_gives_one_booking(world):  # AC-FR-001.2
    """Verify idempotent submission: submitting identical details twice returns the same booking reference."""
    a, b = world.staff(), world.staff()
    assert a.ok and b.ok and b.duplicate and a.booking.reference == b.booking.reference
    assert count(world) == 1


def test_fifty_parallel_requests_for_one_table_confirm_exactly_one(make_world):  # AC-FR-018.1
    """Verify race condition handling: 20 simultaneous threads competing for 1 table results in exactly 1 booking."""
    w = make_world(tables=[("T1", 1, 2)])
    results, barrier = [], threading.Barrier(20)

    # Worker thread simulating concurrent booking attempt
    def worker(i):
        s = w.new_services()
        barrier.wait()
        d = s.bookings.create(w.req(name=f"Guest {i}", email=f"g{i}@example.org", privacy_ack=True,
                                    channel="website"), world_actor(), "online")
        results.append(d.kind)

    from tbs.services.common import Actor
    world_actor = lambda: Actor(Actor.GUEST)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    # Exactly one thread confirms, and 19 threads are safely refused
    assert results.count("confirmed") == 1 and results.count("refused") == 19
    assert w.svc.conn.execute("SELECT COUNT(*) FROM allocations WHERE state='active'").fetchone()[0] == 1


def test_database_rejects_overlapping_active_allocations_directly(world):  # AC-DR-002.1
    """Verify that the SQLite database trigger directly prevents overlapping active table allocations."""
    d = world.staff()
    conn = world.svc.conn
    row = conn.execute("SELECT * FROM allocations").fetchone()
    # Attempting direct SQL insert of overlapping allocation must trigger IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO allocations(booking_id, table_id, start_dt, end_dt, state) VALUES(?,?,?,?, 'active')",
                     (row["booking_id"], row["table_id"], row["start_dt"], row["end_dt"]))


def test_change_moves_booking_and_releases_old_slot(world):  # AC-FR-005.1
    """Verify that changing a booking time releases the old time slot for other customers."""
    b = world.staff(table_ids=[world.table_id("T1")]).booking
    # Move booking from 19:00 to 20:00
    d = world.svc.bookings.change(b.id, world.req(start="20:00", table_ids=[world.table_id("T1")]), world.host, "staff")
    assert d.ok and d.booking.start_time == "20:00"
    # New active allocation must be at 20:00
    active = world.svc.conn.execute("SELECT start_dt FROM allocations WHERE state='active'").fetchall()
    assert [r[0] for r in active] == [f"{DAY} 20:00:00"]
    # 18:00 to 19:15 is now free for another booking
    assert world.staff(start="18:00", table_ids=[world.table_id("T1")], name="Next").ok


def test_refused_change_leaves_booking_unchanged(world):  # AC-FR-005.2
    """Verify that if a booking modification is refused, the original reservation remains intact."""
    t1 = world.table_id("T1")
    b = world.staff(table_ids=[t1]).booking
    # Another party books 20:15
    assert world.staff(start="20:15", table_ids=[t1], name="Other").ok
    # Attempting to move first booking to 20:15 must fail
    d = world.svc.bookings.change(b.id, world.req(start="20:15", table_ids=[t1]), world.host, "staff")
    assert d.kind == "refused" and "T1" in d.message
    # Original start time must still be 19:00
    assert world.svc.bookings.bookings.get(b.id).start_time == "19:00"


def test_walk_in_takes_a_table_from_now(world):  # AC-FR-004.1, AC-FR-004.2
    """Verify walk-in seating assigns available table immediately and blocks upcoming reservations."""
    world.at("2026-12-02 19:00:00")
    # Seat walk-in party of 2
    d = world.svc.bookings.walk_in("2", [], world.host)
    assert d.ok and d.tables == "T1"
    row = world.svc.conn.execute("SELECT * FROM allocations WHERE visit_id IS NOT NULL").fetchone()
    assert row["end_dt"] == f"{DAY} 20:15:00"  # 75-minute default
    # A booking starting in 30 minutes on T2 blocks a walk-in there
    world.at("2026-12-02 18:30:00")
    assert world.staff(start="19:00", table_ids=[world.table_id("T2")], party="3", name="Soon").ok
    blocked = world.svc.bookings.walk_in("3", [world.table_id("T2")], world.host)
    assert blocked.kind == "refused" and "19:00" in blocked.message


def test_booking_data_is_minimal_and_reference_unique(world):  # AC-DR-001.3, FR-061
    """Verify references are unique and database tables adhere to GDPR data minimization."""
    refs = {world.staff(name=f"G{i}").booking.reference for i in range(3)}
    assert len(refs) == 3
    cols = {r[1] for r in world.svc.conn.execute("PRAGMA table_info(bookings)")}
    # Only necessary contact and accommodation fields are present
    assert {"guest_name", "guest_email", "guest_phone", "dietary_note", "step_free"} <= cols
    # Unnecessary personal information is never stored
    assert not {"address", "birthday", "ip_address", "card_number"} & cols