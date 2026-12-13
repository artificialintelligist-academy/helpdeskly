"""The files a customer sends with a message, such as an invoice or a photo."""

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import anthropic
from anthropic.types import FileMetadata
from anthropic.types.beta import BetaImageBlockParam, BetaRequestDocumentBlockParam

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
EXPIRES_IN_SECONDS = 3600

type AttachmentBlock = BetaRequestDocumentBlockParam | BetaImageBlockParam

logger = logging.getLogger(__name__)


class AttachmentNotSupported(Exception):
    """A file Claude cannot read. The message says why."""


def media_type(path: Path) -> str:
    """The media type of a file the customer sent, from its extension.

    Claude reads PDF files and JPEG, PNG, GIF and WebP images. Any other file,
    or a path that is not a file, raises AttachmentNotSupported.
    """
    if not path.is_file():
        raise AttachmentNotSupported(f"{path} is not a file.")
    try:
        return MEDIA_TYPES[path.suffix.lower()]
    except KeyError:
        raise AttachmentNotSupported(
            f"{path.name} cannot be read: Helpdeskly reads PDF files and JPEG, "
            "PNG, GIF and WebP images."
        ) from None


def check_attachments(paths: Sequence[Path]) -> None:
    """Make sure Claude can read every file, before any of them is uploaded."""
    for path in paths:
        media_type(path)


def attachment_block(file: FileMetadata) -> AttachmentBlock:
    """The content block that shows Claude an uploaded file.

    A PDF becomes a document with citations enabled, titled with its file
    name. Citations must be enabled on every document of a request or on
    none, and the returns policy already has them, so Claude can also quote
    the lines of an invoice. An image becomes an image block.
    """
    source = {"type": "file", "file_id": file.id}
    if file.mime_type == "application/pdf":
        return {
            "type": "document",
            "source": source,
            "title": file.filename,
            "citations": {"enabled": True},
        }
    return {"type": "image", "source": source}


@contextmanager
def uploaded_attachments(
    client: anthropic.Anthropic, paths: Sequence[Path]
) -> Iterator[list[AttachmentBlock]]:
    """Upload the customer's files for one conversation, and delete them after it.

    Each file is uploaded once with the Files API, so every round of the
    conversation refers to it by its id instead of sending its bytes again.
    The files hold the customer's personal data, so they are deleted as soon
    as the conversation ends, even when it fails. If a deletion fails, the
    file still expires EXPIRES_IN_SECONDS after it was uploaded.
    """
    files: list[FileMetadata] = []
    try:
        for path in paths:
            file = client.files.upload(
                file=(path.name, path.read_bytes(), media_type(path)),
                expires_in_seconds=EXPIRES_IN_SECONDS,
            )
            files.append(file)
        yield [attachment_block(file) for file in files]
    finally:
        for file in files:
            delete_file(client, file)


def delete_file(client: anthropic.Anthropic, file: FileMetadata) -> None:
    """Delete an uploaded file, logging a warning instead of failing."""
    try:
        client.files.delete(file.id)
    except (anthropic.APIStatusError, anthropic.APIConnectionError):
        logger.warning(
            "Could not delete %s (%s). It expires at %s.",
            file.filename,
            file.id,
            file.expires_at,
        )