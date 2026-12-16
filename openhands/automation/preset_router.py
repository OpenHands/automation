"""FastAPI router for preset-based automation creation.

Presets are ready-to-use automation templates where users provide arguments
(like a prompt or plugin configuration) instead of writing SDK scripts.
The service generates the necessary boilerplate code and packages it into a tarball.

Currently supported presets:
- prompt: Create an automation from a natural language prompt
- plugin: Create an automation using one or more plugins
"""

import io
import json
import logging
import os
import tarfile
import uuid
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
    status,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import (
    AuthenticatedUser,
    get_http_client,
)
from openhands.automation.brokered_launch import valid_github_repository
from openhands.automation.config import get_config
from openhands.automation.constants import MODEL_PROFILE_PATTERN
from openhands.automation.db import get_session
from openhands.automation.factory.router import (
    authorize_factory_for_create,
    lock_factory_for_assignment,
    reject_factory_conflict,
)
from openhands.automation.git_sync import mark_git_sync_dirty
from openhands.automation.models import (
    Automation,
    AutomationRunAsKind,
    AutomationVisibility,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.observability_associations import (
    validate_observability_associations as validate_observability_association_exprs,
)
from openhands.automation.outcome_parser_registry import validate_parser_registry
from openhands.automation.outcome_parsers import (
    OutcomeParserDefinition,
    validate_outcome_parsers,
)
from openhands.automation.plugin_secrets import preflight_secret_lookup
from openhands.automation.plugin_specs import (
    PluginSecretLookup,
    PluginSpecError,
    no_plugin_secrets,
    pin_plugin_refs,
)
from openhands.automation.schemas import (
    FACTORY_ID_DESCRIPTION,
    RUN_AS_USER_ID_DESCRIPTION,
    VISIBILITY_DESCRIPTION,
    AutomationResponse,
    PublicAutomationState,
    TemplateProvenance,
    Trigger,
    continue_conversation_keep_alive,
    normalize_automation_state_enabled,
    reject_private_service_account,
    reject_public_draft_state,
)
from openhands.automation.storage import FileStore, ObjectNotFoundError, get_file_store
from openhands.automation.telemetry import (
    automation_created_event,
    automation_created_properties,
    capture_automation_event,
    get_request_telemetry_context,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.conversation_budget import (
    max_budget_per_run_conflict,
    max_budget_per_run_field,
)
from openhands.automation.utils.model_profiles import (
    ensure_agent_profile_exists,
    resolve_model_profile_for_user,
    validate_agent_profile_combination,
)
from openhands.automation.utils.run_as import (
    require_automation_creator,
    resolve_run_as,
)
from openhands.automation.utils.state import (
    automation_state_enabled,
    model_automation_state,
)
from openhands.automation.utils.tarball_validation import (
    build_internal_url,
    build_upload_storage_path,
    get_org_upload,
    parse_internal_upload_id,
)
from openhands.automation.utils.templates import (
    TEMPLATE_EXISTS_RESPONSE,
    find_existing_template_automation,
    reject_template_install_conflict,
)
from openhands.automation.utils.timeout import (
    build_automation_timeout_description,
    default_automation_timeout,
    validate_automation_timeout,
)
from openhands.automation.webhook_policy import require_compatible_trigger
from openhands.sdk.plugin import PluginSource
from openhands.workspace import RepoSource


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/preset", tags=["Presets"])

# Preset files directories
PRESETS_DIR = Path(__file__).parent / "presets"
SHARED_FINISH_TOOL_HOOK = PRESETS_DIR / "finish_tool_hook.py"
SHARED_SETUP_PY = PRESETS_DIR / "setup.py"
PROMPT_PRESET_DIR = PRESETS_DIR / "prompt"
PLUGIN_PRESET_DIR = PRESETS_DIR / "plugin"


def _get_preset_entrypoint() -> str:
    """Return the preset entrypoint for the current host platform.

    Preset automations create their virtual environment inside the run working
    directory. Cloud sandboxes use the POSIX layout (``.venv/bin/python``),
    while native Windows uses ``.venv/Scripts/python.exe``.
    """
    python_path = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    return f"{python_path} main.py"


# Preset file caches to avoid I/O on every request
_PROMPT_PRESET_CACHE: dict[str, str] | None = None
_PLUGIN_PRESET_CACHE: dict[str, str] | None = None


def _load_prompt_preset_files() -> dict[str, str]:
    """Load and cache prompt preset files from disk.

    Preset files are cached at module level to avoid I/O on every request.
    """
    global _PROMPT_PRESET_CACHE
    if _PROMPT_PRESET_CACHE is None:
        _PROMPT_PRESET_CACHE = {
            "main.py": (PROMPT_PRESET_DIR / "sdk_main.py").read_text(),
            "setup.sh": (PROMPT_PRESET_DIR / "setup.sh").read_text(),
            "setup.py": SHARED_SETUP_PY.read_text(),
            "finish_tool_hook.py": SHARED_FINISH_TOOL_HOOK.read_text(),
            "outcome_prompt.py": (PRESETS_DIR / "outcome_prompt.py").read_text(),
        }
    return _PROMPT_PRESET_CACHE


def _load_plugin_preset_files() -> dict[str, str]:
    """Load and cache plugin preset files from disk.

    Preset files are cached at module level to avoid I/O on every request.
    """
    global _PLUGIN_PRESET_CACHE
    if _PLUGIN_PRESET_CACHE is None:
        _PLUGIN_PRESET_CACHE = {
            "main.py": (PLUGIN_PRESET_DIR / "sdk_main.py").read_text(),
            "setup.sh": (PLUGIN_PRESET_DIR / "setup.sh").read_text(),
            "setup.py": SHARED_SETUP_PY.read_text(),
            "finish_tool_hook.py": SHARED_FINISH_TOOL_HOOK.read_text(),
            "outcome_prompt.py": (PRESETS_DIR / "outcome_prompt.py").read_text(),
        }
    return _PLUGIN_PRESET_CACHE


def _safe_truncate(text: str, max_bytes: int) -> str:
    """Safely truncate a string to max_bytes without breaking UTF-8 characters."""
    encoded = text.encode("utf-8")[:max_bytes]
    return encoded.decode("utf-8", errors="ignore")


async def _bytes_to_async_iter(data: bytes) -> AsyncIterator[bytes]:
    """Convert bytes to an async iterator yielding a single chunk."""
    yield data


class PromptGitLabScope(BaseModel):
    """One GitLab project to reauthorize when the stock prompt launches."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["gitlab"] = "gitlab"
    host: str = Field(min_length=1, max_length=253)
    repository: str = Field(min_length=3, max_length=1024)
    git_provider_id: int = Field(gt=0, strict=True)
    project_id: int = Field(gt=0, strict=True)
    access: Literal["read", "read_write"]


class PromptGitHubScope(BaseModel):
    """One GitHub.com repository reached through an org service account's app."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["github"]
    host: Literal["github.com"] = "github.com"
    service_account_id: uuid.UUID
    app_id: int = Field(gt=0, strict=True)
    installation_id: int = Field(gt=0, strict=True)
    repository_id: int = Field(gt=0, strict=True)
    repository: str = Field(min_length=3, max_length=140)
    access: Literal["read", "read_write"]

    @field_validator("repository")
    @classmethod
    def validate_repository(cls, repository: str) -> str:
        if not valid_github_repository(repository):
            raise ValueError("Expected a GitHub repository in owner/name format")
        return repository


class CreatePromptAutomationRequest(BaseModel):
    """Request to create an automation from a prompt."""

    model_config = ConfigDict(extra="forbid")

    brokered_git_scope: PromptGitLabScope | PromptGitHubScope | None = None

    run_as_user_id: uuid.UUID | None = Field(
        default=None, description=RUN_AS_USER_ID_DESCRIPTION
    )
    visibility: AutomationVisibility = Field(
        default=AutomationVisibility.ORGANIZATION, description=VISIBILITY_DESCRIPTION
    )
    agent_profile_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Agent profile the runs launch from. It owns the model, so it "
            "cannot be combined with 'model'."
        ),
    )

    name: str = Field(..., min_length=1, max_length=500)
    factory_id: uuid.UUID | None = Field(
        default=None, description=FACTORY_ID_DESCRIPTION
    )
    description: str | None = Field(default=None, max_length=2000)
    prompt: str = Field(
        ...,
        min_length=1,
        max_length=50000,
        description="The prompt to execute in the automation",
    )
    max_budget_per_run: float | None = max_budget_per_run_field()
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=MODEL_PROFILE_PATTERN,
        description=(
            "Model profile name to use for automation runs. Defaults to the active "
            "profile at creation time when omitted."
        ),
    )
    trigger: Trigger = Field(
        ...,
        description=(
            "Trigger configuration. Either a cron trigger (type: 'cron') "
            "or an event trigger (type: 'event') for webhook-based automation."
        ),
    )
    observability_associations: dict[str, str] | None = Field(
        default=None,
        description=(
            "High-cardinality observability metadata to attach to event run "
            "traces. Keys are metadata names and values are JMESPath expressions "
            "evaluated against the incoming event payload."
        ),
    )
    outcome_parsers: list[OutcomeParserDefinition] | None = None
    timeout: int | None = Field(
        default=None,
        description=build_automation_timeout_description(include_default=True),
    )
    keep_alive: bool | None = Field(
        default=None,
        description=(
            "If true, leave the sandbox for runtime TTL cleanup after the run "
            "finishes. If false or null, explicitly clean it up after "
            "completion (or after post-run callbacks, when configured)."
        ),
    )
    repos: list[RepoSource] | None = Field(
        default=None,
        description=(
            "Repository/repositories to clone. Skills (AGENTS.md, .agents/skills/) "
            "are automatically loaded from each cloned repository. "
            "Can be a single repo or a list of repos."
        ),
    )
    template: TemplateProvenance | None = Field(
        default=None,
        description=(
            "Opaque provenance of the extension template this automation is "
            "created from. Enables idempotent creation: when a live automation "
            "for the same user and template id already exists, it is returned "
            "unchanged with HTTP 200 instead of creating a duplicate."
        ),
    )
    enabled: bool = Field(
        default=True,
        description="Whether the automation starts enabled.",
    )
    state: PublicAutomationState | None = Field(
        default=None,
        description=(
            "Public automation lifecycle state. Use ACTIVE or INACTIVE; "
            "drafts are managed through /v1/drafts."
        ),
    )

    @field_validator("observability_associations")
    @classmethod
    def validate_observability_associations(
        cls, v: dict[str, str] | None
    ) -> dict[str, str] | None:
        return validate_observability_association_exprs(v)

    @field_validator("outcome_parsers")
    @classmethod
    def validate_parser_definitions(
        cls, value: list[OutcomeParserDefinition] | None
    ) -> list[OutcomeParserDefinition] | None:
        return validate_outcome_parsers(value)

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, v: int | None) -> int | None:
        return validate_automation_timeout(v)

    @field_validator("state", mode="before")
    @classmethod
    def validate_public_state(cls, v: Any) -> Any:
        return reject_public_draft_state(v)

    @field_validator("visibility")
    @classmethod
    def validate_visibility(
        cls, v: AutomationVisibility, info: ValidationInfo
    ) -> AutomationVisibility:
        return reject_private_service_account(v, info)

    @model_validator(mode="before")
    @classmethod
    def normalize_repos(cls, data: Any) -> Any:
        """Normalize repos to always be a list if provided."""
        data = normalize_automation_state_enabled(data)
        if isinstance(data, dict) and "repos" in data and data["repos"] is not None:
            repos = data["repos"]
            if isinstance(repos, (str, dict)):
                data["repos"] = [repos]
        return data

    @model_validator(mode="after")
    def keep_alive_for_continued_conversations(
        self,
    ) -> "CreatePromptAutomationRequest":
        self.keep_alive = continue_conversation_keep_alive(
            self.trigger, self.keep_alive
        )
        if conflict := max_budget_per_run_conflict(
            self.max_budget_per_run, trigger=self.trigger
        ):
            raise ValueError(conflict)
        return self


def _add_file_to_tar(
    tar: tarfile.TarFile, name: str, content: str, mode: int = 0o644
) -> None:
    """Add a file with the given content to the tarball."""
    content_bytes = content.encode("utf-8")
    info = tarfile.TarInfo(name=name)
    info.size = len(content_bytes)
    info.mode = mode
    tar.addfile(info, io.BytesIO(content_bytes))


def _add_setup_scripts(tar: tarfile.TarFile, preset_files: dict[str, str]) -> None:
    """Add the preset setup scripts to *tar*.

    A Windows agent server runs commands with cmd.exe and has no POSIX shell
    for ``setup.sh``, so tarballs created on Windows also carry ``setup.py``,
    which the Windows runner prefers.
    """
    _add_file_to_tar(tar, "setup.sh", preset_files["setup.sh"], mode=0o755)
    if os.name == "nt":
        _add_file_to_tar(tar, "setup.py", preset_files["setup.py"])


def _generate_tarball(prompt: str, repos: list[RepoSource] | None = None) -> bytes:
    """Generate a tarball containing SDK code and the user's prompt.

    The tarball contains:
    - main.py: SDK boilerplate that loads and executes the prompt
    - prompt.txt: The user's prompt text
    - setup.sh: Script to install the SDK
    - repos_config.json: (optional) Repository configuration for cloning

    Note: Clone and skill loading functionality is now provided by the SDK's
    OpenHandsCloudWorkspace.clone_repos() and load_skills_from_agent_server()
    methods, so separate scripts are no longer needed.

    Args:
        prompt: The user's prompt text
        repos: Optional list of repositories to clone

    Returns:
        bytes: The tarball content as bytes
    """
    preset_files = _load_prompt_preset_files()
    tarball_buffer = io.BytesIO()

    with tarfile.open(fileobj=tarball_buffer, mode="w:gz") as tar:
        _add_file_to_tar(tar, "main.py", preset_files["main.py"])
        _add_file_to_tar(tar, "outcome_prompt.py", preset_files["outcome_prompt.py"])
        _add_file_to_tar(
            tar, "finish_tool_hook.py", preset_files["finish_tool_hook.py"]
        )
        _add_file_to_tar(tar, "prompt.txt", prompt)
        _add_setup_scripts(tar, preset_files)

        # Add repos config if repos specified (SDK workspace handles cloning)
        if repos:
            _add_file_to_tar(
                tar, "repos_config.json", repos_config_json(dump_repos(repos))
            )

    tarball_buffer.seek(0)
    return tarball_buffer.read()


def dump_repos(repos: list[RepoSource] | None) -> list[dict[str, Any]]:
    """Repositories as presets record them in ``preset_metadata.repos``."""
    return [r.model_dump(exclude_none=True) for r in repos or []]


def repos_config_json(repos: list[dict[str, Any]]) -> str:
    """The ``repos_config.json`` a preset tarball carries, from ``dump_repos``."""
    return json.dumps(repos, indent=2)


# Alias kept for existing call sites; canonical impl now in tarball_validation.
_build_storage_path = build_upload_storage_path


def _replace_files_in_tarball(
    tarball_bytes: bytes, files: Mapping[str, str | None]
) -> bytes | None:
    """Return a copy of a preset tarball with the named files replaced.

    A ``None`` value removes that file, and a name the archive lacks is added.
    Every other member (``main.py``, ``setup.sh``, ``plugins_config.json``, ...)
    is copied through unchanged, so the working template is untouched.

    Returns ``None`` if the archive has no ``prompt.txt`` member — i.e. it is not a
    regenerable preset tarball — so the caller can leave the tarball as-is.
    """
    out_buffer = io.BytesIO()
    found = False
    replaced: set[str] = set()
    with (
        tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:gz") as src,
        tarfile.open(fileobj=out_buffer, mode="w:gz") as dst,
    ):
        for member in src.getmembers():
            if member.name == "prompt.txt":
                found = True
            if member.name in files:
                replaced.add(member.name)
                content = files[member.name]
                if content is not None:
                    _add_file_to_tar(
                        dst, member.name, content, mode=member.mode or 0o644
                    )
                continue
            if member.isfile():
                extracted = src.extractfile(member)
                data = extracted.read() if extracted is not None else b""
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                info.mode = member.mode
                info.mtime = member.mtime
                dst.addfile(info, io.BytesIO(data))
            else:
                dst.addfile(member)
        for name, content in files.items():
            if name not in replaced and content is not None:
                _add_file_to_tar(dst, name, content)

    if not found:
        return None

    out_buffer.seek(0)
    return out_buffer.read()


# Every preset runner, back to the first release, opens with one of these lines.
_PRESET_RUNNER_KINDS = (
    (b'"""Prompt-based automation script', "prompt"),
    (b'"""Plugin-based automation script', "plugin"),
)


def is_stock_preset_invocation(
    entrypoint: str | None, setup_script_path: str | None
) -> bool:
    return entrypoint == _get_preset_entrypoint() and setup_script_path == "setup.sh"


def preset_runner_kind(tarball_bytes: bytes) -> str | None:
    """Return the preset runner kind in a tarball, if it has one."""
    try:
        with tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:gz") as tar:
            names = set(tar.getnames())
            if "prompt.txt" not in names or "main.py" not in names:
                return None
            member = tar.extractfile("main.py")
            head = member.read(64) if member is not None else b""
    except (tarfile.TarError, OSError, EOFError):
        return None
    return next(
        (kind for prefix, kind in _PRESET_RUNNER_KINDS if head.startswith(prefix)),
        None,
    )


def with_current_preset_runner(tarball_bytes: bytes) -> bytes:
    """Return a preset tarball with the current runner, else the tarball unchanged.

    A preset tarball bakes the service's runner (``main.py``, ``setup.sh`` and
    ``finish_tool_hook.py``) next to the user's content (``prompt.txt`` and the
    repository or plugin configuration) when the automation is created. The
    runner has to match the service that dispatches it, so every run gets the
    current one; the stored tarball is not rewritten. A tarball that is not a
    preset (no ``prompt.txt``, or a ``main.py`` that is not a preset runner) is
    returned as is.

    On Windows the run also gets ``setup.py`` (see ``_add_setup_scripts``), so
    a preset created before the service shipped it still runs there.
    """
    kind = preset_runner_kind(tarball_bytes)
    if kind is None:
        return tarball_bytes
    files = dict(
        _load_prompt_preset_files() if kind == "prompt" else _load_plugin_preset_files()
    )
    if os.name != "nt":
        # A missing file is added, and only a Windows agent server uses setup.py.
        del files["setup.py"]
    return _replace_files_in_tarball(tarball_bytes, files) or tarball_bytes


def _delete_storage_object_best_effort(
    file_store: FileStore, storage_path: str
) -> None:
    """Best-effort post-commit removal of a superseded tarball object."""
    try:
        file_store.delete(storage_path)
    except ObjectNotFoundError:
        pass  # already gone -- nothing to clean up
    except Exception:
        logger.exception("Failed to delete superseded tarball at %s", storage_path)


_PRESET_FILE_LABELS = {"prompt.txt": "Prompt", "repos_config.json": "Repositories"}


async def regenerate_preset_tarball(
    automation: Automation,
    files: Mapping[str, str | None],
    session: AsyncSession,
    background_tasks: BackgroundTasks,
) -> str | None:
    """Rebuild a preset automation's tarball with updated files.

    Preset automations bake the prompt into ``prompt.txt`` and their repositories
    into ``repos_config.json`` inside the tarball the dispatcher executes; the
    stored ``prompt`` column and ``preset_metadata`` are a record only. When either
    is edited the tarball must be rewritten too, otherwise dispatching keeps running
    the original files.

    Reads the automation's current internal-upload tarball, replaces ``files``
    (``None`` removes a file; all other files are untouched), uploads the result as
    a new internal upload, and returns its ``oh-internal://`` URL for the caller to
    store on ``tarball_path``.
    The superseded upload is soft-deleted in the current transaction; its storage
    object is removed via ``background_tasks`` only after the transaction commits.

    Returns ``None`` — leaving the tarball unchanged — when the automation is not a
    regenerable preset: its ``tarball_path`` is an external URL, the referenced upload
    is missing or outside the automation's org, or the archive contains no
    ``prompt.txt``. The file store is resolved lazily so that updates to non-preset
    automations never construct one.
    """
    upload_id = parse_internal_upload_id(automation.tarball_path)
    if upload_id is None:
        return None

    file_store = get_file_store()
    source_upload = await get_org_upload(session, upload_id, automation.org_id)
    if source_upload is None:
        return None

    try:
        current_tarball = file_store.read(source_upload.storage_path)
    except ObjectNotFoundError:
        # Only confirmed absence means "not regenerable"; a transient storage
        # error must propagate (rolling back the edit) rather than silently
        # leaving the old files baked into the tarball.
        return None

    new_tarball = _replace_files_in_tarball(current_tarball, files)
    if new_tarball is None:
        return None

    new_upload_id = uuid.uuid4()
    storage_path = _build_storage_path(
        automation.org_id, automation.user_id, new_upload_id
    )
    changed = " and ".join(
        _PRESET_FILE_LABELS.get(name, name) for name in sorted(files)
    )
    upload = TarballUpload(
        id=new_upload_id,
        user_id=automation.user_id,
        org_id=automation.org_id,
        name=f"prompt-automation-{_safe_truncate(automation.name, 50)}-edit",
        description=f"{changed} updated for: {_safe_truncate(automation.name, 100)}",
        status=UploadStatus.UPLOADING,
        storage_path=storage_path,
    )
    session.add(upload)
    await session.flush()

    try:
        size_bytes = await file_store.write_stream(
            path=storage_path,
            stream=_bytes_to_async_iter(new_tarball),
            content_type="application/x-tar",
        )
        upload.status = UploadStatus.COMPLETED
        upload.size_bytes = size_bytes
    except Exception as e:
        # The session is rolled back when the HTTPException propagates (see
        # get_session), so don't flush here — the in-memory status/error_message
        # are only for log/debug context and won't be persisted.
        logger.exception("Failed to upload regenerated tarball: %s", e)
        upload.status = UploadStatus.FAILED
        upload.error_message = f"Upload failed: {e!s}"
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload regenerated tarball: {e!s}",
        )

    # The old tarball is now superseded. Soft-delete its record inside this
    # transaction, but remove its storage object only after the commit, via a
    # background task (which runs only for a successful response, after the
    # function-scoped session has committed -- see update_automation). Deleting
    # before the commit destroyed the object irreversibly while a rollback
    # reverted this soft-delete and the tarball_path update, stranding a live
    # record pointing at a missing object. Worst case now -- a crash between
    # commit and task -- leaks an orphaned object whose record is already
    # soft-deleted, which is the recoverable direction.
    source_upload.deleted_at = utcnow()
    background_tasks.add_task(
        _delete_storage_object_best_effort, file_store, source_upload.storage_path
    )

    logger.info(
        "Regenerated preset tarball: automation_id=%s, old_upload_id=%s, "
        "new_upload_id=%s",
        automation.id,
        source_upload.id,
        new_upload_id,
        extra={
            "automation_id": str(automation.id),
            "old_upload_id": str(source_upload.id),
            "old_storage_path": source_upload.storage_path,
            "new_upload_id": str(new_upload_id),
            "new_storage_path": storage_path,
            "files": sorted(files),
        },
    )

    await session.flush()
    return build_internal_url(new_upload_id)


@router.post(
    "/prompt", status_code=status.HTTP_201_CREATED, responses=TEMPLATE_EXISTS_RESPONSE
)
async def create_automation_from_prompt(
    body: CreatePromptAutomationRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
    file_store: FileStore = Depends(get_file_store),
) -> AutomationResponse:
    """Create an automation from a prompt.

    This endpoint simplifies automation creation by accepting just a prompt.
    The service generates SDK boilerplate code, packages it with the prompt
    into a tarball, uploads it to storage, and creates the automation.

    The generated automation will:
    1. Set up the OpenHands SDK environment
    2. Clone any specified repositories (optional)
    3. Load skills from cloned repositories (AGENTS.md, .agents/skills/)
    4. Create a conversation with the user's LLM settings
    5. Execute the provided prompt
    6. Report completion status back to the automation service
    """
    if body.brokered_git_scope is not None:
        settings = get_config().service
        github_scope = isinstance(body.brokered_git_scope, PromptGitHubScope)
        enabled = (
            settings.brokered_github_launch_enabled
            if github_scope
            else settings.brokered_git_launch_enabled
        )
        if not enabled or settings.is_local_mode:
            provider = "GitHub" if github_scope else "GitLab"
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"Brokered {provider} automation is unavailable",
            )
        if isinstance(body.brokered_git_scope, PromptGitHubScope):
            if (
                body.repos
                or body.factory_id
                or body.template
                or body.run_as_user_id != body.brokered_git_scope.service_account_id
            ):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "Brokered GitHub requires one repository and its service account",
                )
        elif body.repos or body.run_as_user_id or body.factory_id or body.template:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Brokered GitLab needs one project on an owner-run prompt preset",
            )
    validate_agent_profile_combination(body.agent_profile_id, body.model)
    await authorize_factory_for_create(session, user, body.factory_id)
    await validate_parser_registry(
        session, user.org_id, body.factory_id, body.outcome_parsers
    )

    # Idempotent creation: enabling the same extension template twice returns
    # the existing automation unchanged instead of creating a duplicate.
    if body.template is not None:
        existing = await find_existing_template_automation(
            session, user, body.template.id
        )
        if existing is not None:
            reject_factory_conflict(existing, body.factory_id)
            reject_template_install_conflict(existing, user, body)
            response.status_code = status.HTTP_200_OK
            return AutomationResponse.model_validate(existing)

    await require_compatible_trigger(user.org_id, body.trigger.model_dump(), session)

    await ensure_agent_profile_exists(
        body.agent_profile_id, request, user, runs_as_user_id=body.run_as_user_id
    )
    run_as = await resolve_run_as(body.run_as_user_id, user, get_http_client(request))
    if isinstance(body.brokered_git_scope, PromptGitHubScope) and (
        run_as.kind != AutomationRunAsKind.SERVICE
        or run_as.user_id != body.brokered_git_scope.service_account_id
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Brokered GitHub must run as the connected service account",
        )
    model = (
        None
        if body.agent_profile_id
        else resolve_model_profile_for_user(body.model, user)
    )
    state = model_automation_state(body.state, body.enabled)

    # 1. Generate tarball with SDK code, prompt, and optional repos config
    tarball_content = _generate_tarball(body.prompt, repos=body.repos)

    # 2. Upload tarball to storage
    upload_id = uuid.uuid4()
    storage_path = _build_storage_path(user.org_id, run_as.user_id, upload_id)

    # Create upload record with safe UTF-8 truncation
    truncated_prompt = _safe_truncate(body.prompt, 100)
    upload = TarballUpload(
        id=upload_id,
        user_id=run_as.user_id,
        org_id=user.org_id,
        name=f"prompt-automation-{_safe_truncate(body.name, 50)}",
        description=f"Auto-generated from prompt: {truncated_prompt}...",
        status=UploadStatus.UPLOADING,
        storage_path=storage_path,
    )
    session.add(upload)
    await session.flush()

    # Upload to storage using async write_stream
    try:
        size_bytes = await file_store.write_stream(
            path=storage_path,
            stream=_bytes_to_async_iter(tarball_content),
            content_type="application/x-tar",
        )
        upload.status = UploadStatus.COMPLETED
        upload.size_bytes = size_bytes
    except Exception as e:
        logger.exception("Failed to upload generated tarball: %s", e)
        upload.status = UploadStatus.FAILED
        upload.error_message = f"Upload failed: {e!s}"
        await session.flush()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload tarball: {e!s}",
        )

    await session.flush()

    # 3. Create the automation referencing the internal upload
    tarball_path = build_internal_url(upload_id)

    preset_metadata: dict[str, Any] = {
        "preset_type": "prompt",
        "prompt": body.prompt,
    }
    if body.repos:
        preset_metadata["repos"] = dump_repos(body.repos)
    if body.template is not None:
        preset_metadata["template"] = body.template.model_dump(exclude_none=True)

    try:
        await lock_factory_for_assignment(session, user.org_id, body.factory_id)
        automation = Automation(
            user_id=run_as.user_id,
            run_as_kind=run_as.kind,
            created_by_user_id=user.user_id,
            visibility=body.visibility,
            org_id=user.org_id,
            name=body.name,
            description=body.description,
            prompt=body.prompt,
            factory_id=body.factory_id,
            preset_metadata=preset_metadata,
            brokered_git_scope=(
                body.brokered_git_scope.model_dump(mode="json")
                if body.brokered_git_scope
                else None
            ),
            model=model,
            agent_profile_id=body.agent_profile_id,
            max_budget_per_run=body.max_budget_per_run,
            trigger=body.trigger.model_dump(),
            observability_associations=body.observability_associations,
            outcome_parsers=[parser.model_dump() for parser in body.outcome_parsers]
            if body.outcome_parsers is not None
            else None,
            tarball_path=tarball_path,
            setup_script_path="setup.sh",
            entrypoint=_get_preset_entrypoint(),
            timeout=default_automation_timeout(body.timeout),
            keep_alive=body.keep_alive,
            enabled=automation_state_enabled(state),
            state=state,
            telemetry_distinct_id=get_request_telemetry_context(
                request
            ).frontend_distinct_id,
        )
        session.add(automation)
        await session.flush()
        await session.refresh(automation)
        await mark_git_sync_dirty(session, automation)
    except HTTPException:
        _delete_storage_object_best_effort(file_store, storage_path)
        raise
    except Exception as e:
        _delete_storage_object_best_effort(file_store, storage_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create automation: {e!s}",
        )

    logger.info(
        "Created automation from prompt",
        extra={
            "automation_id": str(automation.id),
            "upload_id": str(upload_id),
            "prompt_length": len(body.prompt),
        },
    )
    creation_properties: dict[str, Any] = {"creation_path": "prompt_preset"}
    if body.template is not None:
        creation_properties["template_id"] = body.template.id
        creation_properties["template_version"] = body.template.version
    creation_properties.update(await automation_created_properties(session, automation))
    await capture_automation_event(
        automation_created_event(),
        request=request,
        user=user,
        automation=automation,
        properties=creation_properties,
    )

    return AutomationResponse.model_validate(automation)


# --- Plugin Preset ---

MAX_VARIANTS = 10


class ExperimentVariant(BaseModel):
    """A single variant in an A/B test experiment."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=100)
    weight: int = Field(..., gt=0, description="Relative selection weight (> 0)")
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=MODEL_PROFILE_PATTERN,
        description=(
            "Model profile name to use when this variant is selected. Defaults "
            "to the active profile at creation time when omitted."
        ),
    )
    plugins: list[PluginSource] = Field(
        ...,
        min_length=1,
        description="Plugin(s) for this variant.",
    )


class CreatePluginAutomationRequest(BaseModel):
    """Request to create an automation using plugins."""

    model_config = ConfigDict(extra="forbid")

    run_as_user_id: uuid.UUID | None = Field(
        default=None, description=RUN_AS_USER_ID_DESCRIPTION
    )
    visibility: AutomationVisibility = Field(
        default=AutomationVisibility.ORGANIZATION, description=VISIBILITY_DESCRIPTION
    )
    agent_profile_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Agent profile the runs launch from. It owns the model, so it "
            "cannot be combined with 'model'."
        ),
    )

    name: str = Field(..., min_length=1, max_length=500)
    factory_id: uuid.UUID | None = Field(
        default=None, description=FACTORY_ID_DESCRIPTION
    )
    description: str | None = Field(default=None, max_length=2000)
    plugins: list[PluginSource] | None = Field(
        default=None,
        description="Plugin(s) to load. Mutually exclusive with 'variants'.",
    )
    variants: list[ExperimentVariant] | None = Field(
        default=None,
        description=(
            "A/B test variants. Each variant specifies its own plugin set and a "
            "relative weight. Mutually exclusive with 'plugins'."
        ),
    )
    experiment_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Required when using variants. A human-readable experiment name.",
    )
    prompt: str = Field(
        ...,
        min_length=1,
        max_length=50000,
        description=(
            "The prompt to execute. Can include plugin command invocations "
            "like /plugin-name:command or be a custom prompt."
        ),
    )
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=MODEL_PROFILE_PATTERN,
        description=(
            "Model profile name to use for automation runs. Defaults to the active "
            "profile at creation time when omitted."
        ),
    )

    trigger: Trigger = Field(
        ...,
        description=(
            "Trigger configuration. Either a cron trigger (type: 'cron') "
            "or an event trigger (type: 'event') for webhook-based automation."
        ),
    )
    observability_associations: dict[str, str] | None = Field(
        default=None,
        description=(
            "High-cardinality observability metadata to attach to event run "
            "traces. Keys are metadata names and values are JMESPath expressions "
            "evaluated against the incoming event payload."
        ),
    )
    outcome_parsers: list[OutcomeParserDefinition] | None = None
    timeout: int | None = Field(
        default=None,
        description=build_automation_timeout_description(include_default=True),
    )
    keep_alive: bool | None = Field(
        default=None,
        description=(
            "If true, leave the sandbox for runtime TTL cleanup after the run "
            "finishes. If false or null, explicitly clean it up after "
            "completion (or after post-run callbacks, when configured)."
        ),
    )
    repos: list[RepoSource] | None = Field(
        default=None,
        description=(
            "Repository/repositories to clone. Skills (AGENTS.md, .agents/skills/) "
            "are automatically loaded from each cloned repository. "
            "Can be a single repo or a list of repos."
        ),
    )
    template: TemplateProvenance | None = Field(
        default=None,
        description=(
            "Opaque provenance of the extension template this automation is "
            "created from. Enables idempotent creation: when a live automation "
            "for the same user and template id already exists, it is returned "
            "unchanged with HTTP 200 instead of creating a duplicate."
        ),
    )
    enabled: bool = Field(
        default=True,
        description="Whether the automation starts enabled.",
    )
    state: PublicAutomationState | None = Field(
        default=None,
        description=(
            "Public automation lifecycle state. Use ACTIVE or INACTIVE; "
            "drafts are managed through /v1/drafts."
        ),
    )

    @field_validator("observability_associations")
    @classmethod
    def validate_observability_associations(
        cls, v: dict[str, str] | None
    ) -> dict[str, str] | None:
        return validate_observability_association_exprs(v)

    @field_validator("outcome_parsers")
    @classmethod
    def validate_parser_definitions(
        cls, value: list[OutcomeParserDefinition] | None
    ) -> list[OutcomeParserDefinition] | None:
        return validate_outcome_parsers(value)

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, v: int | None) -> int | None:
        return validate_automation_timeout(v)

    @field_validator("state", mode="before")
    @classmethod
    def validate_public_state(cls, v: Any) -> Any:
        return reject_public_draft_state(v)

    @field_validator("visibility")
    @classmethod
    def validate_visibility(
        cls, v: AutomationVisibility, info: ValidationInfo
    ) -> AutomationVisibility:
        return reject_private_service_account(v, info)

    @model_validator(mode="before")
    @classmethod
    def normalize_plugins_and_repos(cls, data: dict) -> dict:  # type: ignore[type-arg]
        """Normalize plugins and repos to always be lists."""
        data = normalize_automation_state_enabled(data)
        if isinstance(data, dict):
            # Normalize plugins
            if "plugins" in data and data["plugins"] is not None:
                plugins = data["plugins"]
                if isinstance(plugins, dict):
                    data["plugins"] = [plugins]
                elif isinstance(plugins, list) and len(plugins) == 0:
                    raise ValueError("At least one plugin is required")
            # Normalize repos
            if "repos" in data and data["repos"] is not None:
                repos = data["repos"]
                if isinstance(repos, (str, dict)):
                    data["repos"] = [repos]
        return data

    @model_validator(mode="after")
    def validate_plugins_or_variants(self) -> "CreatePluginAutomationRequest":
        """Enforce mutual exclusivity between plugins and variants."""
        if (self.plugins is None) == (self.variants is None):
            raise ValueError("Exactly one of 'plugins' or 'variants' must be provided.")
        if self.variants is not None and self.agent_profile_id is not None:
            raise ValueError("'agent_profile_id' cannot be used with 'variants'.")

        if self.variants is not None:
            if self.experiment_id is None:
                raise ValueError("'experiment_id' is required when using 'variants'.")
            if len(self.variants) < 2:
                raise ValueError("At least two variants are required for an A/B test.")
            if len(self.variants) > MAX_VARIANTS:
                raise ValueError(f"At most {MAX_VARIANTS} variants are allowed.")
            names = [v.name for v in self.variants]
            if len(names) != len(set(names)):
                raise ValueError("Variant names must be unique.")
        else:
            if self.experiment_id is not None:
                raise ValueError(
                    "'experiment_id' can only be used with 'variants', not 'plugins'."
                )

        return self

    @model_validator(mode="after")
    def keep_alive_for_continued_conversations(
        self,
    ) -> "CreatePluginAutomationRequest":
        self.keep_alive = continue_conversation_keep_alive(
            self.trigger, self.keep_alive
        )
        return self


def _resolve_experiment_variant_models(
    variants: list[ExperimentVariant] | None,
    user: AuthenticatedUser,
    default_model: str | None = None,
) -> list[ExperimentVariant] | None:
    """Return variants with model profile names resolved for persistence.

    Variant-level model profiles are stored in the generated experiment config so
    each run can load the profile selected by weighted variant assignment. Missing
    variant models use the automation-level model, which itself defaults to the
    user's active profile at creation time.
    """
    if variants is None:
        return None

    return [
        variant.model_copy(
            update={
                "model": resolve_model_profile_for_user(
                    variant.model if variant.model is not None else default_model,
                    user,
                )
            }
        )
        for variant in variants
    ]


async def _pin_preset_plugin_refs(
    body: CreatePluginAutomationRequest,
    secrets: PluginSecretLookup = no_plugin_secrets,
) -> CreatePluginAutomationRequest:
    """Return ``body`` with every plugin ref (variants too) pinned to its commit.

    The generated tarball stores the refs as given, so an automation that runs
    as a service account stores SHAs (see ``pin_plugin_refs``). A private
    source is read with ``secrets``, those of the service account.

    Raises:
        HTTPException: 422 when a ref cannot be resolved to a commit SHA.
    """
    allow_local_sources = get_config().service.is_local_mode

    async def pin(plugins: list[PluginSource]) -> list[PluginSource]:
        pinned = await pin_plugin_refs(
            [p.model_dump(exclude_none=True) for p in plugins],
            allow_local_sources=allow_local_sources,
            secrets=secrets,
        )
        return [PluginSource.model_validate(item) for item in pinned]

    try:
        return body.model_copy(
            update={
                "plugins": await pin(body.plugins)
                if body.plugins is not None
                else None,
                "variants": [
                    v.model_copy(update={"plugins": await pin(v.plugins)})
                    for v in body.variants
                ]
                if body.variants is not None
                else None,
            }
        )
    except PluginSpecError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _generate_plugin_tarball(
    plugins: list[PluginSource] | None,
    prompt: str,
    repos: list[RepoSource] | None = None,
    *,
    experiment_id: str | None = None,
    variants: list[ExperimentVariant] | None = None,
) -> bytes:
    """Generate a tarball containing SDK code, plugin config, and prompt.

    When *variants* is provided the tarball contains ``experiment_config.json``
    instead of ``plugins_config.json``.  The two are mutually exclusive.
    """
    preset_files = _load_plugin_preset_files()

    tarball_buffer = io.BytesIO()

    with tarfile.open(fileobj=tarball_buffer, mode="w:gz") as tar:
        _add_file_to_tar(tar, "main.py", preset_files["main.py"])
        _add_file_to_tar(tar, "outcome_prompt.py", preset_files["outcome_prompt.py"])
        _add_file_to_tar(
            tar, "finish_tool_hook.py", preset_files["finish_tool_hook.py"]
        )
        _add_file_to_tar(tar, "prompt.txt", prompt)
        _add_setup_scripts(tar, preset_files)

        if variants is not None:
            experiment_config = {
                "experiment_id": experiment_id,
                "variants": [
                    {
                        "model": v.model,
                        "name": v.name,
                        "weight": v.weight,
                        "plugins": [p.model_dump(exclude_none=True) for p in v.plugins],
                    }
                    for v in variants
                ],
            }
            _add_file_to_tar(
                tar,
                "experiment_config.json",
                json.dumps(experiment_config, indent=2),
            )
        else:
            assert plugins is not None  # guaranteed by caller
            plugins_config = [p.model_dump(exclude_none=True) for p in plugins]
            _add_file_to_tar(
                tar, "plugins_config.json", json.dumps(plugins_config, indent=2)
            )

        if repos:
            _add_file_to_tar(
                tar, "repos_config.json", repos_config_json(dump_repos(repos))
            )

    tarball_buffer.seek(0)
    return tarball_buffer.read()


def _format_plugin_sources_for_description(plugins: list[PluginSource]) -> str:
    """Format plugin sources for use in upload description."""
    return ", ".join(f"{p.source}@{p.ref}" if p.ref else p.source for p in plugins)


@router.post(
    "/plugin", status_code=status.HTTP_201_CREATED, responses=TEMPLATE_EXISTS_RESPONSE
)
async def create_automation_from_plugin(
    body: CreatePluginAutomationRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
    file_store: FileStore = Depends(get_file_store),
) -> AutomationResponse:
    """Create an automation using plugins.

    This endpoint creates an automation that loads one or more plugins and
    executes a prompt. Plugins provide skills, MCP configurations, hooks,
    and commands that extend the agent's capabilities.

    The generated automation will:
    1. Set up the OpenHands SDK environment
    2. Clone any specified repositories (optional)
    3. Load skills from cloned repositories (AGENTS.md, .agents/skills/)
    4. Create a conversation with the user's LLM settings
    5. Load all specified plugins (fetched at runtime from their sources)
    6. Execute the provided prompt (which can invoke plugin commands)
    7. Report completion status back to the automation service

    Plugin sources can be:
    - GitHub shorthand: github:owner/repo
    - Git URL: https://github.com/owner/repo.git
    - With ref: branch, tag, or commit SHA
    - With repo_path: subdirectory for monorepos
    """
    validate_agent_profile_combination(body.agent_profile_id, body.model)
    await authorize_factory_for_create(session, user, body.factory_id)
    await validate_parser_registry(
        session, user.org_id, body.factory_id, body.outcome_parsers
    )

    # Idempotent creation: enabling the same extension template twice returns
    # the existing automation unchanged instead of creating a duplicate.
    if body.template is not None:
        existing = await find_existing_template_automation(
            session, user, body.template.id
        )
        if existing is not None:
            reject_factory_conflict(existing, body.factory_id)
            reject_template_install_conflict(existing, user, body)
            response.status_code = status.HTTP_200_OK
            return AutomationResponse.model_validate(existing)

    await require_compatible_trigger(user.org_id, body.trigger.model_dump(), session)

    await ensure_agent_profile_exists(
        body.agent_profile_id, request, user, runs_as_user_id=body.run_as_user_id
    )
    run_as = await resolve_run_as(body.run_as_user_id, user, get_http_client(request))
    if run_as.kind == AutomationRunAsKind.SERVICE:
        body = await _pin_preset_plugin_refs(
            body,
            preflight_secret_lookup(
                get_http_client(request), user_id=run_as.user_id, org_id=user.org_id
            ),
        )
    model = (
        None
        if body.agent_profile_id
        else resolve_model_profile_for_user(body.model, user)
    )
    state = model_automation_state(body.state, body.enabled)
    variants = _resolve_experiment_variant_models(
        body.variants, user, default_model=model
    )

    # 1. Generate tarball with SDK code, plugin/experiment config, and prompt
    tarball_content = _generate_plugin_tarball(
        body.plugins,
        body.prompt,
        repos=body.repos,
        experiment_id=body.experiment_id,
        variants=variants,
    )

    # 2. Upload tarball to storage
    upload_id = uuid.uuid4()
    storage_path = _build_storage_path(user.org_id, run_as.user_id, upload_id)

    # Create upload record
    if body.variants is not None:
        variant_names = ", ".join(v.name for v in body.variants)
        description = _safe_truncate(
            f"A/B experiment {body.experiment_id}: {variant_names}", 200
        )
    else:
        assert body.plugins is not None  # guaranteed by validator
        plugin_sources_str = _format_plugin_sources_for_description(body.plugins)
        truncated = _safe_truncate(plugin_sources_str, 100)
        description = f"Auto-generated with plugins: {truncated}"

    upload = TarballUpload(
        id=upload_id,
        user_id=run_as.user_id,
        org_id=user.org_id,
        name=f"plugin-automation-{_safe_truncate(body.name, 50)}",
        description=description,
        status=UploadStatus.UPLOADING,
        storage_path=storage_path,
    )
    session.add(upload)
    await session.flush()

    # Upload to storage using async write_stream
    try:
        size_bytes = await file_store.write_stream(
            path=storage_path,
            stream=_bytes_to_async_iter(tarball_content),
            content_type="application/x-tar",
        )
        upload.status = UploadStatus.COMPLETED
        upload.size_bytes = size_bytes
    except Exception as e:
        logger.exception("Failed to upload generated tarball: %s", e)
        upload.status = UploadStatus.FAILED
        upload.error_message = f"Upload failed: {e!s}"
        await session.flush()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload tarball: {e!s}",
        )

    await session.flush()

    # 3. Create the automation referencing the internal upload
    tarball_path = build_internal_url(upload_id)

    preset_metadata: dict[str, Any] = {
        "preset_type": "plugin",
        "prompt": body.prompt,
    }
    if body.plugins:
        preset_metadata["plugins"] = [
            p.model_dump(exclude_none=True) for p in body.plugins
        ]
    if body.repos:
        preset_metadata["repos"] = dump_repos(body.repos)
    if body.template is not None:
        preset_metadata["template"] = body.template.model_dump(exclude_none=True)

    try:
        await lock_factory_for_assignment(session, user.org_id, body.factory_id)
        automation = Automation(
            user_id=run_as.user_id,
            run_as_kind=run_as.kind,
            created_by_user_id=user.user_id,
            visibility=body.visibility,
            org_id=user.org_id,
            name=body.name,
            description=body.description,
            prompt=body.prompt,
            factory_id=body.factory_id,
            preset_metadata=preset_metadata,
            model=model,
            agent_profile_id=body.agent_profile_id,
            trigger=body.trigger.model_dump(),
            observability_associations=body.observability_associations,
            outcome_parsers=[parser.model_dump() for parser in body.outcome_parsers]
            if body.outcome_parsers is not None
            else None,
            tarball_path=tarball_path,
            setup_script_path="setup.sh",
            entrypoint=_get_preset_entrypoint(),
            timeout=default_automation_timeout(body.timeout),
            keep_alive=body.keep_alive,
            enabled=automation_state_enabled(state),
            state=state,
            telemetry_distinct_id=get_request_telemetry_context(
                request
            ).frontend_distinct_id,
        )
        session.add(automation)
        await session.flush()
        await session.refresh(automation)
        await mark_git_sync_dirty(session, automation)
    except HTTPException:
        _delete_storage_object_best_effort(file_store, storage_path)
        raise
    except Exception as e:
        _delete_storage_object_best_effort(file_store, storage_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create automation: {e!s}",
        )

    log_extra: dict[str, Any] = {
        "automation_id": str(automation.id),
        "upload_id": str(upload_id),
        "prompt_length": len(body.prompt),
    }
    if body.variants is not None:
        log_extra["experiment_id"] = body.experiment_id
        log_extra["variant_count"] = len(body.variants)
    elif body.plugins is not None:
        log_extra["plugin_count"] = len(body.plugins)

    logger.info("Created automation from plugin", extra=log_extra)
    creation_properties: dict[str, Any] = {
        "creation_path": "plugin_preset",
        "plugin_count": len(body.plugins or []),
    }
    if body.template is not None:
        creation_properties["template_id"] = body.template.id
        creation_properties["template_version"] = body.template.version
    creation_properties.update(await automation_created_properties(session, automation))
    await capture_automation_event(
        automation_created_event(),
        request=request,
        user=user,
        automation=automation,
        properties=creation_properties,
    )

    return AutomationResponse.model_validate(automation)
