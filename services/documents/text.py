"""Text from a typed PDF, DOCX or TXT file, for contract review (SCRUM-586).

``extract_text`` first runs the upload checks (``validate_uploaded_file``:
name, extension, size, file signature, malware), then reads the text:

- TXT: UTF-8;
- DOCX: paragraphs and table cells, in document order (``python-docx``);
- PDF: the text layer of each page (``pypdf``).

There is no OCR (PRD story C4). A scanned PDF, or one whose text layer is not
readable (a broken font gives symbols instead of letters), raises
``UnreadableDocumentError``; show the client ``UNREADABLE_MESSAGE_AR`` and let
them paste the text instead.

Limits against hostile files: at most ``MAX_PDF_PAGES`` pages; a DOCX may
hold at most ``MAX_DOCX_ENTRIES`` files and may not unpack to more than
``MAX_DOCX_UNPACKED_BYTES`` (zip bomb), counted on the bytes actually
decompressed, not the sizes the archive declares; a DOCX part may not contain
``<!DOCTYPE`` or ``<!ENTITY`` (not allowed in OOXML, used by XML entity bombs);
encrypted PDFs are refused unless they open with an empty password (many PDFs
are "encrypted" only to restrict printing), and the text is cut at
``MAX_TEXT_CHARS``.

Any error from the PDF or DOCX parser (damaged XML, damaged compressed data, a
PDF object that refers to itself...) becomes ``UnreadableDocumentError``. Only
the exception's type is logged, never its message or the file's text.

The text is untrusted: pass it to ``prepare_document_for_llm`` before it goes
anywhere near a model.
"""

from __future__ import annotations

import io
import logging
import unicodedata
import zipfile
from dataclasses import dataclass

from services.security.documents import validate_uploaded_file

logger = logging.getLogger(__name__)

MAX_PDF_PAGES = 200
MAX_DOCX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_DOCX_ENTRIES = 1000
_DOCX_CHUNK = 64 * 1024
# Forbidden in OOXML (ECMA-376); also checked in UTF-16, which XML allows.
_DTD_MARKERS = tuple(
    marker.encode(encoding)
    for marker in ("<!DOCTYPE", "<!doctype", "<!ENTITY", "<!entity")
    for encoding in ("utf-8", "utf-16-le", "utf-16-be")
)
_DTD_OVERLAP = max(len(marker) for marker in _DTD_MARKERS)
MAX_TEXT_CHARS = 200_000
# Below this many letters a file is treated as having no text (a scan).
MIN_LETTERS = 20
# A readable text layer is mostly whole words. A broken font gives tokens such
# as «WM/BEL» or «d/EML/SUB»: on the Gazette PDFs, real text was 96-100% words
# and a broken-font PDF 37-48%.
MIN_WORD_SHARE = 0.75

UNREADABLE_MESSAGE_AR = (
    "تعذّرت قراءة النص من هذا الملف. إن كان صورة أو مستنداً ممسوحاً ضوئياً، "
    "انسخ نص العقد والصقه بدلاً من رفع الملف."
)


class UnreadableDocumentError(ValueError):
    """The file passed the upload checks but has no usable text (scan, bad font)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message_ar = UNREADABLE_MESSAGE_AR


@dataclass(frozen=True)
class ExtractedDocument:
    filename: str
    extension: str
    text: str
    pages: int | None  # PDFs only
    truncated: bool


def _clean(text: str) -> str:
    # NFKC turns Arabic presentation forms (ﻻ، ﺍﻟ…) into normal letters.
    text = unicodedata.normalize("NFKC", text).replace("\x00", "")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _is_word(token: str) -> bool | None:
    """True for a word, False for a symbol mix, None for numbers and punctuation."""
    core = "".join(c for c in token if not unicodedata.category(c).startswith("P"))
    if not core or all(unicodedata.category(c).startswith("N") for c in core):
        return None
    return all(unicodedata.category(c)[0] in "LM" for c in core)


def _check_readable(text: str) -> None:
    letters = sum(1 for c in text if unicodedata.category(c).startswith("L"))
    if letters < MIN_LETTERS:
        raise UnreadableDocumentError("no text layer")
    kinds = [k for k in map(_is_word, text.split()) if k is not None]
    if sum(kinds) / len(kinds) < MIN_WORD_SHARE:
        raise UnreadableDocumentError("text layer is not readable")


def _read_pdf(content: bytes) -> tuple[str, int]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnreadableDocumentError("encrypted PDF")
        pages = len(reader.pages)
        if pages > MAX_PDF_PAGES:
            raise UnreadableDocumentError(f"more than {MAX_PDF_PAGES} pages")
        parts = []
        size = 0
        for page in reader.pages:
            part = page.extract_text() or ""
            parts.append(part)
            size += len(part)
            if size > MAX_TEXT_CHARS:
                break
    except UnreadableDocumentError:
        raise
    except Exception as exc:  # any parser failure: damaged file, loops, limits
        logger.info("PDF could not be parsed: %s", type(exc).__name__)
        raise UnreadableDocumentError("PDF could not be parsed") from exc
    return "\n".join(parts), pages


def _check_docx_archive(content: bytes) -> None:
    """Count the bytes really unpacked and refuse DTDs, before python-docx runs."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_DOCX_ENTRIES:
            raise UnreadableDocumentError("DOCX has too many files")
        unpacked = 0
        for info in entries:
            is_xml = info.filename.lower().endswith((".xml", ".rels"))
            tail = b""
            with archive.open(info) as part:
                while chunk := part.read(_DOCX_CHUNK):
                    unpacked += len(chunk)
                    if unpacked > MAX_DOCX_UNPACKED_BYTES:
                        raise UnreadableDocumentError("DOCX unpacks to too much data")
                    if is_xml:
                        window = tail + chunk
                        if any(marker in window for marker in _DTD_MARKERS):
                            raise UnreadableDocumentError("DOCX contains a DTD")
                        tail = window[-_DTD_OVERLAP:]


def _read_docx(content: bytes) -> str:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        _check_docx_archive(content)
        document = Document(io.BytesIO(content))
        lines: list[str] = []
        for block in document.iter_inner_content():
            if isinstance(block, Paragraph):
                lines.append(block.text)
            elif isinstance(block, Table):
                for row in block.rows:
                    cells: list[str] = []
                    for cell in row.cells:
                        if cell.text not in cells:  # merged cells repeat their text
                            cells.append(cell.text)
                    lines.append(" | ".join(cells))
    except UnreadableDocumentError:
        raise
    except Exception as exc:  # any parser failure: bad XML, bad zip data, ...
        logger.info("DOCX could not be parsed: %s", type(exc).__name__)
        raise UnreadableDocumentError("DOCX could not be parsed") from exc
    return "\n".join(lines)


def extract_text(filename: str, content: bytes) -> ExtractedDocument:
    """The text of an uploaded typed document.

    Raises ``DocumentSecurityError`` when the upload checks fail, and
    ``UnreadableDocumentError`` when the file has no usable text.
    """
    document = validate_uploaded_file(filename, content)
    pages: int | None = None
    if document.extension == ".pdf":
        raw, pages = _read_pdf(content)
    elif document.extension == ".docx":
        raw = _read_docx(content)
    else:
        raw = content.decode("utf-8")

    text = _clean(raw)
    _check_readable(text)
    truncated = len(text) > MAX_TEXT_CHARS
    return ExtractedDocument(
        filename=document.filename,
        extension=document.extension,
        text=text[:MAX_TEXT_CHARS],
        pages=pages,
        truncated=truncated,
    )
