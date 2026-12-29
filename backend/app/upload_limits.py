"""Size limits for endpoints that accept file uploads.

The service runs as a single small machine shared by every organization, so an
upload has to be refused before it is buffered or parsed, not after.
"""
from __future__ import annotations

import copy
import io
import zipfile

from fastapi import HTTPException, UploadFile, status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_SPREADSHEET_BYTES = 2 * 1024 * 1024
MAX_AUDIO_BYTES = 3 * 1024 * 1024
# xlsx/docx/pptx are zip archives; this caps what the parsers may inflate.
MAX_ARCHIVE_EXPANDED_BYTES = 5 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 1000
_SAFE_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
_INFLATE_STEP = 64 * 1024

# Multipart framing (boundaries, part headers, small form fields) around the file.
_FORM_OVERHEAD = 64 * 1024

BODY_LIMITS: dict[str, int] = {
    "/api/uploads": MAX_SPREADSHEET_BYTES + _FORM_OVERHEAD,
    "/api/voice/transcribe": MAX_AUDIO_BYTES + _FORM_OVERHEAD,
}


class UploadTooLarge(ValueError):
    pass


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):g} MB"


def _too_large(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail)


async def read_upload(file: UploadFile, limit: int) -> bytes:
    """Read an uploaded file, refusing it once it exceeds ``limit`` bytes."""
    if file.size is not None and file.size > limit:
        raise _too_large(f"File is too large (limit {_mb(limit)}).")
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise _too_large(f"File is too large (limit {_mb(limit)}).")
    return data


def check_archive(data: bytes) -> None:
    """Refuse zip-based documents (xlsx/docx/pptx) that inflate past the caps.

    The declared sizes in the zip directory cannot be trusted: ``zipfile``
    inflates a whole compressed chunk before trimming it to the declared size,
    and bzip2/lzma members are inflated with no output bound at all. So only
    stored/deflated members are accepted, and each one is inflated here in
    small bounded steps to measure its real size.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return
    too_big = UploadTooLarge(
        f"Document expands past {_mb(MAX_ARCHIVE_EXPANDED_BYTES)} when opened; split it into smaller files."
    )
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise UploadTooLarge(f"Document has too many parts (limit {MAX_ARCHIVE_MEMBERS}).")
        if sum(m.file_size for m in members) > MAX_ARCHIVE_EXPANDED_BYTES:
            raise too_big
        total = 0
        for info in members:
            if info.compress_type not in _SAFE_COMPRESSION:
                raise ValueError("Document uses an unsupported compression method.")
            probe = copy.copy(info)
            probe.file_size = MAX_ARCHIVE_EXPANDED_BYTES + 1
            actual = 0
            try:
                with archive.open(probe) as member:
                    while chunk := member.read(_INFLATE_STEP):
                        actual += len(chunk)
                        total += len(chunk)
                        if total > MAX_ARCHIVE_EXPANDED_BYTES:
                            raise too_big
            except UploadTooLarge:
                raise
            except Exception as e:
                raise ValueError(f"Document is damaged: {e}") from e
            if actual != info.file_size:
                raise ValueError("Document is damaged: a part does not match its declared size.")


class BodySizeLimitMiddleware:
    """Reject request bodies over a per-path limit before the app reads them.

    Checks ``Content-Length`` up front and also counts streamed bytes, so a
    chunked body without a length is cut off at the same limit.
    """

    def __init__(self, app: ASGIApp, limits: dict[str, int]) -> None:
        self.app = app
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = None
        if scope["type"] == "http":
            limit = self.limits.get(scope["path"].rstrip("/"))
        if limit is None:
            await self.app(scope, receive, send)
            return

        detail = f"Request is too large (limit {_mb(limit)})."
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = limit + 1
                if declared > limit:
                    await JSONResponse({"detail": detail}, status_code=413)(scope, receive, send)
                    return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _too_large(detail)
            return message

        await self.app(scope, limited_receive, send)
