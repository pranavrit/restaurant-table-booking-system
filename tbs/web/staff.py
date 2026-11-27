"""
Staff web pages and dashboard controllers.

Handles internal restaurant operations:
- Staff login and logout
- Daily bookings view (day list)
- Creating and changing bookings (phone/walk-in/exceptions)
- Marking attendance (arrived, seated, no-show) and correcting mistakes
- Seating walk-in parties
- Manager restaurant setup (hours, tables, settings, closures)
- Business reports and exception logs
- Managing staff user accounts
- Guest data privacy and deletion requests (GDPR)
"""
# Allow using type hints before classes are defined
from __future__ import annotations

# Import Flask tools for routing, templates, flash alerts, and sessions
from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for

# Import domain constants for channels, date format, roles, settings, and booking status
from ..domain import (
    Channel,
    D_FMT,
    Role,
    SETTING_SPECS,
    Status,
)
# Import booking constants and request container
from ..services.booking_service import EXCEPTION, STAFF, BookingRequest
# Import web helpers: current user actor, route guard decorator, and service locator
from . import current_actor, staff_required, svc

# Create Flask Blueprint for all staff pages with the /staff URL prefix
bp = Blueprint("staff", __name__, url_prefix="/staff")

# List of weekday names in order
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _safe_next(target: str | None) -> str | None:
    """Validate redirect URL after login to prevent open-redirect security vulnerabilities."""
    # Ensure redirect URL stays inside /staff and doesn't point to external domains
    return target if target and target.startswith("/staff") and not target.startswith("//") else None


@bp.route("/login", methods=["GET", "POST"])
def login():
    """Handle staff login page and credential verification."""
    # Access services container
    s = svc()
    # Placeholder for error message
    message = ""
    # When user submits login form
    if request.method == "POST":
        # Check email and password against database
        acct, message = s.accounts.sign_in(request.form.get("email", ""), request.form.get("password", ""))
        # If login was successful
        if acct is not None:
            # Clear any old session data
            session.clear()
            # Store logged-in account ID in cookie session
            session["account_id"] = acct["id"]
            # Keep session cookie active across browser restarts
            session.permanent = True
            # Redirect to originally requested page or default to staff day view
            return redirect(_safe_next(request.args.get("next")) or url_for("staff.day"))
    # Render login form with 401 Unauthorized status if password was wrong
    return render_template("staff/login.html", message=message), (401 if message else 200)


@bp.route("/logout", methods=["POST"])
def logout():
    """Log out the current staff member and clear their session."""
    # Clear session cookie data
    session.clear()
    # Redirect back to login page
    return redirect(url_for("staff.login"))


@bp.route("/")
@staff_required("daylist")
def index():
    """Redirect /staff root directly to the daily bookings list."""
    # Redirect to day view
    return redirect(url_for("staff.day"))


@bp.route("/day")
@staff_required("daylist")
def day():
    """Display the bookings list for a specific date (defaults to today)."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Get current time in restaurant timezone
    now = s.now(setup)
    # Read requested date or default to today's date
    chosen = request.args.get("date", now.strftime(D_FMT))
    try:
        # Validate that date matches YYYY-MM-DD
        from datetime import datetime
        datetime.strptime(chosen, D_FMT)
    except ValueError:
        # Fall back to today if date format was invalid
        chosen = now.strftime(D_FMT)
    # Render day view with booking rows, late arrival warnings, and restaurant hours
    return render_template(
        "staff/day.html", 
        setup=setup, 
        day=chosen, 
        rows=s.outcomes.day_list(chosen),
        missing=s.outcomes.outcome_missing(), 
        closed=chosen in setup.closures,
        grace=setup.values["grace_minutes"], 
        now=now
    )


# ------------------------------------------------------------------
# BOOKING CREATION AND MODIFICATION
# ------------------------------------------------------------------

def _entry_request(form, mode_exception: bool) -> BookingRequest:
    """Extract staff booking form fields into a BookingRequest object."""
    # Parse form inputs into structured request
    return BookingRequest(
        date=form.get("date", "").strip(), 
        start=form.get("start", "").strip(), 
        party=form.get("party", "").strip(),
        name=form.get("name", ""), 
        email=form.get("email", ""), 
        phone=form.get("phone", ""),
        step_free=form.get("step_free") == "on", 
        dietary=form.get("dietary", ""),
        channel=form.get("channel", ""), 
        reason=form.get("reason", "") if mode_exception else "",
        table_ids=[int(t) for t in form.getlist("tables") if t.isdigit()]
    )


@bp.route("/booking/new", methods=["GET", "POST"])
@staff_required("booking.create")
def booking_new():
    """Create a new reservation manually (e.g. over phone, in person, or manager exception)."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Default variables
    form, errors, decision = request.args, {}, None
    # When form is submitted
    if request.method == "POST":
        # Check if staff checked the manager exception override checkbox
        wants_exception = request.form.get("exception") == "on"
        # Only managers are allowed to override capacity limits
        if wants_exception and g.account["role"] != Role.MANAGER:
            return render_template("error.html", error=type("E", (), {
                "code": 403, "name": "Not permitted", "description": "Only a manager can submit exception bookings."})()), 403
        # Select booking channel mode
        mode = EXCEPTION if wants_exception else STAFF
        # Attempt to create the booking
        decision = s.bookings.create(_entry_request(request.form, wants_exception), current_actor(), mode)
        form = request.form
        # If booking was created successfully
        if decision.ok:
            # Show success alert banner
            flash(("Booking already recorded" if decision.duplicate else "Booking confirmed")
                  + f": {decision.booking.reference} at table {decision.tables}.", "ok")
            # Redirect to booking details screen
            return redirect(url_for("staff.booking_view", reference=decision.booking.reference))
        # Store validation error messages if booking was rejected
        errors = decision.errors
    # Render new booking form
    return render_template(
        "staff/booking_form.html", 
        setup=setup, 
        form=form, 
        errors=errors, 
        decision=decision,
        channels=Channel.STAFF, 
        editing=None, 
        default_date=s.now(setup).strftime(D_FMT)
    )


@bp.route("/booking/<reference>")
@staff_required("daylist")
def booking_view(reference: str):
    """View full details of a single booking, including assigned tables and email audit log."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Look up booking by reference code
    b = s.bookings.bookings.by_reference(reference)
    # If booking does not exist, return 404
    if b is None:
        return render_template("error.html", error=type("E", (), {
            "code": 404, "name": "Not found", "description": "No booking has that reference."})()), 404
    # Fetch assigned tables for this booking
    allocs = s.bookings.allocs.for_booking(b.id)
    # Fetch sent notification emails for this booking
    messages = s.bookings.notifier.messages.for_booking(b.id)
    # Render booking detail page
    return render_template(
        "staff/booking.html", 
        setup=setup, 
        b=b, 
        allocs=allocs, 
        messages=messages,
        tables=s.bookings.allocs.tables_label_for_booking(b.id),
        now=s.now(setup)
    )


@bp.route("/booking/<reference>/change", methods=["GET", "POST"])
@staff_required("booking.change")
def booking_change(reference: str):
    """Change the date, time, party size, or assigned tables of an existing booking."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Find existing booking by reference
    b = s.bookings.bookings.by_reference(reference)
    # Only active confirmed bookings can be modified
    if b is None or b.status != Status.CONFIRMED:
        flash("Only a Confirmed booking can be changed.", "error")
        return redirect(url_for("staff.day"))
    decision, errors = None, {}
    # Pre-populate form with existing booking values
    form = {"date": b.booking_date, "start": b.start_time, "party": b.party_size}
    # When changes are submitted
    if request.method == "POST":
        # Check if staff requested manager exception override
        wants_exception = request.form.get("exception") == "on"
        # Only managers can submit exception changes
        if wants_exception and g.account["role"] != Role.MANAGER:
            flash("Only a manager can submit exception bookings.", "error")
            return redirect(url_for("staff.booking_view", reference=reference))
        # Build change request
        req = _entry_request(request.form, wants_exception)
        # Attempt to modify the booking
        decision = s.bookings.change(b.id, req, current_actor(), EXCEPTION if wants_exception else STAFF)
        form = request.form
        # If change succeeded
        if decision.ok:
            flash(f"Booking changed. Table {decision.tables}.", "ok")
            return redirect(url_for("staff.booking_view", reference=reference))
        # Keep validation errors if change failed
        errors = decision.errors
    # Render booking modification form
    return render_template(
        "staff/booking_form.html", 
        setup=setup, 
        form=form, 
        errors=errors, 
        decision=decision,
        channels=Channel.STAFF, 
        editing=b, 
        default_date=b.booking_date
    )


@bp.route("/booking/<reference>/cancel", methods=["POST"])
@staff_required("booking.cancel")
def booking_cancel(reference: str):
    """Cancel a booking on behalf of a guest."""
    # Execute cancellation through cancellation service
    result = svc().cancellations.cancel_by_staff(reference, current_actor())
    # Display result message
    flash(result.message, "ok" if result.ok else "error")
    # Redirect back to booking view
    return redirect(url_for("staff.booking_view", reference=reference))


@bp.route("/booking/<reference>/mark/<outcome>", methods=["POST"])
@staff_required("outcome.mark")
def booking_mark(reference: str, outcome: str):
    """Mark a booking's attendance status (arrived, seated, or no-show)."""
    # Access outcome service
    o = svc().outcomes
    # Map valid outcome actions to service methods
    actions = {"arrived": o.mark_arrived, "seated": o.mark_seated, "no-show": o.mark_no_show}
    # Ignore invalid actions
    if outcome not in actions:
        return redirect(url_for("staff.day"))
    # Execute the status update
    result = actions[outcome](reference, current_actor())
    # Display result message
    flash(result.message, "ok" if result.ok else "error")
    # Redirect back to previous page or default to day view
    return redirect(request.form.get("back") if _safe_next(request.form.get("back")) else url_for("staff.day"))


@bp.route("/booking/<reference>/correct", methods=["POST"])
@staff_required("outcome.correct")
def booking_correct(reference: str):
    """Fix a mistaken attendance status (e.g. marked No-Show by accident)."""
    # Update status to corrected value
    result = svc().outcomes.correct(reference, request.form.get("status", ""), current_actor())
    # Display result alert
    flash(result.message, "ok" if result.ok else "error")
    # Redirect back to booking view
    return redirect(url_for("staff.booking_view", reference=reference))


@bp.route("/walkin", methods=["POST"])
@staff_required("walkin")
def walkin():
    """Immediately seat an unscheduled walk-in party at an available table."""
    # Parse selected table IDs from form
    tables = [int(t) for t in request.form.getlist("tables") if t.isdigit()]
    # Record walk-in booking and seat them right away
    decision = svc().bookings.walk_in(request.form.get("party", ""), tables, current_actor())
    # Show success or error message
    if decision.ok:
        flash(f"Walk-in seated at table {decision.tables}.", "ok")
    else:
        flash(decision.message or "; ".join(decision.errors.values()), "error")
    # Return to staff dashboard
    return redirect(url_for("staff.day"))


# ------------------------------------------------------------------
# RESTAURANT SETUP AND CONFIGURATION (MANAGER ONLY)
# ------------------------------------------------------------------

@bp.route("/setup")
@staff_required("setup")
def setup_page():
    """Display the manager configuration panel (restaurant info, hours, tables, closures)."""
    # Access services container
    s = svc()
    # Load current restaurant configuration
    setup = s.load_setup()
    # Count how many confirmed bookings exist on each closed date
    counts = {d: len([b for b in s.bookings.bookings.for_date(d) if b.status == Status.CONFIRMED])
              for d in sorted(setup.closures)}
    # Render setup management template
    return render_template(
        "staff/setup.html", 
        setup=setup, 
        specs=SETTING_SPECS, 
        days=DAYS, 
        errors={}, 
        form={}, 
        closure_counts=counts
    )


def _setup_response(result, section: str, extra_errors=None):
    """Helper to return consistent redirect or validation error response after updating setup."""
    # If update succeeded
    if result.ok:
        # Show success message
        flash(result.message, "ok")
        # Jump directly back to the edited section anchor
        return redirect(url_for("staff.setup_page") + f"#{section}")
    # If update had validation errors
    s = svc()
    setup = s.load_setup()
    counts = {d: 0 for d in setup.closures}
    # Show error banner
    flash(result.message, "error")
    # Re-render setup page with field validation errors (HTTP 422)
    return render_template(
        "staff/setup.html", 
        setup=setup, 
        specs=SETTING_SPECS, 
        days=DAYS, 
        errors=result.errors,
        form=request.form, 
        closure_counts=counts
    ), 422


@bp.route("/setup/info", methods=["POST"])
@staff_required("setup")
def setup_info():
    """Save restaurant general info (name, address, telephone, timezone)."""
    # Save info and redirect back to #info section
    return _setup_response(svc().setup.save_info(request.form.to_dict()), "info")


@bp.route("/setup/settings", methods=["POST"])
@staff_required("setup")
def setup_settings():
    """Save policy thresholds (max party size, booking cutoff minutes, grace period)."""
    # Save settings and redirect back to #settings section
    return _setup_response(svc().setup.save_settings(request.form.to_dict()), "settings")


@bp.route("/setup/table", methods=["POST"])
@staff_required("setup")
def setup_table():
    """Add a new dining table or edit an existing table's seats and combinable options."""
    # Extract table specifications
    raw = {
        "label": request.form.get("label", ""), 
        "min_seats": request.form.get("min_seats", ""),
        "max_seats": request.form.get("max_seats", ""), 
        "combinable": request.form.getlist("combinable")
    }
    table_id = request.form.get("table_id")
    # Save table and redirect back to #tables section
    return _setup_response(
        svc().setup.save_table(raw, int(table_id) if table_id and table_id.isdigit() else None),
        "tables"
    )


@bp.route("/setup/table/<int:table_id>/remove", methods=["POST"])
@staff_required("setup")
def setup_table_remove(table_id: int):
    """Delete a table from the restaurant floor plan."""
    # Remove table and return to #tables section
    return _setup_response(svc().setup.remove_table(table_id), "tables")


@bp.route("/setup/period", methods=["POST"])
@staff_required("setup")
def setup_period():
    """Add or edit an operating service period (e.g. Lunch or Dinner hours)."""
    # Extract service period schedule
    raw = {
        "name": request.form.get("name", ""), 
        "days": request.form.getlist("days"),
        "start": request.form.get("start", ""), 
        "end": request.form.get("end", ""),
        "last_start": request.form.get("last_start", "")
    }
    period_id = request.form.get("period_id")
    # Save service period and redirect to #periods section
    return _setup_response(
        svc().setup.save_period(raw, int(period_id) if period_id and period_id.isdigit() else None),
        "periods"
    )


@bp.route("/setup/period/<int:period_id>/remove", methods=["POST"])
@staff_required("setup")
def setup_period_remove(period_id: int):
    """Delete an operating service period."""
    # Remove period and return to #periods section
    return _setup_response(svc().setup.remove_period(period_id), "periods")


@bp.route("/setup/closure", methods=["POST"])
@staff_required("setup")
def setup_closure():
    """Add or remove an ad-hoc closure date (e.g. holiday or maintenance day)."""
    # If request is to remove an existing closure date
    if request.form.get("remove"):
        return _setup_response(svc().setup.remove_closure(request.form["remove"]), "closures")
    # Otherwise add a new closure date
    return _setup_response(svc().setup.add_closure(request.form.get("day", "")), "closures")


# ------------------------------------------------------------------
# PERFORMANCE REPORTS AND EXCEPTION LOGS (MANAGER ONLY)
# ------------------------------------------------------------------

@bp.route("/reports")
@staff_required("reports")
def reports():
    """Generate business report: total covers, table turnover, and attendance breakdown."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Get current time
    now = s.now(setup)
    # Default date range: from 1st of current month to today
    first = request.args.get("first", now.replace(day=1).strftime(D_FMT))
    last = request.args.get("last", now.strftime(D_FMT))
    # Calculate report statistics
    result = s.reports.summary(first, last)
    # Render report template
    return render_template("staff/reports.html", first=first, last=last, result=result)


@bp.route("/exceptions")
@staff_required("exceptions.log")
def exceptions():
    """View the audit log of all manager override bookings."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Get current time
    now = s.now(setup)
    # Default range: 1st of month to today
    first = request.args.get("first", now.replace(day=1).strftime(D_FMT))
    last = request.args.get("last", now.strftime(D_FMT))
    # Fetch exception log records
    return render_template("staff/exceptions.html", first=first, last=last, result=s.reports.exception_log(first, last))


# ------------------------------------------------------------------
# STAFF USER ACCOUNTS AND GUEST DATA PRIVACY (MANAGER ONLY)
# ------------------------------------------------------------------

@bp.route("/accounts", methods=["GET", "POST"])
@staff_required("accounts")
def accounts():
    """Create, enable, or disable staff and host user accounts."""
    # Access services container
    s = svc()
    errors: dict = {}
    # When an account management action is submitted
    if request.method == "POST":
        action = request.form.get("action")
        # Action: Create a new staff account
        if action == "create":
            result = s.accounts.create(
                request.form.get("name", ""), 
                request.form.get("email", ""),
                request.form.get("role", ""), 
                request.form.get("password", "")
            )
            # Show success or error alert
            flash(result.message, "ok" if result.ok else "error")
            if not result.ok:
                errors = result.errors
            else:
                return redirect(url_for("staff.accounts"))
        # Action: Enable or disable an account
        elif action in ("disable", "enable") and request.form.get("account_id", "").isdigit():
            result = s.accounts.set_active(int(request.form["account_id"]), action == "enable")
            flash(result.message, "ok" if result.ok else "error")
            return redirect(url_for("staff.accounts"))
    # Render account list
    return render_template("staff/accounts.html", rows=s.accounts.accounts.all(), errors=errors, form=request.form)


@bp.route("/guest-data", methods=["GET", "POST"])
@staff_required("guestdata.delete")
def guest_data():
    """Anonymize or erase a guest's contact records upon GDPR erasure request."""
    # Access services container
    s = svc()
    result = None
    # When deletion is submitted
    if request.method == "POST":
        # Delete or anonymize customer records matching email
        result = s.retention.delete_for_email(
            request.form.get("email", ""), 
            current_actor(),
            confirm_cancel=request.form.get("confirm") == "yes"
        )
    # Render guest privacy management page
    return render_template("staff/guest_data.html", result=result, email=request.form.get("email", ""))