"""Reading text from client documents (SCRUM-586)."""

from services.documents.text import (
    UNREADABLE_MESSAGE_AR,
    ExtractedDocument,
    UnreadableDocumentError,
    extract_text,
)

__all__ = [
    "UNREADABLE_MESSAGE_AR",
    "ExtractedDocument",
    "UnreadableDocumentError",
    "extract_text",
]
