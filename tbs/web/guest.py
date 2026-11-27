"""
Guest web pages and public endpoints.

Handles public guest actions:
- Searching table availability
- Submitting booking details
- Confirming new reservations
- Cancelling, changing, or confirming attendance via secure email links
"""
# Allow type hints before classes are defined
from __future__ import annotations

# Import datetime and timedelta to calculate dates and booking cutoff times
from datetime import datetime, timedelta

# Import Flask components for routes, templates, redirects, and JSON responses
from flask import Blueprint, jsonify, redirect, render_template, request, url_for

# Import standard date format (YYYY-MM-DD) and email link purpose constants
from ..domain import D_FMT, LinkPurpose
# Import booking channel and request container
from ..services.booking_service import ONLINE, BookingRequest
# Import Actor to identify guest actions
from ..services.common import Actor
# Import svc helper to get service instances
from . import svc

# Create a Flask Blueprint for guest routes
bp = Blueprint("guest", __name__)


def _today(setup) -> str:
    """Get today's date formatted as YYYY-MM-DD in the restaurant's timezone."""
    # Convert current time to string
    return svc().now(setup).strftime(D_FMT)


def _booking_request(form) -> BookingRequest:
    """Extract and build a BookingRequest object from submitted HTML form data."""
    # Read and clean all guest booking fields
    return BookingRequest(
        date=form.get("date", "").strip(), 
        start=form.get("start", "").strip(), 
        party=form.get("party", "").strip(),
        name=form.get("name", ""), 
        email=form.get("email", ""), 
        phone=form.get("phone", ""),
        step_free=form.get("step_free") == "on", 
        dietary=form.get("dietary", ""),
        privacy_ack=form.get("privacy") == "on"
    )


@bp.route("/")
def home():
    """Redirect website root URL to the table booking page."""
    # Redirect user to the booking route
    return redirect(url_for("guest.book"))


@bp.route("/book")
def book():
    """Display the guest table search page."""
    # Access services container
    s = svc()
    # Load restaurant setup settings
    setup = s.load_setup()
    # Get current time in restaurant timezone
    now = s.now(setup)
    # Read date parameter from URL query string
    day = request.args.get("date", "").strip()
    # Read party size parameter from URL query string
    party = request.args.get("party", "").strip()
    # Search for available times if user entered date or party size
    result = s.availability.search(day, party, setup, now) if (day or party) else None
    # Render the search template with available results
    return render_template(
        "guest/book.html", 
        setup=setup, 
        day=day or now.strftime(D_FMT), 
        party=party or "2",
        result=result, 
        searched=result is not None, 
        today=now.strftime(D_FMT)
    )


@bp.route("/api/availability")
def api_availability():
    """API endpoint called by JavaScript to fetch available times without page reload."""
    # Access services container
    s = svc()
    # Load restaurant setup
    setup = s.load_setup()
    # Search for available table times
    r = s.availability.search(
        request.args.get("date", "").strip(), 
        request.args.get("party", "").strip(),
        setup, 
        s.now(setup)
    )
    # Return available times and messages as JSON
    return jsonify(times=r.times, message=r.message, reason=r.reason)


@bp.route("/book/details")
def details():
    """Display the guest contact details form for the chosen date, time, and party size."""
    # Load restaurant settings
    setup = svc().load_setup()
    # Render details form passing through chosen date and time from query parameters
    return render_template("guest/details.html", setup=setup, form=request.args, errors={})


@bp.route("/book/confirm", methods=["POST"])
def confirm():
    """Process guest booking submission and reserve the table."""
    # Access services container
    s = svc()
    # Try creating the booking via online channel
    decision = s.bookings.create(_booking_request(request.form), Actor(Actor.GUEST), ONLINE)
    # Load restaurant settings
    setup = s.load_setup()
    # If form had validation errors (e.g. missing name or invalid email)
    if decision.kind == "rejected":
        # Re-render details form showing validation error messages (HTTP 422)
        return render_template("guest/details.html", setup=setup, form=request.form, errors=decision.errors), 422
    # If booking was refused (e.g. table was taken or restaurant closed)
    if decision.kind == "refused":
        # Render refusal explanation page (HTTP 409 Conflict)
        return render_template("guest/refused.html", setup=setup, decision=decision, form=request.form), 409
    # If booking succeeded, render confirmation page
    return render_template("guest/confirmed.html", setup=setup, decision=decision)


def _link_context(token: str, purpose: str):
    """Helper to validate an email link security token and retrieve the associated booking."""
    # Access services container
    s = svc()
    # Load restaurant settings
    setup = s.load_setup()
    # Resolve and verify cancellation or attendance link token
    booking = s.cancellations.resolve_link(token, purpose, s.now(setup))
    # Return setup and booking record
    return setup, booking


@bp.route("/cancel/<token>", methods=["GET", "POST"])
def cancel(token: str):
    """Allow a guest to cancel their reservation using the link sent in their confirmation email."""
    # Access services container
    s = svc()
    # Verify token and find booking
    setup, booking = _link_context(token, LinkPurpose.CANCEL)
    # If token is invalid or expired, show 404 error page
    if booking is None:
        return render_template("guest/link_invalid.html", setup=setup), 404
    # When guest clicks 'Confirm Cancellation'
    if request.method == "POST":
        # Execute cancellation
        result = s.cancellations.cancel_by_link(token)
        # Show cancellation success page
        return render_template("guest/cancelled.html", setup=setup, result=result, booking=booking)
    # On GET request, show cancellation confirmation prompt
    return render_template("guest/cancel.html", setup=setup, booking=booking, token=token)


@bp.route("/attend/<token>", methods=["GET", "POST"])
def attend(token: str):
    """Allow a guest to confirm they are attending using their reminder email link."""
    # Access services container
    s = svc()
    # Verify token and find booking
    setup, booking = _link_context(token, LinkPurpose.ATTEND)
    # If token is invalid or expired, show 404 error page
    if booking is None:
        return render_template("guest/link_invalid.html", setup=setup), 404
    # When guest clicks 'Confirm Attendance'
    if request.method == "POST":
        # Record attendance confirmation
        result = s.cancellations.confirm_attendance(token)
        # Show attendance recorded page
        return render_template("guest/attended.html", setup=setup, result=result, booking=booking)
    # On GET request, show attendance confirmation prompt
    return render_template("guest/attend.html", setup=setup, booking=booking, token=token)


@bp.route("/change/<token>", methods=["GET", "POST"])
def change(token: str):
    """Allow a guest to modify their booking time or party size before the cutoff deadline."""
    # Access services container
    s = svc()
    # Verify token and retrieve booking
    setup, booking = _link_context(token, LinkPurpose.CHANGE)
    # If token is invalid or expired, show error
    if booking is None:
        return render_template("guest/link_invalid.html", setup=setup), 404
    # Get current restaurant time
    now = s.now(setup)
    # Check if the change cutoff window has passed
    cutoff_passed = now > booking.start_dt - timedelta(minutes=setup.values["cutoff_minutes"])
    # If cutoff passed, show late change disallowed page
    if cutoff_passed:
        return render_template("guest/change_late.html", setup=setup, booking=booking)
    # When guest submits new booking time or party size
    if request.method == "POST":
        # Build booking request from form
        req = BookingRequest(
            date=request.form.get("date", "").strip(), 
            start=request.form.get("start", "").strip(),
            party=request.form.get("party", "").strip()
        )
        # Attempt to change booking
        decision = s.bookings.change(booking.id, req, Actor(Actor.GUEST), ONLINE)
        # If change succeeded, show success page
        if decision.ok:
            return render_template("guest/changed.html", setup=setup, decision=decision)
        # If refused or invalid, re-render change form with error messages
        return render_template(
            "guest/change.html", 
            setup=setup, 
            booking=booking, 
            token=token, 
            decision=decision,
            form=request.form, 
            times=[], 
            searched=False
        ), (409 if decision.kind == "refused" else 422)
    # For GET request, prepopulate current date and party size
    day = request.args.get("date", booking.booking_date)
    party = request.args.get("party", str(booking.party_size))
    times, searched = [], "date" in request.args
    # If user searched for other times on this date
    if searched:
        try:
            # Validate date format
            datetime.strptime(day, D_FMT)
            # Find alternative start times excluding current booking's table hold
            times = s.availability.start_times(setup, day, int(party), now, exclude_booking_id=booking.id) \
                if 1 <= int(party) <= setup.values["online_max_party"] and day not in setup.closures else []
        except ValueError:
            times = []
    # Render the change booking form
    return render_template(
        "guest/change.html", 
        setup=setup, 
        booking=booking, 
        token=token, 
        decision=None,
        form={"date": day, "party": party}, 
        times=times, 
        searched=searched
    )