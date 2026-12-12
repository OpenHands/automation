"""Factory plugin specification preflight support."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from jsonschema import (
    Draft202012Validator,
    ValidationError as JSONSchemaValidationError,
    validators as jsonschema_validators,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from openhands.automation.plugin_specs import (
    PLUGIN_AUTOMATION_KEY,
    AutomationPluginManifest,
    AutomationPluginSource,
    PluginSecretLookup,
    PluginSpecError,
    no_plugin_secrets,
    plugin_fetch_error,
    plugin_secret_names,
    plugin_source_secret_names,
    preflight_manifest,
    resolve_suggested_trigger,
    validate_plugin_config,
    validate_plugin_source_allowed,
    validate_required_plugins,
)
from openhands.automation.schemas import AutomationResponse, FactoryResponse, Trigger
from openhands.sdk.plugin import preflight_plugin
from openhands.sdk.secret import SecretValue


FACTORY_PLUGIN_KEY = "factory"
FACTORY_SCHEMA_VERSION = "openhands.factory.plugin.v1"
FACTORY_DESCRIPTION_FILENAME = "Factory.MD"
FACTORY_DESCRIPTION_MAX_BYTES = 64 * 1024
_INPUT_TEMPLATE_RE = re.compile(
    r"{{\s*(?P<json>json\s+)?inputs\.(?P<path>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*}}"
)
_TRIGGER_ADAPTER: TypeAdapter[Trigger] = TypeAdapter(Trigger)


class FactorySpecPreflightError(BaseModel):
    """A UI-friendly factory preflight validation error."""

    model_config = ConfigDict(extra="forbid")

    code: str
    location: str
    message: str
    hint: str | None = None


class FactoryMemberPluginReference(BaseModel):
    """A factory member plugin reference.

    A reference with no source is relative to the factory plugin repository and
    must only name a repo_path. A reference with a source follows the normal
    automation plugin source contract.
    """

    model_config = ConfigDict(extra="forbid")

    source: str | None = Field(default=None, min_length=1)
    ref: str | None = Field(default=None, min_length=1)
    repo_path: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_reference(self) -> FactoryMemberPluginReference:
        if self.source is None:
            if self.ref is not None:
                raise ValueError("same-repository member references cannot set ref")
            if self.repo_path is None:
                raise ValueError("same-repository member references must set repo_path")
            AutomationPluginSource(
                source="github:OpenHands/extensions", repo_path=self.repo_path
            )
            return self
        AutomationPluginSource.model_validate(self.model_dump(exclude_none=True))
        return self

    def to_external_source(self) -> AutomationPluginSource:
        if self.source is None:
            raise ValueError("same-repository member reference has no source")
        return AutomationPluginSource.model_validate(self.model_dump(exclude_none=True))


class FactoryMemberSpec(BaseModel):
    """Member automation declared by a factory manifest."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=100)
    plugin: FactoryMemberPluginReference
    config_template: dict[str, Any] = Field(default_factory=dict)
    trigger: Trigger | None = None
    trigger_template: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_trigger_source(self) -> FactoryMemberSpec:
        if self.trigger is not None and self.trigger_template is not None:
            raise ValueError("Only one of trigger or trigger_template may be set")
        return self


class FactoryPluginDefinition(BaseModel):
    """Factory metadata embedded under .plugin/plugin.json's factory key."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["openhands.factory.plugin.v1"]
    inputs_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    automations: list[FactoryMemberSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_inputs_schema(self) -> FactoryPluginDefinition:
        schema_type = self.inputs_schema.get("type") if self.inputs_schema else "object"
        if schema_type != "object":
            raise ValueError("inputs_schema.type must be 'object' when provided")
        Draft202012Validator.check_schema(self.inputs_schema or {"type": "object"})
        return self


class FactoryPluginManifest(FactoryPluginDefinition):
    """Complete factory plugin metadata resolved from a plugin manifest."""

    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class FactorySpecPreflightRequest(BaseModel):
    """Read-only factory preflight request."""

    model_config = ConfigDict(extra="forbid")

    plugin: AutomationPluginSource
    inputs: dict[str, Any] = Field(default_factory=dict)


class FactorySpecInstallRequest(FactorySpecPreflightRequest):
    """Install a spec-managed factory from a factory plugin."""

    name: str = Field(..., min_length=1, max_length=255)
    identifier: str = Field(..., min_length=1, max_length=255)

    @field_validator("name", "identifier")
    @classmethod
    def strip_non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped


class FactorySpecUpdateRequest(BaseModel):
    """Update an installed factory spec by re-pulling or changing its plugin."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["repull"] | None = None
    plugin: AutomationPluginSource | None = None
    confirm_destructive: bool = False

    @model_validator(mode="after")
    def validate_update_target(self) -> FactorySpecUpdateRequest:
        if self.mode is None and self.plugin is None:
            raise ValueError("Either mode='repull' or plugin must be provided")
        if self.mode is not None and self.plugin is not None:
            raise ValueError("Only one of mode or plugin may be provided")
        return self


class FactoryPluginPreview(BaseModel):
    """Resolved factory plugin identity and manifest."""

    model_config = ConfigDict(extra="forbid")

    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_ref: str | None = None
    manifest: FactoryPluginManifest
    description: str | None = None


class FactoryMemberPluginPreview(BaseModel):
    """Resolved member automation plugin identity."""

    model_config = ConfigDict(extra="forbid")

    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_ref: str | None = None
    same_repository: bool = False


class FactoryMemberRuntimeSummary(BaseModel):
    """Runtime requirements surfaced to setup UIs."""

    model_config = ConfigDict(extra="forbid")

    agent_profile: dict[str, Any] | None = None
    llm_profile: dict[str, Any] | None = None
    required_tools: list[str] = Field(default_factory=list)
    required_mcp_servers: list[str] = Field(default_factory=list)
    required_secrets: list[str] = Field(default_factory=list)
    plugin_source_secrets: list[str] = Field(default_factory=list)
    required_plugins: list[dict[str, Any]] = Field(default_factory=list)


class FactoryMemberPreview(BaseModel):
    """Resolved member automation preview."""

    model_config = ConfigDict(extra="forbid")

    id: str
    plugin: FactoryMemberPluginPreview
    manifest: AutomationPluginManifest
    config: dict[str, Any]
    trigger: Trigger | None = None
    runtime: FactoryMemberRuntimeSummary


class FactorySpecInstallResponse(BaseModel):
    """Installed spec-managed factory and materialized member automations."""

    model_config = ConfigDict(extra="forbid")

    factory: FactoryResponse
    automations: list[AutomationResponse]


class FactorySpecChangeSource(BaseModel):
    """Source identity shown in factory spec update previews."""

    model_config = ConfigDict(extra="forbid")

    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_sha: str | None = None


class FactorySpecChangeEntry(BaseModel):
    """Per-member update preview entry."""

    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "member_added",
        "member_updated",
        "member_removed",
        "member_unchanged",
    ]
    member_id: str
    destructive: bool
    message: str
    before: FactorySpecChangeSource | None = None
    after: FactorySpecChangeSource | None = None
    changed_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FactorySpecChangeSummary(BaseModel):
    """Summary counts for a factory spec update preview."""

    model_config = ConfigDict(extra="forbid")

    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    destructive: int = 0
    warnings: int = 0


class FactorySpecUpdatePreviewResponse(BaseModel):
    """Preview of changes for an installed factory spec update."""

    model_config = ConfigDict(extra="forbid")

    valid: bool
    summary: FactorySpecChangeSummary = Field(default_factory=FactorySpecChangeSummary)
    changes: list[FactorySpecChangeEntry] = Field(default_factory=list)
    errors: list[FactorySpecPreflightError] = Field(default_factory=list)
    factory: FactoryPluginPreview | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)


class FactorySpecDeleteResponse(BaseModel):
    """Result of deleting a spec-managed factory instance."""

    model_config = ConfigDict(extra="forbid")

    factory_id: str
    deleted_automation_ids: list[str] = Field(default_factory=list)
    preserved_automation_ids: list[str] = Field(default_factory=list)


class FactorySpecPreflightResponse(BaseModel):
    """Factory preflight result.

    Validation failures are represented in-band so callers can show multiple
    actionable errors without treating expected setup mistakes as transport
    failures.
    """

    model_config = ConfigDict(extra="forbid")

    valid: bool
    factory: FactoryPluginPreview | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    members: list[FactoryMemberPreview] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[FactorySpecPreflightError] = Field(default_factory=list)


def _extend_with_default(validator_class: type[Draft202012Validator]) -> Any:
    validate_properties = validator_class.VALIDATORS["properties"]

    def set_defaults(
        validator: Any, properties: dict[str, Any], instance: Any, schema: Any
    ) -> Any:
        if isinstance(instance, dict):
            for property_name, subschema in properties.items():
                if "default" in subschema:
                    instance.setdefault(property_name, subschema["default"])
        yield from validate_properties(validator, properties, instance, schema)

    return jsonschema_validators.extend(validator_class, {"properties": set_defaults})


_DEFAULTING_VALIDATOR = _extend_with_default(Draft202012Validator)


def _error(
    code: str,
    location: str,
    message: str,
    *,
    hint: str | None = None,
) -> FactorySpecPreflightError:
    return FactorySpecPreflightError(
        code=code, location=location, message=message, hint=hint
    )


def _description_error(
    code: str, message: str, *, hint: str | None = None
) -> FactorySpecPreflightError:
    return _error(code, FACTORY_DESCRIPTION_FILENAME, message, hint=hint)


def load_factory_description_markdown(
    plugin_root: Path,
) -> tuple[str | None, list[FactorySpecPreflightError]]:
    """Read a factory plugin's optional root Factory.MD file."""
    path = plugin_root / FACTORY_DESCRIPTION_FILENAME
    try:
        file_stat = path.lstat()
    except FileNotFoundError:
        return None, []
    except OSError as exc:
        return None, [
            _description_error(
                "factory_description_unreadable",
                f"Factory.MD exists but cannot be read: {exc}",
                hint="Make Factory.MD a readable UTF-8 markdown file.",
            )
        ]
    if not stat.S_ISREG(file_stat.st_mode):
        return None, [
            _description_error(
                "factory_description_unreadable",
                "Factory.MD exists but is not a regular text file.",
                hint="Make Factory.MD a readable UTF-8 markdown file.",
            )
        ]
    try:
        data = path.read_bytes()
    except OSError as exc:
        return None, [
            _description_error(
                "factory_description_unreadable",
                f"Factory.MD exists but cannot be read: {exc}",
                hint="Make Factory.MD a readable UTF-8 markdown file.",
            )
        ]
    if len(data) > FACTORY_DESCRIPTION_MAX_BYTES:
        return None, [
            _description_error(
                "factory_description_too_large",
                (
                    "Factory.MD exceeds the 64 KiB limit "
                    f"({len(data)} bytes > {FACTORY_DESCRIPTION_MAX_BYTES} bytes)."
                ),
                hint="Shorten Factory.MD to 64 KiB or less.",
            )
        ]
    try:
        return data.decode("utf-8"), []
    except UnicodeDecodeError as exc:
        return None, [
            _description_error(
                "factory_description_unreadable",
                f"Factory.MD exists but cannot be read as UTF-8 text: {exc}",
                hint="Save Factory.MD as UTF-8 markdown text.",
            )
        ]


def _preflight_factory_plugin_metadata(
    plugin: AutomationPluginSource,
    *,
    allow_local_sources: bool,
    secrets: Mapping[str, SecretValue] | None = None,
) -> tuple[str | None, dict[str, Any], str | None, list[FactorySpecPreflightError]]:
    validate_plugin_source_allowed(plugin, allow_local_sources=allow_local_sources)
    try:
        with preflight_plugin(
            source=plugin.source,
            ref=plugin.ref,
            repo_path=plugin.repo_path,
            secrets=_source_secrets(plugin, secrets),
            allow_local=allow_local_sources,
        ) as checked:
            description, description_errors = load_factory_description_markdown(
                checked.path
            )
            return (
                checked.resolved_ref,
                checked.manifest,
                description,
                description_errors,
            )
    except Exception as exc:
        raise plugin_fetch_error(
            "Failed to preflight factory plugin", exc, plugin
        ) from exc


def _source_secrets(
    plugin: AutomationPluginSource, secrets: Mapping[str, SecretValue] | None
) -> dict[str, SecretValue] | None:
    names = plugin_source_secret_names(plugin.source)
    if not names or not secrets:
        return None
    return {name: secrets[name] for name in names if name in secrets}


def _preflight_plugin_metadata(
    plugin: AutomationPluginSource,
    *,
    allow_local_sources: bool,
    secrets: Mapping[str, SecretValue] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    validate_plugin_source_allowed(plugin, allow_local_sources=allow_local_sources)
    try:
        with preflight_plugin(
            source=plugin.source,
            ref=plugin.ref,
            repo_path=plugin.repo_path,
            secrets=_source_secrets(plugin, secrets),
            allow_local=allow_local_sources,
        ) as checked:
            return checked.resolved_ref, checked.manifest
    except Exception as exc:
        raise plugin_fetch_error(
            "Failed to preflight factory plugin", exc, plugin
        ) from exc


def _factory_manifest_from_metadata(
    metadata: dict[str, Any], *, location: str
) -> tuple[FactoryPluginManifest | None, list[FactorySpecPreflightError]]:
    has_factory = metadata.get(FACTORY_PLUGIN_KEY) is not None
    has_automation = metadata.get(PLUGIN_AUTOMATION_KEY) is not None
    if has_factory and has_automation:
        return None, [
            _error(
                "manifest_declares_factory_and_automation",
                location,
                "Plugin manifest declares both `factory` and `automation` blocks.",
                hint=(
                    "Publish this plugin as either a factory or a member "
                    "automation, not both."
                ),
            )
        ]
    if not has_factory and not has_automation:
        return None, [
            _error(
                "manifest_declares_neither_factory_nor_automation",
                location,
                (
                    "Plugin manifest declares neither a `factory` nor an "
                    "`automation` block."
                ),
                hint="Add a supported `factory` block for factory preflight.",
            )
        ]
    if not has_factory:
        return None, [
            _error(
                "factory_manifest_missing",
                f"{location}.factory",
                "Plugin manifest does not declare a factory block.",
                hint=(
                    "Use an automation plugin as a factory member, not as the "
                    "factory plugin."
                ),
            )
        ]

    payload = metadata.get(FACTORY_PLUGIN_KEY)
    if not isinstance(payload, dict):
        return None, [
            _error(
                "factory_manifest_invalid",
                f"{location}.factory",
                "The factory block must be an object.",
                hint=(
                    "Replace `factory` with an object containing schema_version "
                    "and automations."
                ),
            )
        ]
    data = {
        **payload,
        "name": metadata.get("name"),
        "description": metadata.get("description"),
    }
    try:
        return FactoryPluginManifest.model_validate(data), []
    except ValidationError as exc:
        return None, _validation_errors(
            exc,
            location=f"{location}.factory",
            default_code="factory_manifest_invalid",
            default_hint=(
                "Update the factory manifest to match openhands.factory.plugin.v1."
            ),
        )
    except Exception as exc:
        return None, [
            _error(
                "factory_manifest_invalid",
                f"{location}.factory",
                f"Factory manifest is invalid: {exc}",
                hint=(
                    "Update the factory manifest to match openhands.factory.plugin.v1."
                ),
            )
        ]


def _validate_member_is_automation_metadata(
    metadata: dict[str, Any], *, location: str
) -> list[FactorySpecPreflightError]:
    has_factory = metadata.get(FACTORY_PLUGIN_KEY) is not None
    has_automation = metadata.get(PLUGIN_AUTOMATION_KEY) is not None
    if has_factory and has_automation:
        return [
            _error(
                "member_declares_factory_and_automation",
                location,
                (
                    "Member plugin manifest declares both `factory` and "
                    "`automation` blocks."
                ),
                hint="Factory members must be automation plugins only.",
            )
        ]
    if has_factory:
        return [
            _error(
                "nested_factory_member",
                f"{location}.factory",
                "Factory plugins cannot be installed as member automations.",
                hint="Reference an automation plugin from the factory member list.",
            )
        ]
    if not has_automation:
        return [
            _error(
                "member_manifest_missing_automation",
                f"{location}.automation",
                "Member plugin manifest does not declare an automation block.",
                hint="Reference a valid automation plugin manifest.",
            )
        ]
    return []


def _validation_errors(
    exc: ValidationError,
    *,
    location: str,
    default_code: str,
    default_hint: str | None = None,
) -> list[FactorySpecPreflightError]:
    errors: list[FactorySpecPreflightError] = []
    for item in exc.errors():
        loc = ".".join(str(part) for part in item.get("loc", ()))
        code = default_code
        full_location = f"{location}.{loc}" if loc else location
        if full_location.endswith("schema_version"):
            code = "factory_schema_version_invalid"
        elif ".automations" in full_location:
            code = "factory_automations_invalid"
        errors.append(
            _error(
                code,
                full_location,
                str(item.get("msg", "Invalid value")),
                hint=default_hint,
            )
        )
    return errors


def _json_schema_error_location(prefix: str, exc: JSONSchemaValidationError) -> str:
    path = ".".join(str(part) for part in exc.absolute_path)
    return f"{prefix}.{path}" if path else prefix


def _validate_inputs(
    schema: dict[str, Any], inputs: dict[str, Any]
) -> tuple[dict[str, Any], list[FactorySpecPreflightError]]:
    validated = dict(inputs)
    validator = _DEFAULTING_VALIDATOR(schema or {"type": "object"})
    errors = sorted(validator.iter_errors(validated), key=lambda exc: list(exc.path))
    return validated, [
        _error(
            "factory_inputs_invalid",
            _json_schema_error_location("inputs", exc),
            f"Factory input is invalid: {exc.message}",
            hint="Update the setup inputs to satisfy the factory inputs_schema.",
        )
        for exc in errors
    ]


def _input_value(inputs: dict[str, Any], path: str) -> Any:
    current: Any = inputs
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise PluginSpecError(
                f"Template references missing input value: inputs.{path}"
            )
        current = current[part]
    return current


def _render_input_templates(value: Any, inputs: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {
            key: _render_input_templates(item, inputs) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_render_input_templates(item, inputs) for item in value]
    if not isinstance(value, str):
        return value

    full = _INPUT_TEMPLATE_RE.fullmatch(value.strip())
    if full is not None and full.group(0) == value:
        resolved = _input_value(inputs, full.group("path"))
        if full.group("json"):
            return json.loads(json.dumps(resolved))
        return resolved

    def replace(match: re.Match[str]) -> str:
        resolved = _input_value(inputs, match.group("path"))
        if match.group("json"):
            return json.dumps(resolved)
        return str(resolved)

    return _INPUT_TEMPLATE_RE.sub(replace, value)


def _member_source(
    *,
    factory_plugin: AutomationPluginSource,
    factory_resolved_ref: str | None,
    member: FactoryMemberSpec,
) -> tuple[AutomationPluginSource, str | None, bool]:
    if member.plugin.source is not None:
        source = member.plugin.to_external_source()
        return source, member.plugin.ref, False
    ref = factory_resolved_ref or factory_plugin.ref
    source = AutomationPluginSource(
        source=factory_plugin.source,
        ref=ref,
        repo_path=member.plugin.repo_path,
    )
    return source, factory_plugin.ref, True


def _resolve_member_trigger(
    member: FactoryMemberSpec,
    manifest: AutomationPluginManifest,
    config: dict[str, Any],
    inputs: dict[str, Any],
) -> Trigger | None:
    if member.trigger is not None:
        return member.trigger
    if member.trigger_template is not None:
        rendered = _render_input_templates(member.trigger_template, inputs)
        try:
            return _TRIGGER_ADAPTER.validate_python(rendered)
        except Exception as exc:
            raise PluginSpecError(f"Rendered member trigger is invalid: {exc}") from exc
    return resolve_suggested_trigger(manifest, config)


def _runtime_summary(
    source: AutomationPluginSource,
    manifest: AutomationPluginManifest,
    required_plugins: list[dict[str, Any]],
) -> FactoryMemberRuntimeSummary:
    agent_profile = manifest.runtime.agent_profile
    llm_profile = manifest.runtime.llm_profile
    required_tools = []
    required_mcp_servers = []
    required_secrets = []
    if agent_profile is not None:
        required_tools = list(agent_profile.allowed_tools or [])
        required_mcp_servers = list(agent_profile.allowed_mcp_server_refs or [])
        required_secrets = list(agent_profile.allowed_secret_refs or [])
    source_secret_names = set(plugin_secret_names([source]))
    source_secret_names.update(plugin_secret_names(manifest.runtime.plugins))
    return FactoryMemberRuntimeSummary(
        agent_profile=agent_profile.model_dump(exclude_none=True)
        if agent_profile is not None
        else None,
        llm_profile=llm_profile.model_dump(exclude_none=True)
        if llm_profile is not None
        else None,
        required_tools=sorted(required_tools),
        required_mcp_servers=sorted(required_mcp_servers),
        required_secrets=sorted(required_secrets),
        plugin_source_secrets=sorted(source_secret_names),
        required_plugins=required_plugins,
    )


def _member_limit_errors(
    members: list[FactoryMemberSpec], max_members: int
) -> list[FactorySpecPreflightError]:
    errors: list[FactorySpecPreflightError] = []
    if len(members) > max_members:
        errors.append(
            _error(
                "factory_member_limit_exceeded",
                "factory.automations",
                (
                    f"Factory declares {len(members)} member automations; "
                    f"the limit is {max_members}."
                ),
                hint=(
                    "Remove member automations or raise "
                    "AUTOMATION_FACTORY_SPEC_MAX_MEMBERS above "
                    f"{max_members}."
                ),
            )
        )
    seen: set[str] = set()
    duplicate_ids: set[str] = set()
    for member in members:
        if member.id in seen:
            duplicate_ids.add(member.id)
        seen.add(member.id)
    for member_id in sorted(duplicate_ids):
        errors.append(
            _error(
                "duplicate_member_id",
                "factory.automations",
                f"Factory declares duplicate member id `{member_id}`.",
                hint="Give every factory member a unique id.",
            )
        )
    return errors


def _prefixed_plugin_error(
    *,
    prefix: str,
    location: str,
    exc: PluginSpecError,
) -> FactorySpecPreflightError:
    message = str(exc)
    code = exc.code or prefix
    hint = "Check that the plugin source, ref, repo path, and credentials are correct."
    if "Template references missing input value" in message:
        code = "member_config_template_invalid"
        location = location.removesuffix(".plugin") + ".config_template"
        hint = "Use only values declared by the factory inputs_schema."
    elif "Plugin automation config is invalid" in message:
        code = "member_config_invalid"
        location = location.removesuffix(".plugin") + ".config"
        hint = (
            "Update the factory member config_template to satisfy the "
            "member config_schema."
        )
    elif (
        "Rendered suggested trigger is invalid" in message
        or "Rendered member trigger is invalid" in message
    ):
        code = "member_trigger_invalid"
        location = location.removesuffix(".plugin") + ".trigger"
        hint = "Update the member trigger template or member config values."
    elif code in {"ref_not_found", "invalid_ref"}:
        code = f"{prefix}_ref_not_found"
    elif code in {"repo_path_not_found", "path_not_found"}:
        code = f"{prefix}_repo_path_not_found"
    elif code in {"source_unavailable", "auth_failed", "missing_secret"}:
        code = f"{prefix}_repository_unavailable"
    return _error(code, location, message, hint=hint)


async def preflight_factory_spec(
    request: FactorySpecPreflightRequest,
    *,
    allow_local_sources: bool = True,
    max_members: int = 20,
    secrets: PluginSecretLookup = no_plugin_secrets,
) -> FactorySpecPreflightResponse:
    """Resolve and validate a factory plugin without persistent side effects."""
    factory_errors: list[FactorySpecPreflightError] = []
    try:
        factory_secret_values = await secrets(plugin_secret_names([request.plugin]))
        (
            factory_resolved_ref,
            metadata,
            description,
            description_errors,
        ) = _preflight_factory_plugin_metadata(
            request.plugin,
            allow_local_sources=allow_local_sources,
            secrets=factory_secret_values,
        )
        factory_errors.extend(description_errors)
    except PluginSpecError as exc:
        return FactorySpecPreflightResponse(
            valid=False,
            errors=[
                _prefixed_plugin_error(
                    prefix="factory_plugin",
                    location="plugin",
                    exc=exc,
                )
            ],
        )

    factory_manifest, manifest_errors = _factory_manifest_from_metadata(
        metadata, location=".plugin/plugin.json"
    )
    factory_errors.extend(manifest_errors)
    if factory_manifest is None:
        return FactorySpecPreflightResponse(valid=False, errors=factory_errors)

    factory_preview = FactoryPluginPreview(
        source=request.plugin.source,
        repo_path=request.plugin.repo_path,
        requested_ref=request.plugin.ref,
        resolved_ref=factory_resolved_ref,
        manifest=factory_manifest,
        description=description,
    )

    errors = [
        *factory_errors,
        *_member_limit_errors(factory_manifest.automations, max_members),
    ]
    inputs, input_errors = _validate_inputs(
        factory_manifest.inputs_schema, request.inputs
    )
    errors.extend(input_errors)
    if errors:
        return FactorySpecPreflightResponse(
            valid=False,
            factory=factory_preview,
            inputs=inputs,
            errors=errors,
        )

    previews: list[FactoryMemberPreview] = []
    for index, member in enumerate(factory_manifest.automations):
        member_location = f"factory.automations.{member.id or index}"
        try:
            member_source, requested_ref, same_repository = _member_source(
                factory_plugin=request.plugin,
                factory_resolved_ref=factory_resolved_ref,
                member=member,
            )
            member_secret_values = await secrets(plugin_secret_names([member_source]))
            try:
                _metadata_ref, member_metadata = _preflight_plugin_metadata(
                    member_source,
                    allow_local_sources=allow_local_sources,
                    secrets=member_secret_values,
                )
                metadata_errors = _validate_member_is_automation_metadata(
                    member_metadata, location=f"{member_location}.plugin"
                )
                if metadata_errors:
                    errors.extend(metadata_errors)
                    continue
            except PluginSpecError as exc:
                # Catalog automations can be valid without .plugin/plugin.json; the
                # full automation preflight below will accept or reject them.
                if "plugin.json not found" not in str(exc):
                    raise

            member_resolved_ref, member_manifest = preflight_manifest(
                member_source,
                allow_local_sources=allow_local_sources,
                secrets=member_secret_values,
            )
            required_plugin_secrets = await secrets(
                plugin_secret_names(member_manifest.runtime.plugins)
            )
            required_plugins = validate_required_plugins(
                member_manifest.runtime.plugins,
                allow_local_sources=allow_local_sources,
                secrets=required_plugin_secrets,
            )
            rendered_config = _render_input_templates(member.config_template, inputs)
            if not isinstance(rendered_config, dict):
                raise PluginSpecError(
                    "Rendered member config_template must be an object"
                )
            config = validate_plugin_config(member_manifest, rendered_config)
            trigger = _resolve_member_trigger(member, member_manifest, config, inputs)
            previews.append(
                FactoryMemberPreview(
                    id=member.id,
                    plugin=FactoryMemberPluginPreview(
                        source=member_source.source,
                        repo_path=member_source.repo_path,
                        requested_ref=requested_ref,
                        resolved_ref=member_resolved_ref,
                        same_repository=same_repository,
                    ),
                    manifest=member_manifest,
                    config=config,
                    trigger=trigger,
                    runtime=_runtime_summary(
                        member_source, member_manifest, required_plugins
                    ),
                )
            )
        except PluginSpecError as exc:
            errors.append(
                _prefixed_plugin_error(
                    prefix="member_plugin",
                    location=f"{member_location}.plugin",
                    exc=exc,
                )
            )
        except ValidationError as exc:
            errors.extend(
                _validation_errors(
                    exc,
                    location=member_location,
                    default_code="member_invalid",
                    default_hint="Update the member reference or template.",
                )
            )

    return FactorySpecPreflightResponse(
        valid=not errors,
        factory=factory_preview,
        inputs=inputs,
        members=previews if not errors else [],
        errors=errors,
        warnings=[],
    )
