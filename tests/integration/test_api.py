"""Upload, status, idempotency, and review through the HTTP API."""

from tests.support import auth_headers, make_zip, payload


def test_upload_review_and_idempotency(client):
    body = make_zip(
        {
            "rentals/a.txt": b"Agreement for flat 12.",
            "rentals/b.txt": b"Agreement for flat 18.",
            "rentals/notes.xyz": b"ignore me",
            "rentals/c.txt": b"Agreement for flat 3.",
        }
    )
    created = client.post(
        "/api/v1/batches",
        headers=auth_headers(**{"Idempotency-Key": "batch-1"}),
        data={"payload": payload("effective_date", "monthly_rent", name="Rentals")},
        files={"file": ("contracts.zip", body, "application/zip")},
    )
    assert created.status_code == 202, created.text
    batch = created.json()
    assert batch["status"] == "completed"
    assert batch["total_documents"] == 4
    assert batch["processed_count"] == 3
    assert batch["skipped_count"] == 1
    assert created.headers["location"].endswith(batch["id"])

    replay = client.post(
        "/api/v1/batches",
        headers=auth_headers(**{"Idempotency-Key": "batch-1"}),
        data={"payload": payload("effective_date", "monthly_rent", name="Rentals")},
        files={"file": ("contracts.zip", body, "application/zip")},
    )
    assert replay.status_code == 202
    assert replay.json()["id"] == batch["id"]

    conflict = client.post(
        "/api/v1/batches",
        headers=auth_headers(**{"Idempotency-Key": "batch-1"}),
        data={"payload": payload("effective_date", name="Rentals")},
        files={"file": ("contracts.zip", body, "application/zip")},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "idempotency_conflict"

    listed = client.get("/api/v1/batches?limit=10", headers=auth_headers())
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    documents = client.get(f"/api/v1/batches/{batch['id']}/documents?limit=2", headers=auth_headers())
    page = documents.json()
    assert page["total"] == 4
    assert len(page["items"]) == 2

    extracted = next(item for item in client.get(
        f"/api/v1/batches/{batch['id']}/documents?limit=20", headers=auth_headers()
    ).json()["items"] if item["status"] == "extracted")
    detail = client.get(f"/api/v1/documents/{extracted['id']}", headers=auth_headers())
    assert detail.status_code == 200
    findings = detail.json()["findings"]
    assert [item["variable_name"] for item in findings] == ["effective_date", "monthly_rent"]

    finding_id = findings[0]["id"]
    accepted = client.post(
        f"/api/v1/findings/{finding_id}/accept",
        headers=auth_headers(),
        json={"note": "Matches the signature page"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["review_status"] == "accepted"

    again = client.post(f"/api/v1/findings/{finding_id}/accept", headers=auth_headers(), json={})
    assert again.status_code == 200
    assert again.json()["review_note"] == "Matches the signature page"

    rejected = client.post(f"/api/v1/findings/{finding_id}/reject", headers=auth_headers(), json={})
    assert rejected.status_code == 409
    assert rejected.json()["error_code"] == "review_conflict"

    missing = client.get("/api/v1/batches/00000000-0000-0000-0000-000000000000", headers=auth_headers())
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "batch_not_found"


def test_only_unsupported_files_are_rejected(client):
    response = client.post(
        "/api/v1/batches",
        headers=auth_headers(),
        data={"payload": payload("effective_date")},
        files={"file": ("c.zip", make_zip({"notes.xyz": b"nope"}), "application/zip")},
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "zip_no_processable_documents"


def test_ready(client):
    response = client.get("/api/v1/ready")
    if response.status_code == 503 and response.json()["details"]["reason"] in {"ConnectionError", "TimeoutError"}:
        return
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"
