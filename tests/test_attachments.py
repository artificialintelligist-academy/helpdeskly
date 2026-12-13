import json
from datetime import UTC, datetime

import httpx2
import pytest
from anthropic.types import FileMetadata
from fakes import (
    ANSWER,
    CACHED_POLICY,
    REQUEST_ID,
    api_error,
    claude_response,
    fake_client,
    ticket_response,
)

from helpdeskly.attachments import (
    AttachmentNotSupported,
    attachment_block,
    check_attachments,
    media_type,
)
from helpdeskly.cli import main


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


FILE_ID = "file_011HelpdesklyInvoice"
INVOICE_QUESTION = "Where is my order? My invoice is attached."


def file_uploaded():
    """The API's answer to the upload of the customer's invoice."""
    return httpx2.Response(
        200,
        json={
            "id": FILE_ID,
            "type": "file",
            "filename": "invoice-1042.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 8,
            "created_at": "2026-12-13T10:00:00Z",
            "downloadable": False,
            "expires_at": "2026-12-13T11:00:00Z",
        },
        headers={"request-id": REQUEST_ID},
    )


def file_deleted():
    return httpx2.Response(
        200,
        json={"id": FILE_ID, "type": "file_deleted"},
        headers={"request-id": REQUEST_ID},
    )


@pytest.fixture
def invoice(tmp_path):
    path = tmp_path / "invoice-1042.pdf"
    path.write_bytes(b"%PDF-1.7")
    return path


def test_ask_uploads_the_attachment_and_sends_it_before_the_question(
    api_key, invoice
):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    responses = [file_uploaded(), reply, file_deleted(), ticket_response()]
    client = fake_client(responses, requests)

    main(["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client)

    upload = requests[0]
    assert (upload.method, str(upload.url)) == (
        "POST",
        "https://api.anthropic.com/v1/files",
    )
    assert "anthropic-beta" not in upload.headers
    assert b'name="expires_in_seconds"\r\n\r\n3600\r\n' in upload.content
    assert (
        b'filename="invoice-1042.pdf"\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.7'
        in upload.content
    )
    assert json.loads(requests[1].content)["messages"] == [
        {
            "role": "user",
            "content": [
                CACHED_POLICY,
                {
                    "type": "document",
                    "source": {"type": "file", "file_id": FILE_ID},
                    "title": "invoice-1042.pdf",
                    "citations": {"enabled": True},
                },
                {"type": "text", "text": INVOICE_QUESTION},
            ],
        }
    ]


def test_ask_deletes_the_attachment_once_claude_has_answered(api_key, invoice):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    responses = [file_uploaded(), reply, file_deleted(), ticket_response()]
    client = fake_client(responses, requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 0
    delete = requests[2]
    assert (delete.method, str(delete.url)) == (
        "DELETE",
        f"https://api.anthropic.com/v1/files/{FILE_ID}",
    )
    assert len(requests) == 4


def test_ask_deletes_the_attachment_even_when_claude_fails(api_key, invoice):
    requests = []
    refused = api_error(400, "invalid_request_error", "Bad request.")
    client = fake_client([file_uploaded(), refused, file_deleted()], requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 1
    assert [request.method for request in requests] == ["POST", "POST", "DELETE"]


def test_ask_refuses_an_attachment_claude_cannot_read(api_key, tmp_path, capsys):
    photo = tmp_path / "grinder-1042.heic"
    photo.write_bytes(b"heic")
    requests = []
    client = fake_client([], requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(photo)], client=client
    )

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "grinder-1042.heic cannot be read: Helpdeskly reads PDF files and JPEG, "
        "PNG, GIF and WebP images.\n"
    )


def test_a_file_that_cannot_be_deleted_does_not_hide_the_reply(
    api_key, invoice, capsys, caplog
):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    unavailable = api_error(503, "api_error", "Internal server error.")
    responses = [file_uploaded(), reply, *[unavailable] * 3, ticket_response()]
    client = fake_client(responses, [])

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 0
    assert capsys.readouterr().out == ANSWER + "\n"
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"Could not delete invoice-1042.pdf ({FILE_ID}). "
        "It expires at 2026-12-13 11:00:00+00:00."
    )