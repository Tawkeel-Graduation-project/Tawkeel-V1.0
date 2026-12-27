"""Transactional email (SCRUM-562): one interface, swappable providers."""

from services.email.sender import (
    ConsoleEmailSender,
    EmailDeliveryError,
    EmailSender,
    FakeEmailSender,
    OutgoingEmail,
    ResendEmailSender,
    build_email_sender,
)

__all__ = [
    "ConsoleEmailSender",
    "EmailDeliveryError",
    "EmailSender",
    "FakeEmailSender",
    "OutgoingEmail",
    "ResendEmailSender",
    "build_email_sender",
]
