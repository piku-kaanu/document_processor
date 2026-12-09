"""Deterministic stand-in for an OCR or LLM extractor.

Values are seeded by document id and variable name, so a retry returns the same
finding. Failure and timeout rates are off unless a test or incident drill sets them.
"""

from __future__ import annotations

import hashlib
import random
import time
from datetime import date, timedelta
from uuid import UUID

from app.core.config import get_settings
from app.extraction.base import ExtractedValue, ExtractionError, ExtractionTimeout, Variable
from app.storage.base import Storage

_JURISDICTIONS = (
    "State of Delaware",
    "England and Wales",
    "State of California",
    "India",
)
_CLAUSES = (
    "Either party may terminate for material breach if the breach remains uncured for 30 days after notice.",
    "Either party may terminate for convenience with written notice equal to the notice period.",
    "The agreement ends on the expiry date unless the parties renew it in writing.",
)
_MONEY_SUFFIXES = ("_rent", "_deposit", "_charges", "_amount", "_fee")


def _stable_rng(document_id: UUID, name: str) -> random.Random:
    digest = hashlib.sha256(f"{document_id}:{name}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def value_for(document_id: UUID, name: str) -> str:
    rng = _stable_rng(document_id, name)
    if name == "notice_period" or name.endswith("_notice_period"):
        return rng.choice(("30 days", "60 days", "90 days"))
    if name == "governing_law" or name.endswith("_governing_law"):
        return rng.choice(_JURISDICTIONS)
    if name.endswith("_date") or name.startswith("date_"):
        chosen = date(2020, 1, 1) + timedelta(days=rng.randint(0, 2000))
        return chosen.isoformat()
    if any(name.endswith(suffix) for suffix in _MONEY_SUFFIXES):
        amount = rng.randint(100, 100_000) + (rng.randint(0, 99) / 100)
        return f"{amount:.2f}"
    if name.endswith("_clause"):
        return rng.choice(_CLAUSES)
    token = hashlib.sha256(f"{document_id}:{name}".encode("utf-8")).hexdigest()[:8]
    return f"mock_{token}"


class MockExtractionClient:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def extract(
        self,
        *,
        document_id: UUID,
        storage_key: str,
        variables: list[Variable],
        timeout_s: float,
    ) -> list[ExtractedValue]:
        if not self.storage.exists(storage_key):
            raise ExtractionError("missing_object", "Document object is missing from storage.")

        settings = get_settings()
        roll = random.random()
        if roll < settings.mock_failure_rate:
            raise ExtractionError("extraction_failed", "Mock extractor was configured to fail this call.")
        if roll < settings.mock_failure_rate + settings.mock_timeout_rate:
            time.sleep(timeout_s + 0.01)
            raise ExtractionTimeout("Mock extractor exceeded the timeout.")

        low = settings.mock_latency_ms_min
        high = max(low, settings.mock_latency_ms_max)
        delay_ms = random.randint(low, high) if high else 0
        if delay_ms:
            time.sleep(delay_ms / 1000)

        return [ExtractedValue(name=variable.name, value=value_for(document_id, variable.name)) for variable in variables]
