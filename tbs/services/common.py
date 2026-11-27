"""
Defines common result objects and user identities.
Services return these objects so the web routes know if an operation succeeded
and can easily read messages, errors, or updated booking details.
"""

# Allows modern Python typing annotations
from __future__ import annotations

# Import dataclass helper for lightweight data containers
from dataclasses import dataclass, field
# Import typing helpers
from typing import Any

# Import standard Role definitions
from ..domain import Role


@dataclass
class Actor:
    """Represents the person or automated process performing an action."""
    name: str                 # Display name (e.g., 'Hana Host' or 'Guest Link')
    role: str = ""            # Permission role ('Host', 'Manager', or empty for guests)

    # Constant string identifier for actions taken by a guest via an email link
    GUEST = "guest link"


@dataclass
class Decision:
    """Returned by the booking creation and change operations."""
    kind: str                                  # Outcome status: 'confirmed', 'rejected', or 'refused'
    booking: Any = None                        # The Booking object if one was created or changed
    tables: str = ""                           # Friendly label string of assigned tables (e.g. 'T1 + T2')
    errors: dict[str, str] = field(default_factory=dict)  # Validation field error messages
    reason: str = ""                           # Specific refusal reason code (e.g. 'conflict', 'capacity')
    message: str = ""                          # Human-readable explanation message
    conflict: Any = None                       # Details of the conflicting booking if refused
    alternatives: list[str] = field(default_factory=list) # Up to 3 suggested alternative times
    duplicate: bool = False                    # True if this was an identical re-submission within 5 seconds

    @property
    def ok(self) -> bool:
        """Returns True if the booking was successfully confirmed."""
        return self.kind == "confirmed"


@dataclass
class Result:
    """General-purpose return value for state-changing service operations."""
    ok: bool                                   # True if the operation succeeded, False otherwise
    message: str = ""                          # Descriptive feedback message for the user
    errors: dict[str, str] = field(default_factory=dict)  # Field-level validation errors
    data: dict[str, Any] = field(default_factory=dict)    # Additional payload details (e.g. token, reason)

    @classmethod
    def success(cls, message: str = "", **kwargs) -> "Result":
        """Factory helper to build a successful Result object with optional data payload."""
        return cls(ok=True, message=message, data=kwargs)

    @classmethod
    def fail(cls, message: str = "", errors: dict[str, str] | None = None, **kwargs) -> "Result":
        """Factory helper to build a failed Result object with error messages and reason data."""
        return cls(ok=False, message=message, errors=errors or {}, data=kwargs)