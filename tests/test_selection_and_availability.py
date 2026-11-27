"""
Unit tests for table selection and availability search algorithms (AC-FR-007, AC-FR-016, AC-FR-017).
"""
# Import timedelta for duration math
from datetime import timedelta

# Import Table domain model
from tbs.domain import Table
# Import table selection algorithm and fit check
from tbs.services.selection import TableSelector, set_fits

# Import standard test booking date from conftest
from conftest import DAY


def tables():
    """Helper to create sample dining tables for unit testing."""
    t1, t2, t3 = Table(1, "T1", 1, 2), Table(2, "T2", 2, 4), Table(3, "T3", 2, 4)
    return t1, t2, t3


def test_picks_fewest_total_max_seats_then_lowest_label():  # AC-FR-017.1, AC-FR-017.2
    """Verify algorithm picks table with best fit first (T1 over T2 for party of 2), then lowest alphabetical label."""
    t1, t2, t3 = tables()
    # Party of 2 gets T1 (max seats 2) instead of larger T2 (max seats 4)
    assert [t.label for t in TableSelector.select(2, [t1, t2, t3])] == ["T1"]
    # Party of 3 gets T2 because T2 has lower alphabetical label than T3
    assert [t.label for t in TableSelector.select(3, [t2, t3])] == ["T2"]
    # Party of 3 gets T3 when T2 is unavailable
    assert [t.label for t in TableSelector.select(3, [t3])] == ["T3"]


def test_combines_only_tables_marked_combinable():  # AC-FR-016.1, AC-FR-016.2
    """Verify two tables are only combined if they have mutual combinable permission."""
    # Tables T1 and T2 are marked combinable with each other
    a, b = Table(1, "T1", 2, 4, {2}), Table(2, "T2", 2, 4, {1})
    # Party of 7 fits at combined tables T1 + T2
    assert sorted(t.label for t in TableSelector.select(7, [a, b])) == ["T1", "T2"]
    # Remove combinability link
    a.combinable.clear(); b.combinable.clear()
    # When not combinable, party of 7 cannot be accommodated
    assert TableSelector.select(7, [a, b]) is None


def test_big_table_is_not_used_for_a_small_party():  # AC-FR-016.3
    """Verify that a party smaller than table minimum seats is rejected (no 2-person booking at an 8-person table)."""
    assert TableSelector.select(2, [Table(1, "B1", 6, 8)]) is None


def test_exception_may_exceed_table_maximum():
    """Verify that manager exception mode allows exceeding the table's maximum seat limit."""
    t = Table(1, "T1", 2, 4)
    # Normal mode rejects 5 guests at a 4-person table
    assert TableSelector.select(5, [t]) is None
    # Manager exception mode permits seating 5 guests at table T1
    assert [x.label for x in TableSelector.select(5, [t], exception=True)] == ["T1"]
    # Regular set_fits check still recognizes party exceeds standard capacity
    assert not set_fits([t], 5)


def test_lists_only_slots_on_grid_inside_period_and_with_capacity(world):
    """Verify availability search returns only valid time slots within service hours."""
    s = world.svc
    result = s.availability.search(DAY, 2, s.load_setup(), world.now)
    # First slot is Dinner opening (18:00), last slot is last allowable start (21:30)
    assert result.times[0] == "18:00" and result.times[-1] == "21:30"
    # Slots outside operating window must not appear
    assert "21:45" not in result.times and "17:45" not in result.times
    # All slots must align with 15-minute grid intervals
    assert all(int(t[3:]) % 15 == 0 for t in result.times)


def test_a_booked_only_table_hides_overlapping_start_times(make_world):  # AC-FR-007.1
    """Verify that an existing booking blocks that table for the entire duration of the meal."""
    # Seed world with only 1 table and 90-minute dining duration
    w = make_world(tables=[("T1", 1, 2)], durations={"duration_1_2": 90})
    # Book table at 19:00
    assert w.staff(start="19:00").ok
    # Search for available times
    times = w.svc.availability.search(DAY, 2, w.svc.load_setup(), w.now).times
    # Times during the 90-minute meal (19:00 to 20:15) must be hidden
    assert not any("19:00" <= t <= "20:15" for t in times)
    # Times after the 90-minute meal (20:30 onwards) must be available
    assert "20:30" in times


def test_closed_date_lists_nothing(world):  # AC-FR-007.2
    """Verify that dates marked closed return an empty slot list with reason 'closed'."""
    # Mark the date as a closure date
    world.svc.setup.add_closure(DAY)
    r = world.svc.availability.search(DAY, 2, world.svc.load_setup(), world.now)
    assert r.times == [] and r.reason == "closed"


def test_minimum_lead_time(world):  # AC-FR-007.3
    """Verify that slots sooner than the online minimum lead time (60 min) are not offered."""
    # Set current time to 17:30
    world.at("2026-12-02 17:30:00")
    times = world.svc.availability.search(DAY, 2, world.svc.load_setup(), world.now).times
    # 18:00 is only 30 mins away (less than 60 min lead time), so it must be hidden
    assert "18:00" not in times and "18:30" in times


def test_party_above_online_maximum_gets_the_phone_number(world):  # AC-FR-010.1
    """Verify that parties exceeding maximum online size are advised to call the restaurant."""
    # Search with party of 9 (default online maximum is 8)
    r = world.svc.availability.search(DAY, 9, world.svc.load_setup(), world.now)
    # Times must be empty and message must include telephone number
    assert r.times == [] and r.reason == "large_party" and "+97140000000" in r.message
    # Party of 8 is allowed to book online
    assert world.svc.availability.search(DAY, 8, world.svc.load_setup(), world.now).reason in ("ok", "full")


def test_online_booking_unavailable_until_set_up(tmp_path):  # AC-FR-014.1
    """Verify that booking is unavailable if restaurant setup is incomplete."""
    from conftest import World
    # Create unconfigured world without tables or hours
    w = World(tmp_path)
    r = w.svc.availability.search(DAY, 2, w.svc.load_setup(), w.now)
    assert r.times == [] and r.reason == "unavailable"
    assert w.online().kind == "refused"


def test_horizon_and_past_dates(world):
    """Verify dates in the past or beyond the 60-day booking horizon are rejected."""
    s = world.svc
    setup = s.load_setup()
    # Past date returns 'past'
    assert s.availability.search("2026-11-30", 2, setup, world.now).reason == "past"
    # Date 61 days ahead returns 'horizon'
    far = (world.now + timedelta(days=61)).strftime("%Y-%m-%d")
    assert s.availability.search(far, 2, setup, world.now).reason == "horizon"