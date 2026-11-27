"""
Command line tools: flask --app tbs <command>.

Provides terminal commands for setting up and managing the restaurant database:
- init-db: Creates the SQLite database tables
- create-account: Creates a new staff or manager account
- run-jobs: Sends pending email reminders and removes expired personal data
- seed-demo: Fills an empty database with sample tables, hours, and demo accounts
"""
# Allow type annotations before classes are defined
from __future__ import annotations

# Import secrets module to generate random passwords
import secrets

# Import click library for terminal CLI commands
import click
# Import Flask type
from flask import Flask

# Import transaction manager for database operations
from .db import transaction
# Import Role constants (Host, Manager)
from .domain import Role


def register_cli(app: Flask) -> None:
    """Register custom CLI commands with the Flask application."""

    # Define the 'flask --app tbs init-db' terminal command
    @app.cli.command("init-db")
    def init_db_command():
        """Create the tables (safe to run again)."""
        # Call services container to initialize the database connection and tables
        app.services()  # type: ignore[attr-defined]
        # Print confirmation message to the terminal
        click.echo(f"Database ready at {app.config['DATABASE']}")

    # Define the 'flask --app tbs create-account' terminal command
    @app.cli.command("create-account")
    # Prompt user for staff member's name
    @click.option("--name", prompt=True)
    # Prompt user for staff member's email
    @click.option("--email", prompt=True)
    # Prompt user for staff member's role (Host or Manager)
    @click.option("--role", type=click.Choice([Role.HOST, Role.MANAGER]), default=Role.MANAGER, show_default=True)
    # Prompt user securely for password (hidden input)
    @click.password_option()
    def create_account(name, email, role, password):
        """Create a staff account (the first manager has to be made here)."""
        # Call the account service to create the new user
        result = app.services().accounts.create(name, email, role, password)  # type: ignore[attr-defined]
        # Print the success or error message
        click.echo(result.message)
        # Print any specific validation errors
        for message in result.errors.values():
            click.echo(f"  - {message}")
        # Exit with error status code if creation failed
        if not result.ok:
            raise SystemExit(1)

    # Define the 'flask --app tbs run-jobs' terminal command
    @app.cli.command("run-jobs")
    def run_jobs():
        """Send due reminders and retries, and remove expired personal data. Safe to run from cron."""
        # Get the services container
        svc = app.services()  # type: ignore[attr-defined]
        # Send any due reminder emails
        sent = svc.notifications.process_due()
        # Delete expired customer personal data for privacy retention rules
        removed = svc.retention.remove_expired()
        # Print summary to the terminal
        click.echo(f"{sent} message(s) sent, personal data removed from {removed} booking(s).")

    # Define the 'flask --app tbs seed-demo' terminal command
    @app.cli.command("seed-demo")
    # Optional password flag for demo accounts
    @click.option("--password", default=None, help="Password for the demo accounts (random if left out).")
    def seed_demo(password):
        """Fill an empty database with sample tables, opening hours and two staff accounts."""
        # Get the services container
        svc = app.services()  # type: ignore[attr-defined]
        # If database already has tables configured, stop to prevent overwriting
        if svc.load_setup().tables:
            raise click.ClickException("The database already has tables. Demo data was not added.")
        # Generate a random password if none was provided
        password = password or secrets.token_urlsafe(12)
        # Save sample restaurant information
        svc.setup.save_info({"restaurant_name": "Demo Bistro", "contact_phone": "+97140000000",
                             "time_zone": "Asia/Dubai"})
        # Define layout of 6 sample dining tables (label, min seats, max seats)
        layout = [("T1", 1, 2), ("T2", 1, 2), ("T3", 2, 4), ("T4", 2, 4), ("T5", 4, 6), ("T6", 6, 8)]
        # Insert each table into the database
        for label, low, high in layout:
            svc.setup.save_table({"label": label, "min_seats": str(low), "max_seats": str(high)})
        # Build mapping of table labels to their generated database IDs
        by_label = {t.label: t.id for t in svc.load_setup().tables}
        # Configure combinable tables (T1 with T2, and T3 with T4)
        for a, b in (("T1", "T2"), ("T3", "T4")):
            svc.setup.save_table({"label": a, "min_seats": "1" if a == "T1" else "2",
                                  "max_seats": "2" if a == "T1" else "4", "combinable": [str(by_label[b])]},
                                 by_label[a])
        # Save Lunch operating period (12:00 to 15:00, last booking at 14:00, all days)
        svc.setup.save_period({"name": "Lunch", "days": list("0123456"), "start": "12:00", "end": "15:00",
                               "last_start": "14:00"})
        # Save Dinner operating period (18:00 to 23:00, last booking at 21:30, all days)
        svc.setup.save_period({"name": "Dinner", "days": list("0123456"), "start": "18:00", "end": "23:00",
                               "last_start": "21:30"})
        # Create sample manager account
        svc.accounts.create("Demo Manager", "manager@example.com", Role.MANAGER, password)
        # Create sample host account
        svc.accounts.create("Demo Host", "host@example.com", Role.HOST, password)
        # Print confirmation messages
        click.echo("Demo data added.")
        click.echo(f"Manager login: manager@example.com  password: {mgr_pass}")
        click.echo(f"Host login:    host@example.com     password: {host_pass}")