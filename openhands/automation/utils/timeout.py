"""Automation timeout policy helpers."""

from openhands.automation.config import get_config
from openhands.automation.runtime_policy import runtime_policy_applies, runtime_setting
from openhands.automation.utils.kv import KV_TOKEN_EXPIRATION_HOURS


def get_default_automation_timeout_seconds() -> int:
    """Return the configured default run timeout in seconds."""
    config = get_config()
    if not runtime_policy_applies():
        return config.sandbox.default_run_duration
    default = runtime_setting(
        "default_run_duration", config.sandbox.default_run_duration
    )
    return min(default, get_max_automation_timeout_seconds())


def get_max_automation_timeout_seconds() -> int:
    """Return the configured maximum user-provided run timeout in seconds."""
    config = get_config()
    deployment_max = config.sandbox.max_run_duration
    if not runtime_policy_applies():
        return deployment_max

    # The remote policy may tighten the deployment limit. The factory token
    # also has a configurable lifetime and can expire sooner than the KV token.
    return min(
        runtime_setting("max_run_duration", deployment_max),
        deployment_max,
        KV_TOKEN_EXPIRATION_HOURS * 60 * 60,
        config.service.factory_token_ttl_seconds,
    )


def build_automation_timeout_description(*, include_default: bool) -> str:
    """Return import-time OpenAPI metadata using configured timeout values.

    Runtime validation and dispatch use the helper functions below so they keep
    reading current config even though Pydantic field descriptions are static.
    """
    if get_config().service.uses_runtime_timeout_policy:
        default_copy = (
            "Omit this field to use the installation default. "
            if include_default
            else ""
        )
        return (
            "Maximum execution time in seconds. "
            f"{default_copy}See GET /v1/capabilities for the current maximum."
        )
    max_timeout = get_max_automation_timeout_seconds()
    if include_default:
        default_timeout = get_default_automation_timeout_seconds()
        return (
            "Maximum execution time in seconds "
            f"(default: {default_timeout} seconds, maximum: {max_timeout} seconds)"
        )
    return f"Maximum execution time in seconds (maximum: {max_timeout} seconds)"


def validate_automation_timeout(timeout: int | None) -> int | None:
    """Validate a user-provided automation timeout in seconds."""
    if timeout is None:
        return timeout
    if timeout <= 0:
        raise ValueError("timeout must be a positive number")

    max_timeout = get_max_automation_timeout_seconds()
    if timeout > max_timeout:
        max_minutes = max_timeout // 60
        raise ValueError(
            f"timeout must not exceed {max_timeout} seconds ({max_minutes} minutes)"
        )
    return timeout


def default_automation_timeout(timeout: int | None) -> int:
    """Validate and default a timeout for newly-created automations."""
    validated_timeout = validate_automation_timeout(timeout)
    if validated_timeout is None:
        return get_default_automation_timeout_seconds()
    return validated_timeout


def resolve_deployment_timeout_seconds(timeout: int | None) -> int:
    """Resolve a run budget using deployment settings."""
    sandbox = get_config().sandbox
    effective_timeout = timeout if timeout is not None else sandbox.default_run_duration
    return min(effective_timeout, sandbox.max_run_duration)


def resolve_automation_timeout_seconds(timeout: int | None) -> int:
    """Return the effective run timeout in seconds.

    ``None`` preserves the configured service default, while explicit user values
    are capped by the configured public API limit as a defense in depth.
    """
    if not runtime_policy_applies():
        return resolve_deployment_timeout_seconds(timeout)
    effective_timeout = (
        timeout if timeout is not None else get_default_automation_timeout_seconds()
    )
    return min(effective_timeout, get_max_automation_timeout_seconds())
