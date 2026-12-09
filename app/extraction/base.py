from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


class ExtractionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ExtractionTimeout(ExtractionError):
    def __init__(self, message: str = "Extraction timed out.") -> None:
        super().__init__("extraction_timeout", message)


@dataclass(frozen=True)
class Variable:
    name: str
    description: str | None = None

    def as_dict(self) -> dict[str, str]:
        payload = {"name": self.name}
        if self.description:
            payload["description"] = self.description
        return payload


@dataclass(frozen=True)
class ExtractedValue:
    name: str
    value: str


class ExtractionClient(Protocol):
    def extract(
        self,
        *,
        document_id: UUID,
        storage_key: str,
        variables: list[Variable],
        timeout_s: float,
    ) -> list[ExtractedValue]: ...
