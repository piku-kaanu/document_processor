"""Parse the variable list captured on a batch. The snapshot is immutable after create."""

from __future__ import annotations

import hashlib
import json
import re

from app.core.errors import AppError
from app.extraction.base import Variable

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_VARIABLES = 50
MAX_DESCRIPTION = 500
MAX_NAME = 200


def parse_variables(raw_payload: str) -> tuple[str | None, list[Variable]]:
    try:
        data = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        raise AppError("variables_invalid", "payload must be JSON.") from exc
    if not isinstance(data, dict):
        raise AppError("variables_invalid", "payload must be a JSON object.")

    name = data.get("name")
    if name is not None:
        if not isinstance(name, str):
            raise AppError("variables_invalid", "Batch name must be a string.")
        name = name.strip() or None
        if name is not None and len(name) > MAX_NAME:
            raise AppError("variables_invalid", "Batch name is too long.", details={"limit": MAX_NAME})

    raw_variables = data.get("variables")
    if not isinstance(raw_variables, list) or not raw_variables:
        raise AppError("variables_invalid", "At least one variable is required.")
    if len(raw_variables) > MAX_VARIABLES:
        raise AppError(
            "variables_invalid",
            f"At most {MAX_VARIABLES} variables are allowed.",
            details={"limit": MAX_VARIABLES, "actual": len(raw_variables)},
        )

    seen: set[str] = set()
    variables: list[Variable] = []
    for item in raw_variables:
        variable_name, description = _one_variable(item)
        if variable_name in seen:
            raise AppError(
                "variables_invalid",
                f"Duplicate variable name '{variable_name}'.",
                details={"name": variable_name},
            )
        seen.add(variable_name)
        variables.append(Variable(name=variable_name, description=description))
    return name, variables


def _one_variable(item: object) -> tuple[str, str | None]:
    description: str | None = None
    if isinstance(item, str):
        variable_name = item
    elif isinstance(item, dict):
        variable_name = item.get("name")
        description = item.get("description")
        if description is not None:
            if not isinstance(description, str):
                raise AppError("variables_invalid", "Variable description must be a string.")
            description = description.strip() or None
            if description is not None and len(description) > MAX_DESCRIPTION:
                raise AppError(
                    "variables_invalid",
                    "Variable description is too long.",
                    details={"limit": MAX_DESCRIPTION},
                )
    else:
        raise AppError("variables_invalid", "Each variable must be a name or an object with a name.")

    if not isinstance(variable_name, str) or NAME_RE.fullmatch(variable_name) is None:
        raise AppError(
            "variables_invalid",
            "Variable names must match ^[a-z][a-z0-9_]{0,63}$.",
            details={"name": variable_name if isinstance(variable_name, str) else None},
        )
    return variable_name, description


def fingerprint(variables: list[Variable], file_sha256: str) -> str:
    payload = {
        "variables": [variable.as_dict() for variable in variables],
        "file_sha256": file_sha256,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
