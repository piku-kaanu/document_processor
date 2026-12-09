from fastapi.testclient import TestClient

from app.main import app
from tests.support import auth_headers, make_zip, payload


def test_health_and_auth_and_validation():
    with TestClient(app) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.headers["x-request-id"]

        missing = client.post("/api/v1/batches")
        assert missing.status_code == 401
        assert missing.json()["error_code"] == "unauthorized"

        rejected = client.post(
            "/api/v1/batches",
            headers=auth_headers(),
            data={"payload": payload("EffectiveDate")},
            files={"file": ("c.zip", make_zip({"a.txt": b"hello"}), "application/zip")},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error_code"] == "variables_invalid"

        slipped = client.post(
            "/api/v1/batches",
            headers=auth_headers(),
            data={"payload": payload("effective_date")},
            files={"file": ("c.zip", make_zip({"../evil.txt": b"hello"}), "application/zip")},
        )
        assert slipped.status_code == 400
        assert slipped.json()["error_code"] == "zip_slip"
