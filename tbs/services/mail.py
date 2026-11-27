"""
Email gateways for outbound messaging.
Provides a console adapter that writes emails to text files for local testing,
an SMTP adapter for real sending, and an in-memory recorder for automated tests.
"""

# Allows modern Python typing
from __future__ import annotations

# Logging tool to report errors
import logging
# Filesystem path helpers
import os
# Real SMTP email sending libraries
import smtplib
from email.message import EmailMessage
# Data container helper
from dataclasses import dataclass
# Date and time formatting
from datetime import datetime

# Domain message states ('Sent' or 'Failed')
from ..domain import MsgState

# Setup logger for email module
log = logging.getLogger("tbs.mail")


@dataclass
class OutboundMessage:
    """Holds the recipient, subject, text body, and sender address of an email."""
    to: str       # Recipient email address
    subject: str  # Email subject line
    body: str     # Plain-text email message content
    sender: str   # From email address


class EmailGateway:
    """Base interface for all email delivery backends."""

    def send(self, msg: OutboundMessage) -> str:
        """Sends an email and returns MsgState.SENT or MsgState.FAILED."""
        raise NotImplementedError


class ConsoleEmailGateway(EmailGateway):
    """Saves outgoing emails as text files in instance/outbox/ instead of sending real mail."""

    def __init__(self, outbox_dir: str):
        """Ensures the outbox directory exists on disk."""
        self.outbox_dir = outbox_dir                          # Save outbox path
        os.makedirs(outbox_dir, exist_ok=True)                # Create directory if missing

    def send(self, msg: OutboundMessage) -> str:
        """Writes the message to a timestamped .txt file on disk."""
        # Create a unique filename based on timestamp and recipient
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        clean_to = msg.to.replace("@", "_at_").replace(".", "_")
        filename = f"{stamp}-{clean_to}.txt"
        path = os.path.join(self.outbox_dir, filename)
        # Assemble email header and body content
        content = (
            f"From: {msg.sender}\n"
            f"To: {msg.to}\n"
            f"Subject: {msg.subject}\n"
            f"Date: {datetime.now().isoformat()}\n\n"
            f"{msg.body}\n"
        )
        try:
            # Write file using UTF-8 encoding
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            # Log successful file write
            log.info("email written to %s", path)
            return MsgState.SENT
        except Exception:
            # If writing fails, log error and return Failed
            log.exception("failed to write email to %s", path)
            return MsgState.FAILED


class SmtpEmailGateway(EmailGateway):
    """Sends real emails using an external SMTP mail server."""

    def __init__(self, host: str, port: int, user: str, password: str, starttls: bool = True):
        """Saves SMTP server credentials and port."""
        self.host = host                                      # SMTP server address
        self.port = port                                      # SMTP port (e.g. 587)
        self.user = user                                      # SMTP username
        self.password = password                              # SMTP password
        self.starttls = starttls                              # Whether to use TLS encryption

    def send(self, msg: OutboundMessage) -> str:
        """Connects to SMTP server and transmits the message."""
        # Create standard MIME plain text email
        em = EmailMessage()
        em["From"] = msg.sender
        em["To"] = msg.to
        em["Subject"] = msg.subject
        em.set_content(msg.body)
        try:
            # Connect to SMTP server with 30-second timeout limit
            with smtplib.SMTP(self.host, self.port, timeout=30) as server:
                # Upgrade connection to secure TLS if requested
                if self.starttls:
                    server.starttls()
                # Sign in if credentials were provided
                if self.user:
                    server.login(self.user, self.password)
                # Transmit email
                server.send_message(em)
            return MsgState.SENT
        except Exception:
            # Log any network or authentication error and return Failed
            log.exception("smtp send failed to %s", msg.to)
            return MsgState.FAILED


class RecordingEmailGateway(EmailGateway):
    """In-memory email recorder used exclusively by unit and integration tests."""

    def __init__(self):
        """Initializes an empty list of recorded messages."""
        self.sent: list[OutboundMessage] = []                 # Stores sent messages in memory
        self.failing: bool = False                            # Flag to simulate email server outages

    def send(self, msg: OutboundMessage) -> str:
        """Records message in memory or simulates failure if failing flag is set."""
        if self.failing:
            return MsgState.FAILED
        self.sent.append(msg)
        return MsgState.SENT