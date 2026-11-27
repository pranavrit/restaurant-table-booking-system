"""
Cancellation, attendance, outcomes (processes 4.0 and 6.0).

Tests:
- Guest self-cancellation via secure email link
- Cancellation cutoffs and late cancellation tracking
- Confirming attendance via reminder email link
- Staff attendance tracking (Arrived, Seated, No-Show)
- Grace period enforcement before marking No-Show
- Manager outcome corrections and audit logging
"""
# Import datetime for time comparisons
from datetime import datetime

# Import booking Status constants
from tbs.domain import Status
# Import secure token generator
from tbs.repositories import make_token

# Import standard test date
from conftest import DAY


def token(world, ref, purpose):
    """Helper to generate expected link token for a booking reference and purpose."""
    return make_token("test-secret", ref, purpose)


def book_at_19(world, **kw):
    """Helper to create a standard online booking at 19:00."""
    return world.online(**kw).booking


def test_cancel_link_before_cutoff_releases_the_table(world):  # AC-FR-038.1
    """Verify that cancelling via email link before cutoff marks status Cancelled and frees the table."""
    b = book_at_19(world)
    world.at(f"{DAY} 17:00:00")  # exactly 120 minutes before start
    r = world.svc.cancellations.cancel_by_link(token(world, b.reference, "cancel"))
    assert r.ok
    # Status updated to Cancelled
    assert world.svc.bookings.bookings.get(b.id).status == Status.CANCELLED
    # Active table allocation released
    assert world.svc.conn.execute("SELECT COUNT(*) FROM allocations WHERE state='active'").fetchone()[0] == 0
    # Cancellation confirmation email sent
    assert any("cancelled" in m.subject for m in world.gateway.sent)  # AC-FR-035.1
    # Table T1 is immediately re-bookable
    assert world.staff(table_ids=[world.table_id("T1")], name="Rebook").ok


def test_cancel_link_one_second_after_cutoff_changes_nothing(world):  # AC-FR-038.2, AC-FR-039.1
    """Verify that guest self-cancellation after cutoff is refused and provides restaurant phone number."""
    b = book_at_19(world)
    world.at(f"{DAY} 17:00:01")  # 1 second after 120-minute cutoff
    r = world.svc.cancellations.cancel_by_link(token(world, b.reference, "cancel"))
    assert not r.ok and r.data["reason"] == "late" and "+97140000000" in r.message
    # Booking remains Confirmed
    assert world.svc.bookings.bookings.get(b.id).status == Status.CONFIRMED


def test_bad_links_all_look_the_same_and_leak_nothing(world):  # AC-FR-042.1, AC-FR-042.2
    """Verify that invalid or reused tokens return uniform error messages without leaking guest information."""
    b = book_at_19(world)
    svc = world.svc.cancellations
    # Test blank, corrupt, wrong purpose, and wrong token inputs
    messages = {svc.cancel_by_link(t).message for t in ("", "x" * 200, "deadbeef", token(world, b.reference, "attend"))}
    assert len(messages) == 1
    # Successfully cancel with valid token
    ok = token(world, b.reference, "cancel")
    assert svc.cancel_by_link(ok).ok
    # Second use of token returns the same uniform invalid message
    again = svc.cancel_by_link(ok)
    assert not again.ok and again.message in messages and b.guest_name not in again.message


def test_link_after_the_booking_started_is_invalid(world):
    """Verify that attendance and cancellation links expire once booking time has passed."""
    b = book_at_19(world)
    world.at(f"{DAY} 19:05:00")
    assert not world.svc.cancellations.confirm_attendance(token(world, b.reference, "attend")).ok


def test_attendance_link_marks_the_booking(world):  # AC-FR-034.1
    """Verify that clicking attendance link sets attendance_confirmed_at timestamp."""
    b = book_at_19(world)
    assert world.svc.cancellations.confirm_attendance(token(world, b.reference, "attend")).ok
    assert world.svc.bookings.bookings.get(b.id).attendance_confirmed_at is not None


def test_staff_late_cancellation_is_marked(world):  # AC-FR-040.1, AC-FR-040.2
    """Verify staff cancellations past cutoff are flagged as late cancellations."""
    late = world.staff().booking
    early = world.staff(name="Early", start="19:30").booking
    world.at(f"{DAY} 17:30:00")
    assert world.svc.cancellations.cancel_by_staff(late.reference, world.host).data["late"] is True
    world.at(f"{DAY} 17:15:00")
    # 19:30 booking: cutoff is 17:30, so 17:15 is before it
    assert world.svc.cancellations.cancel_by_staff(early.reference, world.host).data["late"] is False
    assert world.svc.bookings.bookings.get(late.id).late_cancel
    assert not world.svc.bookings.bookings.get(early.id).late_cancel


def test_a_seated_booking_cannot_be_cancelled(world):  # AC-DR-001.1
    """Verify that once a booking is marked Seated, it cannot be cancelled."""
    b = world.staff().booking
    world.at(f"{DAY} 19:00:00")
    assert world.svc.outcomes.mark_seated(b.reference, world.host).ok
    assert not world.svc.cancellations.cancel_by_staff(b.reference, world.host).ok


def test_no_show_only_after_the_grace_period(world):  # AC-FR-046.1, AC-FR-046.2
    """Verify that a booking can only be marked No-Show after the grace period (15 minutes) has elapsed."""
    b = world.staff().booking
    # At 19:14 (14 minutes after start), No-Show is rejected
    world.at(f"{DAY} 19:14:00")
    r = world.svc.outcomes.mark_no_show(b.reference, world.host)
    assert not r.ok and "19:15" in r.message
    # At 19:15 (15 minutes after start), No-Show is accepted
    world.at(f"{DAY} 19:15:00")
    assert world.svc.outcomes.mark_no_show(b.reference, world.host).ok
    # Table T1 is now released and re-bookable
    assert world.staff(start="19:15", table_ids=[world.table_id("T1")], name="Walk").ok  # table rebookable


def test_arrived_then_seated_records_a_visit(world):  # AC-FR-044.1, AC-FR-045.1
    """Verify transition from Arrived to Seated creates a visit record with arrival timestamp."""
    b = world.staff().booking
    world.at(f"{DAY} 19:02:00")
    assert world.svc.outcomes.mark_arrived(b.reference, world.host).ok
    assert world.svc.outcomes.mark_seated(b.reference, world.host).ok
    visit = world.svc.conn.execute("SELECT * FROM visits WHERE booking_id=?", (b.id,)).fetchone()
    assert visit["arrival"] == f"{DAY} 19:02:00"
    assert not world.svc.outcomes.mark_arrived(b.reference, world.host).ok  # DR-001: no going back


def test_outcome_missing_list(world):  # AC-FR-047.1, AC-FR-047.2
    """Verify that bookings past their grace period without an outcome appear in outcome_missing()."""
    b = world.staff().booking
    world.at(f"{DAY} 19:15:00")
    assert world.svc.outcomes.outcome_missing() == []
    # 1 minute past grace period (19:16), booking is flagged as missing an outcome
    world.at(f"{DAY} 19:16:00")
    assert [x.reference for x in world.svc.outcomes.outcome_missing()] == [b.reference]
    # Marking seated removes it from missing list
    world.svc.outcomes.mark_seated(b.reference, world.host)
    assert world.svc.outcomes.outcome_missing() == []


def test_manager_correction_logged_and_conflict_checked(world):  # AC-FR-048.1, AC-FR-048.2
    """Verify manager correction is recorded in audit log and prevented if tables were given away."""
    t1 = world.table_id("T1")
    b = world.staff(table_ids=[t1]).booking
    world.at(f"{DAY} 19:20:00")
    world.svc.outcomes.mark_no_show(b.reference, world.host)
    # Manager corrects status to Seated
    assert world.svc.outcomes.correct(b.reference, "Seated", world.manager).ok
    row = world.svc.conn.execute("SELECT detail FROM audit_log WHERE action='correction'").fetchone()
    assert row["detail"] == "No-show -> Seated"
    # A second booking whose table was re-used blocks a correction
    c = world.staff(start="20:15", table_ids=[t1], name="Next").booking
    world.at(f"{DAY} 20:30:00")
    world.svc.outcomes.mark_no_show(c.reference, world.host)
    d = world.staff(start="20:30", table_ids=[t1], name="Third", date=DAY)
    assert d.ok
    r = world.svc.outcomes.correct(c.reference, "Confirmed", world.manager)
    assert not r.ok and "T1" in r.message
    assert world.svc.bookings.bookings.get(c.id).status == Status.NO_SHOW


def test_correction_window_is_today_or_yesterday(world):
    """Verify that outcome corrections are only permitted for today or yesterday."""
    b = world.staff().booking
    world.at("2026-12-05 10:00:00")
    assert not world.svc.outcomes.correct(b.reference, "Seated", world.manager).ok


def test_day_list_shows_marks_and_walk_ins_in_time_order(world):  # AC-FR-043.1, AC-FR-037.1, AC-FR-012.1
    """Verify daily bookings list shows reservations, walk-ins, and special needs in chronological order."""
    world.staff(email="", phone="+971501234567", name="Phone Only", start="20:00", step_free=True, dietary="nuts")
    world.staff(name="With Mail", start="19:00")
    world.at(f"{DAY} 19:30:00")
    world.svc.bookings.walk_in("2", [], world.host)
    rows = world.svc.outcomes.day_list(DAY)
    assert [r.start for r in rows] == ["19:00", "19:30", "20:00"]
    phone_only = rows[2]
    # Check indicators for no email, step-free access, and dietary notes
    assert phone_only.no_email_mark and phone_only.booking.step_free and phone_only.booking.dietary_note == "nuts"
    assert not rows[0].no_email_mark and rows[1].kind == "walkin"
    assert world.svc.outcomes.day_list("2026-12-09") == []