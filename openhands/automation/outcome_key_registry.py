"""Read a factory's stored outcome keys one key at a time.

One key this release cannot read must not break the rest of the factory.
"""

from dataclasses import dataclass
from typing import Any, Final

from pydantic import ValidationError

from openhands.automation.models import Factory as FactoryRow
from openhands.automation.schemas import OutcomeKeyDefinition, UnsupportedOutcomeKey


MAX_REASON_LENGTH: Final[int] = 300


def _reason(error: ValidationError) -> str:
    parts = []
    for item in error.errors(include_url=False):
        field = ".".join(str(part) for part in item["loc"])
        message = item["msg"].removeprefix("Value error, ")
        parts.append(f"{field}: {message}" if field else message)
    return "; ".join(parts)[:MAX_REASON_LENGTH]


def _declared_contract(spec: Any) -> int | None:
    """The contract a stored key declares: 0 when it has none, None when unreadable."""
    contract = spec.get("contract", 0) if isinstance(spec, dict) else None
    return contract if type(contract) is int else None


@dataclass(frozen=True)
class OutcomeKeys:
    """A factory's stored outcome keys, split into the ones this release reads
    and the ones it cannot."""

    supported: dict[str, OutcomeKeyDefinition]
    unsupported: list[UnsupportedOutcomeKey]

    @classmethod
    def read(cls, stored: dict[str, Any] | None) -> "OutcomeKeys":
        supported: dict[str, OutcomeKeyDefinition] = {}
        unsupported: list[UnsupportedOutcomeKey] = []
        for key, spec in (stored or {}).items():
            try:
                supported[key] = OutcomeKeyDefinition.model_validate(spec)
            except ValidationError as error:
                unsupported.append(
                    UnsupportedOutcomeKey(
                        key=key,
                        contract=_declared_contract(spec),
                        reason=_reason(error),
                    )
                )
        return cls(supported=supported, unsupported=unsupported)


def unsupported_outcome_key_reason(factory: FactoryRow, key: str) -> str | None:
    """Why the stored ``key`` cannot be read, or None if it is read or absent."""
    stored = factory.outcome_keys or {}
    if key not in stored:
        return None
    unsupported = OutcomeKeys.read({key: stored[key]}).unsupported
    return unsupported[0].reason if unsupported else None
