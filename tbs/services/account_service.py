"""
Handles staff accounts, sign-in, and account security.
Checks passwords using secure hashing, locks accounts after 5 wrong attempts,
and enforces permissions for Host and Manager roles.
"""

# Allows modern Python typing
from __future__ import annotations

# Database connection type
import sqlite3
# Date and time manipulation tools
from datetime import datetime, timedelta

# Password security tools: generate secure hash and verify typed password
from werkzeug.security import check_password_hash, generate_password_hash

# Database transaction context manager
from ..db import transaction
# Role definitions, role permission checker, and email validator
from ..domain import Role, role_may, valid_email
# Staff accounts database repository
from ..repositories import AccountRepository
# Standard result object
from .common import Result

# Maximum failed password attempts before locking an account
MAX_FAILURES = 5
# Duration in minutes an account remains locked after reaching max failures
LOCK_MINUTES = 15
# Minimum required password length for security
MIN_PASSWORD = 10
# Generic error message so attackers cannot guess if email or password was wrong
GENERIC_FAILURE = "The e-mail address or password is not correct."
# Dummy hash used to balance timing attacks when an unknown email is submitted
_DUMMY_HASH = generate_password_hash("not-a-real-password")


class AccountService:
    """Manages staff login, password checks, and account creation."""

    def __init__(self, conn: sqlite3.Connection, clock, tz_getter):
        """Saves database connection, clock, and timezone getter function."""
        self.conn = conn                                      # SQLite database connection
        self.clock = clock                                    # System clock abstraction
        self.tz_getter = tz_getter                            # Function returning restaurant timezone string
        self.accounts = AccountRepository(conn)               # Repository for staff_accounts table

    def _now(self) -> datetime:
        """Helper that returns the current time in the restaurant's timezone."""
        return self.clock.now(self.tz_getter())

    def sign_in(self, email: str, password: str):
        """
        Validates login credentials.
        Returns the account row on success, or None with a generic error message on failure.
        """
        # Get current localized timestamp
        now = self._now()
        # Run inside database transaction
        with transaction(self.conn):
            # Look up staff account by email
            acct = self.accounts.by_email(email or "")
            # If account does not exist, run fake password check (prevents timing attacks)
            if acct is None:
                check_password_hash(_DUMMY_HASH, password or "")
                return None, GENERIC_FAILURE
            # If account has been disabled by manager, refuse login
            if not acct["active"]:
                return None, GENERIC_FAILURE
            # If account is locked due to 5 failed attempts, check if lock has expired
            if acct["locked_until"] and now < datetime.strptime(acct["locked_until"], "%Y-%m-%d %H:%M:%S"):
                return None, "This account is locked for a while after repeated failed sign-ins. Try again later."
            # Check if the entered password matches the stored password hash
            if check_password_hash(acct["password_hash"], password or ""):
                # Password correct: reset failed count back to zero
                self.accounts.reset_failures(acct["id"])
                # Return account data and empty error message
                return acct, ""
            # Password was wrong: increase failure count
            failures = acct["failed_count"] + 1
            # If failed 5 times, lock the account for 15 minutes
            if failures >= MAX_FAILURES:
                self.accounts.record_failure(acct["id"], 0, now + timedelta(minutes=LOCK_MINUTES))
            else:
                # Otherwise, just record the new failure count
                self.accounts.record_failure(acct["id"], failures, None)
            # Return failure with generic message
            return None, GENERIC_FAILURE

    def authorize(self, role: str | None, action: str) -> bool:
        """Checks if a staff role is permitted to perform the requested action."""
        return role_may(role, action)

    def create(self, name: str, email: str, role: str, password: str) -> Result:
        """
        Creates a new staff account after validating name, email, role, and password.
        Hashes password with salted hash before storing in the database.
        """
        # Container for field validation errors
        errors: dict[str, str] = {}
        # Clean up input strings
        name, email = (name or "").strip(), (email or "").strip().lower()
        # Name must be between 1 and 100 characters
        if not 1 <= len(name) <= 100:
            errors["name"] = "Name must be 1 to 100 characters."
        # Email must be valid
        if not valid_email(email):
            errors["email"] = "Enter a valid e-mail address."
        # Role must be either 'Host' or 'Manager'
        if role not in (Role.HOST, Role.MANAGER):
            errors["role"] = "Choose Host or Manager."
        # Password must be at least 10 characters long
        if len(password or "") < MIN_PASSWORD:
            errors["password"] = f"Password must have at least {MIN_PASSWORD} characters."
        # If any validation errors exist, stop and return them
        if errors:
            return Result.fail("The account was not created.", errors)
        # Run inside database transaction
        with transaction(self.conn):
            # Check if an account already exists with this email address
            if self.accounts.by_email(email):
                return Result.fail("The account was not created.", {"email": "An account with this e-mail exists."})
            # Save account with securely hashed password
            self.accounts.insert(name, email, role, generate_password_hash(password))
        # Return success confirmation
        return Result.success(f"Account for {name} created.")

    def set_active(self, account_id: int, active: bool) -> Result:
        """Enables or disables an account. Refuses to disable the last remaining manager."""
        with transaction(self.conn):
            # Fetch the target account
            acct = self.accounts.get(account_id)
            if acct is None:
                return Result.fail("That account does not exist.")
            # Prevent locking out the system: cannot disable the last active manager account
            if not active and acct["role"] == Role.MANAGER and acct["active"] and self.accounts.active_managers() <= 1:
                return Result.fail("The last active manager account cannot be disabled.")
            # Update the account status
            self.accounts.set_active(account_id, active)
        # Return success message
        return Result.success("Account enabled." if active else "Account disabled.")