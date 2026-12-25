"""SCRUM-586: text from typed PDF, DOCX and TXT files, with no OCR.

Test files are built in memory; no real documents are stored.
"""

import io
import logging
import struct
import zipfile

import pytest
from docx import Document
from pypdf import PdfWriter
from services.documents import (
    UNREADABLE_MESSAGE_AR,
    UnreadableDocumentError,
    extract_text,
)
from services.documents.text import (
    _DOCX_CHUNK,
    MAX_DOCX_ENTRIES,
    MAX_DOCX_UNPACKED_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
)
from services.security.documents import DocumentSecurityError

CONTRACT_AR = "عقد إيجار بين الطرف الأول والطرف الثاني لمدة سنة تبدأ من أول الشهر."


def typed_pdf(lines: list[str]) -> bytes:
    """A one-page PDF with a real text layer (Helvetica, Latin text)."""
    text_ops = " ".join(
        f"BT /F1 12 Tf 72 {720 - 20 * i} Td ({line}) Tj ET"
        for i, line in enumerate(lines)
    )
    stream = text_ops.encode("latin-1")
    return pdf_from_objects(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        ]
    )


def pdf_from_objects(objects: list[bytes]) -> bytes:
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref)
    )
    return out.getvalue()


def blank_pdf(
    pages: int = 1, password: str | None = None, owner_only: bool = False
) -> bytes:
    """Pages with no text layer, like a scan."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    if password:
        if owner_only:
            writer.encrypt(user_password="", owner_password=password)
        else:
            writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def docx_file() -> bytes:
    document = Document()
    document.add_paragraph("البند الأول: " + CONTRACT_AR)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "الطرف الأول"
    table.cell(0, 1).text = "المؤجر"
    table.cell(1, 0).text = "الطرف الثاني"
    table.cell(1, 1).text = "المستأجر"
    document.add_paragraph("البند الثاني: يدفع المستأجر الأجرة شهرياً.")
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def docx_with_part(name: str, data: bytes) -> bytes:
    """A real DOCX with one part replaced."""
    source = zipfile.ZipFile(io.BytesIO(docx_file()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for info in source.infolist():
            body = data if info.filename == name else source.read(info.filename)
            archive.writestr(info.filename, body)
    return out.getvalue()


def zip_with_declared_sizes_of_zero(entries: dict[str, bytes]) -> bytes:
    """A zip whose headers say every file unpacks to 0 bytes."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    data = bytearray(out.getvalue())
    for signature, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        start = data.find(signature)
        while start != -1:
            data[start + offset : start + offset + 4] = struct.pack("<I", 0)
            start = data.find(signature, start + 4)
    return bytes(data)


def test_scrum_586_typed_pdf() -> None:
    lines = ["Lease agreement between the parties.", "Term: one year from signing."]
    result = extract_text("contract.pdf", typed_pdf(lines))
    assert "Lease agreement between the parties." in result.text
    assert "Term: one year from signing." in result.text
    assert (result.extension, result.pages, result.truncated) == (".pdf", 1, False)


def test_scrum_586_scanned_pdf_asks_the_client_to_paste_the_text() -> None:
    with pytest.raises(UnreadableDocumentError) as error:
        extract_text("scan.pdf", blank_pdf())
    assert error.value.reason == "no text layer"
    assert error.value.message_ar == UNREADABLE_MESSAGE_AR
    assert "الصقه" in UNREADABLE_MESSAGE_AR


def test_scrum_586_encrypted_pdf_is_refused() -> None:
    with pytest.raises(UnreadableDocumentError, match="encrypted"):
        extract_text("locked.pdf", blank_pdf(password="secret"))


def test_scrum_586_pdf_locked_only_for_printing_is_still_read() -> None:
    """Many PDFs are encrypted with an empty password; they open normally."""
    with pytest.raises(UnreadableDocumentError, match="no text layer"):
        extract_text("restricted.pdf", blank_pdf(password="owner", owner_only=True))


def test_scrum_586_pdf_with_too_many_pages_is_refused() -> None:
    with pytest.raises(UnreadableDocumentError, match="pages"):
        extract_text("huge.pdf", blank_pdf(pages=MAX_PDF_PAGES + 1))


def test_scrum_586_broken_pdf_is_unreadable_not_a_crash() -> None:
    with pytest.raises(UnreadableDocumentError):
        extract_text("broken.pdf", b"%PDF-1.4\nthis is not a real pdf")


def test_scrum_586_docx_paragraphs_and_tables_in_order() -> None:
    result = extract_text("contract.docx", docx_file())
    lines = result.text.splitlines()
    assert lines[0] == "البند الأول: " + CONTRACT_AR
    assert lines[1:3] == ["الطرف الأول | المؤجر", "الطرف الثاني | المستأجر"]
    assert lines[3] == "البند الثاني: يدفع المستأجر الأجرة شهرياً."
    assert result.pages is None


def test_scrum_586_docx_zip_bomb_is_refused() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", b"\0" * (60 * 1024 * 1024))
    with pytest.raises(UnreadableDocumentError, match="too much data"):
        extract_text("bomb.docx", out.getvalue())


def test_scrum_586_docx_zip_bomb_with_fake_sizes_is_refused() -> None:
    """The sizes in the zip headers are not trusted."""
    bomb = zip_with_declared_sizes_of_zero(
        {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"\0" * (MAX_DOCX_UNPACKED_BYTES + 1),
        }
    )
    assert all(i.file_size == 0 for i in zipfile.ZipFile(io.BytesIO(bomb)).infolist())
    with pytest.raises(UnreadableDocumentError):
        extract_text("bomb.docx", bomb)


def test_scrum_586_docx_with_too_many_files_is_refused() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        for number in range(MAX_DOCX_ENTRIES):
            archive.writestr(f"word/media/{number}.bin", b"")
    with pytest.raises(UnreadableDocumentError, match="too many files"):
        extract_text("many.docx", out.getvalue())


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_scrum_586_docx_with_an_xml_entity_bomb_is_refused(encoding: str) -> None:
    xml = (
        '<?xml version="1.0"?><!DOCTYPE w [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><w:document>&b;</w:document>'
    )
    with pytest.raises(UnreadableDocumentError, match="DTD"):
        extract_text(
            "entities.docx", docx_with_part("word/document.xml", xml.encode(encoding))
        )


def test_scrum_586_dtd_split_across_two_reads_is_found() -> None:
    xml = b" " * (_DOCX_CHUNK - 4) + b"<!DOCTYPE w>"
    with pytest.raises(UnreadableDocumentError, match="DTD"):
        extract_text("split.docx", docx_with_part("word/document.xml", xml))


def test_scrum_586_docx_with_broken_xml_is_unreadable_not_a_crash(caplog) -> None:
    broken = docx_with_part("word/document.xml", b"<w:document><w:body><w:p>")
    with caplog.at_level(logging.INFO, logger="services.documents.text"):
        with pytest.raises(UnreadableDocumentError, match="could not be parsed"):
            extract_text("broken.docx", broken)
    # Only the exception type is logged, never its message or the file's text.
    assert [r.getMessage() for r in caplog.records] == [
        "DOCX could not be parsed: XMLSyntaxError"
    ]


def test_scrum_586_docx_with_damaged_compressed_data_is_unreadable() -> None:
    content = bytearray(docx_file())
    archive = zipfile.ZipFile(io.BytesIO(bytes(content)))
    info = archive.getinfo("word/document.xml")
    name_len, extra_len = struct.unpack(
        "<HH", content[info.header_offset + 26 : info.header_offset + 30]
    )
    data_start = info.header_offset + 30 + name_len + extra_len
    for i in range(data_start, data_start + info.compress_size):
        content[i] = 0xFF
    with pytest.raises(UnreadableDocumentError):
        extract_text("damaged.docx", bytes(content))


@pytest.mark.parametrize(
    "pages_object",
    [
        b"2 0 R",  # an object that refers to itself (crashed with AttributeError)
        b"<< /Type /Pages /Kids [2 0 R] /Count 1 >>",  # a page tree that loops
    ],
)
def test_scrum_586_looping_pdf_is_unreadable_not_a_crash(pages_object: bytes) -> None:
    looping = pdf_from_objects([b"<< /Type /Catalog /Pages 2 0 R >>", pages_object])
    with pytest.raises(UnreadableDocumentError, match="could not be parsed"):
        extract_text("loop.pdf", looping)


def test_scrum_586_txt() -> None:
    result = extract_text("contract.txt", ("  " + CONTRACT_AR + "  \n\n\n").encode())
    assert result.text == CONTRACT_AR


def test_scrum_586_presentation_forms_become_normal_letters() -> None:
    # «ﺍﻟﻌﻘﺪ» in presentation forms, as some PDFs store Arabic.
    shaped = "ﺍﻟﻌﻘﺪ " * 10
    result = extract_text("contract.txt", shaped.encode())
    assert result.text.split()[0] == "العقد"


def test_scrum_586_symbols_instead_of_letters_are_unreadable() -> None:
    # What a broken font gave on a real Gazette PDF.
    garbled = ("≤∞±∏ WM/BEL d/EML/SUB/EM/BEL ±≥ v/DLE l/SOHU/STX ≥∑ " * 10).encode()
    with pytest.raises(UnreadableDocumentError, match="not readable"):
        extract_text("garbled.txt", garbled)


def test_scrum_586_long_text_is_cut_and_marked() -> None:
    long_text = ("كلمة " * (MAX_TEXT_CHARS // 4)).encode()
    result = extract_text("long.txt", long_text)
    assert result.truncated is True
    assert len(result.text) == MAX_TEXT_CHARS


def test_scrum_586_upload_checks_still_apply() -> None:
    with pytest.raises(DocumentSecurityError):
        extract_text("contract.pdf", b"not a pdf at all")
    with pytest.raises(DocumentSecurityError):
        extract_text("../contract.txt", b"text")
    with pytest.raises(DocumentSecurityError):
        extract_text("contract.html", b"<html></html>")
