"""Typed outcome value validation."""

import json
import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from openhands.automation.utils.time import to_utc


# Persisted factory registries and parser configs depend on this cap; lowering it
# would make existing saved outcome definitions invalid.
MAX_OUTCOME_KEYS = 50
# The contract the service writes. A stored key with no contract is contract 0,
# the alpha shape.
CURRENT_OUTCOME_CONTRACT = 1
MAX_OUTCOME_PAYLOAD_BYTES = 64 * 1024
MAX_OUTCOME_STRING_LENGTH = 2048
MAX_OUTCOME_STREAM_NAME_LENGTH = 50
OUTCOME_KEY_PATTERN = r"^[a-zA-Z0-9_.-]+$"
OUTCOME_STREAM_NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
# Reserved for metrics the platform computes itself; users and agents may not
# register or submit them.
RESERVED_OUTCOME_KEY_PREFIX = "platform."

OutcomeValueType = Literal["number", "string", "boolean", "datetime", "json"]
# How a plugin reports a key. ``events``: one fact for each event, and every
# fact counts. ``periods``: one number for each period, and a later report for
# the same period replaces the earlier one.
OutcomeReporting = Literal["events", "periods"]
# What a number means. ``flow``: an amount that happened, so amounts add up over
# time. ``level``: a reading of how much exists at a time, so readings do not.
OutcomeKind = Literal["flow", "level"]
OutcomeGrain = Literal["hour", "day", "week", "month"]
# A named, versioned contract for the value of a json key. The service checks
# every write against it.
OutcomeShape = Literal["table.v1"]
MAX_OUTCOME_DEDUPE_KEY_LENGTH = 200
MAX_OUTCOME_DIMENSIONS = 8
MAX_OUTCOME_DIMENSION_VALUE_LENGTH = 64
OutcomeAggregation = Literal[
    "sum", "count", "avg", "min", "max", "last", "count_true", "count_false"
]


def allowed_aggregations(
    value_type: OutcomeValueType, kind: OutcomeKind, reporting: OutcomeReporting
) -> list[OutcomeAggregation]:
    """The reads that mean something for a key. ``avg`` of readings reported for
    each event depends on how often the plugin reports, so only a level reported
    by period may average."""
    if value_type == "boolean":
        return ["count", "count_true", "count_false"]
    if value_type != "number":
        return ["count"]
    if kind == "flow":
        return ["sum", "count", "avg", "min", "max"]
    allowed: list[OutcomeAggregation] = ["last", "min", "max", "count"]
    if reporting == "periods":
        allowed.insert(1, "avg")
    return allowed


def check_aggregation(
    key: str,
    value_type: OutcomeValueType,
    kind: OutcomeKind,
    reporting: OutcomeReporting,
    operation: OutcomeAggregation,
) -> None:
    allowed = allowed_aggregations(value_type, kind, reporting)
    if operation not in allowed:
        raise ValueError(
            f"{operation} does not apply to outcome key {key!r}, a {kind} of type "
            f"{value_type}. Use one of: {', '.join(allowed)}"
        )


def validate_outcome_payload_size(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"payload must be strict JSON: {exc}") from exc
    if len(encoded) > MAX_OUTCOME_PAYLOAD_BYTES:
        raise ValueError(
            f"payload exceeds maximum size of {MAX_OUTCOME_PAYLOAD_BYTES} bytes"
        )
    return payload


def validate_outcome_key(key: str) -> str:
    if len(key) > 100 or not re.fullmatch(OUTCOME_KEY_PATTERN, key):
        raise ValueError(f"Invalid outcome key: {key!r}")
    if key.lower().startswith(RESERVED_OUTCOME_KEY_PREFIX):
        raise ValueError(
            f"Outcome keys starting with {RESERVED_OUTCOME_KEY_PREFIX!r} are "
            f"reserved for the platform: {key!r}"
        )
    return key


def validate_outcome_stream_name(stream_name: str) -> str:
    if len(stream_name) > MAX_OUTCOME_STREAM_NAME_LENGTH or not re.fullmatch(
        OUTCOME_STREAM_NAME_PATTERN, stream_name
    ):
        raise ValueError(f"Invalid outcome stream name: {stream_name!r}")
    return stream_name


def normalize_outcome_dimensions(dimensions: dict[str, str]) -> dict[str, str]:
    """Check dimensions and return them with sorted keys, one form per set."""
    if len(dimensions) > MAX_OUTCOME_DIMENSIONS:
        raise ValueError(f"At most {MAX_OUTCOME_DIMENSIONS} dimensions are allowed")
    for name, value in dimensions.items():
        if not re.fullmatch(OUTCOME_KEY_PATTERN, name) or len(name) > 40:
            raise ValueError(f"Invalid dimension name: {name!r}")
        if not 0 < len(value) <= MAX_OUTCOME_DIMENSION_VALUE_LENGTH:
            raise ValueError(
                f"Dimension {name!r} must be 1 to "
                f"{MAX_OUTCOME_DIMENSION_VALUE_LENGTH} characters"
            )
    return dict(sorted(dimensions.items()))


def _validate_string(value: str, key: str) -> str:
    if len(value) > MAX_OUTCOME_STRING_LENGTH:
        raise ValueError(
            f"Outcome value '{key}' exceeds {MAX_OUTCOME_STRING_LENGTH} characters"
        )
    return value


def validate_outcome_number(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"Outcome value '{key}' is not a number")
    if abs(value) > 2**53:
        raise ValueError(f"Outcome value {key!r} exceeds the 2^53 numeric limit")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"Outcome value '{key}' must be finite")
    return numeric


def validate_outcome_datetime(value: Any, key: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Outcome value '{key}' is not an ISO datetime string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"Outcome value '{key}' is not an ISO datetime string"
        ) from exc
    try:
        return to_utc(parsed)
    except ValueError as exc:
        raise ValueError(f"Outcome value '{key}': {exc}") from None


def _validate_json_value(value: Any, key: str) -> Any:
    if value is None:
        raise ValueError(f"Outcome value '{key}' cannot be null")
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Outcome value '{key}' is not strict JSON: {exc}") from exc
    return value


def _typed_columns(
    key: str, value: Any, value_type: OutcomeValueType
) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "key": key,
        "value_type": value_type,
        "numeric_value": None,
        "text_value": None,
        "boolean_value": None,
        "datetime_value": None,
        "json_value": None,
    }
    if value_type == "number":
        columns["numeric_value"] = validate_outcome_number(value, key)
    elif value_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"Outcome value '{key}' is not a string")
        columns["text_value"] = _validate_string(value, key)
    elif value_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"Outcome value '{key}' is not a boolean")
        columns["boolean_value"] = value
    elif value_type == "datetime":
        columns["datetime_value"] = validate_outcome_datetime(value, key)
    elif value_type == "json":
        columns["json_value"] = _validate_json_value(value, key)
    else:
        raise ValueError(f"Unsupported outcome value type: {value_type}")
    return columns


def _flat_value_type(value: Any, key: str) -> OutcomeValueType:
    if value is None:
        raise ValueError(f"Outcome value '{key}' cannot be null")
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        validate_outcome_number(value, key)
        return "number"
    if isinstance(value, str):
        _validate_string(value, key)
        return "string"
    raise ValueError(
        f"Outcome value '{key}' must be a string, finite number, or boolean"
    )


def extract_outcome_value_columns(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a flat payload without parser configuration."""
    validate_outcome_payload_size(payload)
    if len(payload) > MAX_OUTCOME_KEYS:
        raise ValueError(f"At most {MAX_OUTCOME_KEYS} outcome keys are allowed")
    return [
        _typed_columns(validate_outcome_key(key), value, _flat_value_type(value, key))
        for key, value in payload.items()
    ]


def normalize_outcome_values(values: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate already-typed facts before persistence."""
    if not 0 < len(values) <= MAX_OUTCOME_KEYS:
        raise ValueError(f"Submit between 1 and {MAX_OUTCOME_KEYS} outcome values")
    validate_outcome_payload_size({"values": values})
    keys = [item["key"] for item in values]
    if len(keys) != len(set(keys)):
        raise ValueError("Outcome keys must be unique within a submission")
    return [
        _typed_columns(
            validate_outcome_key(item["key"]), item["value"], item["value_type"]
        )
        for item in values
    ]
