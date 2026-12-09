from pathlib import Path
from uuid import uuid4

import pytest

from app.core.errors import AppError
from app.services.archive import ArchiveLimits, safe_archive_path, stage_zip
from app.storage.local import LocalStorage
from tests.support import make_zip


LIMITS = ArchiveLimits(max_documents=5, max_document_bytes=20, max_uncompressed_bytes=30)


def _stage(tmp_path: Path, files: dict[str, bytes], limits: ArchiveLimits = LIMITS):
    archive_path = tmp_path / "batch.zip"
    archive_path.write_bytes(make_zip(files))
    storage = LocalStorage(tmp_path / "store")
    return stage_zip(archive_path, uuid4(), storage, limits)


def test_safe_path_normalizes_and_rejects_traversal():
    assert safe_archive_path(r"contracts\a.txt") == "contracts/a.txt"
    with pytest.raises(AppError) as escaped:
        safe_archive_path("../evil.txt")
    assert escaped.value.error_code == "zip_slip"
    with pytest.raises(AppError):
        safe_archive_path("/etc/passwd")


def test_stage_keeps_supported_files_and_skips_the_rest(tmp_path: Path):
    staged = _stage(
        tmp_path,
        {
            "rent.txt": b"rent",
            "notes.xyz": b"nope",
            "__MACOSX/._rent.txt": b"meta",
            "folder/": b"",
        },
    )
    by_path = {item.relative_path: item.status for item in staged}
    assert by_path["rent.txt"] == "queued"
    assert by_path["notes.xyz"] == "skipped"
    assert by_path["__MACOSX/._rent.txt"] == "skipped"
    assert "folder/" not in by_path


def test_stage_rejects_slip_count_size_and_empty(tmp_path: Path):
    with pytest.raises(AppError) as slip:
        _stage(tmp_path, {"../evil.txt": b"x"})
    assert slip.value.error_code == "zip_slip"

    with pytest.raises(AppError) as crowded:
        _stage(tmp_path, {f"{index}.txt": b"x" for index in range(6)})
    assert crowded.value.error_code == "zip_too_many_files"

    with pytest.raises(AppError) as large:
        _stage(tmp_path, {"big.txt": b"x" * 21})
    assert large.value.error_code == "zip_entry_too_large"

    with pytest.raises(AppError) as total:
        _stage(
            tmp_path,
            {"a.txt": b"123456789012345", "b.txt": b"123456789012345"},
            ArchiveLimits(max_documents=5, max_document_bytes=20, max_uncompressed_bytes=20),
        )
    assert total.value.error_code == "zip_too_large"

    with pytest.raises(AppError) as useless:
        _stage(tmp_path, {"notes.xyz": b"nope"})
    assert useless.value.error_code == "zip_no_processable_documents"

    archive_path = tmp_path / "empty.zip"
    archive_path.write_bytes(make_zip({}))
    with pytest.raises(AppError) as empty:
        stage_zip(archive_path, uuid4(), LocalStorage(tmp_path / "empty-store"), LIMITS)
    assert empty.value.error_code == "zip_invalid"

    junk = tmp_path / "not.zip"
    junk.write_bytes(b"hello")
    with pytest.raises(AppError) as invalid:
        stage_zip(junk, uuid4(), LocalStorage(tmp_path / "junk-store"), LIMITS)
    assert invalid.value.error_code == "zip_invalid"
