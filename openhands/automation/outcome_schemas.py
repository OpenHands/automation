"""Schemas for automation outcome submissions."""

import uuid
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from openhands.automation.outcome_values import (
    MAX_OUTCOME_DEDUPE_KEY_LENGTH,
    OutcomeAggregation,
    OutcomeValueType,
    normalize_outcome_dimensions,
    validate_outcome_payload_size,
)
from openhands.automation.utils.time import UtcDatetime


class OutcomeMetadata(BaseModel):
    """Fields that can apply to the whole submission or to individual facts."""

    model_config = ConfigDict(extra="forbid")

    period: str | None = Field(
        default=None,
        description=(
            "The period a key reported by period covers: 2026-11-24T14 (hour), "
            "2026-11-24 (day), 2026-W48 (ISO week) or 2026-11 (month), in UTC. "
            "The format must match the grain of the key."
        ),
    )
    effective_at: UtcDatetime | None = Field(
        default=None,
        description=(
            "The time a fact counts at, usually when it happened. Defaults to now. "
            "A key reported by period takes its time from period."
        ),
    )
    dedupe_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_OUTCOME_DEDUPE_KEY_LENGTH,
        description=(
            "Names the event a fact reports. A second submission of the "
            "same key and dedupe_key is ignored."
        ),
    )
    dimensions: dict[str, str] | None = Field(
        default=None,
        description=(
            "Labels such as the repository. A later total replaces an earlier "
            "one only when its automation, period and dimensions all match."
        ),
    )

    @model_validator(mode="after")
    def validate_dimensions(self) -> Self:
        if self.dimensions is not None:
            self.dimensions = normalize_outcome_dimensions(self.dimensions) or None
        return self


class TypedOutcomeValue(OutcomeMetadata):
    # Keep non-finite values visible to the strict JSON check in JSON mode.
    model_config = ConfigDict(ser_json_inf_nan="constants")

    key: str = Field(..., min_length=1, max_length=100)
    value_type: OutcomeValueType = Field(alias="type")
    value: Any


class SubmitOutcomeRequest(OutcomeMetadata):
    """Submit a flat payload or typed values.

    Each of period, effective_at, dedupe_key and dimensions can be supplied
    once for every fact or on individual values, never at both levels.
    """

    payload: dict[str, Any] | None = None
    values: list[TypedOutcomeValue] | None = None
    run_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def validate_shape(self) -> "SubmitOutcomeRequest":
        if (self.payload is None) == (self.values is None):
            raise ValueError("Provide exactly one of payload or values")
        if self.payload is not None:
            if not self.payload:
                raise ValueError("payload must not be empty")
            validate_outcome_payload_size(self.payload)
        for index, item in enumerate(self.values or []):
            # An explicit null cannot opt out of a shared field.
            if overlap := self.model_fields_set & item.model_fields_set:
                raise ValueError(
                    f"values[{index}] ({item.key!r}): {', '.join(sorted(overlap))} "
                    "also supplied at the top level"
                )
        return self

    def metadata_for(self, index: int) -> OutcomeMetadata:
        if self.values is None:
            return self
        shared = self.model_dump(
            include=set(OutcomeMetadata.model_fields), exclude_unset=True
        )
        return self.values[index].model_copy(update=shared)


class SubmitOutcomeResponse(BaseModel):
    stored: int
    duplicates: int = Field(
        default=0, description="Facts ignored because their dedupe_key was seen."
    )


class OutcomeValueResponse(BaseModel):
    id: uuid.UUID
    factory_id: uuid.UUID
    automation_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    source: str
    key: str
    stream_name: str | None = None
    value_type: str
    numeric_value: float | None = None
    text_value: str | None = None
    boolean_value: bool | None = None
    datetime_value: UtcDatetime | None = None
    json_value: Any | None = None
    created_at: UtcDatetime
    effective_at: UtcDatetime
    dedupe_key: str | None = None
    dimensions: dict[str, str] | None = None

    @computed_field
    @property
    def value(self) -> Any:
        if self.value_type == "number":
            return self.numeric_value
        if self.value_type == "string":
            return self.text_value
        if self.value_type == "boolean":
            return self.boolean_value
        if self.value_type == "datetime":
            return self.datetime_value
        if self.value_type == "json":
            return self.json_value
        return None

    model_config = ConfigDict(from_attributes=True)


class OutcomeValuesResponse(BaseModel):
    values: list[OutcomeValueResponse]
    total: int


class OutcomeAggregatePoint(BaseModel):
    time: UtcDatetime
    value: float | int | None
    count: int


class OutcomeAggregateResponse(BaseModel):
    key: str
    operation: OutcomeAggregation
    value: float | int | None = None
    count: int | None = None
    since: UtcDatetime | None = None
    until: UtcDatetime | None = None
    group_by: str | None = None
    points: list[OutcomeAggregatePoint] | None = None
