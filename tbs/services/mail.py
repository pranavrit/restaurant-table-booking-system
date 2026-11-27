"""E-mail integration (IF-003, IF-004). NotificationService depends only on EmailGateway.

This file defines how emails are actually sent.
There are three gateways: a real SMTP one for production,
a file-based one for development, and a recording one used in tests.
"""
from __future__ import annotations

import logging
import smtplib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from ..domain import MsgState

log = logging.getLogger("tbs.mail")
SEND_TIMEOUT_SECONDS = 30  # IF-004: no acceptance within 30 seconds counts as not accepted


@dataclass
class OutboundMessage:
    """A ready-to-send email: who it goes to, what it says, and who it's from."""

    to: str       # the guest's email address
    subject: str  # the email subject line
    body: str     # the plain-text email body
    sender: str   # the restaurant's sending address (shown as 'From')


class EmailGateway(ABC):
    """The interface that every email gateway must follow.

    NotificationService only talks to this interface, so the real SMTP gateway
    can be swapped out for a test or development one without changing anything else.
    """

    @abstractmethod
    def send(self, message: OutboundMessage) -> str:
        """Hand one message over. Return MsgState.SENT or MsgState.FAILED."""


class SmtpEmailGateway(EmailGateway):
    """The real email gateway — sends messages over SMTP to an actual mail server."""

    def __init__(self, host: str, port: int, user: str = "", password: str = "", starttls: bool = True):
        """Store the SMTP connection details."""
        self.host, self.port, self.user, self.password, self.starttls = host, port, user, password, starttls  # save all connection settings

    def send(self, message: OutboundMessage) -> str:
        """Build and send one email over SMTP.

        Returns 'Sent' if the mail server accepted it, or 'Failed' if anything went wrong.
        """
        mail = EmailMessage()  # create a blank email object
        mail["From"], mail["To"], mail["Subject"] = message.sender, message.to, message.subject  # fill in the headers
        mail.set_content(message.body)  # set the plain-text body
        try:
            with smtplib.SMTP(self.host, self.port, timeout=SEND_TIMEOUT_SECONDS) as smtp:  # open a connection to the mail server
                if self.starttls:
                    smtp.starttls()  # upgrade to a secure/encrypted connection
                if self.user:
                    smtp.login(self.user, self.password)  # log in if credentials were provided
                smtp.send_message(mail)  # hand the email to the mail server
            return MsgState.SENT  # the server accepted it
        except Exception as exc:  # any refusal, timeout or network error means "not accepted"
            log.warning("SMTP hand-over failed: %s", exc.__class__.__name__)  # log what went wrong
            return MsgState.FAILED  # tell the caller the send did not succeed


class ConsoleEmailGateway(EmailGateway):
    """Development gateway. Writes each message to a text file instead of sending it."""

    def __init__(self, outbox: str | None = None):
        """Set up the gateway with an optional folder path to save emails into."""
        self.outbox = Path(outbox) if outbox else None  # convert the path string to a Path object if provided

    def send(self, message: OutboundMessage) -> str:
        """Write the email to a text file (or just log it) instead of actually sending it."""
        text = f"To: {message.to}\nFrom: {message.sender}\nSubject: {message.subject}\n\n{message.body}\n"  # format the email as plain text
        if self.outbox:
            self.outbox.mkdir(parents=True, exist_ok=True)  # create the outbox folder if it doesn't exist
            name = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".txt"  # give the file a unique name based on the current time
            (self.outbox / name).write_text(text, encoding="utf-8")  # write the email to that file
        log.info("e-mail (not sent, development gateway) to %s: %s", message.to, message.subject)  # log that we skipped the real send
        return MsgState.SENT  # always report success in development


class RecordingEmailGateway(EmailGateway):
    """Test double. Records sent messages so tests can inspect them. Can be told to fail."""

    def __init__(self, fail: bool = False):
        """Set up the gateway. Pass fail=True to simulate an email server that rejects messages."""
        self.sent: list[OutboundMessage] = []  # keeps a record of all successfully sent messages
        self.fail = fail  # when True, all sends will fail — used to test retry and failure behaviour

    def send(self, message: OutboundMessage) -> str:
        """Simulate sending an email.

        If fail is True, returns Failed without recording the message.
        Otherwise records the message and returns Sent.
        """
        if self.fail:
            return MsgState.FAILED  # simulate the email server rejecting the message — do NOT record it
        self.sent.append(message)  # record the message so tests can check what was sent
        return MsgState.SENT  # simulate a successful send