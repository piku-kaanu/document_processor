"""Upload a tiny archive and wait until the batch is terminal.

Usage:
    set API_KEY=...
    python scripts/smoke.py
"""

import io
import json
import os
import time
import urllib.error
import urllib.request
import zipfile


def main() -> None:
    base = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
    api_key = os.environ["API_KEY"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("sample.txt", b"This is a sample contract.")
    boundary = "----document-processor-smoke"
    payload = json.dumps({"name": "smoke", "variables": ["effective_date", "governing_law"]}).encode()
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="payload"\r\n\r\n',
            payload,
            b"\r\n",
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="file"; filename="sample.zip"\r\n',
            b"Content-Type: application/zip\r\n\r\n",
            archive.getvalue(),
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    request = urllib.request.Request(
        f"{base}/api/v1/batches",
        data=body,
        headers={
            "X-API-Key": api_key,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        batch = json.loads(response.read().decode())
    batch_id = batch["id"]
    deadline = time.time() + 60
    status = batch["status"]
    while status not in {"completed", "completed_with_errors", "failed"} and time.time() < deadline:
        time.sleep(1)
        poll = urllib.request.Request(
            f"{base}/api/v1/batches/{batch_id}",
            headers={"X-API-Key": api_key},
        )
        with urllib.request.urlopen(poll, timeout=30) as response:
            status = json.loads(response.read().decode())["status"]
    if status not in {"completed", "completed_with_errors"}:
        raise SystemExit(f"Batch {batch_id} finished as {status}")
    print(f"Batch {batch_id} {status}")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as exc:
        raise SystemExit(exc.read().decode()) from exc
