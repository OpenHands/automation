"""Factory metric card and outcome key declarations."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openhands.automation.outcome_shapes import TableColumn
from openhands.automation.outcome_values import (
    CURRENT_OUTCOME_CONTRACT,
    OutcomeAggregation,
    OutcomeGrain,
    OutcomeKind,
    OutcomeReporting,
    OutcomeShape,
    OutcomeValueType,
    validate_outcome_key,
    validate_outcome_stream_name,
)
from openhands.automation.schemas import OutcomeKeyDefinition


CARD_ID_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


class AutomationOutcomeKeyDeclaration(OutcomeKeyDefinition):
    """Outcome key metadata declared by an automation plugin manifest."""

    value_type: OutcomeValueType = Field(alias="type")
    kind: OutcomeKind = "flow"
    reporting: OutcomeReporting = "events"
    grain: OutcomeGrain | None = None
    shape: OutcomeShape | None = None
    columns: list[TableColumn] | None = None


class MetricCardQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=100)
    stream_name: str | None = Field(default=None, min_length=1, max_length=50)
    operation: OutcomeAggregation

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        return validate_outcome_key(value)

    @field_validator("stream_name")
    @classmethod
    def validate_stream_name(cls, value: str | None) -> str | None:
        return validate_outcome_stream_name(value) if value is not None else None


class MetricCardDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["number", "currency", "percent", "duration"] | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=40)
    precision: int | None = Field(default=None, ge=0, le=6)
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class MetricCardDefaultView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: Literal["small", "medium", "large", "full"] | None = None
    chart: Literal["none", "sparkline"] | None = None
    window: Literal["24h", "7d", "30d", "all"] | None = None
    group_by: Literal["none", "hour", "day", "week"] | None = None
    headline: Literal["window_total", "rate", "last"] | None = None
    per: Literal["hour", "day", "week"] | None = None
    rate_of: OutcomeAggregation | None = None
    compare: Literal["previous_window"] | None = None


class MetricCardDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)
    type: Literal["metric"]
    title: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    query: MetricCardQuery
    display: MetricCardDisplay | None = None
    default_view: MetricCardDefaultView | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("title must not be blank")
        return stripped


class FactoryMetricsDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cards: list[MetricCardDeclaration] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_card_ids(self) -> FactoryMetricsDefinition:
        seen: set[str] = set()
        duplicates: list[str] = []
        for card in self.cards:
            if card.id in seen:
                duplicates.append(card.id)
            seen.add(card.id)
        if duplicates:
            raise ValueError(
                "Duplicate metric card id(s): " + ", ".join(sorted(set(duplicates)))
            )
        return self


def outcome_declaration_dump(
    declaration: OutcomeKeyDefinition,
) -> dict[str, Any]:
    return declaration.model_copy(
        update={"contract": CURRENT_OUTCOME_CONTRACT}
    ).model_dump(by_alias=True, exclude_defaults=True, exclude_none=True)


def outcome_declarations_for_manifest(manifest: Any) -> dict[str, dict[str, Any]]:
    outcomes = getattr(manifest, "outcomes", None)
    if outcomes is None:
        return {}
    return {
        key: outcome_declaration_dump(definition)
        for key, definition in outcomes.keys.items()
    }


def collect_factory_outcome_keys(members: Iterable[Any]) -> dict[str, dict[str, Any]]:
    keys: dict[str, dict[str, Any]] = {}
    for member in members:
        for key, definition in outcome_declarations_for_manifest(
            member.manifest
        ).items():
            keys.setdefault(key, definition)
    return keys
