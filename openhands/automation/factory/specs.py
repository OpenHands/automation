"""Factory plugin specification preflight support."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal
from urllib.parse import urlparse

from jsonschema import Draft202012Validator, SchemaError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from openhands.automation.factory.metrics import (
    outcome_declarations_for_manifest,
    rate_view_error,
    ratio_alignment_error,
)
from openhands.automation.outcome_values import OutcomeAggregation, check_aggregation
from openhands.automation.plugin_specs import (
    _TRIGGER_ADAPTER,
    PLUGIN_AUTOMATION_KEY,
    PLUGIN_MANIFEST_NAME,
    AutomationPluginManifest,
    AutomationPluginProfileRequirement,
    AutomationPluginSource,
    PluginIdentity,
    PluginSecretLookup,
    PluginSpecError,
    _source_secrets,
    apply_defaults_and_validate,
    no_plugin_secrets,
    plugin_fetch_error,
    plugin_secret_names,
    preflight_manifest,
    resolve_suggested_trigger,
    validate_plugin_config,
    validate_plugin_source_allowed,
    validate_required_plugins,
)
from openhands.automation.schemas import (
    AutomationResponse,
    Factory,
    FactorySpecAggregateMetricCardQueryMetadata,
    FactorySpecMetricsMetadata,
    FactorySpecRatioMetricCardQueryMetadata,
    FactorySpecScalarMetricCardMetadata,
    FactorySpecTableMetricCardMetadata,
    FactorySpecTableMetricCardQueryMetadata,
    OutcomeKeyDefinition,
    Trigger,
)
from openhands.sdk.plugin import CheckedPlugin
from openhands.sdk.plugin.strict_fetch import fetch_plugin_strict
from openhands.sdk.secret import SecretValue


logger = logging.getLogger(__name__)

FACTORY_PLUGIN_KEY: Final[str] = "factory"
# One preflight can fetch many repositories, each with its own 60 s git timeout.
FACTORY_PREFLIGHT_TIMEOUT_SECONDS: Final[float] = 120.0
FACTORY_DESCRIPTION_FILENAME: Final[str] = "FACTORY.md"
FACTORY_DESCRIPTION_MAX_BYTES: Final[int] = 64 * 1024
_INPUT_TEMPLATE_RE: Final[re.Pattern[str]] = re.compile(
    r"{{\s*(?P<json>json\s+)?inputs\.(?P<path>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*}}"
)
_ANY_TEMPLATE_RE: Final[re.Pattern[str]] = re.compile(r"{{.*?}}", re.DOTALL)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FactorySpecPreflightError(_StrictModel):
    """A UI-friendly factory preflight validation error."""

    code: str
    location: str
    message: str
    hint: str | None = None


class FactoryAutomationPluginReference(_StrictModel):
    """A factory automation plugin reference.

    A reference with no source is relative to the factory plugin repository and
    must only name a repo_path. A reference with a source follows the normal
    automation plugin source contract.
    """

    source: str | None = Field(default=None, min_length=1)
    ref: str | None = Field(default=None, min_length=1)
    repo_path: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_reference(self) -> FactoryAutomationPluginReference:
        if self.source is None:
            if self.ref is not None:
                raise ValueError(
                    "same-repository factory automation references cannot set ref"
                )
            if self.repo_path is None:
                raise ValueError(
                    "same-repository factory automation references must set repo_path"
                )
        # Building the source runs its checks (repo_path, credentials). The real
        # factory repository is not known yet, so any valid one stands in for it.
        self.resolve("github:OpenHands/extensions", None)
        return self

    def resolve(
        self, factory_source: str, factory_ref: str | None
    ) -> AutomationPluginSource:
        """Resolve the factory automation plugin source."""
        return AutomationPluginSource(
            source=factory_source if self.source is None else self.source,
            ref=factory_ref if self.source is None else self.ref,
            repo_path=self.repo_path,
        )


class FactoryAutomationSpec(_StrictModel):
    """Automation declared by a factory manifest."""

    id: str = Field(..., min_length=1, max_length=64)
    plugin: FactoryAutomationPluginReference
    config_template: dict[str, Any] = Field(default_factory=dict)
    trigger: Trigger | None = None
    trigger_template: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_trigger_source(self) -> FactoryAutomationSpec:
        if self.trigger is not None and self.trigger_template is not None:
            raise ValueError("Only one of trigger or trigger_template may be set")
        return self


class FactoryPluginDefinition(_StrictModel):
    """Factory metadata embedded under .plugin/plugin.json's factory key."""

    # The version of this manifest format, not of the factory itself.
    schema_version: Literal["openhands.factory.plugin.v1"]
    inputs_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    automations: list[FactoryAutomationSpec] = Field(min_length=1)
    metrics: FactorySpecMetricsMetadata | None = None

    @model_validator(mode="after")
    def validate_inputs_schema(self) -> FactoryPluginDefinition:
        schema_type = self.inputs_schema.get("type") if self.inputs_schema else "object"
        if schema_type != "object":
            raise ValueError("inputs_schema.type must be 'object' when provided")
        # `inputs_schema` comes from the plugin author: check that it is valid
        # JSON Schema before validating the caller's inputs with it.
        try:
            Draft202012Validator.check_schema(self.inputs_schema)
        except SchemaError as exc:
            raise ValueError(f"inputs_schema is invalid: {exc.message}") from exc
        return self


class FactoryPluginManifest(PluginIdentity, FactoryPluginDefinition):
    """Complete factory plugin metadata resolved from a plugin manifest."""


class FactoryPluginSource(AutomationPluginSource):
    """Source of the factory plugin to preflight, install, or update."""


class FactorySpecPreflightRequest(_StrictModel):
    """Read-only factory preflight request."""

    plugin: FactoryPluginSource
    inputs: dict[str, Any] = Field(default_factory=dict)
    approved_secret_sources: list[str] = Field(
        default_factory=list,
        description=(
            "Plugin sources, exactly as the factory manifest writes them, that may "
            "receive the caller's secrets. Only `plugin.source` may by default: the "
            "factory author, not the caller, chooses the other sources."
        ),
    )


class FactorySpecInstallRequest(FactorySpecPreflightRequest):
    """Install a spec-managed factory from a factory plugin."""

    name: str = Field(..., min_length=1, max_length=255)
    identifier: str = Field(..., min_length=1, max_length=255)

    @field_validator("name", "identifier")
    @classmethod
    def strip_non_blank(cls, value: str, info: ValidationInfo) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{info.field_name} must not be blank")
        return stripped


class FactorySpecUpdateRequest(_StrictModel):
    """Update an installed factory spec by re-pulling or changing its plugin."""

    plugin: FactoryPluginSource | None = None
    inputs: dict[str, Any] | None = Field(
        default=None, description="New setup inputs; omitted, the installed ones."
    )
    confirm_destructive: bool = False
    fingerprint: str | None = Field(
        default=None,
        description=(
            "The ``fingerprint`` of the preview the user confirmed. When given, "
            "the update answers 409 with the new preview if the changes differ."
        ),
    )
    approved_secret_sources: list[str] = Field(
        default_factory=list,
        description=(
            "As in the preflight request. The approvals given at install are not "
            "reused: the secrets are those of whoever makes this request."
        ),
    )


class _ResolvedPlugin(_StrictModel):
    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_ref: str | None = None


class FactoryPluginPreview(_ResolvedPlugin):
    """Resolved factory plugin identity and manifest."""

    manifest: FactoryPluginManifest
    description: str | None = None


class FactoryAutomationPluginPreview(_ResolvedPlugin):
    """Resolved factory automation plugin identity."""

    same_repository: bool = False


class FactoryAutomationRuntimeSummary(_StrictModel):
    """Runtime requirements surfaced to setup UIs."""

    agent_profile: dict[str, Any] | None = None
    llm_profile: dict[str, Any] | None = None
    required_tools: list[str] = Field(default_factory=list)
    required_mcp_servers: list[str] = Field(default_factory=list)
    required_secrets: list[str] = Field(default_factory=list)
    plugin_source_secrets: list[str] = Field(default_factory=list)
    required_plugins: list[dict[str, Any]] = Field(default_factory=list)


class FactoryAutomationPreview(_StrictModel):
    """Resolved factory automation preview."""

    id: str
    plugin: FactoryAutomationPluginPreview
    manifest: AutomationPluginManifest
    config: dict[str, Any]
    trigger: Trigger | None = None
    runtime: FactoryAutomationRuntimeSummary


class FactorySpecInstallResponse(_StrictModel):
    """Installed spec-managed factory and materialized factory automations."""

    factory: Factory
    automations: list[AutomationResponse]


class FactorySpecChangeSource(_StrictModel):
    """Source identity shown in factory spec update previews."""

    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_sha: str | None = None


class FactorySpecChangeType(StrEnum):
    """Factory automation update preview change type."""

    ADDED = "added"
    UPDATED = "updated"
    REMOVED = "removed"
    UNCHANGED = "unchanged"


class FactorySpecChangeEntry(_StrictModel):
    """Per-automation update preview entry."""

    type: FactorySpecChangeType
    factory_automation_key: str
    destructive: bool
    message: str
    before: FactorySpecChangeSource | None = None
    after: FactorySpecChangeSource | None = None
    changed_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FactorySpecChangeSummary(_StrictModel):
    """Summary counts for a factory spec update preview."""

    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    destructive: int = 0
    warnings: int = 0


class FactorySpecUpdatePreviewResponse(_StrictModel):
    """Preview of changes for an installed factory spec update."""

    valid: bool
    summary: FactorySpecChangeSummary = Field(default_factory=FactorySpecChangeSummary)
    changes: list[FactorySpecChangeEntry] = Field(default_factory=list)
    errors: list[FactorySpecPreflightError] = Field(default_factory=list)
    factory: FactoryPluginPreview | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    fingerprint: str | None = None


class FactorySpecDeleteResponse(_StrictModel):
    """Result of deleting a spec-managed factory instance."""

    factory_id: str
    deleted_automation_ids: list[str] = Field(default_factory=list)
    preserved_automation_ids: list[str] = Field(default_factory=list)


class FactorySpecPreflightResponse(_StrictModel):
    """Factory preflight result.

    Validation failures are represented in-band so callers can show multiple
    actionable errors without treating expected setup mistakes as transport
    failures.
    """

    valid: bool
    factory: FactoryPluginPreview | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    automations: list[FactoryAutomationPreview] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[FactorySpecPreflightError] = Field(default_factory=list)


# (declares `factory`, declares `automation`) -> (code, location suffix, message, hint)
_KindErrors = Mapping[tuple[bool, bool], tuple[str, str, str, str]]

_FACTORY_KIND_ERRORS: Final[_KindErrors] = {
    (True, True): (
        "manifest_declares_factory_and_automation",
        "",
        "Plugin manifest declares both `factory` and `automation` blocks.",
        "Publish this plugin as either a factory or a factory automation, not both.",
    ),
    (False, False): (
        "manifest_declares_neither_factory_nor_automation",
        "",
        "Plugin manifest declares neither a `factory` nor an `automation` block.",
        "Add a supported `factory` block for factory preflight.",
    ),
    (False, True): (
        "factory_manifest_missing",
        ".factory",
        "Plugin manifest does not declare a factory block.",
        "Use an automation plugin as a factory automation, not as the factory plugin.",
    ),
}
# A factory automation with neither block is left to preflight_manifest.
# It also accepts the older automation-plugin.json and catalog manifests.
_FACTORY_AUTOMATION_KIND_ERRORS: Final[_KindErrors] = {
    (True, True): (
        "factory_automation_declares_factory_and_automation",
        "",
        (
            "Factory automation plugin manifest declares both `factory` and "
            "`automation` blocks."
        ),
        "Factory automations must be automation plugins only.",
    ),
    (True, False): (
        "nested_factory_automation",
        ".factory",
        "Factory plugins cannot be installed as factory automations.",
        "Reference an automation plugin from the factory automation list.",
    ),
}
_FETCH_CODE_SUFFIXES: Final = {
    "ref_not_found": "ref_not_found",
    "invalid_ref": "ref_not_found",
    "repo_path_not_found": "repo_path_not_found",
    "path_not_found": "repo_path_not_found",
    "source_unavailable": "repository_unavailable",
    "auth_failed": "repository_unavailable",
    "missing_secret": "repository_unavailable",
}


class FactorySpecError(PluginSpecError):
    """Preflight failures that are ready to be returned to the caller."""

    def __init__(self, *errors: FactorySpecPreflightError) -> None:
        super().__init__("; ".join(error.message for error in errors))
        self.errors = errors


@contextmanager
def _reported_as(code: str, location: str, hint: str) -> Iterator[None]:
    """Give a ``PluginSpecError`` raised inside its public code and location."""
    try:
        yield
    except PluginSpecError as exc:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code=code, location=location, message=str(exc), hint=hint
            )
        ) from exc


def _public_errors(
    exc: PluginSpecError, prefix: str, location: str
) -> list[FactorySpecPreflightError]:
    """The errors of ``exc``; a plain one failed while fetching a plugin."""
    if isinstance(exc, FactorySpecError):
        return list(exc.errors)
    suffix = _FETCH_CODE_SUFFIXES.get(exc.code or "")
    return [
        FactorySpecPreflightError(
            code=f"{prefix}_{suffix}" if suffix else exc.code or prefix,
            location=location,
            message=str(exc),
            hint=(
                "Check that the plugin source, ref, repo path, and credentials "
                "are correct."
            ),
        )
    ]


def _check_kind(
    metadata: dict[str, Any], kind_errors: _KindErrors, location: str
) -> None:
    kind = (
        metadata.get(FACTORY_PLUGIN_KEY) is not None,
        metadata.get(PLUGIN_AUTOMATION_KEY) is not None,
    )
    if kind in kind_errors:
        code, suffix, message, hint = kind_errors[kind]
        raise FactorySpecError(
            FactorySpecPreflightError(
                code=code, location=location + suffix, message=message, hint=hint
            )
        )


def _factory_description_names(names: Iterable[str]) -> list[str]:
    """Names matching FACTORY.md in any case, in ASCII order; the first one wins."""
    wanted = FACTORY_DESCRIPTION_FILENAME.casefold()
    return sorted(name for name in names if name.casefold() == wanted)


def load_factory_description_markdown(plugin_root: Path) -> str | None:
    """Read a factory plugin's optional root FACTORY.md file, in any case."""
    try:
        names = os.listdir(plugin_root)
    except OSError as exc:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_description_unreadable",
                location=FACTORY_DESCRIPTION_FILENAME,
                message=(
                    f"{FACTORY_DESCRIPTION_FILENAME} exists but cannot be inspected."
                ),
                hint=(
                    f"Make {FACTORY_DESCRIPTION_FILENAME} a readable UTF-8 "
                    "markdown file."
                ),
            )
        ) from exc
    candidates = _factory_description_names(names)
    if not candidates:
        logger.info(
            "No %s in the factory plugin; the factory has no description",
            FACTORY_DESCRIPTION_FILENAME,
        )
        return None
    name = candidates[0]
    hint = f"Make {name} a readable UTF-8 markdown file."
    try:
        file_stat = (plugin_root / name).lstat()
        if not stat.S_ISREG(file_stat.st_mode):
            raise FactorySpecError(
                FactorySpecPreflightError(
                    code="factory_description_unreadable",
                    location=name,
                    message=f"{name} exists but is not a regular text file.",
                    hint=hint,
                )
            )
        if file_stat.st_size > FACTORY_DESCRIPTION_MAX_BYTES:
            raise FactorySpecError(
                FactorySpecPreflightError(
                    code="factory_description_too_large",
                    location=name,
                    message=(
                        f"{name} exceeds the 64 KiB limit "
                        f"({file_stat.st_size} bytes > "
                        f"{FACTORY_DESCRIPTION_MAX_BYTES} bytes)."
                    ),
                    hint=f"Shorten {name} to 64 KiB or less.",
                )
            )
        data = (plugin_root / name).read_bytes()
    except OSError as exc:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_description_unreadable",
                location=name,
                message=f"{name} exists but cannot be read.",
                hint=hint,
            )
        ) from exc
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_description_unreadable",
                location=name,
                message=f"{name} must be valid UTF-8 markdown text.",
                hint=f"Save {name} as UTF-8 markdown text.",
            )
        ) from exc
    # Valid UTF-8, but Postgres text columns cannot store it.
    if "\x00" in text:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_description_unreadable",
                location=name,
                message=f"{name} must not contain NUL characters.",
                hint=f"Remove the NUL characters from {name}.",
            )
        )
    return text


def _factory_description_name_warnings(plugin_root: Path) -> list[str]:
    """Warn about FACTORY.md spellings that lose the tie to the first one."""
    try:
        candidates = _factory_description_names(os.listdir(plugin_root))
    except OSError:
        return []
    return [
        f"{name} is ignored: {candidates[0]} sorts first and is used as the "
        "factory description."
        for name in candidates[1:]
    ]


def _fetch_factory(
    plugin: AutomationPluginSource,
    *,
    allow_local_sources: bool,
    secrets: Mapping[str, SecretValue],
) -> tuple[tempfile.TemporaryDirectory[str], CheckedPlugin]:
    """Fetch the factory into a temporary directory the caller cleans up."""
    validate_plugin_source_allowed(plugin, allow_local_sources=allow_local_sources)
    directory = tempfile.TemporaryDirectory(
        prefix="factory-preflight-", ignore_cleanup_errors=True
    )
    try:
        return directory, fetch_plugin_strict(
            source=plugin.source,
            ref=plugin.ref,
            repo_path=plugin.repo_path,
            secrets=_source_secrets(plugin, secrets),
            work_dir=Path(directory.name),
            allow_local=allow_local_sources,
            use_cache=False,
        )
    except Exception as exc:
        directory.cleanup()
        raise plugin_fetch_error(
            "Failed to preflight factory plugin", exc, plugin
        ) from exc


def _repository_root(factory: CheckedPlugin) -> Path | None:
    """The factory's git checkout; a local folder has none to share."""
    if factory.resolved_ref is None:
        return None
    depth = len(PurePosixPath((factory.repo_path or "").strip("/")).parts)
    return factory.path.parents[depth - 1] if depth else factory.path


def _factory_manifest(metadata: dict[str, Any]) -> FactoryPluginManifest:
    _check_kind(metadata, _FACTORY_KIND_ERRORS, PLUGIN_MANIFEST_NAME)
    location = f"{PLUGIN_MANIFEST_NAME}.{FACTORY_PLUGIN_KEY}"
    payload = metadata[FACTORY_PLUGIN_KEY]
    if not isinstance(payload, dict):
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_manifest_invalid",
                location=location,
                message="The factory block must be an object.",
                hint=(
                    "Replace `factory` with an object containing schema_version "
                    "and automations."
                ),
            )
        )
    try:
        return FactoryPluginManifest.model_validate(
            payload | {key: metadata.get(key) for key in ("name", "description")}
        )
    except ValidationError as exc:
        raise FactorySpecError(*_manifest_errors(exc, location)) from exc


def _manifest_errors(
    exc: ValidationError, location: str
) -> list[FactorySpecPreflightError]:
    errors = []
    for item in exc.errors():
        item_location = ".".join([location, *map(str, item["loc"])])
        if item_location.endswith("schema_version"):
            code = "factory_schema_version_invalid"
        elif ".automations" in item_location:
            code = "factory_automations_invalid"
        else:
            code = "factory_manifest_invalid"
        errors.append(
            FactorySpecPreflightError(
                code=code,
                location=item_location,
                message=item["msg"],
                hint=(
                    "Update the factory manifest to match openhands.factory.plugin.v1."
                ),
            )
        )
    return errors


def _validate_inputs(
    schema: dict[str, Any], inputs: dict[str, Any]
) -> tuple[dict[str, Any], list[FactorySpecPreflightError]]:
    """The inputs with the schema's defaults filled in, and their errors."""
    validated = deepcopy(inputs)
    with _reported_as(
        "factory_manifest_invalid",
        f"{PLUGIN_MANIFEST_NAME}.{FACTORY_PLUGIN_KEY}.inputs_schema",
        "Fix the factory inputs_schema. References must stay inside the schema.",
    ):
        violations = apply_defaults_and_validate(
            schema or {"type": "object"}, validated
        )
    return validated, [
        FactorySpecPreflightError(
            code="factory_inputs_invalid",
            location=".".join(["inputs", *map(str, violation.absolute_path)]),
            message=f"Factory input is invalid: {violation.message}",
            hint="Update the setup inputs to satisfy the factory inputs_schema.",
        )
        for violation in sorted(violations, key=lambda item: list(item.path))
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


def _reject_templates(text: str) -> None:
    if unsupported := _ANY_TEMPLATE_RE.search(text):
        raise PluginSpecError(
            f"Unsupported template {unsupported[0]}: it would be kept as plain text"
        )


def _render_input_templates(value: Any, inputs: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        for key in value:
            _reject_templates(key)
        return {k: _render_input_templates(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_input_templates(item, inputs) for item in value]
    if not isinstance(value, str):
        return value
    # Checked on the template: a rendered input value may contain `{{` too.
    _reject_templates(_INPUT_TEMPLATE_RE.sub(" ", value))
    if full := _INPUT_TEMPLATE_RE.fullmatch(value):
        # Copied: applying config defaults must not change the inputs.
        return deepcopy(_input_value(inputs, full["path"]))

    def replace(match: re.Match[str]) -> str:
        resolved = _input_value(inputs, match["path"])
        return json.dumps(resolved) if match["json"] else str(resolved)

    return _INPUT_TEMPLATE_RE.sub(replace, value)


def _factory_automation_config(
    member: FactoryAutomationSpec,
    manifest: AutomationPluginManifest,
    inputs: dict[str, Any],
    location: str,
) -> dict[str, Any]:
    try:
        Draft202012Validator.check_schema(manifest.config_schema)
    except SchemaError as exc:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_automation_config_schema_invalid",
                location=f"{location}.plugin",
                message=f"Factory automation config_schema is invalid: {exc.message}",
                hint="Fix the factory automation plugin config_schema.",
            )
        ) from exc
    with _reported_as(
        "factory_automation_config_template_invalid",
        f"{location}.config_template",
        "Use only {{ inputs.<name> }} templates for values declared by the factory "
        "inputs_schema.",
    ):
        config = _render_input_templates(member.config_template, inputs)
    with _reported_as(
        "factory_automation_config_invalid",
        f"{location}.config",
        "Update config_template to satisfy the factory automation config_schema.",
    ):
        return validate_plugin_config(manifest, config)


def _factory_automation_trigger(
    member: FactoryAutomationSpec,
    manifest: AutomationPluginManifest,
    config: dict[str, Any],
    inputs: dict[str, Any],
    location: str,
) -> Trigger:
    with _reported_as(
        "factory_automation_trigger_invalid",
        f"{location}.trigger",
        "Update the trigger template or factory automation config values.",
    ):
        if member.trigger is not None:
            # A static trigger is not rendered.
            _reject_templates(member.trigger.model_dump_json())
            return member.trigger
        if member.trigger_template is not None:
            rendered = _render_input_templates(member.trigger_template, inputs)
            try:
                return _TRIGGER_ADAPTER.validate_python(rendered)
            except ValidationError as exc:
                raise PluginSpecError(
                    f"Rendered factory automation trigger is invalid: {exc}"
                ) from exc
        suggested = resolve_suggested_trigger(manifest, config)
    if suggested is None:
        raise FactorySpecError(
            FactorySpecPreflightError(
                code="factory_automation_trigger_missing",
                location=f"{location}.trigger",
                message="The factory automation has no trigger or suggested trigger.",
                hint="Set `trigger` or `trigger_template` on the factory automation.",
            )
        )
    return suggested


def _check_profile_defaults(manifest: AutomationPluginManifest, location: str) -> None:
    """Reject a required profile with no default: install has none to select."""
    agent = manifest.runtime.agent_profile
    llm = manifest.runtime.llm_profile
    if agent is not None and agent.default_name:
        # The agent profile brings its own LLM.
        return
    for kind, profile in (("agent_profile", agent), ("llm_profile", llm)):
        if profile is not None and profile.required and not profile.default_name:
            raise FactorySpecError(
                FactorySpecPreflightError(
                    code="factory_automation_profile_missing",
                    location=f"{location}.plugin",
                    message=f"Factory automation requires an {kind} with no default.",
                    hint=f"Set runtime.{kind}.default_name in the manifest.",
                )
            )


def _runtime_summary(
    source: AutomationPluginSource,
    manifest: AutomationPluginManifest,
    required_plugins: list[dict[str, Any]],
) -> FactoryAutomationRuntimeSummary:
    agent = manifest.runtime.agent_profile
    llm = manifest.runtime.llm_profile
    allowed = agent or AutomationPluginProfileRequirement()
    return FactoryAutomationRuntimeSummary(
        agent_profile=agent and agent.model_dump(exclude_none=True),
        llm_profile=llm and llm.model_dump(exclude_none=True),
        required_tools=sorted(allowed.allowed_tools or []),
        required_mcp_servers=sorted(allowed.allowed_mcp_server_refs or []),
        required_secrets=sorted(allowed.allowed_secret_refs or []),
        plugin_source_secrets=plugin_secret_names([source, *manifest.runtime.plugins]),
        required_plugins=required_plugins,
    )


def _factory_automation_list_errors(
    automations: list[FactoryAutomationSpec], max_automations: int
) -> list[FactorySpecPreflightError]:
    errors = []
    if len(automations) > max_automations:
        errors.append(
            FactorySpecPreflightError(
                code="factory_automation_limit_exceeded",
                location="factory.automations",
                message=(
                    f"Factory declares {len(automations)} factory automations; "
                    f"the limit is {max_automations}."
                ),
                hint=(
                    "Remove factory automations or raise "
                    f"AUTOMATION_FACTORY_SPEC_MAX_AUTOMATIONS above {max_automations}."
                ),
            )
        )
    counts = Counter(automation.id for automation in automations)
    errors.extend(
        FactorySpecPreflightError(
            code="duplicate_factory_automation_key",
            location="factory.automations",
            message=(
                "Factory declares duplicate factory automation key "
                f"`{factory_automation_key}`."
            ),
            hint="Give every factory automation a unique key.",
        )
        for factory_automation_key in sorted(counts)
        if counts[factory_automation_key] > 1
    )
    return errors


def _metric_operation_error(
    key: str, definition: dict[str, Any], operation: OutcomeAggregation
) -> str | None:
    try:
        typed = OutcomeKeyDefinition.model_validate(definition)
        check_aggregation(
            key,
            typed.value_type,
            typed.kind,
            typed.reporting,
            operation,
        )
    except ValueError as exc:
        return str(exc)
    return None


def _record_metric_outcome_key(
    keys: dict[str, tuple[dict[str, Any], list[str]]],
    errors: list[FactorySpecPreflightError],
    factory_automation_key: str,
    outcome_key: str,
    definition: dict[str, Any],
) -> None:
    location = (
        f"factory.automations.{factory_automation_key}.plugin.automation."
        f"outcomes.keys.{outcome_key}"
    )
    existing = keys.get(outcome_key)
    if existing is None:
        keys[outcome_key] = (definition, [location])
        return
    if existing[0] == definition:
        existing[1].append(location)
        return
    errors.append(
        FactorySpecPreflightError(
            code="metric_outcome_key_conflict",
            location=location,
            message=(
                f"Outcome key `{outcome_key}` is declared with conflicting definitions."
            ),
            hint=(
                "Use the same outcome-key definition in every factory automation "
                "that writes this key. Other declaration: " + ", ".join(existing[1])
            ),
        )
    )


# default_view settings that only one card type reads. A table card shows
# the newest snapshot, so the chart and aggregation settings do nothing on it;
# `window` stays allowed while the read window for tables is undecided.
_SCALAR_ONLY_VIEW_FIELDS = (
    "chart",
    "group_by",
    "headline",
    "per",
    "rate_of",
    "compare",
)
_TABLE_ONLY_VIEW_FIELDS = ("max_rows",)
# display fields the canvas draws only on a Metric card.
_SCALAR_ONLY_DISPLAY_FIELDS = ("footnote", "count_unit")


def _metric_card_bucket_errors(
    card: FactorySpecScalarMetricCardMetadata, index: int
) -> list[FactorySpecPreflightError]:
    """A chart and a last-full-bucket headline are drawn from buckets, which
    only `group_by` asks the read for. The canvas sends no `group_by` of its own,
    so a declaration without one never gets points."""
    view = card.default_view
    if view is None or not (message := view.bucket_error()):
        return []
    return [
        FactorySpecPreflightError(
            code="metric_card_view_unsupported",
            location=f"factory.metrics.cards.{index}.default_view.group_by",
            message=f"Metric card `{card.id}` is invalid: {message}.",
            hint="Set default_view.group_by to `hour`, `day` or `week`.",
        )
    ]


def _metric_card_rate_errors(
    card: FactorySpecScalarMetricCardMetadata,
    index: int,
    definition: dict[str, Any] | None,
) -> list[FactorySpecPreflightError]:
    """A rate settings the read could not honour: `definition` is the card's key,
    `None` for a ratio or a key that is not declared (reported elsewhere)."""
    view = card.default_view
    if view is None:
        return []
    definitions: list[tuple[str, OutcomeKeyDefinition]] = []
    if not isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
        if definition is None:
            return []
        definitions = [
            (card.query.key, OutcomeKeyDefinition.model_validate(definition))
        ]
    if not (message := rate_view_error(card, definitions, view, view.window)):
        return []
    return [
        FactorySpecPreflightError(
            code="metric_card_view_unsupported",
            location=f"factory.metrics.cards.{index}.default_view.headline",
            message=f"Metric card `{card.id}` is invalid: {message}.",
            hint=(
                "Use headline `rate` with `per` on a flow key, over a window "
                "other than `all`, or remove per and rate_of."
            ),
        )
    ]


def _metric_card_view_errors(
    card: FactorySpecScalarMetricCardMetadata | FactorySpecTableMetricCardMetadata,
    index: int,
) -> list[FactorySpecPreflightError]:
    view = card.default_view
    errors: list[FactorySpecPreflightError] = []
    if isinstance(card, FactorySpecTableMetricCardMetadata):
        unsupported, card_type = _SCALAR_ONLY_VIEW_FIELDS, "table"
        errors += [
            FactorySpecPreflightError(
                code="metric_card_display_unsupported",
                location=f"factory.metrics.cards.{index}.display.{field}",
                message=(
                    f"Metric card `{card.id}` sets display.{field}, which a "
                    "`table` card does not use."
                ),
                hint=f"Remove display.{field} from this card.",
            )
            for field in _SCALAR_ONLY_DISPLAY_FIELDS
            if card.display is not None and getattr(card.display, field) is not None
        ]
    else:
        unsupported, card_type = _TABLE_ONLY_VIEW_FIELDS, "metric"
        errors += _metric_card_bucket_errors(card, index)
    if view is None:
        return errors
    return errors + [
        FactorySpecPreflightError(
            code="metric_card_view_unsupported",
            location=f"factory.metrics.cards.{index}.default_view.{field}",
            message=(
                f"Metric card `{card.id}` sets default_view.{field}, which a "
                f"`{card_type}` card does not use."
            ),
            hint=f"Remove default_view.{field} from this card.",
        )
        for field in unsupported
        if getattr(view, field) is not None
    ]


def _factory_metrics_reference_errors(
    metrics: FactorySpecMetricsMetadata | None,
    automations: list[FactoryAutomationPreview],
) -> list[FactorySpecPreflightError]:
    keys: dict[str, tuple[dict[str, Any], list[str]]] = {}
    stream_keys: set[tuple[str, str]] = set()
    key_streams: dict[str, set[str]] = {}
    errors: list[FactorySpecPreflightError] = []
    for factory_automation in automations:
        declarations = outcome_declarations_for_manifest(factory_automation.manifest)
        outcomes = factory_automation.manifest.outcomes
        if outcomes is not None:
            for outcome_key in declarations:
                stream_keys.add((outcomes.stream_name, outcome_key))
                key_streams.setdefault(outcome_key, set()).add(outcomes.stream_name)
        for outcome_key, definition in declarations.items():
            _record_metric_outcome_key(
                keys, errors, factory_automation.id, outcome_key, definition
            )

    if metrics is None or not metrics.cards:
        return errors

    def registered_definition(
        *, card_id: str, key: str, role: str, location: str
    ) -> dict[str, Any] | None:
        registered = keys.get(key)
        if registered is not None:
            return registered[0]
        errors.append(
            FactorySpecPreflightError(
                code=f"metric_card_{role}_unknown",
                location=location,
                message=(
                    f"Metric card `{card_id}` references outcome key `{key}`, "
                    "but no factory automation declares it."
                ),
                hint=(
                    "Declare the key under automation.outcomes.keys in the member "
                    "automation plugin that writes it."
                ),
            )
        )
        return None

    def validate_stream_reference(
        *, card_id: str, key: str, stream_name: str, role: str, location: str
    ) -> None:
        if (stream_name, key) in stream_keys:
            return
        errors.append(
            FactorySpecPreflightError(
                code="metric_card_stream_unknown"
                if role == ""
                else f"metric_card_{role}_stream_unknown",
                location=location,
                message=(
                    f"Metric card `{card_id}` references stream `{stream_name}` "
                    f"for key `{key}`, but no factory automation declares that pair."
                ),
                hint=(
                    "Use a stream_name from the automation.outcomes block that "
                    "declares this key, or omit stream_name to read all streams."
                ),
            )
        )

    def referenced_definition(
        card_id: str,
        query: FactorySpecAggregateMetricCardQueryMetadata
        | FactorySpecTableMetricCardQueryMetadata,
        location: str,
        role: str = "",
    ) -> dict[str, Any] | None:
        """The definition of the query's key, after checking its key and stream."""
        definition = registered_definition(
            card_id=card_id,
            key=query.key,
            role=f"{role or 'outcome'}_key",
            location=f"{location}.key",
        )
        if definition is not None and query.stream_name is not None:
            validate_stream_reference(
                card_id=card_id,
                key=query.key,
                stream_name=query.stream_name,
                role=role,
                location=f"{location}.stream_name",
            )
        return definition

    def validate_aggregate(
        card_id: str,
        query: FactorySpecAggregateMetricCardQueryMetadata,
        location: str,
        role: str = "",
    ) -> dict[str, Any] | None:
        definition = referenced_definition(card_id, query, location, role)
        if definition is None:
            return None
        if message := _metric_operation_error(query.key, definition, query.operation):
            errors.append(
                FactorySpecPreflightError(
                    code=f"metric_card_{'ratio_' if role else ''}operation_unsupported",
                    location=f"{location}.operation",
                    message=f"Metric card `{card_id}` is invalid: {message}.",
                    hint=(
                        "Choose an operation compatible with the declared outcome "
                        "key type."
                    ),
                )
            )
        return definition

    for index, card in enumerate(metrics.cards):
        errors += _metric_card_view_errors(card, index)
        location = f"factory.metrics.cards.{index}.query"
        if isinstance(card, FactorySpecScalarMetricCardMetadata):
            if not isinstance(card.query, FactorySpecRatioMetricCardQueryMetadata):
                errors += _metric_card_rate_errors(
                    card, index, validate_aggregate(card.id, card.query, location)
                )
                continue
            errors += _metric_card_rate_errors(card, index, None)
            operands = {}
            for role in ("numerator", "denominator"):
                operand = getattr(card.query, role)
                definition = validate_aggregate(
                    card.id, operand, f"{location}.{role}", role
                )
                if definition is not None:
                    operands[role] = (
                        operand.key,
                        OutcomeKeyDefinition.model_validate(definition),
                    )
            if len(operands) == 2 and (
                message := ratio_alignment_error(
                    operands["numerator"], operands["denominator"]
                )
            ):
                errors.append(
                    FactorySpecPreflightError(
                        code="metric_card_ratio_reporting_mismatch",
                        location=f"{location}.denominator.key",
                        message=f"Metric card `{card.id}` is invalid: {message}.",
                        hint=(
                            "Use two keys reported the same way (both for each "
                            "event, or both by period of the same grain)."
                        ),
                    )
                )
            if card.display is not None and card.display.format not in (
                None,
                "percent",
            ):
                errors.append(
                    FactorySpecPreflightError(
                        code="metric_card_display_unsupported",
                        location=f"factory.metrics.cards.{index}.display.format",
                        message=(
                            f"Metric card `{card.id}` is invalid: ratio "
                            "queries must use percent display format."
                        ),
                        hint="Set display.format to `percent` or omit it.",
                    )
                )
            continue
        query = card.query
        definition = referenced_definition(card.id, query, location)
        if definition is None:
            continue
        if not isinstance(card, FactorySpecTableMetricCardMetadata):
            continue
        table_query = card.query

        if definition.get("type") != "json" or definition.get("shape") != "table.v1":
            errors.append(
                FactorySpecPreflightError(
                    code="metric_card_table_key_invalid",
                    location=f"{location}.key",
                    message=(
                        f"Table metric card `{card.id}` references outcome key "
                        f"`{query.key}`, but it is not a json table.v1 key."
                    ),
                    hint="Use a json outcome key with shape `table.v1` and columns.",
                )
            )
        if query.stream_name is None and len(key_streams.get(query.key, set())) > 1:
            errors.append(
                FactorySpecPreflightError(
                    code="metric_card_stream_required",
                    location=f"{location}.stream_name",
                    message=(
                        f"Table metric card `{card.id}` references outcome key "
                        f"`{query.key}` without stream_name, but multiple factory "
                        "automations declare that key."
                    ),
                    hint=(
                        "Set stream_name to choose which table snapshot writer to read."
                    ),
                )
            )
        if table_query.headline_key is None:
            continue
        headline = registered_definition(
            card_id=card.id,
            key=table_query.headline_key,
            role="headline_key",
            location=f"{location}.headline_key",
        )
        if headline is None:
            continue
        if headline.get("type") != "number":
            errors.append(
                FactorySpecPreflightError(
                    code="metric_card_headline_key_invalid",
                    location=f"{location}.headline_key",
                    message=(
                        f"Table metric card `{card.id}` references headline key "
                        f"`{table_query.headline_key}`, but it is not numeric."
                    ),
                    hint="Use a number outcome key for table card headlines.",
                )
            )
        if query.stream_name is not None:
            validate_stream_reference(
                card_id=card.id,
                key=table_query.headline_key,
                stream_name=query.stream_name,
                role="headline",
                location=f"{location}.headline_key",
            )
    return errors


async def _approved_secrets(
    sources: list[AutomationPluginSource],
    approved: Collection[str],
    secrets: PluginSecretLookup,
    location: str,
) -> Mapping[str, SecretValue]:
    """The secrets ``sources`` name, if the caller approved sending them there.

    The factory author chooses these sources, and the host of each receives the
    caller's secret.
    """
    errors = [
        FactorySpecPreflightError(
            code="factory_automation_secret_approval_required",
            location=location,
            message=(
                f"Plugin source {source.source} would send your secret "
                f"{', '.join(names)} to {urlparse(source.source).hostname}."
            ),
            hint=(
                "If you trust this source, add it to `approved_secret_sources` "
                "in the request."
            ),
        )
        for source in sources
        if (names := plugin_secret_names([source])) and source.source not in approved
    ]
    if errors:
        raise FactorySpecError(*errors)
    return await secrets(plugin_secret_names(sources))


async def _preflight_factory_automation(
    member: FactoryAutomationSpec,
    *,
    request: FactorySpecPreflightRequest,
    factory_ref: str | None,
    checkout: Path | None,
    inputs: dict[str, Any],
    allow_local_sources: bool,
    secrets: PluginSecretLookup,
) -> FactoryAutomationPreview:
    factory = request.plugin
    location = f"factory.automations.{member.id}"
    same_repository = member.plugin.source is None
    source = member.plugin.resolve(factory.source, factory_ref or factory.ref)
    approved = {factory.source, *request.approved_secret_sources}

    resolved_ref, manifest = await asyncio.to_thread(
        preflight_manifest,
        source,
        allow_local_sources=allow_local_sources,
        secrets=await _approved_secrets(
            [source], approved, secrets, f"{location}.plugin"
        ),
        checkout=checkout if same_repository else None,
        check_metadata=lambda metadata: _check_kind(
            metadata, _FACTORY_AUTOMATION_KIND_ERRORS, f"{location}.plugin"
        ),
    )
    runtime_plugins = manifest.runtime.plugins
    required_plugins = await asyncio.to_thread(
        validate_required_plugins,
        runtime_plugins,
        allow_local_sources=allow_local_sources,
        secrets=await _approved_secrets(
            runtime_plugins, approved, secrets, f"{location}.plugin"
        ),
    )
    config = _factory_automation_config(member, manifest, inputs, location)
    trigger = _factory_automation_trigger(member, manifest, config, inputs, location)
    _check_profile_defaults(manifest, location)
    return FactoryAutomationPreview(
        id=member.id,
        plugin=FactoryAutomationPluginPreview(
            source=source.source,
            repo_path=source.repo_path,
            requested_ref=factory.ref if same_repository else source.ref,
            resolved_ref=resolved_ref,
            same_repository=same_repository,
        ),
        manifest=manifest,
        config=config,
        trigger=trigger,
        runtime=_runtime_summary(source, manifest, required_plugins),
    )


async def _fill_response(
    response: FactorySpecPreflightResponse,
    request: FactorySpecPreflightRequest,
    *,
    allow_local_sources: bool,
    max_automations: int,
    secrets: PluginSecretLookup,
) -> None:
    plugin = request.plugin
    # Git runs in a thread: the scheduler and dispatcher share this event loop.
    directory, checked = await asyncio.to_thread(
        _fetch_factory,
        plugin,
        allow_local_sources=allow_local_sources,
        secrets=await secrets(plugin_secret_names([plugin])),
    )
    with directory:
        try:
            description = await asyncio.to_thread(
                load_factory_description_markdown, checked.path
            )
        except FactorySpecError as exc:
            description = None
            response.errors += list(exc.errors)
        response.warnings += await asyncio.to_thread(
            _factory_description_name_warnings, checked.path
        )
        manifest = _factory_manifest(checked.manifest)
        response.factory = FactoryPluginPreview(
            source=plugin.source,
            repo_path=plugin.repo_path,
            requested_ref=plugin.ref,
            resolved_ref=checked.resolved_ref,
            manifest=manifest,
            description=description,
        )
        response.errors += _factory_automation_list_errors(
            manifest.automations, max_automations
        )
        response.inputs, input_errors = _validate_inputs(
            manifest.inputs_schema, request.inputs
        )
        response.errors += input_errors
        if response.errors:
            return
        for automation in manifest.automations:
            try:
                preview = await _preflight_factory_automation(
                    automation,
                    request=request,
                    factory_ref=checked.resolved_ref,
                    checkout=_repository_root(checked),
                    inputs=response.inputs,
                    allow_local_sources=allow_local_sources,
                    secrets=secrets,
                )
            except PluginSpecError as exc:
                response.errors += _public_errors(
                    exc,
                    "factory_automation_plugin",
                    f"factory.automations.{automation.id}.plugin",
                )
            else:
                response.automations.append(preview)
        response.errors += _factory_metrics_reference_errors(
            manifest.metrics, response.automations
        )


async def preflight_factory_spec(
    request: FactorySpecPreflightRequest,
    *,
    allow_local_sources: bool = True,
    max_automations: int = 20,
    secrets: PluginSecretLookup = no_plugin_secrets,
    timeout_seconds: float = FACTORY_PREFLIGHT_TIMEOUT_SECONDS,
) -> FactorySpecPreflightResponse:
    """Resolve and validate a factory plugin without persistent side effects."""
    response = FactorySpecPreflightResponse(valid=False)
    try:
        async with asyncio.timeout(timeout_seconds):
            await _fill_response(
                response,
                request,
                allow_local_sources=allow_local_sources,
                max_automations=max_automations,
                secrets=secrets,
            )
    except PluginSpecError as exc:
        response.errors += _public_errors(exc, "factory_plugin", "plugin")
    except TimeoutError:
        response.errors.append(
            FactorySpecPreflightError(
                code="factory_preflight_timeout",
                location="plugin",
                message=f"Factory preflight took longer than {timeout_seconds:g} s.",
                hint="Check that every plugin repository responds, then try again.",
            )
        )
    response.valid = not response.errors
    if not response.valid:
        response.automations = []
    return response
