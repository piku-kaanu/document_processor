"""Shared builders for archive and API tests."""

import io
import json
import zipfile
from uuid import uuid4

from app.db.models import Batch, Document
from app.db.session import session_scope
from app.storage import get_storage


def make_zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def auth_headers(**extra: str) -> dict[str, str]:
    headers = {"X-API-Key": "test-api-key"}
    headers.update(extra)
    return headers


def payload(*variables: str, name: str | None = None) -> str:
    body: dict = {"variables": list(variables)}
    if name is not None:
        body["name"] = name
    return json.dumps(body)


def seed_batch(document_count: int = 1, variables: list[dict] | None = None, *, status: str = "queued"):
    """Insert a batch and queued documents with bytes already in storage."""
    variables = variables or [{"name": "effective_date"}]
    batch_id = uuid4()
    document_ids = []
    storage = get_storage()
    with session_scope() as session:
        session.add(
            Batch(
                id=batch_id,
                name="seed",
                status="queued" if status == "queued" else status,
                variables=variables,
                total_documents=document_count,
                processed_count=0,
                failed_count=0,
                skipped_count=0,
                request_fingerprint="seed",
                source_archive_key=f"batches/{batch_id}/source.zip",
                source_checksum_sha256="a" * 64,
            )
        )
        for index in range(document_count):
            document_id = uuid4()
            storage_key = f"batches/{batch_id}/{document_id}"
            storage.put_bytes(storage_key, b"This is a contract for testing.")
            session.add(
                Document(
                    id=document_id,
                    batch_id=batch_id,
                    relative_path=f"contracts/file-{index}.txt",
                    checksum_sha256="b" * 64,
                    storage_key=storage_key,
                    media_type="text/plain",
                    size_bytes=31,
                    status="queued",
                    attempt_count=0,
                    dispatch_pending=True,
                )
            )
            document_ids.append(document_id)
    return batch_id, document_ids
