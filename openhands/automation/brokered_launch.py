"""Preserve an automation's saved Git credential scope on each run."""

from typing import Any

from openhands.automation.models import Automation


def snapshot_brokered_launch(
    automation: Automation, *, subject_key: str | None = None
) -> dict[str, Any] | None:
    """Snapshot the server-owned configuration, never the triggering payload."""
    saved_scope = automation.brokered_git_scope
    if saved_scope is None:
        return None
    if (
        subject_key is not None
        or automation.plugin_spec
        or (automation.preset_metadata or {}).get("preset_type") != "prompt"
    ):
        return {"version": 1, "mode": "brokered", "refusal": "unsupported_runner"}
    if (
        not isinstance(saved_scope, dict)
        or set(saved_scope)
        != {"provider", "host", "git_provider_id", "project_id", "repository", "access"}
        or saved_scope["provider"] != "gitlab"
        or any(
            not isinstance(saved_scope[field], str) or not saved_scope[field]
            for field in ("host", "repository")
        )
        or any(
            type(saved_scope[field]) is not int or saved_scope[field] <= 0
            for field in ("git_provider_id", "project_id")
        )
        or saved_scope["access"] not in ("read", "read_write")
    ):
        return {"version": 1, "mode": "brokered", "refusal": "invalid_saved_scope"}
    return {
        "version": 1,
        "mode": "brokered",
        "identity": {
            "user_id": str(automation.user_id),
            "org_id": str(automation.org_id),
        },
        "scope": dict(saved_scope),
    }
