"""Dispatcher for processing pending automation runs.

Polls the automation_runs table for PENDING jobs and dispatches them
to execution backends (Cloud sandbox or local agent server).

Uses FOR UPDATE SKIP LOCKED for multi-worker safety (PostgreSQL).
SQLite deployments skip row locking (single-process mode assumed).

Completion is handled asynchronously: the SDK running inside the execution
environment POSTs to ``/v1/runs/{id}/complete`` when the entry-point
exits, so the dispatcher does **not** block waiting for results.

The dispatcher is mode-agnostic — all mode-specific logic is encapsulated
in the ExecutionBackend (see automation/backends/).
"""

import asyncio
import io
import json
import logging
import random
import tarfile
import uuid
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import Any

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from openhands.automation.auth import X_ORG_ID_HEADER
from openhands.automation.backends import (
    ConversationStart,
    ExecutionBackend,
    ExecutionContext,
    StartedConversation,
    get_backend,
)
from openhands.automation.backends.cloud import CloudSandboxBackend
from openhands.automation.brokered_launch import snapshot_brokered_launch
from openhands.automation.config import ServiceSettings, get_config
from openhands.automation.conversations import COALESCED_TURNS_KEY
from openhands.automation.db import using_sqlite
from openhands.automation.exceptions import (
    AgentProfileSandboxError,
    ConcurrencyLimitReachedError,
    ConversationStartError,
    ConversationStartUnavailable,
    DailySandboxLimitReachedError,
    LicenseLimitReachedError,
    PermanentDispatchError,
    SandboxProvisioningError,
    TarballNotFoundError,
)
from openhands.automation.execution import execute_in_context, upload_files
from openhands.automation.factory.token import create_factory_token
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
)
from openhands.automation.observability import (
    add_event,
    automation_attributes,
    automation_env_metadata,
    inject_trace_context,
    span,
)
from openhands.automation.outcome_parsers import build_outcome_payload_schema
from openhands.automation.plugin_secrets import PluginSourceSecrets
from openhands.automation.plugin_specs import (
    PluginSpecError,
    build_execution_payload,
    plugin_secret_names,
    runtime_metadata_env,
)
from openhands.automation.preset_router import (
    is_stock_preset_invocation,
    preset_runner_kind,
    with_current_preset_runner,
)
from openhands.automation.run_callback_tokens import (
    MAX_TTL_SECONDS,
    CallbackPurpose,
    mint_run_callback_token,
)
from openhands.automation.runtime_policy import RUN_TIMEOUT_METADATA_KEY
from openhands.automation.subjects import conversation_id_for, service_account_id_of
from openhands.automation.telemetry import (
    capture_automation_event,
    get_automation_backend_distinct_id,
)
from openhands.automation.utils import log_extra
from openhands.automation.utils.api_key import APIKeyError
from openhands.automation.utils.app_server_repos import (
    RepositorySplit,
    split_repositories,
)
from openhands.automation.utils.conversation_budget import (
    BUDGET_UNSUPPORTED,
    BUDGET_UNSUPPORTED_MODE,
    CAPPED_CONVERSATION_KEY,
    MAX_BUDGET_PER_RUN_ENV,
    verify_agent_server_budget_capability,
)
from openhands.automation.utils.finish_plugin import (
    finish_plugin_dir,
    finish_plugin_files,
)
from openhands.automation.utils.kv import create_kv_token
from openhands.automation.utils.model_profiles import (
    validate_agent_profile_allowlists_with_client,
)
from openhands.automation.utils.run import (
    count_running_runs,
    disable_automation,
    expire_aged_deferred_runs,
    mark_run_status,
    mark_run_terminal,
    record_run_metadata,
    requeue_deferred_run,
    run_is_running,
    update_bash_command_id,
    update_run_current_phase,
    update_run_resolved_runtime,
    update_run_timeout_at,
    update_sandbox_id,
)
from openhands.automation.utils.run_status_detail import (
    RunStatusDetailKind,
    RunStatusPhase,
    make_run_status_detail,
    run_status_detail_from_exception,
)
from openhands.automation.utils.tarball_validation import (
    get_org_upload,
    is_http_url,
    parse_internal_upload_id,
)
from openhands.automation.utils.time import utcnow
from openhands.automation.utils.timeout import resolve_automation_timeout_seconds
from openhands.automation.utils.transient import classify_httpx_transient_error
from openhands.automation.utils.unhealthy import (
    maybe_disable_unhealthy_automation_after_run,
)


logger = logging.getLogger("automation.dispatcher")


_RETRYABLE_HTTP_STATUS_CODES = {408, 429}


def _is_retryable_http_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_HTTP_STATUS_CODES or status_code >= 500


def _run_status_kind_for_http_status(status_code: int) -> RunStatusDetailKind:
    if status_code == 429:
        return RunStatusDetailKind.RATE_LIMITED
    if status_code in {408, 504}:
        return RunStatusDetailKind.TIMEOUT
    if status_code >= 500:
        return RunStatusDetailKind.SERVER_ERROR
    return RunStatusDetailKind.UNKNOWN


def _http_exception_status_detail(
    exc: HTTPException,
    *,
    phase: RunStatusPhase,
    source: str,
    operation: str,
) -> dict[str, Any]:
    status_code = exc.status_code
    return make_run_status_detail(
        phase=phase,
        kind=_run_status_kind_for_http_status(status_code),
        detail=str(exc.detail),
        transient=_is_retryable_http_status(status_code),
        source=source,
        operation=operation,
        code=type(exc).__name__,
        status_code=status_code,
    )


# The enterprise key mint answers 403/404 when the run-as identity can no
# longer have a key (removed from the org, or the user is gone), and 401 when
# the shared service key is wrong. Retrying cannot help.
_RUN_AS_API_KEY_STATUS_CODES = frozenset({403, 404})
_SERVICE_KEY_API_KEY_STATUS_CODES = frozenset({401})


def _api_key_error_is_transient(exc: APIKeyError) -> bool:
    """A 5xx, 408, 429 or network failure of the key mint may pass on retry."""
    if exc.status_code is not None:
        return _is_retryable_http_status(exc.status_code)
    return isinstance(exc.__cause__, httpx.RequestError)


def _api_key_error_status_detail(
    exc: APIKeyError, *, operation: str, error: str
) -> dict[str, Any]:
    """Run status detail for a failed run-as key mint.

    A 403/404 concerns only this automation's run-as identity: kind ``auth``,
    which the unhealthy-automation check counts, so the automation pauses after
    the usual streak. A 401 is non-transient but keeps kind ``unknown`` on
    purpose: the service key is shared, and a counted kind would pause every
    automation when it is wrong. A 5xx, 408, 429 or a network error is
    transient.
    """
    status_code = exc.status_code
    if status_code in _RUN_AS_API_KEY_STATUS_CODES:
        kind, transient = RunStatusDetailKind.AUTH, False
    elif status_code in _SERVICE_KEY_API_KEY_STATUS_CODES:
        kind, transient = RunStatusDetailKind.UNKNOWN, False
    elif _api_key_error_is_transient(exc):
        kind = (
            RunStatusDetailKind.TRANSPORT
            if status_code is None
            else _run_status_kind_for_http_status(status_code)
        )
        transient = True
    else:
        kind, transient = RunStatusDetailKind.UNKNOWN, False
    return make_run_status_detail(
        phase=RunStatusPhase.DISPATCH,
        kind=kind,
        detail=error,
        transient=transient,
        source="openhands_api",
        operation=operation,
        code=type(exc).__name__,
        status_code=status_code,
    )


def _api_key_error_message(exc: APIKeyError, what: str) -> str:
    """The failure message for ``exc``; permanent statuses get the likely cause."""
    if exc.status_code in _SERVICE_KEY_API_KEY_STATUS_CODES:
        # Enterprise answers 401 only when the shared service key is missing or
        # wrong. That is an operator fault, not a run-as identity problem.
        return (
            f"Could not get an API key to {what} (HTTP 401). The service key "
            "for the OpenHands API was rejected."
        )
    if exc.status_code in _RUN_AS_API_KEY_STATUS_CODES:
        return (
            f"Could not get an API key to {what} (HTTP {exc.status_code}). The "
            "user or service account the automation runs as may be disabled or "
            "no longer in the organization."
        )
    return f"Failed to get API key to {what}: {exc}"


# Presets whose runner the service ships, so it can be told to attach to a
# conversation the app server started for the run.
_STOCK_PRESET_TYPES = frozenset({"prompt", "plugin"})
_PLUGIN_SOURCE_KEYS = frozenset({"source", "ref", "repo_path"})


def _conversation_tags(automation: Automation, run: AutomationRun) -> dict[str, str]:
    """The tags the stock runners put on their conversations."""
    return {
        "automationtrigger": "automation",
        "automationid": str(automation.id),
        "automationname": automation.name[:256],
        "automationrunid": str(run.id),
    }


def _run_agent_profile_id(
    automation: Automation, resolved_runtime: dict[str, Any] | None
) -> str | None:
    """The agent profile a run selects, for its sandbox and its conversation."""
    agent_profile_id = (resolved_runtime or {}).get(
        "agent_profile_id"
    ) or automation.agent_profile_id
    return str(agent_profile_id) if agent_profile_id else None


def _conversation_start(
    automation: Automation,
    run: AutomationRun,
    resolved_runtime: dict[str, Any] | None,
    plugin_fetches: list[dict[str, Any]],
    env_vars: dict[str, str],
    runner_takes_repository_list: bool = False,
    git_connections: Mapping[str, str | None] | None = None,
    preset_kind: str | None = None,
    require_matching_preset_runner: bool = False,
) -> ConversationStart | None:
    """What the app server needs to start this run's conversation, or None.

    Only a run whose runner the service ships can attach to a conversation
    started for it: the prompt and plugin presets, and plugin-spec runs on the
    stock conversation runner. Custom tarballs keep creating their own.
    A preset's repositories go to the app server only when its runner clones
    just the ones it is told to (``AUTOMATION_RUNNER_REPOS``): an older runner
    clones them all and would fail on the app server's checkouts. Of those,
    only the ones on a provider and host the owner is connected to
    (``git_connections``) go: the app server clones through that connection.
    Without the owner's connections (None) the runner clones them all.
    """
    preset_type = (automation.preset_metadata or {}).get("preset_type")
    if resolved_runtime is not None:
        if resolved_runtime.get("runner") != "conversation":
            return None
        # The agent profile owns the model for plugin-spec runs.
        llm_profile = None
        plugins = [
            {k: v for k, v in plugin.items() if k in _PLUGIN_SOURCE_KEYS}
            for plugin in plugin_fetches
        ]
        repositories: list[dict[str, Any]] = []
    elif preset_type in _STOCK_PRESET_TYPES:
        if require_matching_preset_runner and preset_kind != preset_type:
            return None
        preset_plugins: list[dict[str, Any]] = []
        if preset_type == "plugin":
            preset_plugins = (automation.preset_metadata or {}).get("plugins") or []
            if not preset_plugins:
                # An A/B experiment: the runner picks the variant's plugins and
                # model itself, so only it can create that conversation.
                return None
        # The presets require the finish tool; the app server's start request
        # takes that requirement as a plugin (see utils/finish_plugin.py).
        plugins = [{"source": finish_plugin_dir(str(run.id))}, *preset_plugins]
        llm_profile = automation.model
        repositories = (
            [
                {
                    "repository": r.repository,
                    "git_provider": r.git_provider,
                    "branch": r.branch,
                }
                for r in _repository_split(automation, git_connections).app_server
            ]
            if runner_takes_repository_list and git_connections is not None
            else []
        )
    else:
        return None
    return ConversationStart(
        agent_profile_id=_run_agent_profile_id(automation, resolved_runtime),
        llm_profile=llm_profile or None,
        conversation_id=env_vars.get("AUTOMATION_CONVERSATION_ID"),
        plugins=plugins,
        tags=_conversation_tags(automation, run),
        repositories=repositories,
        # If the service starts the conversation, the cap belongs in that
        # start request. Otherwise the run env carries it for SDK code to pass
        # to conversations it creates.
        max_budget_per_run=run.max_budget_per_run,
    )


def _budget_mode_conflict(run: AutomationRun) -> str | None:
    """Why a capped run cannot run capped here, or None (uncapped runs too).

    A run that continues an existing subject conversation has no fresh
    conversation start where the cap can be applied. Other run shapes are
    allowed: stock presets pass the cap to the conversation they create, while
    custom SDK code receives it in ``AUTOMATION_MAX_BUDGET_PER_RUN`` and must
    apply it to the conversations it starts.
    """
    if run.max_budget_per_run is None:
        return None
    if run.subject_key:
        return (
            "max_budget_per_run cannot apply to a continue_conversation run: its "
            "events reach an existing conversation"
        )
    if run.brokered_launch_intent is not None:
        return "max_budget_per_run cannot apply to a brokered Git automation run"
    return None


def _repository_split(
    automation: Automation, git_connections: Mapping[str, str | None] | None
) -> RepositorySplit:
    """A preset's repositories: those the app server clones, and the rest."""
    return split_repositories(
        (automation.preset_metadata or {}).get("repos"), git_connections or {}
    )


def _runner_repositories(
    automation: Automation,
    start: ConversationStart,
    started: StartedConversation,
    git_connections: Mapping[str, str | None] | None,
) -> list[dict[str, Any]]:
    """Repositories the runner still clones itself after the app server start.

    Those the app server cannot take, plus the additional ones when it does
    not report repositories (an app server from before it cloned several).
    """
    split = _repository_split(automation, git_connections)
    runner = list(split.runner)
    if not started.reports_repositories and len(start.repositories) > 1:
        recorded = [
            r
            for r in (automation.preset_metadata or {}).get("repos") or []
            if r not in split.runner
        ]
        runner.extend(recorded[1:])
    return runner


async def _owner_git_connections(
    backend: ExecutionBackend,
    client: httpx.AsyncClient,
    ctx: ExecutionContext,
    log_extra: dict[str, Any],
) -> dict[str, str | None] | None:
    """The run owner's git connections, or None when they cannot be read.

    Without them no repository goes to the app server: the runner clones them
    all, as it did before the app server cloned any.
    """
    try:
        return await backend.git_connections(client, ctx)
    except Exception as exc:
        logger.warning(
            "git_connections_unavailable: %s; the runner clones every repository",
            str(exc) or type(exc).__name__,
            extra=log_extra,
        )
        return None


def _runner_source(tarball_source: bytes | str | None) -> bytes:
    """The runner (``main.py``) of a tarball the service holds, else empty."""
    if not isinstance(tarball_source, bytes):
        return b""
    try:
        with tarfile.open(fileobj=io.BytesIO(tarball_source), mode="r:*") as tar:
            member = tar.extractfile("main.py")
            return member.read() if member is not None else b""
    except (tarfile.TarError, KeyError, OSError):
        return b""


def _runner_takes_repository_list(tarball_source: bytes | str | None) -> bool:
    """Whether a preset tarball's runner clones only ``AUTOMATION_RUNNER_REPOS``.

    A preset tarball keeps the runner it was created with, so an automation
    created before this support still clones every recorded repository itself.
    """
    return b"AUTOMATION_RUNNER_REPOS" in _runner_source(tarball_source)


def _check_shared_sandbox_run(
    started: StartedConversation | None, tarball_source: bytes | str | None
) -> None:
    """Fail a run that cannot keep to a folder of its own in a shared sandbox.

    It needs the folder the app server gave its conversation, and a runner
    that works there (``AUTOMATION_WORKSPACE_DIR``). Without either it would
    clone into the sandbox's project root, next to other conversations.
    """
    if started is None or not started.workspace_dir:
        raise ConversationStartError(
            "The OpenHands API did not report the folder of the run's "
            "conversation in its shared sandbox",
            code="shared_sandbox_folder_missing",
        )
    if b"AUTOMATION_WORKSPACE_DIR" not in _runner_source(tarball_source):
        raise ConversationStartError(
            "This automation's runner cannot work in a sandbox shared with "
            "other conversations. Set its Agent Profile to start a new sandbox.",
            code="shared_sandbox_runner_unsupported",
        )


def _check_launched_profile(
    started: StartedConversation, requested: str | None
) -> None:
    """Fail when the app server launched from another profile, or none.

    An app server that cannot resolve the profile falls back to composed
    settings and reports no launched profile; the run must not go on as if
    it had the one the automation selected.
    """
    if requested is None:
        return
    launched = started.agent_profile_id
    if launched is not None and launched.lower() == requested.lower():
        return
    raise ConversationStartError(
        f"Conversation {started.conversation_id} was launched from agent profile "
        f"{launched or 'none'} instead of {requested}",
        code="agent_profile_mismatch",
    )


def _conversation_start_status_detail(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ConversationStartError):
        if exc.status_code is not None:
            kind = _run_status_kind_for_http_status(exc.status_code)
        elif exc.code == "start_task_timeout":
            kind = RunStatusDetailKind.TIMEOUT
        else:
            kind = RunStatusDetailKind.UNKNOWN
        return make_run_status_detail(
            phase=RunStatusPhase.DISPATCH,
            kind=kind,
            detail=str(exc),
            transient=exc.transient,
            source=(
                "agent_server"
                if exc.code in ("finish_plugin_upload", BUDGET_UNSUPPORTED)
                else "openhands_api"
            ),
            operation="start_conversation",
            code=exc.code or type(exc).__name__,
            status_code=exc.status_code,
        )
    return run_status_detail_from_exception(
        exc,
        phase=RunStatusPhase.DISPATCH,
        source="openhands_api",
        operation="start_conversation",
    )


def _plugin_agent_profile_requirement(
    resolved_runtime: dict[str, Any],
) -> dict[str, Any] | None:
    manifest = resolved_runtime.get("manifest")
    if not isinstance(manifest, dict):
        return None
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict):
        return None
    requirement = runtime.get("agent_profile")
    return requirement if isinstance(requirement, dict) else None


async def _validate_plugin_run_agent_profile(
    *,
    client: httpx.AsyncClient,
    backend: Any,
    automation: Automation,
    resolved_runtime: dict[str, Any],
) -> tuple[str | None, str | None]:
    requirement = _plugin_agent_profile_requirement(resolved_runtime)
    if requirement is None:
        return None, None
    if automation.agent_profile_id is None:
        if requirement.get("required", True):
            raise PluginSpecError(
                "Plugin automation requires an agent profile selection"
            )
        return None, None

    settings = get_config().service
    api_key = await backend.get_api_key()
    if backend.is_local_mode:
        base_url = settings.agent_server_url.rstrip("/")
        headers = {"X-Session-API-Key": api_key}
    else:
        base_url = settings.openhands_api_base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {api_key}",
            X_ORG_ID_HEADER: str(automation.org_id),
        }

    try:
        resolved_id, profile = await validate_agent_profile_allowlists_with_client(
            automation.agent_profile_id,
            None,
            requirement.get("allowed_tools"),
            client,
            base_url=base_url,
            headers=headers,
            allowed_mcp_server_refs=requirement.get("allowed_mcp_server_refs"),
            allowed_secret_refs=requirement.get("allowed_secret_refs"),
            fetch_profile_detail=True,
        )
    except HTTPException as exc:
        if _is_retryable_http_status(exc.status_code):
            raise
        raise PluginSpecError(str(exc.detail)) from exc
    if resolved_id is None:
        raise PluginSpecError("Plugin automation requires an agent profile selection")
    return str(resolved_id), getattr(profile, "agent_kind", None) if profile else None


async def _fetch_plugins_on_agent_server(
    *,
    client: httpx.AsyncClient,
    agent_url: str,
    session_key: str,
    plugin_fetches: list[dict[str, Any]],
    secrets: PluginSourceSecrets | None = None,
) -> list[dict[str, Any]]:
    """Fetch already-preflighted plugins on the target agent server.

    A private source gets references for the secrets it names (``secrets``),
    which the agent server resolves; the source itself is sent unexpanded.
    """
    fetched: list[dict[str, Any]] = []
    headers = {"X-Session-API-Key": session_key} if session_key else {}
    for plugin in plugin_fetches:
        request: dict[str, Any] = {
            key: value
            for key, value in plugin.items()
            if key in {"source", "ref", "repo_path"}
        }
        names = plugin_secret_names([plugin])
        if names and secrets is not None:
            request["secrets"] = secrets.fetch_request_secrets(names)
        response = await client.post(
            f"{agent_url.rstrip('/')}/api/plugins/fetch",
            json=request,
            headers=headers,
            timeout=get_config().http.http_timeout,
        )
        if response.status_code >= 400:
            try:
                detail: Any = response.json().get("detail")
            except Exception:
                detail = response.text
            code = detail.get("code") if isinstance(detail, dict) else None
            if isinstance(detail, dict) and "message" in detail:
                detail = f"{detail['message']} ({code})"
            message = (
                f"Agent server failed to fetch plugin {request.get('source')!r}: "
                f"{detail}"
            )
            if _is_retryable_http_status(response.status_code):
                raise httpx.HTTPStatusError(
                    message, request=response.request, response=response
                )
            raise PluginSpecError(
                message,
                code=code if isinstance(code, str) else None,
                status_code=response.status_code,
            )
        fetched.append(response.json())
    return fetched


async def _download_internal_tarball(
    upload_id: uuid.UUID,
    org_id: uuid.UUID,
    session: AsyncSession | None,
) -> bytes:
    """Download a tarball from storage using the TarballUpload record.

    Only an upload in ``org_id`` (the automation's org) is used; an upload in
    another org is treated as missing.

    Raises:
        TarballNotFoundError: If the tarball upload record doesn't exist in
            ``org_id``, or if the record exists but its storage object is
            missing. Both are permanent errors that should disable the
            automation.
        ValueError: If no database session is provided.
    """
    if session is None:
        raise ValueError("Database session required to resolve oh-internal:// URLs")

    upload = await get_org_upload(session, upload_id, org_id)
    if upload is None:
        raise TarballNotFoundError(
            f"Internal tarball upload not found: {upload_id}. "
            "The tarball may have been deleted."
        )

    from openhands.automation.storage import ObjectNotFoundError, get_file_store

    store = get_file_store()
    try:
        return store.read(upload.storage_path)
    except ObjectNotFoundError as e:
        # Only confirmed absence is permanent; transient storage errors raise
        # plain FileNotFoundError and keep retrying on the next schedule tick.
        raise TarballNotFoundError(
            f"Internal tarball object missing from storage at "
            f"{upload.storage_path!r} for upload {upload_id}. "
            "Recreate the automation to restore it."
        ) from e


async def _poll_pending_runs(
    session: AsyncSession,
    batch_size: int,
) -> list[AutomationRun]:
    """Poll pending runs, optionally using FOR UPDATE SKIP LOCKED.

    For PostgreSQL: Uses FOR UPDATE SKIP LOCKED so multiple workers can poll
    concurrently without picking the same rows.

    For SQLite: Skips row locking (not supported). SQLite deployments assume
    single-process mode where row locking isn't needed.

    Eagerly loads the ``automation`` relationship so that ``user_id``,
    ``org_id``, and tarball config are available for dispatch.

    A PENDING run whose ``deferred_until`` is still in the future was returned
    to the queue by a transient limit and is not eligible yet.
    """
    select_query = (
        select(AutomationRun)
        .join(AutomationRun.automation)
        .options(selectinload(AutomationRun.automation))
        .where(
            AutomationRun.status == AutomationRunStatus.PENDING,
            or_(
                AutomationRun.deferred_until.is_(None),
                AutomationRun.deferred_until <= utcnow(),
            ),
            Automation.deleted_at.is_(None),
            or_(
                AutomationRun.trigger_source == "manual",
                and_(
                    Automation.enabled.is_(True),
                    Automation.state == AutomationState.ACTIVE,
                ),
            ),
        )
        .order_by(AutomationRun.created_at.asc())
        .limit(batch_size)
    )

    # Apply row locking for PostgreSQL only (SQLite doesn't support it)
    if not using_sqlite():
        select_query = select_query.with_for_update(skip_locked=True)

    result = await session.execute(select_query)
    return list(result.scalars().all())


# Fixed key for the admission advisory lock. Namespaced away from the hashed
# per-subject keys in conversations.py so the two can never collide.
DISPATCH_ADMISSION_LOCK_ID = -0x4F48_4155_544F_0001  # "-OHAUTO-0001"


async def _lock_dispatch_admission(session: AsyncSession) -> None:
    """Serialize the count-and-claim admission step across replicas.

    Under read-committed isolation two replicas each read the same RUNNING
    count, compute the same free capacity, and then claim *distinct* pending
    rows under SKIP LOCKED, so their combined admissions exceed the configured
    cap. A transaction-scoped advisory lock held across the count and the
    commit closes that gap: the second replica waits until the first commits
    its RUNNING rows, then sees them. Released by the caller's commit. SQLite
    runs single-process and skips it (the same pattern as conversations.py).
    """
    if using_sqlite():
        return
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)").bindparams(
            key=DISPATCH_ADMISSION_LOCK_ID
        )
    )


def _build_event_payload(
    automation: Automation,
    run: AutomationRun,
) -> dict[str, Any]:
    """Build the AUTOMATION_EVENT_PAYLOAD dict for an automation run.

    The ``trigger`` field is set to the trigger *type* string (e.g. ``"cron"``,
    ``"event"``) rather than the full trigger dict.  This keeps the value short
    enough for use as a conversation tag (max 256 chars).  The complete trigger
    configuration is preserved in ``trigger_payload`` so downstream code
    (including user-authored tarballs) can still access all trigger fields.

    See: https://github.com/OpenHands/automation/issues/111
    """
    trigger = automation.trigger or {}
    if isinstance(trigger, dict):
        trigger_type = trigger.get("type", "unknown")
    else:
        trigger_type = str(trigger)

    payload: dict[str, Any] = {
        "trigger": trigger_type,
        "trigger_payload": automation.trigger,
        "automation_id": str(automation.id),
        "automation_name": automation.name,
    }
    # Events that arrived on this subject while the run was still queued are
    # parked on the payload. Lift them into a field of our own, so the script
    # still reads the provider's payload exactly as it arrived.
    event = dict(run.event_payload or {})
    follow_up_turns = event.pop(COALESCED_TURNS_KEY, None)
    if event:
        payload["event"] = event
    if follow_up_turns:
        payload["follow_up_turns"] = follow_up_turns
    if automation.model:
        payload["model"] = automation.model
    return payload


def _provisioning_deadline_seconds(run_timeout_seconds: int) -> int:
    """Watchdog budget for a run whose entrypoint has not started yet."""
    sandbox_cfg = get_config().sandbox
    return (
        sandbox_cfg.sandbox_ready_timeout
        + run_timeout_seconds
        + sandbox_cfg.run_timeout_margin
    )


def _is_transient_provisioning_error(exc: BaseException) -> bool:
    """Whether a fresh attempt may get the sandbox this attempt failed to get.

    Raised before the entrypoint starts, so no automation code has run.
    """
    if isinstance(exc, SandboxProvisioningError):
        return True
    if isinstance(exc, APIKeyError):
        return _api_key_error_is_transient(exc)
    return (
        classify_httpx_transient_error(
            exc, source="sandbox_api", operation="get_execution_context"
        )
        is not None
    )


async def _acquire_execution_context(
    run: AutomationRun,
    backend: ExecutionBackend,
    client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    run_timeout_seconds: int,
    log_ctx: dict[str, Any],
    agent_profile_id: str | None = None,
    allow_shared_sandbox: bool = False,
) -> ExecutionContext | None:
    """Get an execution context, retrying sandboxes that fail to start.

    Retries ``SandboxProvisioningError`` and transient sandbox-API or key-mint
    errors: no automation code has run and a sandbox that never became ready
    is already deleted. Before each retry the run must
    still be RUNNING; the same guarded write moves the watchdog deadline past
    the next attempt. Returns None if the run was cancelled or reaped while
    provisioning, after releasing any sandbox it got.
    """
    sandbox_cfg = get_config().sandbox
    max_attempts = sandbox_cfg.sandbox_provision_max_attempts
    attempt = 1
    while True:
        try:
            # Without a profile, the call keeps its original shape.
            context_args: dict[str, Any] = {}
            if agent_profile_id:
                context_args["agent_profile_id"] = agent_profile_id
            if allow_shared_sandbox:
                context_args["allow_shared_sandbox"] = True
            ctx = await backend.get_execution_context(client, **context_args)
            break
        except Exception as exc:
            if not _is_transient_provisioning_error(exc):
                raise
            if isinstance(exc, SandboxProvisioningError):
                exc.attempts = attempt
            if attempt >= max_attempts:
                raise
            delay = (
                sandbox_cfg.sandbox_provision_retry_delay
                * 2 ** (attempt - 1)
                * random.uniform(0.5, 1.5)
            )
            deadline = utcnow() + timedelta(
                seconds=delay + _provisioning_deadline_seconds(run_timeout_seconds)
            )
            if not await update_run_timeout_at(session_factory, run.id, deadline):
                logger.info(
                    "Run no longer RUNNING; not retrying sandbox", extra=log_ctx
                )
                return None
            logger.warning(
                "Sandbox failed to start (attempt %d/%d), retrying in %.0fs: %s",
                attempt,
                max_attempts,
                delay,
                exc,
                extra=log_ctx,
            )
            await asyncio.sleep(delay)
            if not await run_is_running(session_factory, run.id):
                logger.info("Run no longer RUNNING after retry backoff", extra=log_ctx)
                return None
            attempt += 1

    if not await run_is_running(session_factory, run.id):
        logger.info(
            "Run no longer RUNNING after provisioning; releasing sandbox",
            extra=log_ctx,
        )
        await backend.release_context(client, ctx)
        return None
    return ctx


async def _defer_or_skip_blocked_run(
    run: AutomationRun,
    automation: Automation,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    kind: RunStatusDetailKind,
    detail: str,
    log_ctx: dict[str, Any],
) -> None:
    """Handle a run blocked by a transient limit without dropping its work.

    The run is returned to PENDING with ``deferred_until`` set from a bounded
    exponential backoff, so a later dispatch pass retries it. Past
    ``AUTOMATION_DEFER_MAX_AGE_SECONDS`` (measured from the run's creation) it
    is marked terminal SKIPPED with a ``defer_expired`` status detail. When
    deferral is disabled (``AUTOMATION_DEFER_MAX_AGE_SECONDS == 0``) the run is
    skipped at once, preserving the previous behavior.
    """
    config = get_config().service
    max_age = config.defer_max_age_seconds
    now = utcnow()
    created_at = run.created_at or now
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=now.tzinfo)
    age_seconds = (now - created_at).total_seconds()

    if max_age > 0 and age_seconds < max_age:
        attempts = run.deferral_count or 0
        # Bound the backoff by the time left before the deadline: a run near
        # max_age must not wait another full backoff and start after its age.
        remaining = max_age - age_seconds
        backoff = config.defer_backoff_base_seconds * (2**attempts)
        delay = min(backoff * random.uniform(0.5, 1.5), remaining)
        deferred_until = now + timedelta(seconds=max(1, delay))
        status_detail = make_run_status_detail(
            phase=RunStatusPhase.DISPATCH,
            kind=kind,
            detail=detail,
            transient=True,
            source="sandbox_api",
            operation="get_execution_context",
            extra={
                "deferral_attempts": attempts + 1,
                "deferred_until": deferred_until.isoformat(),
            },
        )
        requeued = await requeue_deferred_run(
            session_factory,
            run,
            deferred_until=deferred_until,
            status_detail=status_detail,
        )
        if not requeued:
            # A terminal transition (cancel, callback, watchdog) won the race;
            # nothing to defer.
            return
        logger.info(
            "Run deferred after transient limit (attempt %d, retry in %ds)",
            attempts + 1,
            delay,
            extra=log_ctx,
        )
        await capture_automation_event(
            "automation_run_deferred",
            automation=automation,
            run=run,
            session_factory=session_factory,
            properties={
                "trigger_source": "dispatcher",
                "defer_reason": kind.value,
                "deferral_attempts": attempts + 1,
                "deferred_until": deferred_until.isoformat(),
                "retry_delay_seconds": delay,
            },
        )
        return

    # Past the deadline (or deferral disabled): the run is terminal SKIPPED.
    # With deferral disabled the original limit reason is preserved, so
    # existing consumers of the status kind and skip_reason are unchanged.
    if max_age > 0:
        logger.warning(
            "Run deferred past max age; marking SKIPPED: %s", detail, extra=log_ctx
        )
        await _skip_blocked_run(
            run,
            automation,
            session_factory,
            kind=RunStatusDetailKind.DEFER_EXPIRED,
            detail=detail,
            extra={"blocked_by": kind.value},
        )
        return
    logger.warning(
        "Run skipped — transient limit (deferral disabled): %s",
        detail,
        extra=log_ctx,
    )
    await _skip_blocked_run(run, automation, session_factory, kind=kind, detail=detail)


async def _skip_blocked_run(
    run: AutomationRun,
    automation: Automation,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    kind: RunStatusDetailKind,
    detail: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Mark a run blocked by a sandbox limit terminal SKIPPED."""
    status_detail = make_run_status_detail(
        phase=RunStatusPhase.DISPATCH,
        kind=kind,
        detail=detail,
        transient=False,
        source="sandbox_api",
        operation="get_execution_context",
        extra=extra,
    )
    await mark_run_terminal(
        session_factory,
        run,
        AutomationRunStatus.SKIPPED,
        status_detail=status_detail,
    )
    await capture_automation_event(
        "automation_run_skipped",
        automation=automation,
        run=run,
        session_factory=session_factory,
        properties={
            "trigger_source": "dispatcher",
            "skip_reason": kind.value,
        },
    )


def outcome_run_env(
    factory_id: uuid.UUID | None,
    parsers: list[dict] | None,
    base_url: str,
    outcome_token: str | None,
) -> dict[str, str]:
    if factory_id is None or not outcome_token:
        return {}
    env = {
        "AUTOMATION_OUTCOME_TOKEN": outcome_token,
        "AUTOMATION_OUTCOME_URL": f"{base_url.rstrip('/')}/v1/outcomes",
    }
    if schema := build_outcome_payload_schema(parsers):
        env["AUTOMATION_OUTCOME_SCHEMA"] = json.dumps(schema)
    return env


def _brokered_gate_open(settings: ServiceSettings, intent: dict[str, Any]) -> bool:
    scope = intent.get("scope")
    if isinstance(scope, dict) and scope.get("provider") == "github":
        return settings.brokered_github_launch_enabled
    return settings.brokered_git_launch_enabled


async def _dispatch_brokered_prompt(
    run: AutomationRun,
    settings: ServiceSettings,
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    timeout: int,
) -> None:
    """Launch a stock prompt through Enterprise and attach its scoped runner."""
    automation = run.automation
    intent = snapshot_brokered_launch(automation, subject_key=run.subject_key)
    if intent is None or intent != run.brokered_launch_intent or "refusal" in intent:
        raise ValueError("The brokered GitLab scope is unavailable or changed")
    signing_secret = settings.run_callback_signing_key
    signing_key = signing_secret.get_secret_value().encode() if signing_secret else b""
    ttl = timeout + settings.sandbox_event_flush_grace_seconds + 300
    if not settings.service_key or len(signing_key) < 32 or ttl > MAX_TTL_SECONDS:
        raise ValueError("Brokered GitLab automation launch is not configured")

    upload_id = parse_internal_upload_id(automation.tarball_path)
    if upload_id is None:
        raise ValueError("Brokered automation requires the stock prompt preset")
    async with session_factory() as session:
        tarball = with_current_preset_runner(
            await _download_internal_tarball(upload_id, automation.org_id, session)
        )
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:*") as archive:
        runner = archive.extractfile("main.py")
        if (
            runner is None
            or b"AUTOMATION_BROKERED_AGENT_SERVER_URL" not in runner.read()
        ):
            raise ValueError("The prompt runner does not support brokered GitLab")

    backend = get_backend(run)
    if not isinstance(backend, CloudSandboxBackend):
        raise ValueError("Brokered GitLab automation requires the Enterprise backend")
    if not await run_is_running(session_factory, run.id):
        return
    ctx, conversation_id = await backend.start_brokered_conversation(
        client, scope=intent["scope"], service_key=settings.service_key
    )
    try:
        sandbox_id = ctx.sandbox_id
        if sandbox_id is None or ctx.api_url is None:
            raise ValueError("The brokered sandbox is not attachable")
        async with session_factory() as session, session.begin():
            result = await session.execute(
                update(AutomationRun)
                .where(
                    AutomationRun.id == run.id,
                    AutomationRun.status == AutomationRunStatus.RUNNING,
                    AutomationRun.brokered_launch_intent.is_not(None),
                    AutomationRun.sandbox_id == run.sandbox_id,
                )
                .values(sandbox_id=sandbox_id, conversation_id=conversation_id)
                .returning(AutomationRun.id)
            )
            recorded = result.scalar_one_or_none() is not None
        if not recorded:
            await backend.release_context(client, ctx)
            return

        tokens = {
            purpose: mint_run_callback_token(
                key=signing_key,
                run_id=run.id,
                sandbox_id=sandbox_id,
                purpose=purpose,
                ttl_seconds=ttl,
            )
            for purpose in CallbackPurpose
        }
        automation_api_url = settings.resolved_base_url.rstrip("/")
        callback_base = f"{automation_api_url}/v1/runs/{run.id}/brokered"
        env = automation_env_metadata(automation, run)
        env.update(
            {
                (
                    "AUTOMATION_BROKERED_GITHUB"
                    if intent["scope"]["provider"] == "github"
                    else "AUTOMATION_BROKERED_GITLAB"
                ): "1",
                "AUTOMATION_RUN_MODE": "cloud",
                "OPENHANDS_CLOUD_API_URL": ctx.api_url,
                "AUTOMATION_BROKERED_AGENT_SERVER_URL": ctx.agent_url,
                "SANDBOX_ID": sandbox_id,
                "SESSION_API_KEY": ctx.session_key,
                "AUTOMATION_CONVERSATION_ID": conversation_id,
                "AUTOMATION_CONVERSATION_STARTED": "app_server",
                "AUTOMATION_RUNNER_REPOS": "[]",
                "AUTOMATION_API_URL": automation_api_url,
                "AUTOMATION_PHASE_URL": f"{callback_base}/phase",
                "AUTOMATION_CALLBACK_URL": f"{callback_base}/complete",
                "AUTOMATION_PHASE_CALLBACK_TOKEN": tokens[CallbackPurpose.PHASE],
                "AUTOMATION_COMPLETE_CALLBACK_TOKEN": tokens[CallbackPurpose.COMPLETE],
                "AUTOMATION_EVENT_PAYLOAD": json.dumps(
                    _build_event_payload(automation, run)
                ),
            }
        )
        if not await run_is_running(session_factory, run.id):
            await backend.release_context(client, ctx)
            return
        result = await execute_in_context(
            agent_url=ctx.agent_url,
            session_key=ctx.session_key,
            entrypoint=automation.entrypoint,
            tarball_source=tarball,
            work_dir=backend.get_work_dir(str(run.id)),
            env_vars=env,
            timeout=timeout,
            run_id=str(run.id),
            sandbox_id=sandbox_id,
            setup_script_path=None,
        )
        if not result.success:
            raise ValueError("The scoped automation runner could not start")
        if result.bash_command_id:
            await update_bash_command_id(
                session_factory, run.id, result.bash_command_id
            )
        if (
            not await update_run_timeout_at(
                session_factory,
                run.id,
                utcnow()
                + timedelta(seconds=timeout + get_config().sandbox.run_timeout_margin),
            )
            and result.bash_command_id
        ):
            await backend.stop_command(result.bash_command_id)
    except BaseException:
        await backend.release_context(client, ctx)
        raise


async def _execute_run(
    run: AutomationRun,
    settings: ServiceSettings,
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
) -> None:
    """Execute a single run in a background task (fire-and-forget).

    Mode-agnostic execution flow:
    1. Build env vars and calculate timeout
    2. Get execution context (creates sandbox in Cloud, returns config in local)
    3. Prepare tarball source
    4. Start the run's conversation through the app server (cloud mode,
       stock runners), so the run gets the owner's agent profile, MCP and secrets
    5. Execute in context (upload tarball, start entrypoint)
    6. Store sandbox_id for watchdog verification (if applicable)

    The SDK inside the execution environment fires the completion callback on exit.
    The watchdog will verify status if the callback is missed.
    """
    run_id = str(run.id)
    automation = run.automation
    automation_id = str(automation.id)
    tarball_path = automation.tarball_path

    def _log_ctx(sandbox_id: str | None = None) -> dict[str, Any]:
        return log_extra(
            run_id=run_id, automation_id=automation_id, sandbox_id=sandbox_id
        )

    async def _fail(
        error: str,
        disable: bool = False,
        status_detail: dict | None = None,
    ) -> None:
        """Mark run as failed and optionally disable the automation."""
        await mark_run_terminal(
            session_factory,
            run,
            AutomationRunStatus.FAILED,
            error,
            status_detail=status_detail,
        )
        # mark_run_terminal updates a re-fetched row; sync this object so
        # telemetry reports the persisted status instead of RUNNING.
        run.status = AutomationRunStatus.FAILED
        run.error_detail = error
        automation_disabled = disable
        if disable:
            automation_disabled = await disable_automation(
                session_factory,
                automation.id,
                error,
                disabled_detail={"status_detail": status_detail}
                if status_detail is not None
                else None,
                run_id=run.id,
            )
        else:
            # Evaluate whether the automation has failed consecutively and may never
            # succeed
            automation_disabled = await maybe_disable_unhealthy_automation_after_run(
                session_factory,
                automation.id,
            )
        await capture_automation_event(
            "automation_run_failed",
            automation=automation,
            run=run,
            session_factory=session_factory,
            properties={
                "trigger_source": "dispatcher",
                "failure_kind": "dispatch_error",
                "automation_disabled": automation_disabled,
            },
        )

    # A capped run must run capped or not at all: fail before any
    # preflight or sandbox when the cap cannot be applied here.
    budget_conflict = _budget_mode_conflict(run)
    if budget_conflict:
        logger.error(
            "Capped run cannot be dispatched: %s", budget_conflict, extra=_log_ctx()
        )
        await _fail(
            budget_conflict,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.BLOCKED,
                detail=budget_conflict,
                transient=False,
                source="automation_service",
                operation="start_conversation",
                code=BUDGET_UNSUPPORTED_MODE,
            ),
        )
        return

    # 1. Calculate effective timeout (doesn't depend on ctx). This same value
    # drives both the bash command timeout and the watchdog cleanup deadline.
    stored_timeout = (run.run_metadata or {}).get(RUN_TIMEOUT_METADATA_KEY)
    effective_timeout = (
        resolve_automation_timeout_seconds(automation.timeout)
        if stored_timeout is None
        else stored_timeout
    )

    if run.brokered_launch_intent is not None:
        if _brokered_gate_open(settings, run.brokered_launch_intent):
            try:
                await _dispatch_brokered_prompt(
                    run, settings, session_factory, client, effective_timeout
                )
            except Exception as exc:
                logger.warning(
                    "Brokered automation dispatch failed (%s)", type(exc).__name__
                )
                await _fail(
                    "The brokered GitLab automation could not start.",
                    status_detail=make_run_status_detail(
                        phase=RunStatusPhase.DISPATCH,
                        kind=RunStatusDetailKind.ENVIRONMENT_UNAVAILABLE,
                        detail="The brokered GitLab automation could not start.",
                        transient=False,
                        source="automation_service",
                        operation="brokered_git_launch",
                        code="brokered_launch_failed",
                    ),
                )
            return
        detail = "This Automation version cannot launch with brokered Git credentials."
        await _fail(
            detail,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.ENVIRONMENT_UNAVAILABLE,
                detail=detail,
                transient=False,
                source="automation_service",
                operation="authorize_git_launch",
                code="brokered_launch_not_supported",
            ),
        )
        return

    backend = get_backend(run)

    # 2. Preflight plugin automations before creating a sandbox. The agent server
    # performs the real fetch after it is ready, but this catches bad sources,
    # refs, manifests, and required plugins without consuming sandbox capacity.
    work_dir = backend.get_work_dir(run_id)
    entrypoint = automation.entrypoint
    plugin_env: dict[str, str] = {}
    resolved_runtime: dict[str, Any] | None = None
    plugin_fetches: list[dict[str, Any]] = []
    tarball_source: bytes | str | None = None

    async def preflight_secrets(names: Collection[str]) -> Mapping[str, Any]:
        # Private sources resolve their ${NAME} placeholders for the identity
        # the automation runs as.
        if not names:
            return {}
        return (await backend.plugin_preflight_secrets(client, names)).preflight

    try:
        if automation.plugin_spec:
            (
                tarball_source,
                plugin_env,
                resolved_runtime,
                plugin_fetches,
            ) = await build_execution_payload(
                plugin_spec=automation.plugin_spec,
                agent_profile_id=str(automation.agent_profile_id)
                if automation.agent_profile_id
                else None,
                agent_profile_name=automation.plugin_spec.get("agent_profile_name"),
                llm_profile_name=automation.model,
                work_dir=work_dir,
                allow_local_sources=backend.is_local_mode,
                secrets=preflight_secrets,
            )
            profile_id, profile_kind = await _validate_plugin_run_agent_profile(
                client=client,
                backend=backend,
                automation=automation,
                resolved_runtime=resolved_runtime,
            )
            if profile_id:
                plugin_env["AUTOMATION_AGENT_PROFILE_ID"] = profile_id
                resolved_runtime["agent_profile_id"] = profile_id
            if profile_kind:
                plugin_env["AUTOMATION_AGENT_PROFILE_KIND"] = profile_kind
                resolved_runtime["agent_profile_kind"] = profile_kind
            entrypoint = resolved_runtime.get("entrypoint") or automation.entrypoint
    except HTTPException as exc:
        logger.warning(
            "Transient plugin preflight error: %s",
            exc.detail,
            exc_info=True,
            extra=_log_ctx(),
        )
        await _fail(
            str(exc.detail),
            status_detail=_http_exception_status_detail(
                exc,
                phase=RunStatusPhase.DISPATCH,
                source="openhands_api",
                operation="validate_agent_profile",
            ),
        )
        return
    except PluginSpecError as exc:
        status_code = getattr(exc, "status_code", None)
        if status_code is not None and _is_retryable_http_status(status_code):
            logger.warning(
                "Transient plugin preflight error: %s",
                exc,
                exc_info=True,
                extra=_log_ctx(),
            )
            await _fail(
                str(exc),
                status_detail=make_run_status_detail(
                    phase=RunStatusPhase.DISPATCH,
                    kind=_run_status_kind_for_http_status(status_code),
                    detail=str(exc),
                    transient=True,
                    source="automation_service",
                    operation="preflight_plugin",
                    code=getattr(exc, "code", None) or type(exc).__name__,
                    status_code=status_code,
                ),
            )
            return
        logger.error(
            "Permanent dispatch error, disabling automation: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(),
        )
        await _fail(
            str(exc),
            disable=True,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=False,
                source="automation_service",
                operation="preflight_plugin",
                code=getattr(exc, "code", None) or type(exc).__name__,
                status_code=status_code,
            ),
        )
        return
    except APIKeyError as exc:
        # The agent-profile check mints the owner's key (e.g. the owner left
        # the org). Fail through _fail so the unhealthy check and failure
        # telemetry run, the same as the non-plugin dispatch path.
        logger.error(
            "Plugin preflight could not get the API key: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(),
        )
        error = _api_key_error_message(exc, "run the plugin preflight")
        await _fail(
            error,
            status_detail=_api_key_error_status_detail(
                exc, operation="preflight_plugin", error=error
            ),
        )
        return

    # 3. Get execution context - if this fails, nothing to clean up
    # Note: This also initializes backend state (e.g., API key for cloud mode)
    agent_profile_id = _run_agent_profile_id(automation, resolved_runtime)
    # A run follows its Agent Profile's sandbox option when the app server
    # starts its conversation, as it does for a chat: that is what gives the
    # run a folder of its own in a sandbox it shares. A run that continues a
    # conversation stays in that conversation's sandbox.
    allow_shared_sandbox = (
        not backend.is_local_mode
        and agent_profile_id is not None
        and run.subject_key is None
        and _conversation_start(automation, run, resolved_runtime, plugin_fetches, {})
        is not None
    )
    try:
        ctx = await _acquire_execution_context(
            run,
            backend,
            client,
            session_factory,
            effective_timeout,
            _log_ctx(),
            agent_profile_id=agent_profile_id,
            allow_shared_sandbox=allow_shared_sandbox,
        )
    except ConcurrencyLimitReachedError as exc:
        logger.warning(
            "Run blocked — organization concurrency limit reached: %s",
            exc,
            extra=_log_ctx(),
        )
        await _defer_or_skip_blocked_run(
            run,
            automation,
            session_factory,
            kind=RunStatusDetailKind.CONCURRENCY_LIMIT,
            detail=str(exc),
            log_ctx=_log_ctx(),
        )
        return
    except DailySandboxLimitReachedError as exc:
        logger.warning(
            "Run blocked — daily sandbox limit reached: %s",
            exc,
            extra=_log_ctx(),
        )
        # Not deferred: the quota resets only at UTC midnight, so deferred runs
        # would all start together at the reset.
        await _skip_blocked_run(
            run,
            automation,
            session_factory,
            kind=RunStatusDetailKind.DAILY_SANDBOX_LIMIT,
            detail=str(exc),
        )
        return
    except LicenseLimitReachedError as exc:
        logger.warning(
            "Run skipped — the install's license does not allow it: %s",
            exc,
            extra=_log_ctx(),
        )
        # Not transient: nothing changes until the install has a license.
        status_detail = make_run_status_detail(
            phase=RunStatusPhase.DISPATCH,
            kind=RunStatusDetailKind.LICENSE_LIMIT,
            detail=str(exc),
            transient=False,
            source="sandbox_api",
            operation="get_execution_context",
        )
        await mark_run_terminal(
            session_factory,
            run,
            AutomationRunStatus.SKIPPED,
            status_detail=status_detail,
        )
        await capture_automation_event(
            "automation_run_skipped",
            automation=automation,
            run=run,
            session_factory=session_factory,
            properties={
                "trigger_source": "dispatcher",
                "skip_reason": "license_limit",
            },
        )
        return
    except AgentProfileSandboxError as exc:
        logger.warning(
            "Sandbox refused for the run's agent profile: %s",
            exc,
            extra=_log_ctx(),
        )
        await _fail(
            str(exc),
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=False,
                source="sandbox_api",
                operation="get_execution_context",
                code=exc.code,
                status_code=exc.status_code,
            ),
        )
        return
    except SandboxProvisioningError as exc:
        logger.warning(
            "Sandbox failed to start after %d attempt(s): %s",
            exc.attempts,
            exc,
            extra=_log_ctx(sandbox_id=exc.sandbox_id),
        )
        await _fail(
            f"{exc} (attempts: {exc.attempts})",
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.ENVIRONMENT_UNAVAILABLE,
                detail=str(exc),
                transient=True,
                source="sandbox_api",
                operation="get_execution_context",
                code=exc.code,
                extra={
                    "sandbox_status": exc.status,
                    "sandbox_status_detail": exc.reason,
                    "attempts": exc.attempts,
                },
            ),
        )
        return
    except APIKeyError as exc:
        logger.error(
            "Could not get the run-as API key: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(),
        )
        error = _api_key_error_message(exc, "create the sandbox")
        await _fail(
            error,
            status_detail=_api_key_error_status_detail(
                exc, operation="get_execution_context", error=error
            ),
        )
        return
    except Exception as exc:
        logger.exception("Failed to get execution context", extra=_log_ctx())
        source = "agent_server" if backend.is_local_mode else "sandbox_api"
        await _fail(
            "Failed to get execution context",
            status_detail=run_status_detail_from_exception(
                exc,
                phase=RunStatusPhase.DISPATCH,
                source=source,
                operation="get_execution_context",
            ),
        )
        return
    if ctx is None:
        return

    logger.info(
        "Execution context ready: %s",
        ctx.agent_url,
        extra=_log_ctx(sandbox_id=ctx.sandbox_id),
    )
    shared_sandbox = ctx.shared is True
    if shared_sandbox:
        # Other conversations use this sandbox, so the run's files go in a
        # directory of its own instead of the sandbox's project root.
        work_dir = backend.get_work_dir(run_id, shared=True)
        if automation.plugin_spec:
            plugin_env.update(runtime_metadata_env(work_dir))

    if run.max_budget_per_run is not None:
        try:
            await verify_agent_server_budget_capability(
                client, ctx.agent_url, ctx.session_key
            )
        except Exception as exc:
            logger.warning(
                "Agent server budget capability check failed: %s",
                exc,
                exc_info=True,
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
            await backend.release_context(client, ctx)
            await _fail(
                str(exc),
                status_detail=_conversation_start_status_detail(exc),
            )
            return

    # 4. Build env vars (must be after get_execution_context for cloud mode API key)
    callback_url = f"{settings.resolved_base_url.rstrip('/')}/v1/runs/{run_id}/complete"
    env_vars = backend.build_env_vars()
    env_vars.update(automation_env_metadata(automation, run))
    if backend.is_local_mode:
        # Every local installation owns its rows as the same placeholder user
        # (auth._get_local_user), so attribute conversations to the
        # installation instead; never forward the shared placeholder.
        installation_id = await get_automation_backend_distinct_id(
            session_factory=session_factory
        )
        if installation_id:
            env_vars["AUTOMATION_USER_ID"] = installation_id
        else:
            del env_vars["AUTOMATION_USER_ID"]
    inject_trace_context(env_vars)
    if lmnr_span_context := env_vars.get("LMNR_SPAN_CONTEXT"):
        env_vars["OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT"] = lmnr_span_context

    env_vars["AUTOMATION_CALLBACK_URL"] = callback_url
    env_vars["AUTOMATION_PHASE_URL"] = (
        f"{settings.resolved_base_url.rstrip('/')}/v1/runs/{run_id}/phase"
    )
    env_vars["AUTOMATION_API_URL"] = settings.resolved_base_url
    env_vars["AUTOMATION_EVENT_PAYLOAD"] = json.dumps(
        _build_event_payload(automation, run)
    )
    if automation.agent_profile_id:
        env_vars["AUTOMATION_AGENT_PROFILE_ID"] = str(automation.agent_profile_id)
    # A subject-owning run must create its conversation under the id
    # `continue_conversation` addresses later, or every follow-up 404s and
    # silently starts a fresh thread.
    if run.subject_key:
        trigger_source = (automation.trigger or {}).get("source")
        if trigger_source:
            env_vars["AUTOMATION_CONVERSATION_ID"] = conversation_id_for(
                automation.org_id,
                automation.id,
                trigger_source,
                run.subject_key,
                service_account_id_of(automation),
            )
    if automation.model:
        env_vars["AUTOMATION_MODEL"] = automation.model
    if run.max_budget_per_run is not None:
        env_vars[MAX_BUDGET_PER_RUN_ENV] = repr(run.max_budget_per_run)
    if ctx.sandbox_id:
        env_vars["SANDBOX_ID"] = ctx.sandbox_id
        env_vars["SESSION_API_KEY"] = ctx.session_key
        # Cloud mode does not inject this in build_env_vars() (unlike local
        # mode), so fill it in here from the execution context: it lets
        # fire_callback() helpers sign the completion POST. It is the same
        # per-user key already exported as OPENHANDS_API_KEY, which
        # authenticates against /v1/runs/{id}/complete.
        # AGENT_SERVER_URL is never exported here: scripts stored in existing
        # automations (catalog bundles, scripts written from the
        # openhands-automation skill, preset runners from 1.27.0 and earlier)
        # read it as "running on a local Agent Canvas" and would then take
        # their secrets, LLM and conversations from the sandbox's own
        # agent-server, which has none of the user's.
        if ctx.api_key:
            env_vars.setdefault("AUTOMATION_CALLBACK_API_KEY", ctx.api_key)

    # Inject a KV token whenever the service has a KV secret configured.
    # The KV store is always available to automations — there is no per-
    # automation toggle. If no secret is configured the feature is simply
    # disabled service-wide.
    kv_config = get_config().kv
    run_token = None
    outcome_token = None
    if kv_config.kv_secret:
        run_token = create_kv_token(
            secret=kv_config.kv_secret,
            automation_id=automation.id,
            run_id=run.id,
        )
        outcome_token = create_kv_token(
            secret=kv_config.kv_secret,
            automation_id=automation.id,
            run_id=run.id,
            scope="outcomes",
        )
        env_vars["AUTOMATION_KV_TOKEN"] = run_token
    env_vars.update(
        outcome_run_env(
            automation.factory_id,
            automation.outcome_parsers,
            settings.resolved_base_url,
            outcome_token,
        )
    )

    # A run of a factory's automation gets a token naming its factory. Local
    # mode has no OpenHands server to verify the token, and without the service
    # key there is nothing to sign it with. The run starts either way.
    if automation.factory_id and settings.service_key and not settings.is_local_mode:
        env_vars["AUTOMATION_FACTORY_TOKEN"] = create_factory_token(
            settings.service_key,
            org_id=automation.org_id,
            factory_id=automation.factory_id,
            automation_id=automation.id,
            automation_name=automation.name,
            run_id=run.id,
            expires_in=timedelta(seconds=settings.factory_token_ttl_seconds),
        )

    # 5. Prepare tarball source and fetch runtime plugins into agent-server cache.
    try:
        if automation.plugin_spec:
            assert isinstance(tarball_source, bytes)
            env_vars.update(plugin_env)
            # Fresh references: a cloud reference is short-lived, and the
            # sandbox can take minutes to start after the preflight. They are
            # bound to this sandbox (OHE-4328), not to the preflight's service.
            secret_names = plugin_secret_names(plugin_fetches)
            fetch_secrets = (
                await backend.plugin_fetch_secrets(client, secret_names, ctx)
                if secret_names
                else None
            )
            fetched_plugins = await _fetch_plugins_on_agent_server(
                client=client,
                agent_url=ctx.agent_url,
                session_key=ctx.session_key,
                plugin_fetches=plugin_fetches,
                secrets=fetch_secrets,
            )
            if fetched_plugins:
                env_vars["AUTOMATION_PLUGIN_ROOT"] = fetched_plugins[0]["path"]
            if resolved_runtime is not None:
                resolved_runtime["fetched_plugins"] = fetched_plugins
                if fetched_plugins:
                    resolved_runtime["plugin_path"] = fetched_plugins[0]["path"]
                await update_run_resolved_runtime(
                    session_factory, run.id, resolved_runtime
                )
            logger.info(
                "Plugin automation payload built (%d bytes) and %d plugin(s) fetched",
                len(tarball_source),
                len(fetched_plugins),
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
        elif is_http_url(tarball_path):
            tarball_source = tarball_path
            logger.info(
                "HTTP URL tarball, will download in environment",
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
        else:
            upload_id = parse_internal_upload_id(tarball_path)
            if upload_id is None:
                raise ValueError(f"Unsupported tarball_path: {tarball_path!r}")
            async with session_factory() as session:
                stored_tarball = await _download_internal_tarball(
                    upload_id, automation.org_id, session
                )
            # A preset keeps the runner it was created with; run today's.
            tarball_source = with_current_preset_runner(stored_tarball)
            logger.info(
                "Internal tarball downloaded (%d bytes)%s",
                len(stored_tarball),
                ""
                if tarball_source is stored_tarball
                else ", preset runner replaced with the current one",
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
    except PluginSpecError as exc:
        status_code = exc.status_code
        transient = status_code is not None and _is_retryable_http_status(status_code)
        logger.log(
            logging.WARNING if transient else logging.ERROR,
            "%s plugin fetch error%s: %s",
            "Transient" if transient else "Permanent",
            "" if transient else ", disabling automation",
            exc,
            exc_info=True,
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        await backend.release_context(client, ctx)
        await _fail(
            str(exc),
            disable=not transient,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=_run_status_kind_for_http_status(status_code)
                if transient and status_code is not None
                else RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=transient,
                source="automation_service",
                operation="fetch_plugin",
                code=exc.code or type(exc).__name__,
                status_code=status_code,
            ),
        )
        return
    except PermanentDispatchError as exc:
        logger.error(
            "Permanent dispatch error, disabling automation: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        await backend.release_context(client, ctx)
        await _fail(
            str(exc),
            disable=True,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=False,
                source="automation_service",
                operation="prepare_tarball",
                code=type(exc).__name__,
            ),
        )
        return
    except httpx.HTTPError as exc:
        logger.warning(
            "Transient plugin fetch error: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        await backend.release_context(client, ctx)
        await _fail(
            str(exc),
            status_detail=run_status_detail_from_exception(
                exc,
                phase=RunStatusPhase.DISPATCH,
                source="agent_server",
                operation="fetch_plugin",
            ),
        )
        return
    except (APIKeyError, ValueError) as exc:
        logger.error(
            "Dispatch error: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        await backend.release_context(client, ctx)
        await _fail(
            str(exc),
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=False,
                source="automation_service",
                operation="prepare_tarball",
                code=type(exc).__name__,
            ),
        )
        return

    # 6. Start the run's conversation through the profile owner. On OpenHands
    # Cloud/Enterprise the agent profile, MCP servers and secrets live on the
    # app server; a conversation the runner creates on the sandbox's own agent
    # server gets none of them. The stock runners attach to the one started here.
    runner_takes_repository_list = _runner_takes_repository_list(tarball_source)
    preset_kind = (
        preset_runner_kind(tarball_source)
        if isinstance(tarball_source, bytes)
        else None
    )
    require_matching_preset_runner = (
        run.max_budget_per_run is not None
        and (automation.preset_metadata or {}).get("preset_type") in _STOCK_PRESET_TYPES
    )
    if require_matching_preset_runner and not is_stock_preset_invocation(
        automation.entrypoint, automation.setup_script_path
    ):
        # Preset metadata can survive a tarball or entrypoint patch. In that
        # shape, pre-starting an app-server conversation would cap an orphaned
        # conversation while the custom runner creates (or skips) its own. Leave
        # preset_kind unset so custom SDK code gets AUTOMATION_MAX_BUDGET_PER_RUN.
        preset_kind = None
    git_connections = None
    if (
        runner_takes_repository_list
        and not backend.is_local_mode
        and (automation.preset_metadata or {}).get("repos")
    ):
        git_connections = await _owner_git_connections(
            backend, client, ctx, _log_ctx(sandbox_id=ctx.sandbox_id)
        )
    conversation_start = _conversation_start(
        automation,
        run,
        resolved_runtime,
        plugin_fetches,
        env_vars,
        runner_takes_repository_list=runner_takes_repository_list,
        git_connections=git_connections,
        preset_kind=preset_kind,
        require_matching_preset_runner=require_matching_preset_runner,
    )
    if conversation_start is not None:
        started: StartedConversation | None = None
        try:
            finish_dir = finish_plugin_dir(run_id)
            if not backend.is_local_mode and any(
                p.get("source") == finish_dir for p in conversation_start.plugins
            ):
                try:
                    await upload_files(
                        ctx.agent_url, ctx.session_key, finish_plugin_files(run_id)
                    )
                except Exception as exc:
                    raise ConversationStartError(
                        f"Could not write the finish-required plugin: {exc}",
                        transient=True,
                        code="finish_plugin_upload",
                    ) from exc
            try:
                started = await backend.start_conversation(
                    client, ctx, conversation_start
                )
            except ConversationStartUnavailable as exc:
                # The runner's own conversation would run uncapped.
                if conversation_start.max_budget_per_run is not None:
                    raise ConversationStartError(
                        f"{exc}. Only the OpenHands API can start a conversation "
                        "with max_budget_per_run.",
                        status_code=exc.status_code,
                        code=BUDGET_UNSUPPORTED,
                    ) from exc
                # The sandbox's own agent server has no agent profiles.
                if conversation_start.agent_profile_id is None:
                    raise
                raise ConversationStartError(
                    f"{exc}. Only the OpenHands API can launch agent profile "
                    f"{conversation_start.agent_profile_id}.",
                    status_code=exc.status_code,
                    code="agent_profile_unsupported",
                ) from exc
            if started is not None:
                _check_launched_profile(started, conversation_start.agent_profile_id)
            if shared_sandbox:
                _check_shared_sandbox_run(started, tarball_source)
            if (
                conversation_start.max_budget_per_run is not None
                and started is None
                and not backend.is_local_mode
            ):
                raise ConversationStartError(
                    "This deployment did not start the run's conversation, so "
                    "max_budget_per_run cannot be applied",
                    code=BUDGET_UNSUPPORTED,
                )
        except ConversationStartUnavailable as exc:
            # An app server without this contract, and no profile requested:
            # the runner creates the conversation as before.
            logger.warning(
                "conversation_start_fallback: %s",
                exc,
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
            started = None
        except Exception as exc:
            logger.warning(
                "Failed to start the run's conversation: %s",
                exc,
                exc_info=True,
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )
            await backend.release_context(client, ctx)
            await _fail(
                str(exc) or "Failed to start the run's conversation",
                status_detail=_conversation_start_status_detail(exc),
            )
            return
        if started is not None:
            env_vars["AUTOMATION_CONVERSATION_ID"] = started.conversation_id
            env_vars["AUTOMATION_CONVERSATION_STARTED"] = "app_server"
            if shared_sandbox and started.workspace_dir:
                # The runner clones and works in the conversation's own folder.
                env_vars["AUTOMATION_WORKSPACE_DIR"] = started.workspace_dir
                run.conversation_id = started.conversation_id
            if conversation_start.max_budget_per_run is not None:
                await record_run_metadata(
                    session_factory,
                    run.id,
                    {CAPPED_CONVERSATION_KEY: started.conversation_id},
                )
            if conversation_start.repositories:
                env_vars["AUTOMATION_RUNNER_REPOS"] = json.dumps(
                    _runner_repositories(
                        automation, conversation_start, started, git_connections
                    )
                )
            logger.info(
                "Conversation %s started by the OpenHands API from agent profile %s",
                started.conversation_id,
                started.agent_profile_id or "(owner's active profile)",
                extra=_log_ctx(sandbox_id=ctx.sandbox_id),
            )

    # 7. Execute in context
    try:
        result = await execute_in_context(
            agent_url=ctx.agent_url,
            session_key=ctx.session_key,
            entrypoint=entrypoint,
            tarball_source=tarball_source,
            work_dir=work_dir,
            env_vars=env_vars,
            timeout=effective_timeout,
            timeout_is_resolved=stored_timeout is not None,
            run_id=run_id,
            sandbox_id=ctx.sandbox_id,
            # A plugin spec stores its manifest's setup script, which lives in
            # the fetched plugin; the runtime bundle runs it via a root setup.sh.
            setup_script_path=(
                None if automation.plugin_spec else automation.setup_script_path
            ),
            **({"remove_work_dir_on_exit": True} if shared_sandbox else {}),
        )
    except PermanentDispatchError as exc:
        logger.error(
            "Permanent dispatch error, disabling automation: %s",
            exc,
            exc_info=True,
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        await backend.release_context(client, ctx)
        await _fail(
            str(exc),
            disable=True,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.EXECUTION,
                kind=RunStatusDetailKind.UNKNOWN,
                detail=str(exc),
                transient=False,
                source="automation_service",
                operation="execute_in_context",
                code=type(exc).__name__,
            ),
        )
        return
    except Exception as exc:
        logger.exception(
            "Background execution failed", extra=_log_ctx(sandbox_id=ctx.sandbox_id)
        )
        await backend.release_context(client, ctx)
        source = "agent_server" if backend.is_local_mode else "sandbox_api"
        await _fail(
            "Internal error",
            status_detail=run_status_detail_from_exception(
                exc,
                phase=RunStatusPhase.EXECUTION,
                source=source,
                operation="execute_in_context",
            ),
        )
        return

    # 8. Handle result
    if result.success:
        add_event(
            "automation.entrypoint.start",
            automation_attributes(
                automation,
                run,
                **{
                    "automation.sandbox_id": ctx.sandbox_id,
                    "automation.bash_command_id": result.bash_command_id,
                },
            ),
        )
        await update_run_current_phase(session_factory, run.id, "Starting automation")
        if ctx.sandbox_id and shared_sandbox:
            # Recorded on the row for the routes and the watchdog, and on this
            # object for the backend that may stop the command below.
            run.sandbox_id = ctx.sandbox_id
            run.sandbox_shared = True
            await update_sandbox_id(
                session_factory,
                run.id,
                ctx.sandbox_id,
                shared=True,
                conversation_id=run.conversation_id,
            )
        elif ctx.sandbox_id:
            await update_sandbox_id(session_factory, run.id, ctx.sandbox_id)
        if result.bash_command_id:
            # Persist the BashCommand id so the verifier can filter
            # BashOutput events by exactly this command (avoids
            # cross-command contamination on a shared agent server).
            await update_bash_command_id(
                session_factory, run.id, result.bash_command_id
            )
        # Phase-2 deadline: the bash command has started, so its own timeout
        # (enforced by the agent-server from bash start) now governs the run.
        # Align the watchdog deadline with it, plus margin so the bash
        # service's kill always fires first and verification finds a
        # concrete exit code instead of a still-running command.
        still_running = await update_run_timeout_at(
            session_factory,
            run.id,
            utcnow()
            + timedelta(
                seconds=effective_timeout + get_config().sandbox.run_timeout_margin
            ),
        )
        if not still_running and result.bash_command_id:
            # Cancelled while the command was starting, before cancel_run
            # could read its id. Stopping a finished command is a no-op.
            await backend.stop_command(result.bash_command_id)
        logger.info(
            "Automation dispatched successfully, waiting for callback",
            extra=_log_ctx(sandbox_id=ctx.sandbox_id),
        )
        return

    error = result.error or "Execution failed"
    logger.warning(
        "Execution failed: %s", result.error, extra=_log_ctx(sandbox_id=ctx.sandbox_id)
    )
    await backend.release_context(client, ctx)
    await _fail(
        error,
        status_detail=make_run_status_detail(
            phase=RunStatusPhase.EXECUTION,
            kind=RunStatusDetailKind.EXECUTION_ERROR,
            detail=error,
            transient=False,
            source="agent_server" if backend.is_local_mode else "sandbox_api",
            operation="execute_in_context",
        ),
    )


async def dispatch_pending_runs(
    session_factory: async_sessionmaker[AsyncSession],
    settings: ServiceSettings,
    client: httpx.AsyncClient,
    batch_size: int | None = None,
) -> list[AutomationRun]:
    """Poll for pending runs, mark RUNNING, and launch sandboxes.

    Each run is dispatched as an ``asyncio.create_task`` so the
    dispatcher loop is not blocked by long-running automations.

    When ``AUTOMATION_MAX_CONCURRENT_RUNS`` is set, at most that many runs are
    admitted per poll; the rest stay PENDING (the table is the queue) and start
    as slots free.

    Args:
        session_factory: Database session factory
        settings: Service settings for API access
        client: HTTP client for API calls (shared across runs)
        batch_size: Number of pending runs to fetch per poll (from config if None)
    """
    # Use config defaults if not provided
    config = get_config()
    if batch_size is None:
        batch_size = config.service.dispatcher_batch_size
    max_concurrent = config.service.max_concurrent_runs

    # Expire deferred runs past their max age on every poll, independent of
    # available capacity: a poll that finds every slot occupied returns before
    # claiming, so it must still reap aged deferred rows. Two poll intervals of
    # grace leave a run that just came due to the claim below first.
    if config.service.defer_max_age_seconds > 0:
        await expire_aged_deferred_runs(
            session_factory,
            max_age_seconds=config.service.defer_max_age_seconds,
            claim_grace_seconds=2 * config.service.dispatcher_interval_seconds,
            status_detail=make_run_status_detail(
                phase=RunStatusPhase.DISPATCH,
                kind=RunStatusDetailKind.DEFER_EXPIRED,
                detail="Deferred past the maximum deferral age",
                transient=False,
                source="automation_service",
                operation="expire_deferred_run",
            ),
        )

    async with session_factory() as session:
        capacity: int | None = None
        if max_concurrent > 0:
            # Serialize the count-and-claim across replicas so two simultaneous
            # polls cannot each admit the full apparent capacity.
            await _lock_dispatch_admission(session)
            running = await count_running_runs(session)
            capacity = max(0, max_concurrent - running)
            if capacity == 0:
                logger.debug(
                    "At concurrency cap (%d RUNNING); not admitting more runs",
                    running,
                )
                return []

        pending_runs = await _poll_pending_runs(session, batch_size)

        dispatched_runs = []
        for run in pending_runs:
            if capacity is not None and len(dispatched_runs) >= capacity:
                break
            run_id = str(run.id)
            automation_id = str(run.automation_id) if run.automation_id else None
            extra = log_extra(run_id=run_id, automation_id=automation_id)
            try:
                logger.info("Dispatching automation run", extra=extra)
                run_timeout_seconds = resolve_automation_timeout_seconds(
                    run.automation.timeout if run.automation else None
                )
                # Phase-1 provisioning deadline: pads the run budget with the
                # sandbox-ready budget and margin so the watchdog only reaps
                # runs that die during provisioning. Once the bash command
                # actually starts, _execute_run resets timeout_at to
                # bash-start + run budget + margin (phase 2).
                # Freeze the budget even before the first policy arrives.
                if config.service.uses_runtime_timeout_policy:
                    run.run_metadata = {
                        **(run.run_metadata or {}),
                        RUN_TIMEOUT_METADATA_KEY: run_timeout_seconds,
                    }
                elif run.run_metadata and RUN_TIMEOUT_METADATA_KEY in run.run_metadata:
                    metadata = dict(run.run_metadata)
                    metadata.pop(RUN_TIMEOUT_METADATA_KEY)
                    run.run_metadata = metadata
                provisioning_deadline = _provisioning_deadline_seconds(
                    run_timeout_seconds
                )
                await mark_run_status(
                    session,
                    run,
                    AutomationRunStatus.RUNNING,
                    max_duration=timedelta(seconds=provisioning_deadline),
                    current_phase="Preparing environment",
                )
                dispatched_runs.append(run)
            except Exception:
                logger.exception("Failed to dispatch run", extra=extra)
                await capture_automation_event(
                    "automation_run_dispatch_failed",
                    automation=run.automation,
                    run=run,
                    properties={"trigger_source": "dispatcher"},
                    session=session,
                )

        await session.commit()

        for run in dispatched_runs:
            asyncio.create_task(
                _execute_run_safe(run, settings, session_factory, client),
                name=f"execute-run-{run.id}",
            )

        return dispatched_runs


async def _execute_run_safe(
    run: AutomationRun,
    settings: ServiceSettings,
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
) -> None:
    """Wrapper around ``_execute_run`` that never lets exceptions escape.

    ``asyncio.create_task`` silently swallows exceptions from background
    tasks, so this wrapper ensures every failure is logged and the run is
    marked FAILED.
    """
    run_id = str(run.id)
    automation_id = str(run.automation_id) if run.automation_id else None
    extra = log_extra(run_id=run_id, automation_id=automation_id)
    try:
        with span(
            "automation.run.dispatch",
            automation_attributes(run.automation, run),
            parent_span_context=getattr(run, "observability_parent_span_context", None),
        ):
            await _execute_run(run, settings, session_factory, client)
    except Exception as exc:
        logger.exception("Background execution failed", extra=extra)
        await mark_run_terminal(
            session_factory,
            run,
            AutomationRunStatus.FAILED,
            "Internal error",
            status_detail=run_status_detail_from_exception(
                exc,
                phase=RunStatusPhase.DISPATCH,
                source="automation_service",
                operation="execute_run_task",
            ),
        )
        run.status = AutomationRunStatus.FAILED
        run.error_detail = "Internal error"
        await capture_automation_event(
            "automation_run_failed",
            automation=run.automation,
            run=run,
            session_factory=session_factory,
            properties={
                "trigger_source": "dispatcher",
                "failure_kind": "dispatch_error",
            },
        )


async def dispatcher_loop(
    session_factory: async_sessionmaker[AsyncSession],
    settings: ServiceSettings,
    interval_seconds: int | None = None,
    shutdown_event: asyncio.Event | None = None,
    batch_size: int | None = None,
) -> None:
    """Main dispatcher loop — polls for pending runs and dispatches them.

    The HTTP client is created once and kept open for the lifetime of the loop,
    allowing connection reuse across all dispatched runs.
    """
    # Load config once at loop start - all iterations use these values
    config = get_config()
    if interval_seconds is None:
        interval_seconds = config.service.dispatcher_interval_seconds
    if batch_size is None:
        batch_size = config.service.dispatcher_batch_size
    http_timeout = config.http.http_long_timeout

    logger.info(
        "Dispatcher started, polling every %d seconds (batch_size=%d)",
        interval_seconds,
        batch_size,
    )

    async with httpx.AsyncClient(timeout=http_timeout) as client:
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                logger.info("Dispatcher received shutdown signal, exiting")
                break

            try:
                dispatched = await dispatch_pending_runs(
                    session_factory,
                    settings=settings,
                    client=client,
                    batch_size=batch_size,
                )
                if dispatched:
                    logger.info("Dispatched %d run(s)", len(dispatched))
                else:
                    logger.debug("No pending runs to dispatch")
            except Exception:
                logger.error("Error dispatching pending runs", exc_info=True)

            if shutdown_event is not None:
                try:
                    await asyncio.wait_for(
                        shutdown_event.wait(), timeout=interval_seconds
                    )
                    logger.info("Dispatcher received shutdown signal, exiting")
                    break
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(interval_seconds)
