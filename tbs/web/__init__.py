"""
Web layer helpers and access control.

This file provides helper functions for web routes:
- svc(): Gets the active Services container for the current request
- current_actor(): Identifies the logged-in staff member
- staff_required(): Protects staff web pages by requiring login and checking user roles
"""
# Allow type annotations before classes are defined
from __future__ import annotations

# Import wraps to keep original function name and docstrings when decorating
from functools import wraps

# Import Flask web utilities for request handling, templates, redirects, and sessions
from flask import current_app, g, redirect, render_template, request, session, url_for

# Import role permission checking rule
from ..domain import role_may
# Import Actor class to track who is making changes
from ..services.common import Actor


def svc():
    """Retrieve the shared Services container attached to the current Flask application."""
    # Call the services() factory method on the Flask app
    return current_app.services()  # type: ignore[attr-defined]


def current_actor() -> Actor:
    """Create an Actor representing the currently logged-in staff user."""
    # Return an Actor with the staff account's name and role from Flask global context
    return Actor(g.account["name"], g.account["role"])


def staff_required(action: str):
    """
    Decorator that protects staff views.
    
    1. Checks if the user is logged in with an active account.
    2. Checks if their role is allowed to perform the requested action.
    """
    # Define decorator accepting the view function
    def decorator(view):
        # Preserve original view function properties
        @wraps(view)
        def wrapped(*args, **kwargs):
            # Get the logged-in staff account ID from the session cookie
            account_id = session.get("account_id")
            # Fetch the account record from the database if an ID is present
            row = svc().accounts.accounts.get(account_id) if account_id else None
            # If account does not exist or has been disabled
            if row is None or not row["active"]:
                # Clear the invalid account ID from the session
                session.pop("account_id", None)
                # Redirect to staff login page (remembering current URL to return after login)
                return redirect(url_for("staff.login", next=request.full_path if request.method == "GET" else None))
            # Store account details in Flask's global 'g' object for this request
            g.account = row
            # Verify if this user's role has permission for this specific action
            if not role_may(row["role"], action):
                # Return HTTP 403 Forbidden error page if role is not allowed
                return render_template("error.html", error=_Forbidden()), 403
            # Allow the request to proceed to the view function
            return view(*args, **kwargs)

        # Return the wrapped view function
        return wrapped

    # Return the decorator
    return decorator


class _Forbidden:
    """Simple error object passed to the error template when access is denied."""
    # HTTP status code
    code = 403
    # Short error title
    name = "Not permitted"
    # Friendly explanation message
    description = "Your role does not allow this action."