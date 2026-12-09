"""HTTP seam for a future extraction provider. Not wired to a live vendor."""

from __future__ import annotations

from uuid import UUID

import httpx

from app.extraction.base import ExtractedValue, ExtractionError, ExtractionTimeout, Variable


class HttpExtractionClient:
    def __init__(self, url: str | None, transport: httpx.BaseTransport | None = None) -> None:
        self.url = url
        self.transport = transport

    def extract(
        self,
        *,
        document_id: UUID,
        storage_key: str,
        variables: list[Variable],
        timeout_s: float,
    ) -> list[ExtractedValue]:
        if not self.url:
            raise ExtractionError("extraction_not_configured", "EXTRACTION_HTTP_URL is not set.")
        payload = {
            "document_id": str(document_id),
            "storage_key": storage_key,
            "variables": [variable.as_dict() for variable in variables],
        }
        try:
            with httpx.Client(timeout=timeout_s, transport=self.transport) as client:
                response = client.post(self.url, json=payload)
        except httpx.TimeoutException as exc:
            raise ExtractionTimeout("Extraction provider timed out.") from exc
        except httpx.HTTPError as exc:
            raise ExtractionError("extraction_failed", "Extraction provider request failed.") from exc

        if response.status_code >= 400:
            raise ExtractionError(
                "extraction_failed",
                f"Extraction provider returned HTTP {response.status_code}.",
            )
        try:
            body = response.json()
            findings = body["findings"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ExtractionError("validation_failed", "Extraction provider returned an unreadable body.") from exc

        values: list[ExtractedValue] = []
        if not isinstance(findings, list):
            raise ExtractionError("validation_failed", "Extraction provider findings must be a list.")
        for item in findings:
            if not isinstance(item, dict) or "name" not in item or item.get("value") is None:
                raise ExtractionError("validation_failed", "Extraction provider finding is missing a value.")
            values.append(ExtractedValue(name=str(item["name"]), value=str(item["value"])))
        return values
