"""Guards for generic edits to factory-spec managed resources."""

from __future__ import annotations

from typing import Literal, NoReturn

from fastapi import HTTPException, status

from openhands.automation.models import Automation, Factory


FactorySpecResource = Literal["automation", "factory"]


def is_factory_spec_managed_factory(factory: Factory) -> bool:
    return factory.spec_metadata is not None


def is_factory_spec_managed_automation(automation: Automation) -> bool:
    return (
        automation.factory_spec_member_id is not None
        and automation.factory_spec_metadata is not None
    )


def _raise_factory_spec_conflict(resource: FactorySpecResource) -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This {resource} is managed by a factory spec. "
            f"Update the factory spec instance instead of editing this {resource} "
            "directly."
        ),
    )


def assert_direct_automation_edit_allowed(automation: Automation) -> None:
    if is_factory_spec_managed_automation(automation):
        _raise_factory_spec_conflict("automation")


def assert_direct_factory_edit_allowed(factory: Factory) -> None:
    if is_factory_spec_managed_factory(factory):
        _raise_factory_spec_conflict("factory")
