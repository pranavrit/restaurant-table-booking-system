"""
Configuration Loader (tbs/config.py).

Reads application configuration from environment variables (prefixed with TBS_).
Sets defaults for database paths, email delivery, and session security.
"""
# Allow using type hints before classes are defined
from __future__ import annotations

# Import os to read environment variables and system paths
import os


def _flag(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable like '1', 'true', 'yes', or 'on'."""
    # Check if the environment variable value means True
    return os.environ.get(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


def load_config(instance_path: str) -> dict:
    """Build and return the dictionary of application configuration settings."""
    return {
        # Secret key used for signing session cookies and cancellation tokens
        "SECRET_KEY": os.environ.get("TBS_SECRET_KEY", "dev-only-secret-change-me"),
        # File path to the SQLite database
        "DATABASE": os.environ.get("TBS_DATABASE", os.path.join(instance_path, "tbs.sqlite3")),
        # Base URL of the website used in email links
        "BASE_URL": os.environ.get("TBS_BASE_URL", "http://localhost:5000"),
        # Email backend to use ('console' to print/save files or 'smtp' for real emails)
        "MAIL_BACKEND": os.environ.get("TBS_MAIL_BACKEND", "console"),
        # 'From' sender address for outgoing notification emails
        "MAIL_SENDER": os.environ.get("TBS_MAIL_SENDER", "bookings@example.com"),
        # Folder path where console emails are saved
        "MAIL_OUTBOX": os.environ.get("TBS_MAIL_OUTBOX", os.path.join(instance_path, "outbox")),
        # SMTP mail server host
        "SMTP_HOST": os.environ.get("TBS_SMTP_HOST", "localhost"),
        # SMTP mail server port
        "SMTP_PORT": int(os.environ.get("TBS_SMTP_PORT", "587")),
        # SMTP login username
        "SMTP_USER": os.environ.get("TBS_SMTP_USER", ""),
        # SMTP login password
        "SMTP_PASSWORD": os.environ.get("TBS_SMTP_PASSWORD", ""),
        # Whether to use STARTTLS encryption for SMTP
        "SMTP_STARTTLS": _flag("TBS_SMTP_STARTTLS", True),
        # Maximum emails that can be sent per hour (0 means unlimited)
        "MAIL_HOURLY_LIMIT": int(os.environ.get("TBS_MAIL_HOURLY_LIMIT", "0")),
        # Force redirecting HTTP traffic to secure HTTPS
        "FORCE_HTTPS": _flag("TBS_FORCE_HTTPS", False),
        # Whether background reminder and cleanup jobs are enabled
        "SCHEDULER_ENABLED": _flag("TBS_SCHEDULER", True),
        # Whether to dispatch outgoing emails asynchronously
        "ASYNC_EMAIL": _flag("TBS_ASYNC_EMAIL", True),
        # Enable CSRF form token protection
        "CSRF_ENABLED": True,
        # Keep staff sessions logged in for 8 hours
        "PERMANENT_SESSION_LIFETIME": 8 * 3600,
        # Disallow JavaScript from reading session cookies for XSS defense
        "SESSION_COOKIE_HTTPONLY": True,
        # Protect session cookies from cross-site request attacks
        "SESSION_COOKIE_SAMESITE": "Lax",
    }