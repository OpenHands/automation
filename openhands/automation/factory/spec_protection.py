"""Guards for generic edits to factory-spec managed resources."""

from __future__ import annotations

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


def assert_generic_automation_update_allowed(automation: Automation) -> None:
    if not is_factory_spec_managed_automation(automation):
        return
    identifier = factory_spec_identifier_for_automation(automation) or "unknown"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This automation is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this automation "
            "directly."
        ),
    )


def assert_generic_automation_delete_allowed(automation: Automation) -> None:
    if not is_factory_spec_managed_automation(automation):
        return
    identifier = factory_spec_identifier_for_automation(automation) or "unknown"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This automation is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this automation "
            "directly."
        ),
    )


def assert_generic_factory_update_allowed(factory: Factory) -> None:
    if not is_factory_spec_managed_factory(factory):
        return
    identifier = factory_spec_identifier_for_factory(factory) or "unknown"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This factory is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this factory "
            "directly."
        ),
    )


def assert_generic_factory_delete_allowed(factory: Factory) -> None:
    if not is_factory_spec_managed_factory(factory):
        return
    identifier = factory_spec_identifier_for_factory(factory) or "unknown"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This factory is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this factory "
            "directly."
        ),
    )


def assert_generic_factory_detach_allowed(
    factory: Factory,
    automation: Automation,
) -> None:
    if is_factory_spec_managed_automation(automation):
        identifier = factory_spec_identifier_for_automation(automation) or "unknown"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This automation is managed by factory spec {identifier}. "
                "Update the factory spec instance instead of editing this automation "
                "directly."
            ),
        )
    if is_factory_spec_managed_factory(factory):
        identifier = factory_spec_identifier_for_factory(factory) or "unknown"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This factory is managed by factory spec {identifier}. "
                "Update the factory spec instance instead of editing this factory "
                "directly."
            ),
        )
