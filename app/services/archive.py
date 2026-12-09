"""Streaming ZIP intake.

Hostile archives fail the request. Unsupported files become skipped documents so one
stray entry does not throw away the rest of the batch.
"""

from __future__ import annotations

import hashlib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from app.core.config import get_settings
from app.core.errors import AppError
from app.storage.base import Storage

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".txt": "text/plain",
    ".rtf": "application/rtf",
}


@dataclass(frozen=True)
class ArchiveLimits:
    max_documents: int
    max_document_bytes: int
    max_uncompressed_bytes: int


@dataclass(frozen=True)
class StagedDocument:
    id: UUID
    relative_path: str
    storage_key: str
    checksum_sha256: str
    media_type: str | None
    size_bytes: int
    status: str
    error_code: str | None = None
    error_message: str | None = None


def limits_from_settings() -> ArchiveLimits:
    settings = get_settings()
    return ArchiveLimits(
        max_documents=settings.max_documents_per_batch,
        max_document_bytes=settings.max_document_bytes,
        max_uncompressed_bytes=settings.max_uncompressed_bytes,
    )


def safe_archive_path(name: str) -> str:
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        raise AppError(
            "zip_slip",
            "Archive entry path escapes the archive root.",
            details={"entry": name},
        )
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise AppError(
                "zip_slip",
                "Archive entry path escapes the archive root.",
                details={"entry": name},
            )
        if "\x00" in part:
            raise AppError("zip_invalid", "Archive entry name is invalid.", details={"entry": name})
        parts.append(part)
    if not parts:
        raise AppError("zip_invalid", "Archive entry name is invalid.", details={"entry": name})
    relative = "/".join(parts)
    if len(relative) > 1024:
        raise AppError("zip_invalid", "A file name in the archive is too long.", details={"entry": name})
    return relative


def _is_metadata(relative_path: str) -> bool:
    parts = relative_path.split("/")
    if parts[0] == "__MACOSX":
        return True
    base = parts[-1]
    return base == ".DS_Store" or base.startswith("._")


def _read_capped(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int, entry: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with archive.open(info, "r") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise AppError(
                    "zip_entry_too_large",
                    f"{entry} exceeds the per-document size limit.",
                    details={"entry": entry, "limit": limit, "actual": total},
                )
            chunks.append(chunk)
    return b"".join(chunks)


def stage_zip(zip_path: Path, batch_id: UUID, storage: Storage, limits: ArchiveLimits) -> list[StagedDocument]:
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise AppError("zip_invalid", "The upload is not a valid ZIP archive.") from exc

    staged: list[StagedDocument] = []
    running_total = 0
    seen_paths: set[str] = set()
    try:
        files = [info for info in archive.infolist() if not info.is_dir()]
        if not files:
            raise AppError("zip_invalid", "Archive contains no documents.")
        if len(files) > limits.max_documents:
            raise AppError(
                "zip_too_many_files",
                f"Archive contains {len(files)} files; the limit is {limits.max_documents}.",
                details={"limit": limits.max_documents, "actual": len(files)},
            )

        for info in files:
            relative = safe_archive_path(info.filename)
            if relative in seen_paths:
                raise AppError(
                    "zip_invalid",
                    f"Duplicate path in archive: {relative}.",
                    details={"entry": relative},
                )
            seen_paths.add(relative)
            if info.flag_bits & 0x1:
                raise AppError(
                    "zip_invalid",
                    "Encrypted archive entries are not supported.",
                    details={"entry": relative},
                )
            if info.file_size > limits.max_document_bytes:
                raise AppError(
                    "zip_entry_too_large",
                    f"{relative} exceeds the per-document size limit.",
                    details={"entry": relative, "limit": limits.max_document_bytes, "actual": info.file_size},
                )

            payload = _read_capped(archive, info, limits.max_document_bytes, relative)
            running_total += len(payload)
            if running_total > limits.max_uncompressed_bytes:
                raise AppError(
                    "zip_too_large",
                    "Uncompressed contents exceed the archive limit.",
                    details={"limit": limits.max_uncompressed_bytes, "actual": running_total},
                )

            extension = Path(relative).suffix.lower()
            status = "queued"
            error_code = None
            error_message = None
            media_type = MEDIA_TYPES.get(extension)
            if _is_metadata(relative):
                status = "skipped"
                error_code = "ignored_metadata"
                error_message = "Archive metadata was ignored."
                media_type = None
            elif extension not in MEDIA_TYPES:
                status = "skipped"
                error_code = "unsupported_type"
                error_message = f"Unsupported file type '{extension or '(none)'}'."
                media_type = None

            document_id = uuid4()
            storage_key = f"batches/{batch_id}/{document_id}"
            storage.put_bytes(storage_key, payload)
            staged.append(
                StagedDocument(
                    id=document_id,
                    relative_path=relative,
                    storage_key=storage_key,
                    checksum_sha256=hashlib.sha256(payload).hexdigest(),
                    media_type=media_type,
                    size_bytes=len(payload),
                    status=status,
                    error_code=error_code,
                    error_message=error_message,
                )
            )
    finally:
        archive.close()

    if not any(item.status == "queued" for item in staged):
        raise AppError(
            "zip_no_processable_documents",
            "The archive has no supported documents to process.",
        )
    return staged
