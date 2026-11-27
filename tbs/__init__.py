"""
Main Flask application factory and runtime initialization (tbs/__init__.py).

This file configures:
- Creating the Flask app instance and loading settings
- Database initialization and request teardown
- HTTPS enforcement, CSRF protection, and security headers
- Error handlers and Jinja template filters
- Background scheduler thread for sending email reminders and data cleanup
"""
# Allow using type hints before classes are defined
from __future__ import annotations

# Import cryptographic hash comparison for secure CSRF checking
import hmac
# Import logging library to record system errors and warnings
import logging
# Import operating system utilities for creating folders
import os
# Import cryptographically secure random generator for tokens
import secrets
# Import threading to run scheduled jobs in the background
import threading
# Import time library for sleep intervals in the scheduler
import time

# Import Flask core components for routing, requests, sessions, and aborts
from flask import Flask, abort, g, redirect, render_template, request, session
# Import ProxyFix to correctly detect HTTPS behind reverse proxies
from werkzeug.middleware.proxy_fix import ProxyFix

# Import Clock helper to get current time
from .clock import Clock
# Import configuration loader
from .config import load_config
# Import database connection and schema setup functions
from .db import connect, init_db
# Import booking Status constants
from .domain import Status
# Import Runtime container and Services manager
from .services import Runtime, Services
# Import email gateways for testing or SMTP delivery
from .services.mail import ConsoleEmailGateway, EmailGateway, SmtpEmailGateway

# Create a logger named 'tbs'
log = logging.getLogger("tbs")


def create_app(test_config: dict | None = None, gateway: EmailGateway | None = None, clock: Clock | None = None):
    """Flask application factory: builds, configures, and returns the Flask app."""
    # Create the Flask application instance
    app = Flask(__name__, instance_relative_config=True)
    # Ensure the instance directory (where SQLite db lives) exists
    os.makedirs(app.instance_path, exist_ok=True)
    # Load configuration settings from .env and environment variables
    app.config.update(load_config(app.instance_path))
    # Override settings if custom test configuration was passed
    if test_config:
        app.config.update(test_config)
    # Warn in console if developer secret key is used in production
    if app.config["SECRET_KEY"] == "dev-only-secret-change-me" and not app.config.get("TESTING"):
        log.warning("TBS_SECRET_KEY is not set. Set it before real use.")
    # If HTTPS enforcement is enabled
    if app.config["FORCE_HTTPS"]:
        # Only send session cookies over secure HTTPS connections
        app.config["SESSION_COOKIE_SECURE"] = True
        # Fix headers when running behind a proxy like Nginx
        app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)  # type: ignore[method-assign]

    # Set up email gateway if not already provided
    if gateway is None:
        # If configured for real SMTP server delivery
        if app.config["MAIL_BACKEND"] == "smtp":
            gateway = SmtpEmailGateway(
                app.config["SMTP_HOST"], 
                app.config["SMTP_PORT"], 
                app.config["SMTP_USER"],
                app.config["SMTP_PASSWORD"], 
                app.config["SMTP_STARTTLS"]
            )
        # Otherwise print/save emails to files (console mode)
        else:
            gateway = ConsoleEmailGateway(app.config["MAIL_OUTBOX"])

    # Create the process-wide Runtime container
    rt = Runtime(
        secret=app.config["SECRET_KEY"], 
        base_url=app.config["BASE_URL"], 
        sender=app.config["MAIL_SENDER"],
        clock=clock or Clock(), 
        gateway=gateway, 
        db_path=app.config["DATABASE"],
        async_email=app.config["ASYNC_EMAIL"] and not app.config.get("TESTING"),
        hourly_limit=app.config["MAIL_HOURLY_LIMIT"],
    )
    # Store runtime object in Flask app extensions
    app.extensions["tbs"] = rt

    # Connect once on startup to ensure database tables and schema are created
    boot = connect(app.config["DATABASE"])
    init_db(boot)
    boot.close()

    # Function to get or create services container for the current HTTP request
    def services() -> Services:
        """Create or return the Services container connected to SQLite for this request."""
        # Check if services object already exists in Flask's global 'g'
        if "svc" not in g:
            # Open a new SQLite connection for this request
            g.conn = connect(app.config["DATABASE"])
            # Initialize all services with the connection and runtime
            g.svc = Services(g.conn, rt)
        # Return the services container
        return g.svc

    # Attach services locator method directly to the Flask app
    app.services = services  # type: ignore[attr-defined]

    # Teardown callback called when an HTTP request finishes
    @app.teardown_appcontext
    def _close(_exc):
        """Automatically close the database connection at the end of each request."""
        # Pop the connection from request context
        conn = g.pop("conn", None)
        g.pop("svc", None)
        # If open, close connection cleanly
        if conn is not None:
            conn.close()

    # Hook that runs before every incoming HTTP request
    @app.before_request
    def _guard():
        """Enforce HTTPS and verify CSRF tokens on POST submissions."""
        # Redirect HTTP to HTTPS if FORCE_HTTPS is turned on
        if app.config["FORCE_HTTPS"] and not request.is_secure:
            return redirect(request.url.replace("http://", "https://", 1), code=301)
        # Check CSRF token on every POST request to protect against cross-site attacks
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            # Read token submitted in the form
            sent = request.form.get("csrf_token", "")
            # Verify submitted token matches token saved in session
            if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
                # Abort with 400 Bad Request if token expired or missing
                abort(400, "The form expired. Go back, reload the page and try again.")

    # Hook that runs after every HTTP request to set security headers
    @app.after_request
    def _headers(resp):
        """Add modern browser security headers to HTTP responses."""
        # Prevent browsers from MIME-type sniffing
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        # Prevent clickjacking by forbidding embedding in iframes
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # Prevent leaking full URL when navigating away
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # Content Security Policy (CSP) restricting script and style origins
        resp.headers.setdefault("Content-Security-Policy", "default-src 'self'; style-src 'self'; form-action 'self'")
        # Do not cache sensitive pages (guest booking, staff dashboard)
        if request.path.startswith(("/staff", "/cancel", "/change", "/attend", "/book")):
            resp.headers["Cache-Control"] = "no-store"
        # Enforce HTTPS across browser visits for 1 year
        if app.config["FORCE_HTTPS"]:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        # Return modified response
        return resp

    # Function to generate or retrieve current session's CSRF token
    def csrf_token() -> str:
        """Return the active CSRF token for the session, generating one if not present."""
        if "csrf" not in session:
            # Generate a secure 24-character random token
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    # Make csrf_token() accessible inside all HTML Jinja templates
    app.jinja_env.globals["csrf_token"] = csrf_token

    # Inject global variables into all Jinja templates automatically
    @app.context_processor
    def _ctx():
        """Make restaurant name, staff account, and Status constants available in all HTML templates."""
        try:
            # Fetch restaurant name from setup
            info = services().load_setup().info
        except Exception:
            # Prevent layout crash on error pages
            info = {}
        # Return global template variables
        return {
            "restaurant": info.get("restaurant_name", "Restaurant"),
            "account": g.get("account"), 
            "Status": Status
        }

    # Custom Jinja template filter for readable dates
    @app.template_filter("longdate")
    def _longdate(value: str) -> str:
        """Format a YYYY-MM-DD date string into 'Friday 28 November 2026'."""
        from datetime import datetime
        return datetime.strptime(value, "%Y-%m-%d").strftime("%A %d %B %Y")

    # Import web route blueprints
    from .web import guest, staff

    # Register guest and staff blueprints
    app.register_blueprint(guest.bp)
    app.register_blueprint(staff.bp)

    # Custom error handlers for common HTTP status codes
    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def _error(err):
        """Render the custom friendly error.html page."""
        return render_template("error.html", error=err), err.code

    # Register command line CLI commands (e.g. flask seed-demo)
    from .cli import register_cli
    register_cli(app)

    # Return the fully configured Flask application
    return app


def start_scheduler(app: Flask, interval_seconds: int = 30) -> threading.Thread | None:
    """
    Start a background worker thread to process due reminder emails and daily GDPR cleanup.
    
    Runs continuously every interval_seconds.
    """
    # Don't run background scheduler if disabled in config
    if not app.config["SCHEDULER_ENABLED"]:
        return None
    # Access runtime configuration
    rt: Runtime = app.extensions["tbs"]

    # Background loop function
    def loop() -> None:
        """Repeatedly checks for due reminder emails and retention cleanup."""
        # Connect to SQLite for the worker thread
        conn = connect(rt.db_path)
        # Initialize services for background thread
        svc = Services(conn, rt)
        while True:
            try:
                # Send out any due reminder emails
                svc.notifications.process_due()
                # Run GDPR data cleanup once a day
                if svc.retention.maintenance_due():
                    svc.retention.remove_expired()
            except Exception:
                # Log any errors without crashing the thread
                log.exception("scheduled job failed")
            # Sleep until next check
            time.sleep(interval_seconds)

    # Spawn daemon thread so it terminates when the main server stops
    thread = threading.Thread(target=loop, name="tbs-scheduler", daemon=True)
    # Start thread
    thread.start()
    # Return thread handle
    return thread