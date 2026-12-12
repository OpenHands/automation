"""Guards for generic edits to factory-spec managed resources."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException, status
from pydantic import BaseModel

from openhands.automation.models import Automation, Factory


PROTECTED_FACTORY_SPEC_MEMBER_UPDATE_FIELDS = frozenset(
    {
        "agent_profile_id",
        "config",
        "entrypoint",
        "factory_id",
        "model",
        "plugin",
        "prompt",
        "setup_script_path",
        "tarball_path",
        "trigger",
    }
)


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


def factory_spec_automation_conflict(automation: Automation) -> HTTPException:
    identifier = factory_spec_identifier_for_automation(automation) or "unknown"
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This automation is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this automation "
            "directly."
        ),
    )


def factory_spec_factory_conflict(factory: Factory) -> HTTPException:
    identifier = factory_spec_identifier_for_factory(factory) or "unknown"
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This factory is managed by factory spec {identifier}. "
            "Update the factory spec instance instead of editing this factory directly."
        ),
    )


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if not isinstance(value, Mapping):
        return {}
    return {key: item for key, item in value.items() if item is not None}


def _plugin_source_changed(automation: Automation, requested: Any) -> bool:
    if requested is None:
        return False
    current_spec = (
        automation.plugin_spec if isinstance(automation.plugin_spec, dict) else {}
    )
    return _json_mapping(current_spec.get("plugin")) != _json_mapping(requested)


def _plugin_config_changed(automation: Automation, requested: Any) -> bool:
    if requested is None:
        return False
    current_spec = (
        automation.plugin_spec if isinstance(automation.plugin_spec, dict) else {}
    )
    return current_spec.get("config") != requested


def _trigger_changed(automation: Automation, requested: Any) -> bool:
    metadata = (
        automation.factory_spec_metadata
        if isinstance(automation.factory_spec_metadata, dict)
        else {}
    )
    if "trigger" not in metadata:
        return False
    return automation.trigger != requested


def factory_spec_member_protected_update_fields(
    automation: Automation, update_data: Mapping[str, Any]
) -> set[str]:
    if not is_factory_spec_managed_automation(automation):
        return set()

    changed: set[str] = set()
    for field in PROTECTED_FACTORY_SPEC_MEMBER_UPDATE_FIELDS & update_data.keys():
        requested = update_data[field]
        if field == "factory_id":
            if requested != automation.factory_id:
                changed.add(field)
        elif field == "plugin":
            if _plugin_source_changed(automation, requested):
                changed.add(field)
        elif field == "config":
            if _plugin_config_changed(automation, requested):
                changed.add(field)
        elif field == "trigger":
            if _trigger_changed(automation, requested):
                changed.add(field)
        elif getattr(automation, field) != requested:
            changed.add(field)
    return changed


def assert_factory_spec_member_generic_update_allowed(
    automation: Automation,
    update_data: Mapping[str, Any],
    *,
    allow_factory_spec_managed: bool = False,
) -> None:
    if allow_factory_spec_managed:
        return
    if factory_spec_member_protected_update_fields(automation, update_data):
        raise factory_spec_automation_conflict(automation)


def assert_factory_spec_member_generic_delete_allowed(
    automation: Automation, *, allow_factory_spec_managed: bool = False
) -> None:
    if allow_factory_spec_managed:
        return
    if is_factory_spec_managed_automation(automation):
        raise factory_spec_automation_conflict(automation)


def assert_generic_factory_detach_allowed(
    factory: Factory,
    automation: Automation,
    *,
    allow_factory_spec_managed: bool = False,
) -> None:
    if allow_factory_spec_managed:
        return
    if is_factory_spec_managed_factory(factory) and is_factory_spec_managed_automation(
        automation
    ):
        raise factory_spec_automation_conflict(automation)
