"""Preserve an automation's saved Git credential scope on each run."""

import re
from typing import Any

from openhands.automation.models import Automation, AutomationRunAsKind


_GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_GITHUB_SCOPE_FIELDS = {
    "provider",
    "host",
    "service_account_id",
    "app_id",
    "installation_id",
    "repository_id",
    "repository",
    "access",
}


def valid_github_repository(repository: str) -> bool:
    return (
        _GITHUB_REPOSITORY.fullmatch(repository) is not None
        and not repository.lower().endswith(".git")
        and repository.split("/", 1)[1] not in (".", "..")
    )


def _github_scope_valid(scope: dict[str, Any], automation: Automation) -> bool:
    return (
        set(scope) == _GITHUB_SCOPE_FIELDS
        and scope["host"] == "github.com"
        and scope["service_account_id"] == str(automation.user_id)
        and automation.run_as_kind == AutomationRunAsKind.SERVICE
        and all(
            type(scope[field]) is int and scope[field] > 0
            for field in ("app_id", "installation_id", "repository_id")
        )
        and isinstance(scope["repository"], str)
        and valid_github_repository(scope["repository"])
        and scope["access"] in ("read", "read_write")
    )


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
    if isinstance(saved_scope, dict) and saved_scope.get("provider") == "github":
        if not _github_scope_valid(saved_scope, automation):
            return {"version": 1, "mode": "brokered", "refusal": "invalid_saved_scope"}
    elif (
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
