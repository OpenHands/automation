"""Guards for generic edits to factory-spec managed resources."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, status

from openhands.automation.models import Automation, Factory


def factory_spec_identifier_for_factory(factory: Factory) -> str | None:
    if factory.spec_identifier:
        return factory.spec_identifier
    metadata = factory.spec_metadata if isinstance(factory.spec_metadata, dict) else {}
    identifier = metadata.get("identifier")
    return identifier if isinstance(identifier, str) and identifier else None


def factory_spec_identifier_for_automation(automation: Automation) -> str | None:
    metadata = (
        automation.factory_spec_metadata
        if isinstance(automation.factory_spec_metadata, dict)
        else {}
    )
    identifier = metadata.get("identifier")
    return identifier if isinstance(identifier, str) and identifier else None


def is_factory_spec_managed_factory(factory: Factory) -> bool:
    return factory.spec_metadata is not None


def is_factory_spec_managed_automation(automation: Automation) -> bool:
    return (
        automation.factory_spec_member_id is not None
        and automation.factory_spec_metadata is not None
    )


FactorySpecResource = Literal["automation", "factory"]


def _raise_factory_spec_conflict(
    resource: FactorySpecResource, identifier: str | None
) -> None:
    identifier = identifier or "unknown"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This {resource} is managed by factory spec {identifier}. "
            f"Update the factory spec instance instead of editing this {resource} "
            "directly."
        ),
    )


def _assert_generic_operation_allowed(
    resource: FactorySpecResource, *, managed: bool, identifier: str | None
) -> None:
    if managed:
        _raise_factory_spec_conflict(resource, identifier)


def _assert_generic_automation_operation_allowed(automation: Automation) -> None:
    _assert_generic_operation_allowed(
        "automation",
        managed=is_factory_spec_managed_automation(automation),
        identifier=factory_spec_identifier_for_automation(automation),
    )


def _assert_generic_factory_operation_allowed(factory: Factory) -> None:
    _assert_generic_operation_allowed(
        "factory",
        managed=is_factory_spec_managed_factory(factory),
        identifier=factory_spec_identifier_for_factory(factory),
    )


def assert_generic_automation_update_allowed(automation: Automation) -> None:
    _assert_generic_automation_operation_allowed(automation)


def assert_generic_automation_delete_allowed(automation: Automation) -> None:
    _assert_generic_automation_operation_allowed(automation)


def assert_generic_factory_update_allowed(factory: Factory) -> None:
    _assert_generic_factory_operation_allowed(factory)


def assert_generic_factory_delete_allowed(factory: Factory) -> None:
    _assert_generic_factory_operation_allowed(factory)


def assert_generic_factory_detach_allowed(
    factory: Factory,
    automation: Automation,
) -> None:
    _assert_generic_automation_operation_allowed(automation)
    _assert_generic_factory_operation_allowed(factory)
