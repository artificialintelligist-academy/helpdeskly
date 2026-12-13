from datetime import UTC, datetime

import pytest
from anthropic.types import FileMetadata

from helpdeskly.attachments import (
    AttachmentNotSupported,
    attachment_block,
    check_attachments,
    media_type,
)


def uploaded(filename, mime_type):
    return FileMetadata(
        id="file_011HelpdesklyTest",
        type="file",
        filename=filename,
        mime_type=mime_type,
        size_bytes=2048,
        created_at=datetime(2026, 12, 13, 10, 0, tzinfo=UTC),
    )


def test_the_media_type_comes_from_the_extension_in_any_case(tmp_path):
    invoice = tmp_path / "invoice-1042.PDF"
    photo = tmp_path / "grinder-1042.jpg"
    invoice.write_bytes(b"%PDF-1.7")
    photo.write_bytes(b"\xff\xd8\xff")

    assert media_type(invoice) == "application/pdf"
    assert media_type(photo) == "image/jpeg"


def test_every_attachment_is_checked(tmp_path):
    invoice = tmp_path / "invoice-1042.pdf"
    photo = tmp_path / "grinder-1042.heic"
    invoice.write_bytes(b"%PDF-1.7")
    photo.write_bytes(b"heic")

    with pytest.raises(AttachmentNotSupported) as error:
        check_attachments([invoice, photo])

    assert str(error.value) == (
        "grinder-1042.heic cannot be read: Helpdeskly reads PDF files and JPEG, "
        "PNG, GIF and WebP images."
    )


def test_a_path_that_is_not_a_file_is_refused(tmp_path):
    missing = tmp_path / "invoice-1042.pdf"

    with pytest.raises(AttachmentNotSupported) as error:
        check_attachments([missing])

    assert str(error.value) == f"{missing} is not a file."


def test_a_pdf_becomes_a_document_claude_can_cite():
    file = uploaded("invoice-1042.pdf", "application/pdf")

    assert attachment_block(file) == {
        "type": "document",
        "source": {"type": "file", "file_id": "file_011HelpdesklyTest"},
        "title": "invoice-1042.pdf",
        "citations": {"enabled": True},
    }


def test_an_image_becomes_an_image_block():
    file = uploaded("grinder-1042.jpg", "image/jpeg")

    assert attachment_block(file) == {
        "type": "image",
        "source": {"type": "file", "file_id": "file_011HelpdesklyTest"},
    }