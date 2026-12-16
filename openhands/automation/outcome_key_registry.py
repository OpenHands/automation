"""Read a factory's stored outcome keys one key at a time.

One key this release cannot read must not break the rest of the factory.
"""

from typing import Any

from pydantic import ValidationError

from openhands.automation.models import Factory
from openhands.automation.schemas import OutcomeKeyDefinition, UnsupportedOutcomeKey


MAX_REASON_LENGTH = 300


def _reason(error: ValidationError) -> str:
    parts = []
    for item in error.errors(include_url=False):
        field = ".".join(str(part) for part in item["loc"])
        message = item["msg"].removeprefix("Value error, ")
        parts.append(f"{field}: {message}" if field else message)
    return "; ".join(parts)[:MAX_REASON_LENGTH]


def read_outcome_keys(
    stored: dict[str, Any] | None,
) -> tuple[dict[str, OutcomeKeyDefinition], list[UnsupportedOutcomeKey]]:
    supported: dict[str, OutcomeKeyDefinition] = {}
    unsupported: list[UnsupportedOutcomeKey] = []
    for key, spec in (stored or {}).items():
        try:
            supported[key] = OutcomeKeyDefinition.model_validate(spec)
        except ValidationError as error:
            unsupported.append(
                UnsupportedOutcomeKey(
                    key=key,
                    contract=spec.get("contract") if isinstance(spec, dict) else None,
                    reason=_reason(error),
                )
            )
    return supported, unsupported


def unsupported_outcome_key_reason(factory: Factory, key: str) -> str | None:
    """Why the stored ``key`` cannot be read, or None if it is read or absent."""
    stored = factory.outcome_keys or {}
    if key not in stored:
        return None
    for item in read_outcome_keys({key: stored[key]})[1]:
        return item.reason
    return None
