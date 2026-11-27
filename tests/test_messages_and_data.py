"""Messages (process 5.0), setup (1.0), reports (7.0), retention and accounts (8.0)."""
# Import datetime and timedelta to simulate time intervals in tests
from datetime import datetime, timedelta

# Import pytest testing framework
import pytest

# Import Status constants
from tbs.domain import Status
# Import token generator for guest links
from tbs.repositories import make_token
# Import mock email gateway
from tbs.services.mail import RecordingEmailGateway

# Import standard booking date from conftest
from conftest import DAY


# ------------------------------------------------------------------ reminders and retries
def reminders(world):
    """Helper to fetch all queued reminder messages from the database."""
    return world.svc.conn.execute("SELECT * FROM messages WHERE type='reminder'").fetchall()


def test_reminder_is_scheduled_at_the_lead_time_and_sent_once(world):  # AC-FR-032.1, AC-FR-032.2
    """Verify reminder email is scheduled 24 hours before booking and sent exactly once when due."""
    b = world.staff().booking
    # For a booking at 19:00 on Dec 2, reminder is scheduled for 19:00 on Dec 1 (24 hours prior)
    assert [r["scheduled_for"] for r in reminders(world)] == ["2026-12-01 19:00:00"]
    # Advance clock past scheduled time
    world.at("2026-12-01 19:10:00")
    # First execution sends the reminder
    assert world.svc.notifications.process_due() == 1
    # Second execution sends 0 messages (does not re-send)
    assert world.svc.notifications.process_due() == 0
    mails = [m for m in world.gateway.sent if m.subject.startswith("Reminder")]
    # Verify reminder email contains attendance link, cancel link, and booking reference
    assert len(mails) == 1 and "/attend/" in mails[0].body and "/cancel/" in mails[0].body and b.reference in mails[0].body


def test_no_reminder_for_late_bookings_or_missing_e_mail(world):  # AC-FR-033.2, AC-FR-031.2
    """Verify no reminder is scheduled for same-day bookings made inside the 24-hour window, or bookings without email."""
    # Booking made 5 hours before start time (inside the 24h reminder window)
    world.at(f"{DAY} 14:00:00")  # 5 hours before a 19:00 start
    world.staff()
    assert reminders(world) == []
    # Booking made with phone number only (no email address)
    world.at("2026-12-01 10:00:00")
    world.staff(email="", phone="+971501234567", name="Phone", start="20:00")
    assert reminders(world) == []


def test_no_reminder_for_a_cancelled_booking(world):  # AC-FR-033.1
    """Verify that cancelling a booking deletes any pending queued reminder emails."""
    b = world.staff().booking
    world.svc.cancellations.cancel_by_staff(b.reference, world.host)
    # Reminder must be deleted from queue
    assert reminders(world) == []
    world.at("2026-12-01 20:00:00")
    world.svc.notifications.process_due()
    # No reminder emails are sent
    assert not [m for m in world.gateway.sent if m.subject.startswith("Reminder")]


def test_failed_message_is_retried_three_times_then_marked_failed(world):  # AC-FR-036.1, AC-IF-004
    """Verify email delivery failures are retried up to 3 times before being marked permanently Failed."""
    # Simulate email server failure
    world.gateway.fail = True
    b = world.staff().booking
    row = lambda: world.svc.conn.execute("SELECT * FROM messages WHERE type='confirmation'").fetchone()
    assert row()["state"] == "Queued" and row()["attempts"] == 1
    # Retry 2 and 3 after 5-minute intervals
    for expected in (2, 3):
        world.now += timedelta(minutes=5)
        world.svc.notifications.process_due()
        assert row()["attempts"] == expected and row()["state"] == "Queued"
    # 4th failure marks the message as permanently 'Failed'
    world.now += timedelta(minutes=5)
    world.svc.notifications.process_due()
    assert row()["state"] == "Failed" and row()["attempts"] == 4
    # Subsequent runs do not retry failed message
    world.now += timedelta(minutes=30)
    world.svc.notifications.process_due()
    assert row()["attempts"] == 4
    # Host day list highlights that email delivery failed
    rows = world.svc.outcomes.day_list(DAY)
    assert rows[0].message_failed


def test_retry_that_succeeds_clears_the_mark(world):  # AC-FR-036.2
    """Verify that a successful retry marks the message Sent and clears the failure warning."""
    world.gateway.fail = True
    world.staff()
    world.now += timedelta(minutes=5)
    world.svc.notifications.process_due()
    # Fix the email gateway
    world.gateway.fail = False
    world.now += timedelta(minutes=5)
    world.svc.notifications.process_due()
    # Status is updated to Sent
    assert world.svc.conn.execute("SELECT state FROM messages WHERE type='confirmation'").fetchone()[0] == "Sent"
    assert not world.svc.outcomes.day_list(DAY)[0].message_failed


def test_messages_hold_no_text_or_address(world):  # AC-DR-006.1
    """Verify that messages table does not store email body text or recipient addresses directly (GDPR minimization)."""
    world.staff()
    cols = {r[1] for r in world.svc.conn.execute("PRAGMA table_info(messages)")}
    assert cols == {"id", "booking_id", "type", "scheduled_for", "state", "attempts", "last_change"}


def test_hourly_send_limit_queues_the_rest_in_order(tmp_path):  # AC-CON-002.1
    """Verify hourly email sending rate limits are enforced and excess emails stay queued in FIFO order."""
    from conftest import World
    w = World(tmp_path).seed()
    w.rt.hourly_limit = 2
    # Create 3 bookings
    w.staff(name="A"); w.staff(name="B"); w.staff(name="C")
    # Only 2 emails sent during the first hour
    assert len(w.gateway.sent) == 2
    # Advance 1 hour
    w.now += timedelta(hours=1, minutes=1)
    w.svc.notifications.process_due()
    # 3rd email is now sent
    assert len(w.gateway.sent) == 3 and w.gateway.sent[2].body.startswith("Hello C")


def test_guest_links_are_stored_as_hashes_only(world):  # NFR-013
    """Verify raw security tokens are never stored in the database, only SHA-256 hashes."""
    b = world.staff().booking
    tok = make_token("test-secret", b.reference, "cancel")
    hashes = [r[0] for r in world.svc.conn.execute("SELECT token_hash FROM guest_links")]
    # Plaintext token must not be in the database
    assert tok not in hashes and len(hashes) == 3


# ------------------------------------------------------------------ setup
def test_out_of_range_settings_save_nothing(world):  # AC-FR-024.1, AC-FR-025.1, AC-FR-030.1
    """Verify that invalid setting values are rejected without modifying current settings."""
    from tbs.domain import DEFAULTS
    values = {k: str(v) for k, v in DEFAULTS.items()}
    # Pass out-of-range values
    values.update(grace_minutes="61", online_max_party="25", retention_days="400", duration_1_2="10", slot_minutes="20")
    r = world.svc.setup.save_settings(values)
    assert not r.ok and {"grace_minutes", "online_max_party", "retention_days", "duration_1_2", "slot_minutes"} <= set(r.errors)
    # Original value retained
    assert world.svc.load_setup().values["grace_minutes"] == 15
    # Valid values are saved
    values.update(grace_minutes="60", online_max_party="20", retention_days="365", duration_1_2="30", slot_minutes="30")
    assert world.svc.setup.save_settings(values).ok
    assert world.svc.load_setup().values["slot_minutes"] == 30


def test_defaults_match_the_srs(tmp_path):  # AC-DR-007.1
    """Verify factory default settings match all project specification requirements."""
    from conftest import World
    v = World(tmp_path).svc.load_setup().values
    assert v == {"grace_minutes": 15, "cutoff_minutes": 120, "buffer_minutes": 0, "slot_minutes": 15,
                 "online_max_party": 8, "horizon_days": 60, "lead_minutes": 60, "reminder_hours": 24,
                 "retention_days": 30, "duration_1_2": 75, "duration_3_4": 90, "duration_5_6": 105,
                 "duration_7_plus": 120}


def test_table_rules(world):  # AC-FR-021.1 to .3
    """Verify table validation rules: unique labels, min <= max seats, and symmetric combination pairings."""
    s = world.svc.setup
    # Duplicate label rejected
    assert "label" in s.save_table({"label": "t1", "min_seats": "1", "max_seats": "2"}).errors
    # min seats > max seats rejected
    assert "max_seats" in s.save_table({"label": "X", "min_seats": "5", "max_seats": "4"}).errors
    t1, t2 = world.table_id("T1"), world.table_id("T2")
    # Setting T1 combinable with T2 symmetrically updates T2
    assert s.save_table({"label": "T1", "min_seats": "1", "max_seats": "2", "combinable": [str(t2)]}, t1).ok
    assert t1 in world.svc.load_setup().table(t2).combinable  # symmetric
    # Removing combination from T1 symmetrically updates T2
    assert s.save_table({"label": "T1", "min_seats": "1", "max_seats": "2", "combinable": []}, t1).ok
    assert t1 not in world.svc.load_setup().table(t2).combinable  # AC-DR-004.1


def test_service_period_rules(world):  # AC-FR-022.2
    """Verify service period validation: last start time cannot be after the end time."""
    r = world.svc.setup.save_period({"name": "Late", "days": ["0"], "start": "18:00", "end": "23:00", "last_start": "23:30"})
    assert not r.ok and "last_start" in r.errors


def test_cannot_remove_a_table_or_period_in_use(world):  # AC-FR-029.1
    """Verify that dining tables or service periods with upcoming reservations cannot be deleted."""
    b = world.staff(table_ids=[world.table_id("T3")]).booking
    # Deleting table T3 is rejected while it has an active booking
    r = world.svc.setup.remove_table(world.table_id("T3"))
    assert not r.ok and b.reference in r.message
    assert world.svc.load_setup().table(world.table_id("T3")) is not None
    # Deleting the active period is rejected
    period = world.svc.load_setup().periods[0]
    assert not world.svc.setup.remove_period(period.id).ok
    # Table T2 without active bookings can be removed cleanly
    assert world.svc.setup.remove_table(world.table_id("T2")).ok


def test_closing_a_date_keeps_existing_bookings(world):  # AC-FR-027.1, AC-FR-027.2
    """Verify closing a date keeps existing bookings confirmed and prevents new bookings from being made."""
    world.staff(); world.staff(name="B")
    # Add closure date to calendar
    r = world.svc.setup.add_closure(DAY)
    assert r.data["existing"] == 2
    # Existing bookings remain confirmed
    assert all(b.status == Status.CONFIRMED for b in world.svc.bookings.bookings.for_date(DAY))
    # New booking on this closed date is rejected
    assert "date" in world.staff(name="C").errors


def test_changed_duration_does_not_move_existing_bookings(world):  # AC-FR-028.1
    """Verify changing dining duration only affects future bookings and leaves existing table allocations unchanged."""
    world.staff()
    from tbs.domain import DEFAULTS
    v = {k: str(x) for k, x in DEFAULTS.items()}
    # Change duration to 120 minutes
    v["duration_1_2"] = "120"
    assert world.svc.setup.save_settings(v).ok
    # Existing booking keeps original 75-minute duration (19:00 to 20:15)
    assert world.svc.conn.execute("SELECT end_dt FROM allocations").fetchone()[0] == f"{DAY} 20:15:00"
    # New booking receives updated 120-minute duration (21:00 to 23:00)
    world.staff(name="New", start="21:00")
    ends = sorted(r[0] for r in world.svc.conn.execute("SELECT end_dt FROM allocations"))
    assert f"{DAY} 23:00:00" in ends


# ------------------------------------------------------------------ reports
def test_report_counts_rates_and_no_ranking(world):  # AC-FR-051.1, AC-FR-052.1, AC-FR-052.2, AC-FR-054.1
    """Verify monthly reports calculate accurate attendance breakdowns, no-show rates, and outcome shares."""
    # Empty date range returns 'no data'
    empty = world.svc.reports.summary("2026-12-01", "2026-12-31").data["report"]
    assert empty.no_show_rate == "no data" and empty.outcome_share == "no data"
    # Setup test bookings
    a = world.staff(name="A", start="18:00").booking
    b = world.staff(name="B", start="18:00").booking
    c = world.staff(name="C", start="18:00").booking
    d = world.staff(name="D", start="19:30", table_ids=[world.table_id("T1")]).booking
    world.at(f"{DAY} 18:20:00")
    world.svc.outcomes.mark_seated(a.reference, world.host)
    world.svc.outcomes.mark_no_show(b.reference, world.host)
    world.svc.cancellations.cancel_by_staff(c.reference, world.host)  # 18:20 is after the 16:00 cutoff: late
    world.at(f"{DAY} 22:00:00")
    # Generate report
    r = world.svc.reports.summary(DAY, DAY).data["report"]
    assert r.counts["Seated"] == 1 and r.counts["No-show"] == 1 and r.counts["Cancelled late"] == 1
    assert r.counts["Confirmed without outcome"] == 1
    assert r.no_show_rate == "25.0 percent" and "1 no-show out of 4" in r.no_show_detail
    assert r.outcome_share == "75 percent"
    # Date ranges longer than 1 year are rejected
    assert not world.svc.reports.summary("2026-01-01", "2027-02-05").ok  # AC-FR-051.2
    assert world.svc.reports.summary("2026-01-01", "2026-12-31").ok


def test_refusals_are_counted(world):
    """Verify refused booking attempts due to table conflicts are counted in management reports."""
    t1 = world.table_id("T1")
    world.staff(table_ids=[t1]); world.staff(table_ids=[t1], name="B")
    assert world.svc.reports.summary(DAY, "2026-12-31").data["report"].refused_conflicts == 0
    r = world.svc.reports.summary("2026-12-01", "2026-12-31").data["report"]
    assert r.refused_conflicts == 1


def test_exception_log_lists_four_fields(world):  # AC-FR-056.1
    """Verify exception log reports date, actor, reason, and reference code for manager overrides."""
    world.svc.bookings.create(world.req(party="5", reason="Regular, birthday"), world.manager, "exception")
    rows = world.svc.reports.exception_log("2026-12-01", "2026-12-31").data["entries"]
    assert len(rows) == 1 and set(rows[0]) == {"date", "actor", "reason", "reference"}


# ------------------------------------------------------------------ retention
def test_personal_data_removed_after_the_retention_period(world):  # AC-FR-062.1, AC-FR-062.2, AC-DR-010.1/2
    """Verify customer personal data is permanently deleted after retention period (30 days) while preserving stats."""
    old = world.staff(dietary="no nuts", step_free=True).booking
    world.at("2026-12-02 12:00:00")
    young = world.staff(date="2026-12-10", name="Later").booking
    # Advance to 31 days past first booking date
    world.at("2027-01-02 10:00:00")  # 31 days after the first booking date
    assert world.svc.retention.remove_expired() == 1
    row = world.svc.conn.execute("SELECT * FROM bookings WHERE id=?", (old.id,)).fetchone()
    # Personal info is erased to NULL
    assert row["guest_name"] is None and row["guest_email"] is None and row["guest_phone"] is None
    # Statistical data (party size, date) remains for reports
    assert row["dietary_note"] is None and row["party_size"] == 2 and row["booking_date"] == DAY
    # Recent booking still has personal details intact
    assert world.svc.bookings.bookings.get(young.id).guest_name == "Later"
    assert world.svc.reports.summary("2026-12-01", "2026-12-31").data["report"].counts["Confirmed without outcome"] == 2
    assert world.svc.conn.execute("SELECT COUNT(*) FROM guest_links WHERE booking_id=?", (old.id,)).fetchone()[0] == 0


def test_booking_dated_29_days_ago_keeps_its_data(world):
    """Verify that a booking younger than retention cutoff (29 days ago) is not purged."""
    b = world.staff().booking
    world.at("2026-12-31 10:00:00")
    assert world.svc.retention.remove_expired() == 0
    assert world.svc.bookings.bookings.get(b.id).guest_name == "Alex Guest"


def test_audit_entries_older_than_12_months_go(world):  # AC-DR-008.1
    """Verify audit log entries older than 12 months are purged."""
    world.svc.conn.execute("INSERT INTO audit_log(at, actor, action, reference, detail) VALUES('2025-11-01 10:00:00','x','created',NULL,'')")
    world.svc.conn.execute("INSERT INTO audit_log(at, actor, action, reference, detail) VALUES('2026-01-15 10:00:00','x','created',NULL,'')")
    world.svc.retention.remove_expired()
    # 2025 entry is removed, 2026 entry remains
    assert [r[0] for r in world.svc.conn.execute("SELECT at FROM audit_log")] == ["2026-01-15 10:00:00"]


def test_delete_on_request_removes_every_booking_of_that_address(world):  # AC-FR-063.1, AC-FR-063.2
    """Verify GDPR right to erasure deletes or cancels all bookings belonging to that email address."""
    world.at("2026-12-01 10:00:00")
    for day in ("2026-12-02", "2026-12-03"):
        world.staff(date=day, email="guest@example.org", name="G")
    # Requesting deletion without confirming cancellation asks for confirmation
    r = world.svc.retention.delete_for_email("Guest@Example.org", world.manager)
    assert not r.ok and r.data["needs_confirmation"]  # AC-FR-064.1: declined means nothing removed
    assert world.svc.bookings.bookings.by_email("guest@example.org")
    # Deletion with confirmation cancels future bookings and erases personal details
    r = world.svc.retention.delete_for_email("guest@example.org", world.manager, confirm_cancel=True)  # AC-FR-064.2
    assert r.ok and r.data["count"] == 2
    assert all(b.status == Status.CANCELLED and b.guest_name is None for b in
               world.svc.bookings.bookings.in_range("2026-12-01", "2026-12-31"))
    assert world.svc.conn.execute("SELECT COUNT(*) FROM allocations WHERE state='active'").fetchone()[0] == 0
    assert world.svc.retention.delete_for_email("nobody@example.org", world.manager).data["count"] == 0


# ------------------------------------------------------------------ accounts
def test_account_rules(world):  # AC-DR-009.1, AC-FR-060.1
    """Verify staff account rules: duplicate emails rejected, short passwords rejected, cannot disable last manager."""
    a = world.svc.accounts
    assert a.create("Mo", "mo@example.org", "Manager", "long-enough-pw").ok
    # Duplicate email rejected (case-insensitive)
    assert "email" in a.create("Mo 2", "MO@example.org", "Host", "long-enough-pw").errors
    # Password shorter than 8 characters rejected
    assert "password" in a.create("Short", "s@example.org", "Host", "short").errors
    mo = a.accounts.by_email("mo@example.org")
    # Disabling the sole active manager is prevented
    assert not a.set_active(mo["id"], False).ok  # last active manager
    # Creating a second manager allows disabling the first
    assert a.create("Ann", "ann@example.org", "Manager", "long-enough-pw").ok
    assert a.set_active(mo["id"], False).ok


def test_sign_in_messages_lockout_and_reset(world):  # AC-FR-057.2, AC-FR-058.1, AC-FR-058.2
    """Verify account lockout after 5 consecutive failed passwords, and automatic unlock after 15 minutes."""
    a = world.svc.accounts
    a.create("Hana", "hana@example.org", "Host", "correct-horse-battery")
    # Error message is identical for unknown email and wrong password to prevent user enumeration
    _, unknown = a.sign_in("nobody@example.org", "whatever")
    _, wrong = a.sign_in("hana@example.org", "wrong")
    assert unknown == wrong
    # 4 wrong attempts followed by correct password resets failure counter
    for _ in range(3):
        a.sign_in("hana@example.org", "wrong")
    assert a.sign_in("hana@example.org", "correct-horse-battery")[0] is not None  # 4 wrong then right: reset
    # 5 wrong attempts locks account
    for _ in range(5):
        a.sign_in("hana@example.org", "wrong")
    assert a.sign_in("hana@example.org", "correct-horse-battery")[0] is None  # locked
    # After 16 minutes, account unlocks automatically
    world.now += timedelta(minutes=16)
    assert a.sign_in("hana@example.org", "correct-horse-battery")[0] is not None


def test_permissions_by_role(world):  # AC-FR-059.1, AC-FR-059.2
    """Verify role-based access control: Hosts have daily operations; Managers have administrative privileges."""
    a = world.svc.accounts
    # Manager-only actions
    for action in ("setup", "reports", "booking.exception", "outcome.correct", "accounts", "guestdata.delete", "exceptions.log"):
        assert not a.authorize("Host", action) and a.authorize("Manager", action)
    # Shared host actions
    for action in ("booking.create", "booking.change", "booking.cancel", "walkin", "daylist", "outcome.mark"):
        assert a.authorize("Host", action) and a.authorize("Manager", action)
    assert not a.authorize(None, "daylist")