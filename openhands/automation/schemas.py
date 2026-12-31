"""Pydantic request/response schemas for the API."""

import json
import logging
import re
import uuid
import warnings
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from openhands.automation.acknowledgements import DEFAULT_ACKNOWLEDGEMENT
from openhands.automation.constants import MODEL_PROFILE_PATTERN
from openhands.automation.models import (
    AutomationRunAsKind,
    AutomationState,
    AutomationVisibility,
)
from openhands.automation.observability_associations import (
    validate_observability_associations as validate_observability_association_exprs,
)
from openhands.automation.outcome_parsers import (
    OutcomeParserDefinition,
    validate_outcome_parsers,
)
from openhands.automation.outcome_shapes import (
    MAX_TABLE_ROWS,
    TableColumn,
    check_href,
    check_table_columns,
)
from openhands.automation.outcome_values import (
    MAX_OUTCOME_KEYS,
    OutcomeAggregation,
    OutcomeGrain,
    OutcomeKind,
    OutcomeReporting,
    OutcomeShape,
    OutcomeValueType,
    validate_outcome_key,
    validate_outcome_stream_name,
)
from openhands.automation.providers import (
    DEFAULT_VERIFIER,
    is_builtin_source,
    reserved_sources,
    verifier_schemes,
)
from openhands.automation.tags import normalize_tags
from openhands.automation.utils.conversation_budget import (
    MAX_BUDGET_PER_RUN_DESCRIPTION,
    max_budget_per_run_conflict,
    max_budget_per_run_field,
)
from openhands.automation.utils.cron import (
    validate_cron_schedule as validate_cron_schedule_value,
    validate_timezone_name,
)
from openhands.automation.utils.state import (
    automation_state_enabled,
    parse_automation_enabled,
)
from openhands.automation.utils.time import UtcDatetime
from openhands.automation.utils.timeout import (
    build_automation_timeout_description,
    validate_automation_timeout,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.workspace import RepoSource


if TYPE_CHECKING:
    from openhands.automation.models import Factory as FactoryRow


logger = logging.getLogger("automation.schemas")

# Allowed URI schemes for tarball_path (includes internal upload scheme)
_TARBALL_SCHEME_RE = re.compile(r"^(s3|gs|https?|oh-internal)://")

# Shell metacharacters that should not appear in entrypoints or script paths
_SHELL_META_RE = re.compile(r"[;&|`$(){}<>!\\\n\r]")

# Path traversal pattern
_PATH_TRAVERSAL_RE = re.compile(r"(^|/)\.\.(/|$)")

# Control characters (including newlines) collapsed out of run phase messages
_PHASE_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


class CronTrigger(BaseModel):
    """Cron-based trigger configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["cron"] = "cron"
    schedule: str = Field(..., description="Cron expression, e.g. '0 9 * * 5'")
    timezone: str = Field(default="UTC", description="IANA timezone name")

    @field_validator("schedule")
    @classmethod
    def validate_cron_schedule(cls, v: str) -> str:
        return validate_cron_schedule_value(v)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        return validate_timezone_name(v)


class EventTrigger(BaseModel):
    """
    Event-based trigger configuration.

    Triggers automation when a matching event is received from the source.
    Uses pattern matching via the `on` field and optional JMESPath filter.

    ## Event Key Format

    Events are identified by "{event_type}.{action}" or just "{event_type}" for
    events without actions (like push).

    Examples:
    - `pull_request.opened` - PR opened
    - `pull_request.closed` - PR closed
    - `pull_request.*` - Any PR activity (wildcard)
    - `push` - Code pushed
    - `issue.created` - Linear issue created

    ## Filter Expressions (JMESPath DSL)

    The `filter` field accepts a JMESPath expression that is evaluated against
    the raw webhook payload. The expression must evaluate to a truthy value
    for the event to match.

    **Available functions:**
    - `contains(array, value)` - Check if array contains value
    - `glob(str, pattern)` - Wildcard matching (e.g., 'org/*')
    - `icontains(str, substr)` - Case-insensitive substring match
    - `regex(str, pattern)` - Regular expression match
    - `starts_with(str, prefix)` - Check if string starts with prefix
    - `ends_with(str, suffix)` - Check if string ends with suffix
    - `lower(str)` / `upper(str)` - Case conversion

    **Boolean operators:** `&&` (and), `||` (or), `!` (not)

    ## Examples

    ```json
    // GitHub: Match @openhands-resolver mentions in comments
    {
      "source": "github",
      "on": "issue_comment.created",
      "filter": "icontains(comment.body, '@openhands-resolver')"
    }

    // GitHub: PR opened in specific repo
    {
      "source": "github",
      "on": "pull_request.opened",
      "filter": "repository.full_name == 'myorg/myrepo'"
    }

    // GitHub: PR with 'bug' label in any org repo
    {
      "source": "github",
      "on": "pull_request.opened",
      "filter": "glob(repository.full_name, 'myorg/*')"
    }

    // GitHub: Push to main or release branches
    {
      "source": "github",
      "on": "push",
      "filter": "glob(ref, 'refs/heads/main') || glob(ref, 'refs/heads/release/*')"
    }

    // No filter - match any event of this type
    {"source": "github", "on": "push"}
    ```

    ## Conversation reuse

    `destination: continue_conversation` sends events about one external
    subject -- a Slack thread, a pull request -- to the same conversation
    instead of starting a run each time.

    ```json
    {"source": "slack", "on": "app_mention",
     "destination": "continue_conversation"}
    ```

    `subject_key_expr` names that subject, for every source alike.

    ```json
    {"source": "github", "on": "issue_comment.created",
     "destination": "continue_conversation",
     "subject_key_expr":
       "(pull_request.number || issue.number || number) && join('',
          [repository.full_name, '#', to_string(
            pull_request.number || issue.number || number)])"}
    ```

    For Slack over the socket transport, where the payload is the raw envelope:

    ```json
    {"source": "slack", "on": "app_mention",
     "destination": "continue_conversation",
     "subject_key_expr":
       "join('/', [team_id, event.channel, event.thread_ts || event.ts])"}
    ```

    The `|| event.ts` half is load-bearing: the mention that opens a thread
    carries no `thread_ts`, and its own `ts` is what becomes the thread id once
    somebody replies. Without it the opener and its first reply are two
    subjects.

    `turn_text_expr` renders the turn. Without one the event is rendered as
    the message a human wrote, and a shape nothing recognises travels as
    verbatim JSON.

    ```json
    {"source": "github", "on": "issue_comment.created",
     "destination": "continue_conversation",
     "turn_text_expr": "comment.body"}
    ```

    By default a delivered turn also wakes the agent. `wake_agent: false`
    appends it to the conversation and leaves it there, so the script decides
    when to act on what has accumulated.

    ```json
    {"source": "slack", "on": "app_mention",
     "destination": "continue_conversation", "wake_agent": false}
    ```
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["event"] = "event"
    source: str = Field(
        ...,
        description=(
            "Event source: a built-in source such as 'github' or 'azure_devops', "
            "or a custom webhook source name"
        ),
    )
    on: str | list[str] = Field(
        ...,
        description=(
            "Event key pattern(s) to match. "
            "Format: 'event_type.action' or 'event_type'. "
            "Supports wildcards: 'pull_request.*' matches any PR action. "
            "Can be a single pattern or list of patterns."
        ),
    )
    filter: str | None = Field(
        default=None,
        description=(
            "JMESPath expression evaluated against the raw payload. "
            "Must evaluate to truthy for the event to match. "
            "Functions: contains(), glob(), icontains(), regex(). "
            "Example: glob(repository.full_name, 'org/*') && "
            "icontains(comment.body, '@openhands-resolver')"
        ),
    )

    destination: Literal["dispatch_run", "continue_conversation"] = Field(
        default="dispatch_run",
        description=(
            "Where a matching event goes. 'dispatch_run' starts a fresh run. "
            "'continue_conversation' sends it as another turn on the "
            "subject's conversation, falling back to a run when there is none."
        ),
    )
    subject_key_expr: str | None = Field(
        default=None,
        description=(
            "JMESPath expression yielding the subject key events are grouped "
            "by. Required for 'continue_conversation'; without it the event "
            "starts a run as usual. For GitHub: "
            "(pull_request.number || issue.number || number) && join('', "
            "[repository.full_name, '#', to_string(pull_request.number || "
            "issue.number || number)]). "
            "The fallback chain keeps a pull request and its comments on one "
            "subject; the leading guard keeps an event with no number, such "
            "as a push, from becoming the subject '<repo>#null'. "
            "For Slack: join('/', [team_id, event.channel, event.thread_ts "
            "|| event.ts]). "
            "Ignored unless destination is 'continue_conversation'."
        ),
    )
    turn_text_expr: str | None = Field(
        default=None,
        description=(
            "JMESPath expression rendering the event as the follow-up turn's "
            "text, e.g. comment.body, overriding the built-in rendering. "
            "Ignored unless destination is 'continue_conversation'."
        ),
    )
    wake_agent: bool = Field(
        default=True,
        description=(
            "Whether a delivered turn also starts the agent loop. False leaves "
            "it unanswered, making the conversation the buffer the script "
            "drains. Ignored unless destination is 'continue_conversation'."
        ),
    )

    @field_validator("filter", "subject_key_expr", "turn_text_expr")
    @classmethod
    def validate_jmespath_expression(
        cls, v: str | None, info: ValidationInfo
    ) -> str | None:
        """Validate every JMESPath field at creation time.

        One validator over all of them, so a fourth cannot be added without
        validation. It matters more here than for most fields: an unchecked
        typo is indistinguishable from the feature being switched off --
        `subject_key_expr` silently stops threading, `turn_text_expr` silently
        falls back to the built-in rendering.
        """
        if v:
            from openhands.automation.filter_eval import validate_filter

            is_valid, error = validate_filter(v)
            if not is_valid:
                raise ValueError(f"Invalid {info.field_name} expression: {error}")
        return v

    @property
    def event_patterns(self) -> list[str]:
        """Get the event patterns as a list."""
        if isinstance(self.on, str):
            return [self.on]
        return self.on


def _get_trigger_discriminator(v: dict | BaseModel) -> str:
    """Discriminator function for Pydantic's discriminated union.

    Returns the trigger type string, which Pydantic uses to select the
    correct model (CronTrigger or EventTrigger) from the union.

    Why sentinel instead of raising ValueError:
        Pydantic discriminator functions must return a string - they cannot
        raise exceptions. By returning an invalid sentinel value, Pydantic
        generates a proper ValidationError with context like:
        "Input tag '__missing_trigger_type__' found using 'type' does not
        match any of the expected tags: 'cron', 'event'"
        This produces a user-friendly 422 response via FastAPI.
    """
    if isinstance(v, dict):
        trigger_type = v.get("type")
        if not trigger_type:
            return "__missing_trigger_type__"
        return trigger_type
    return getattr(v, "type")


# Union type for all triggers, using discriminated union
Trigger = Annotated[
    Annotated[CronTrigger, Tag("cron")] | Annotated[EventTrigger, Tag("event")],
    Discriminator(_get_trigger_discriminator),
]


class RunStatus(StrEnum):
    """Status of an automation run (for API responses)."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    SKIPPED = "SKIPPED"


type PublicAutomationState = Literal[AutomationState.ACTIVE, AutomationState.INACTIVE]


DraftEndpoint = Literal["/v1", "/v1/preset/prompt", "/v1/preset/plugin"]


def normalize_automation_state_enabled(data: Any) -> Any:
    """Keep automation state and enabled compatible in request bodies.

    Emits a DeprecationWarning when ``enabled`` is explicitly provided —
    callers should migrate to ``state``.
    """
    if not isinstance(data, dict):
        return data
    if "enabled" in data:
        warnings.warn(
            "The 'enabled' field is deprecated; use 'state' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
    state_value = data.get("state")
    if state_value is None:
        return data
    try:
        expected_enabled = automation_state_enabled(state_value)
    except ValueError:
        return data
    if "enabled" in data:
        enabled = parse_automation_enabled(data["enabled"])
        if enabled is not None and enabled != expected_enabled:
            raise ValueError("enabled must be true only when state is ACTIVE")
    data = dict(data)
    data["enabled"] = expected_enabled
    return data


PUBLIC_DRAFT_STATE_ERROR: Final[str] = (
    "state=DRAFT is reserved for automation draft test artifacts. "
    "Use the /v1/drafts API endpoints to create drafts."
)


def reject_public_draft_state(state: Any) -> Any:
    if state in (AutomationState.DRAFT, AutomationState.DRAFT.value):
        raise ValueError(PUBLIC_DRAFT_STATE_ERROR)
    return state


def reject_explicit_null(value: Any, info: ValidationInfo) -> Any:
    """Refuse an explicit ``null`` for a PATCH field backed by a NOT NULL column.

    Field validators run only for fields the client sent, so omitting the
    field still means "leave it unchanged"; sending ``null`` is a 422 instead
    of a constraint failure at commit.
    """
    if value is None:
        raise ValueError(
            f"{info.field_name} cannot be null; omit it to leave it unchanged"
        )
    return value


def validate_command_string(
    v: str | None, field_name: str, *, allow_none: bool = True
) -> str | None:
    """Validate a command/path is relative and safe.

    Rejects traversal patterns and shell metacharacters.

    Used for both entrypoint and setup_script_path validation, including
    by git_sync/loop.py when importing automations from git.

    Args:
        v: The value to validate
        field_name: Field name for error messages
        allow_none: If True, None values pass through unchanged

    Returns:
        The validated value
    """
    if v is None:
        if allow_none:
            return v
        raise ValueError(f"{field_name} is required")
    if not v.strip():
        raise ValueError(f"{field_name} must not be blank")
    if v.startswith("/"):
        raise ValueError(f"{field_name} must be a relative path, not an absolute path")
    if _PATH_TRAVERSAL_RE.search(v):
        raise ValueError(f"{field_name} must not contain path traversal (..)")
    if _SHELL_META_RE.search(v):
        raise ValueError(
            f"{field_name} must not contain shell metacharacters (;&|`$(){{}}<>!\\\\)"
        )
    return v


# --- Template provenance ---

# Keeps an opaque payload from bloating the preset_metadata JSON column.
MAX_TEMPLATE_CONFIG_BYTES: Final[int] = 16_384


class TemplateProvenance(BaseModel):
    """The extension-owned template an automation was created from.

    Stored verbatim under ``preset_metadata["template"]`` and never validated
    against any catalog, which OpenHands/extensions owns. Must not contain
    secrets. Every creation path accepts it, which is why it lives here rather
    than in ``preset_router``.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description=(
            "Identifier of the extension template (catalog entry id). "
            "Plugin-spec installs use a composite id "
            "``plugin-spec:<source>/<repo_path>/<ref>`` which can exceed 100 "
            "chars for deeply nested plugin paths or long branch names."
        ),
    )
    version: str = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Version of the template at creation time.",
    )
    config: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Non-secret configuration the user submitted when enabling the "
            "template (e.g. setup form values)."
        ),
    )

    @field_validator("config")
    @classmethod
    def validate_config_size(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is not None and len(json.dumps(v)) > MAX_TEMPLATE_CONFIG_BYTES:
            raise ValueError(
                f"config must serialize to at most {MAX_TEMPLATE_CONFIG_BYTES} bytes"
            )
        return v


# --- Requests ---

TAGS_DESCRIPTION: Final[str] = (
    "Labels for grouping and filtering automations, e.g. 'software-factory'. "
    "Each is trimmed, lowercased, and has whitespace replaced by '-'; at most "
    "10 tags of up to 50 characters."
)


RUN_AS_USER_ID_DESCRIPTION = (
    "Run the automation as this service account of the organization instead "
    "of as the caller. Requires manage_automations. Its runs use the service "
    "account's API key, and its upload moves to the service account. "
    "Omitted: it runs as the caller."
)


VISIBILITY_DESCRIPTION = (
    "Who in the organization can see the automation: 'organization' (every "
    "member) or 'private' (the person it runs as, and holders of "
    "manage_automations). An automation that runs as a service account is "
    "always 'organization'."
)

PRIVATE_SERVICE_ACCOUNT_ERROR = (
    "An automation that runs as a service account cannot be private"
)


def reject_private_service_account(
    value: AutomationVisibility, info: ValidationInfo
) -> AutomationVisibility:
    """Refuse ``private`` for an automation created to run as a service account.

    ``run_as_user_id`` is read from the fields validated so far, so each create
    schema declares it before ``visibility``.
    """
    if value == AutomationVisibility.PRIVATE and info.data.get("run_as_user_id"):
        raise ValueError(PRIVATE_SERVICE_ACCOUNT_ERROR)
    return value


ALL_HANDS_MODE_DESCRIPTION = (
    "All Hands Mode: every member of the organization can send follow-up "
    "messages to the conversations this automation's runs start. Only an "
    "automation that runs as a service account can turn it on, and it then "
    "keeps the sandbox of each run (keep_alive)."
)

ALL_HANDS_NEEDS_SERVICE_ACCOUNT_ERROR = (
    "Only an automation that runs as a service account can turn on All Hands Mode"
)


def require_service_account_for_all_hands(value: bool, info: ValidationInfo) -> bool:
    """Refuse All Hands Mode for an automation created to run as its creator.

    ``run_as_user_id`` is read from the fields validated so far, so each create
    schema declares it before ``all_hands_mode``.
    """
    if value and not info.data.get("run_as_user_id"):
        raise ValueError(ALL_HANDS_NEEDS_SERVICE_ACCOUNT_ERROR)
    return value


FACTORY_ID_DESCRIPTION = (
    "Factory to create the automation in. Requires manage_automations "
    "(members get 403); an unknown or other-org factory returns 404."
)


CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR = (
    "keep_alive cannot be false when destination is "
    "'continue_conversation': deleting the sandbox would destroy "
    "the conversation the next event continues"
)


def continue_conversation_keep_alive(
    trigger: Trigger | dict[str, Any] | None, keep_alive: bool | None
) -> bool | None:
    """Return the `keep_alive` an automation with `trigger` must store.

    A continued conversation outlives its run, so its sandbox must too: an
    event trigger with `destination: continue_conversation` forces `keep_alive`
    to true and refuses false with `ValueError`. Every other trigger keeps the
    requested value. Every create and update path applies this one rule, so the
    cleanup paths can check `keep_alive` alone. `trigger` is a parsed trigger
    or its stored dict form.
    """
    if isinstance(trigger, EventTrigger):
        destination: Any = trigger.destination
    elif isinstance(trigger, dict):
        destination = trigger.get("destination")
    else:
        destination = None
    if destination != "continue_conversation":
        return keep_alive
    if keep_alive is False:
        raise ValueError(CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR)
    return True


ALL_HANDS_KEEP_ALIVE_ERROR = (
    "keep_alive cannot be false while All Hands Mode is on: deleting the "
    "sandbox would end the conversation members follow up on"
)


def all_hands_keep_alive(all_hands_mode: bool, keep_alive: bool | None) -> bool | None:
    """Return the `keep_alive` an automation with `all_hands_mode` must store.

    Members follow up on a conversation after its run ended, so its sandbox
    must outlive the run: All Hands Mode forces `keep_alive` to true and
    refuses false with `ValueError`. Applied on every create and update path
    after `continue_conversation_keep_alive`, for the same reason.
    """
    if not all_hands_mode:
        return keep_alive
    if keep_alive is False:
        raise ValueError(ALL_HANDS_KEEP_ALIVE_ERROR)
    return True


class CreateAutomationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_as_user_id: uuid.UUID | None = Field(
        default=None, description=RUN_AS_USER_ID_DESCRIPTION
    )
    visibility: AutomationVisibility = Field(
        default=AutomationVisibility.ORGANIZATION, description=VISIBILITY_DESCRIPTION
    )
    all_hands_mode: bool = Field(default=False, description=ALL_HANDS_MODE_DESCRIPTION)

    agent_profile_id: uuid.UUID | None = Field(
        default=None,
        description="Agent profile selected for this automation.",
    )
    max_budget_per_run: float | None = max_budget_per_run_field()

    name: str = Field(..., min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=2000)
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
        ..., description="Trigger configuration (cron or event-based)"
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
    tags: list[str] = Field(default_factory=list, description=TAGS_DESCRIPTION)
    concurrency_pool_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = Field(
        default=None, description=FACTORY_ID_DESCRIPTION
    )
    tarball_path: str = Field(
        ..., description="Path to SDK code tarball (e.g., S3 or GCS URL)"
    )
    setup_script_path: str | None = Field(
        default=None,
        description=(
            "Relative path inside the tarball to a setup script, run with bash "
            "from the tarball root before the entrypoint. Defaults to setup.sh, "
            "which is skipped when absent; any other path must exist or the "
            "run fails."
        ),
    )
    entrypoint: str = Field(
        ..., description='Command to execute the automation (e.g., "uv run script.py")'
    )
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
    enabled: bool = Field(
        default=True,
        deprecated=True,
        description=(
            "Deprecated: use state instead. Backward-compatible active flag; "
            "false creates INACTIVE. Will be removed in a future release."
        ),
    )
    state: PublicAutomationState | None = Field(
        default=None,
        description=(
            "Public automation lifecycle state. Use ACTIVE or INACTIVE; "
            "drafts are managed through /v1/drafts."
        ),
    )
    template: TemplateProvenance | None = Field(
        default=None,
        description=(
            "Provenance of the extension template this automation comes from. "
            "Makes creation idempotent: a live automation for the same user and "
            "template id is returned unchanged with HTTP 200."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def validate_automation_state_enabled(cls, data: Any) -> Any:
        return normalize_automation_state_enabled(data)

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

    @field_validator("all_hands_mode")
    @classmethod
    def validate_all_hands_mode(cls, v: bool, info: ValidationInfo) -> bool:
        return require_service_account_for_all_hands(v, info)

    @field_validator("tarball_path")
    @classmethod
    def validate_tarball_path(cls, v: str) -> str:
        if not _TARBALL_SCHEME_RE.match(v):
            raise ValueError(
                "tarball_path must start with oh-internal://, s3://, gs://, or https://"
            )
        return v

    @field_validator("setup_script_path")
    @classmethod
    def validate_setup_script_path(cls, v: str | None) -> str | None:
        return validate_command_string(v, "setup_script_path")

    @field_validator("entrypoint")
    @classmethod
    def validate_entrypoint(cls, v: str) -> str:
        result = validate_command_string(v, "entrypoint", allow_none=False)
        assert result is not None  # satisfy type checker
        return result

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

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        return normalize_tags(v)

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, v: int | None) -> int | None:
        return validate_automation_timeout(v)

    @model_validator(mode="after")
    def keep_alive_for_continued_conversations(self) -> "CreateAutomationRequest":
        """A continued conversation outlives its run, so its sandbox must too.

        Settling this at creation keeps the cleanup paths checking `keep_alive`
        alone, rather than every deletion site re-deriving that a run holding a
        subject is implicitly kept.
        """
        self.keep_alive = all_hands_keep_alive(
            self.all_hands_mode,
            continue_conversation_keep_alive(self.trigger, self.keep_alive),
        )
        if conflict := max_budget_per_run_conflict(
            self.max_budget_per_run, trigger=self.trigger
        ):
            raise ValueError(conflict)
        return self


class UpdateAutomationPluginSource(BaseModel):
    """Plugin source accepted by the generic automation PATCH endpoint."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(..., min_length=1)
    ref: str | None = Field(default=None, min_length=1)
    repo_path: str | None = Field(default=None, min_length=1)

    @field_validator("repo_path")
    @classmethod
    def validate_repo_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.startswith("/") or "\\" in value:
            raise ValueError("repo_path must be a relative POSIX path")
        if ".." in value.split("/"):
            raise ValueError("repo_path cannot contain '..'")
        return value


class UpdateAutomationRequest(BaseModel):
    """Request to partially update an automation."""

    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Replace a plugin-spec automation's configuration, validated against "
            "its manifest. Omit to preserve it; {} applies schema defaults. "
            "Null is not allowed. The trigger is unchanged unless also supplied."
        ),
    )

    plugin: UpdateAutomationPluginSource | None = Field(
        default=None,
        description=(
            "Plugin source update for plugin-spec automations. The plugin manifest "
            "owns runtime fields such as entrypoint, setup script, agent profile, "
            "and LLM profile."
        ),
    )
    agent_profile_id: uuid.UUID | None = Field(
        default=None,
        description="Agent profile selected for this automation.",
    )
    max_budget_per_run: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description=(
            f"{MAX_BUDGET_PER_RUN_DESCRIPTION} Omit to leave it unchanged; null "
            "removes it. Runs already created keep the cap they were created with."
        ),
    )
    visibility: AutomationVisibility | None = Field(
        default=None, description=VISIBILITY_DESCRIPTION
    )
    all_hands_mode: bool | None = Field(
        default=None, description=ALL_HANDS_MODE_DESCRIPTION
    )

    name: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=2000)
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

    prompt: str | None = Field(default=None, max_length=50000)
    repos: list[RepoSource] | None = Field(
        default=None,
        description=(
            "Repositories a prompt or plugin preset clones before it runs. Replaces "
            "the whole list; an empty list or null removes them. Other automations "
            "answer 422."
        ),
    )
    trigger: Trigger | None = Field(
        default=None, description="Trigger configuration (cron or event-based)"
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
    tags: list[str] | None = Field(
        default=None,
        description=f"{TAGS_DESCRIPTION} Replaces the whole list; [] clears it.",
    )
    concurrency_pool_id: uuid.UUID | None = Field(
        default=None,
        description="Omit to keep the current pool; null detaches it. Changes "
        "require manage_automations and no running executions.",
    )
    factory_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Factory this automation belongs to. Null removes it from its "
            "factory; omit to leave it unchanged. Changing it requires "
            "manage_automations, even for the automation's creator; resending "
            "the current value is not a change."
        ),
    )
    tarball_path: str | None = Field(default=None)
    setup_script_path: str | None = Field(default=None)
    entrypoint: str | None = Field(default=None)
    timeout: int | None = Field(
        default=None,
        description=build_automation_timeout_description(include_default=False),
    )
    keep_alive: bool | None = Field(default=None)
    enabled: bool | None = Field(
        default=None,
        deprecated=True,
        description=(
            "Deprecated: use state instead. Will be removed in a future release."
        ),
    )
    state: PublicAutomationState | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_automation_state_enabled(cls, data: Any) -> Any:
        return normalize_automation_state_enabled(data)

    @field_validator("state", mode="before")
    @classmethod
    def validate_public_state(cls, v: Any) -> Any:
        return reject_public_draft_state(v)

    # state is NOT NULL too, but an explicit null there has always been a
    # no-op (the handler skips it), so it is left out on purpose.
    @field_validator(
        "name",
        "trigger",
        "tarball_path",
        "entrypoint",
        "enabled",
        "visibility",
        "all_hands_mode",
    )
    @classmethod
    def validate_not_null(cls, v: Any, info: ValidationInfo) -> Any:
        return reject_explicit_null(v, info)

    @field_validator("tarball_path")
    @classmethod
    def validate_tarball_path(cls, v: str | None) -> str | None:
        if v is not None and not _TARBALL_SCHEME_RE.match(v):
            raise ValueError(
                "tarball_path must start with oh-internal://, s3://, gs://, or https://"
            )
        return v

    @field_validator("repos", mode="before")
    @classmethod
    def normalize_repos(cls, v: Any) -> Any:
        """Accept a single repository as well as a list, as the presets do."""
        return [v] if isinstance(v, (str, dict)) else v

    @field_validator("setup_script_path")
    @classmethod
    def validate_setup_script_path(cls, v: str | None) -> str | None:
        return validate_command_string(v, "setup_script_path")

    @field_validator("entrypoint")
    @classmethod
    def validate_entrypoint(cls, v: str | None) -> str | None:
        return validate_command_string(v, "entrypoint")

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

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str] | None) -> list[str]:
        # Runs only when the field is sent; an explicit null would hit the
        # NOT NULL column, so clearing is spelled [].
        if v is None:
            raise ValueError("tags cannot be null; send [] to clear them")
        return normalize_tags(v)

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, v: int | None) -> int | None:
        return validate_automation_timeout(v)


# --- Webhook Schemas ---


class WebhookConfig(BaseModel):
    """Configuration for processing a webhook."""

    model_config = ConfigDict(extra="forbid")

    secret: str = Field(repr=False)
    is_builtin: bool = False  # True for built-in OpenHands-forwarded sources
    event_key_expr: str = "type"  # JMESPath expression for extracting event key
    signature_header: str = "X-Hub-Signature-256"  # HTTP header for signature
    signature_scheme: str = DEFAULT_VERIFIER  # a verifier in providers.VERIFIERS
    # HTTP header carrying the provider's own delivery id, or None when the
    # source does not identify its deliveries. Built-in providers take it from
    # their descriptor; a custom webhook takes it from its row.
    event_id_header: str | None = None
    event_id_expr: str | None = None
    admission_expr: str | None = None
    acknowledgement: str = DEFAULT_ACKNOWLEDGEMENT


class EventResponse(BaseModel):
    """Response for event processing."""

    received: bool
    matched: int
    runs_created: list[str]  # List of run IDs created
    # Conversations continued instead of starting a run.
    conversations_continued: list[str] = Field(default_factory=list)


class TeamsMessageResponse(BaseModel):
    """Fixed acknowledgement shown in the invoking Teams channel."""

    type: Literal["message"] = "message"
    text: str


class EventDetectionRule(BaseModel):
    """Payload rule used to detect a source event type."""

    event_type: str
    jmespath: str


class RequestedEventTypesResponse(BaseModel):
    """Event types currently requested by enabled automations for a source."""

    source: str
    event_types: list[str]
    event_detection_rules: list[EventDetectionRule] = Field(default_factory=list)
    # Organizations with an enabled automation on the source, for forwarders
    # that fan an event out to them. None for sources routed to a single org.
    org_ids: list[str] | None = None


# Valid source name pattern: lowercase alphanumeric with hyphens, 1-50 chars
_SOURCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}[a-z0-9]$|^[a-z0-9]$")

# Snapshot for introspection; validation calls `is_builtin_source()` so a
# provider registered after import time is still protected.
RESERVED_SOURCES = reserved_sources()


# Valid HTTP header name pattern
_HEADER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,98}[A-Za-z0-9]$|^[A-Za-z]$")


def _validate_signature_scheme(v: str) -> str:
    """Reject a scheme with no verifier behind it."""
    schemes = verifier_schemes()
    if v not in schemes:
        raise ValueError(
            f"Invalid signature_scheme '{v}'. Must be one of: "
            f"{', '.join(sorted(schemes))}"
        )
    return v


def _validate_header_name(v: str) -> str:
    """Validate an HTTP header name, shared by every configurable header."""
    if not _HEADER_NAME_RE.match(v):
        raise ValueError(
            "Header must be alphanumeric with hyphens, 1-100 chars, "
            "starting with a letter"
        )
    return v


class CustomWebhookCreate(BaseModel):
    """Request schema for creating a custom webhook."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable name for this webhook",
    )
    source: str = Field(
        ...,
        min_length=1,
        max_length=50,
        description=(
            "Unique source identifier (lowercase, alphanumeric with hyphens). "
            "Used in the webhook URL: /v1/events/{org_id}/{source}"
        ),
    )
    event_key_expr: str = Field(
        default="type",
        max_length=500,
        description=(
            "JMESPath expression to extract event type from payload. "
            "Examples: 'type', 'event.type', 'type || event_name'"
        ),
    )
    signature_header: str = Field(
        default="X-Signature-256",
        max_length=100,
        description=(
            "HTTP header name containing the HMAC signature. "
            "Examples: 'X-Signature-256', 'Stripe-Signature', 'X-Slack-Signature'"
        ),
    )
    signature_scheme: str = Field(
        default=DEFAULT_VERIFIER,
        max_length=50,
        description=(
            "How the value in `signature_header` is computed. "
            "'hmac_sha256_hex' (default) is a hex digest over the raw body "
            "(GitHub, Linear). 'standard_webhooks' follows "
            "standardwebhooks.com (GitLab 19.1+ signing tokens, Svix) and also "
            "reads the webhook-id and webhook-timestamp headers. 'slack_v0' is "
            "the Slack Events API scheme and also reads "
            "X-Slack-Request-Timestamp. The timestamped schemes reject "
            "deliveries outside a 5-minute replay window. A slack_v0 webhook "
            "answers Slack's URL verification handshake automatically. "
            "'teams_hmac_sha256' "
            "verifies a Teams-issued base64 token over the raw activity body; "
            "it requires Authorization, teams_message acknowledgement, "
            "admission_expr and event_id_expr. Teams replay protection is "
            "retention-bound deduplication, without a timestamp freshness check."
        ),
    )
    event_id_header: str | None = Field(
        default=None,
        max_length=100,
        description=(
            "Optional HTTP header name carrying the provider's own delivery id, "
            "used to drop redelivered events (e.g. 'X-GitHub-Delivery'). "
            "Use either this header or event_id_expr. With neither configured, "
            "events are recorded and routed, but never deduplicated."
        ),
    )
    event_id_expr: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description=(
            "JMESPath delivery ID from the verified body; excludes event_id_header"
        ),
    )
    admission_expr: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        description=(
            "Source admission policy evaluated before storing or routing an event"
        ),
    )
    acknowledgement: str | None = Field(
        default=None,
        max_length=50,
        description="Named fixed response profile; unset preserves EventResponse",
    )
    webhook_secret: str | None = Field(
        default=None,
        min_length=8,
        max_length=255,
        repr=False,
        json_schema_extra={"writeOnly": True},
        description=(
            "Signing secret; required for Teams and write-only when supplied. "
            "Other schemes generate one if omitted. Use this when the "
            "external service provides a fixed secret."
        ),
    )

    @field_validator("source")
    @classmethod
    def validate_source_name(cls, v: str) -> str:
        """Validate source name format and check for reserved names."""
        v_lower = v.lower()
        if is_builtin_source(v_lower):
            raise ValueError(
                f"'{v}' is a reserved source name. "
                "Use the built-in integration instead."
            )
        if not _SOURCE_NAME_RE.match(v_lower):
            raise ValueError(
                "Source must be lowercase alphanumeric with hyphens, 1-50 chars, "
                "starting and ending with alphanumeric"
            )
        return v_lower

    @field_validator("signature_scheme")
    @classmethod
    def validate_signature_scheme(cls, v: str) -> str:
        """Validate the scheme names a registered verifier."""
        return _validate_signature_scheme(v)

    @field_validator("event_key_expr")
    @classmethod
    def validate_event_key_expr(cls, v: str) -> str:
        """Validate JMESPath expression syntax."""
        import jmespath
        from jmespath import exceptions as jmespath_exceptions

        try:
            jmespath.compile(v)
        except jmespath_exceptions.JMESPathError as e:
            raise ValueError(f"Invalid JMESPath expression: {e}") from e
        return v

    @field_validator("signature_header")
    @classmethod
    def validate_signature_header(cls, v: str) -> str:
        """Validate HTTP header name format."""
        return _validate_header_name(v)

    @field_validator("event_id_header")
    @classmethod
    def validate_event_id_header(cls, v: str | None) -> str | None:
        """Validate HTTP header name format if provided."""
        if v is None:
            return v
        return _validate_header_name(v)

    @field_validator("event_id_expr", "admission_expr")
    @classmethod
    def validate_payload_expression(cls, v: str | None) -> str | None:
        if v is not None:
            from openhands.automation.filter_eval import validate_payload_expression

            valid, _ = validate_payload_expression(v)
            if not valid or not v.strip():
                raise ValueError("Invalid JMESPath expression")
        return v


class CustomWebhookUpdate(BaseModel):
    """Request schema for updating a custom webhook."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    event_key_expr: str | None = Field(default=None, max_length=500)
    signature_header: str | None = Field(default=None, max_length=100)
    signature_scheme: str | None = Field(default=None, max_length=50)
    event_id_header: str | None = Field(default=None, max_length=100)
    event_id_expr: str | None = Field(default=None, min_length=1, max_length=500)
    admission_expr: str | None = Field(default=None, min_length=1, max_length=2000)
    acknowledgement: str | None = Field(default=None, max_length=50)
    webhook_secret: str | None = Field(
        default=None,
        min_length=8,
        max_length=255,
        repr=False,
        json_schema_extra={"writeOnly": True},
        description="Write-only replacement for a Teams-issued token",
    )
    enabled: bool | None = None

    @field_validator("event_id_expr", "admission_expr")
    @classmethod
    def validate_payload_expression(cls, v: str | None) -> str | None:
        return CustomWebhookCreate.validate_payload_expression(v)

    @field_validator("name", "event_key_expr", "signature_header", "enabled")
    @classmethod
    def validate_not_null(cls, v: Any, info: ValidationInfo) -> Any:
        return reject_explicit_null(v, info)

    @field_validator("signature_scheme")
    @classmethod
    def validate_signature_scheme(cls, v: str | None) -> str | None:
        """Validate the scheme names a registered verifier, if provided."""
        if v is None:
            return v
        return _validate_signature_scheme(v)

    @field_validator("event_key_expr")
    @classmethod
    def validate_event_key_expr(cls, v: str | None) -> str | None:
        """Validate JMESPath expression syntax if provided."""
        if v is None:
            return v
        import jmespath
        from jmespath import exceptions as jmespath_exceptions

        try:
            jmespath.compile(v)
        except jmespath_exceptions.JMESPathError as e:
            raise ValueError(f"Invalid JMESPath expression: {e}") from e
        return v

    @field_validator("signature_header")
    @classmethod
    def validate_signature_header(cls, v: str | None) -> str | None:
        """Validate HTTP header name format if provided."""
        if v is None:
            return v
        return _validate_header_name(v)

    @field_validator("event_id_header")
    @classmethod
    def validate_event_id_header(cls, v: str | None) -> str | None:
        """Validate HTTP header name format if provided."""
        if v is None:
            return v
        return _validate_header_name(v)


class CustomWebhookResponse(BaseModel):
    """Response schema for custom webhook (without secret)."""

    id: uuid.UUID
    org_id: uuid.UUID
    name: str
    source: str
    webhook_url: str
    event_key_expr: str
    signature_header: str
    signature_scheme: str
    event_id_header: str | None = None
    event_id_expr: str | None = None
    admission_expr: str | None = None
    acknowledgement: str = DEFAULT_ACKNOWLEDGEMENT
    enabled: bool
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


class CustomWebhookCreateResponse(CustomWebhookResponse):
    """Response schema for webhook creation.

    webhook_secret is only included when the system generated it (user didn't
    provide one). If the user provided their own secret, it won't be echoed back.
    """

    webhook_secret: str | None = Field(
        default=None,
        description=(
            "Webhook signing secret (only shown if system-generated). "
            "Store securely - only shown on create."
        ),
    )


class CustomWebhookSecretResponse(BaseModel):
    """Response schema for secret rotation."""

    webhook_secret: str = Field(
        ...,
        description="New webhook signing secret. Store securely - only shown once.",
    )


class CustomWebhookListResponse(BaseModel):
    """Response schema for listing webhooks."""

    webhooks: list[CustomWebhookResponse]
    total: int


class TelemetryConsentRequest(BaseModel):
    """Frontend telemetry consent state for local automation telemetry."""

    model_config = ConfigDict(extra="forbid")

    consent_granted: bool
    frontend_distinct_id: str | None = Field(default=None, max_length=256)


class TelemetryConsentResponse(BaseModel):
    """Stored aggregate telemetry consent for this automation service."""

    consent_granted: bool


# --- Responses ---


class AutomationResponse(BaseModel):
    agent_profile_id: uuid.UUID | None = None
    max_budget_per_run: float | None = None
    id: uuid.UUID
    user_id: uuid.UUID
    run_as_kind: AutomationRunAsKind = AutomationRunAsKind.USER
    created_by_user_id: uuid.UUID
    visibility: AutomationVisibility = AutomationVisibility.ORGANIZATION
    all_hands_mode: bool = False
    org_id: uuid.UUID
    model: str | None

    name: str
    description: str | None = None
    prompt: str | None
    preset_metadata: dict | None = None
    plugin_spec: dict | None = None
    factory_spec_automation_key: str | None = None
    factory_spec_metadata: dict[str, Any] | None = None
    trigger: dict
    observability_associations: dict[str, str] | None = None
    outcome_parsers: list[OutcomeParserDefinition] | None = None
    outcome_stream_name: str | None = None
    tags: list[str] = Field(default_factory=list)
    factory_id: uuid.UUID | None = None
    concurrency_pool_id: uuid.UUID | None = None
    tarball_path: str
    setup_script_path: str | None
    entrypoint: str
    timeout: int | None
    keep_alive: bool | None
    enabled: bool = Field(
        deprecated=True,
        description=(
            "Deprecated: use state instead. Included for backward "
            "compatibility; will be removed in a future release."
        ),
    )
    state: AutomationState = AutomationState.ACTIVE
    disabled_reason: str | None = None
    disabled_detail: dict[str, Any] | None = None
    disabled_at: UtcDatetime | None = None
    last_triggered_at: UtcDatetime | None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


class AutomationListResponse(BaseModel):
    automations: list[AutomationResponse]
    total: int


class OutcomeKeyDefinition(BaseModel):
    """A registered outcome key.

    To change this model, add an optional field with a default, or bump
    ``contract``. A reshape needs a contract number, a fixture of the old shape
    in ``tests/test_outcome_key_contract.py``, and a rule for keys of the old
    contract. The schema snapshot test fails until you do one of them.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    value_type: OutcomeValueType = Field(alias="type")
    # Keys are stored with exclude_defaults=True, so contract 0 is stored as no
    # field at all. The default must stay 0: changing it would change the
    # contract of every stored key.
    contract: int = Field(
        default=0,
        strict=True,
        description=(
            "The contract version of this key. 0 is the alpha shape, and a stored "
            "key with no contract is contract 0. The service writes contract 1. A "
            "request may send 0 or 1."
        ),
    )
    reporting: OutcomeReporting = Field(
        default="events",
        description=(
            "How the plugin reports the number. events: one fact for each event, "
            "and every fact counts. periods: one number for each period, and the "
            "latest report for a period replaces earlier ones."
        ),
    )
    kind: OutcomeKind = Field(
        default="flow",
        description=(
            "What the number means. flow: an amount that happened, so amounts add "
            "up over time. level: a reading of how much exists at a time, so "
            "readings do not add up over time."
        ),
    )
    grain: OutcomeGrain | None = Field(
        default=None,
        description=(
            "The period size of a key reported by period. Required then, and only then."
        ),
    )
    shape: OutcomeShape | None = Field(
        default=None,
        description=(
            "A named contract for the value of a json key. table.v1: a table "
            "whose columns the key declares. Every write is checked against it."
        ),
    )
    columns: list[TableColumn] | None = Field(
        default=None,
        description="The columns of a table.v1 key. Required for it, and only then.",
    )

    @model_validator(mode="before")
    @classmethod
    def refuse_semantics(cls, data: Any) -> Any:
        if isinstance(data, dict) and "semantics" in data:
            raise ValueError(
                "semantics was replaced by reporting and kind. "
                "A total is reporting: periods"
            )
        return data

    @field_validator("contract")
    @classmethod
    def check_contract(cls, value: int) -> int:
        if value not in (0, 1):
            raise ValueError(f"This release does not support contract {value}")
        return value

    @model_validator(mode="after")
    def check_reporting_and_kind(self) -> "OutcomeKeyDefinition":
        self._check_shape()
        if self.kind == "level" and self.value_type != "number":
            raise ValueError("A level must be a number")
        if self.reporting == "periods":
            if self.grain is None:
                raise ValueError(
                    "A key reported by period needs a grain: hour, day, week or month"
                )
            if self.value_type != "number":
                raise ValueError("A key reported by period must be a number")
        elif self.grain is not None:
            raise ValueError("grain applies only to a key reported by period")
        return self

    def _check_shape(self) -> None:
        if self.shape is None:
            if self.columns is not None:
                raise ValueError("columns apply only to a key with a shape")
            return
        if self.value_type != "json":
            raise ValueError("A shape applies only to a json key")
        if self.reporting != "events" or self.kind != "flow":
            raise ValueError(
                "A key with a shape must be a flow reported for each event"
            )
        if self.columns is None:
            raise ValueError("A table.v1 key needs columns")
        check_table_columns(self.columns)


class UnsupportedOutcomeKey(BaseModel):
    """A stored outcome key this release cannot read."""

    key: str
    contract: int | None = Field(
        default=None,
        description=(
            "The contract the stored key declares: 0 when it declares none. "
            "None when the stored value is not an integer."
        ),
    )
    reason: str


def _trim_pool_name(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise ValueError("Pool names cannot contain control characters")
    return value.strip()


PoolName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=80),
    BeforeValidator(_trim_pool_name),
]
PoolLimit = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class ConcurrencyPoolCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PoolName
    max_concurrent_runs: PoolLimit


class ConcurrencyPoolUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PoolName | None = None
    max_concurrent_runs: PoolLimit | None = None

    @model_validator(mode="after")
    def require_changes(self) -> Self:
        if not self.model_fields_set or any(
            getattr(self, field) is None for field in self.model_fields_set
        ):
            raise ValueError("Supply at least one field and no null values")
        return self


class ConcurrencyPoolResponse(ConcurrencyPoolCreate):
    id: uuid.UUID
    running_count: int
    pending_count: int


class ConcurrencyPoolListResponse(BaseModel):
    items: list[ConcurrencyPoolResponse]


class FactoryCreate(BaseModel):
    """Request to create a factory."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    outcome_keys: dict[str, OutcomeKeyDefinition] = Field(default_factory=dict)

    @field_validator("outcome_keys")
    @classmethod
    def validate_outcome_keys(
        cls, value: dict[str, OutcomeKeyDefinition]
    ) -> dict[str, OutcomeKeyDefinition]:
        if len(value) > MAX_OUTCOME_KEYS:
            raise ValueError(f"At most {MAX_OUTCOME_KEYS} outcome keys are allowed")
        for key in value:
            validate_outcome_key(key)
        return value

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


class FactoryUpdate(BaseModel):
    """Request to rename a factory."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


def _is_none(value: object) -> bool:
    return value is None


CARD_ID_PATTERN: Final[str] = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


FactoryCardSize = Literal["small", "tall", "large", "full"]
FactoryCardChart = Literal["none", "sparkline", "bars"]
FactoryCardHeadline = Literal["window_total", "rate", "last", "last_full_bucket"]


class FactoryMetricCardLink(BaseModel):
    """Makes the whole card a link. An https URL or a path starting `/`."""

    model_config = ConfigDict(extra="forbid")

    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        check_href(value, "link.url")
        return value


class FactoryMetricCardDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["number", "currency", "percent", "duration"] | None = Field(
        default=None, exclude_if=_is_none
    )
    unit: str | None = Field(
        default=None, min_length=1, max_length=40, exclude_if=_is_none
    )
    precision: int | None = Field(default=None, ge=0, le=6, exclude_if=_is_none)
    currency: str | None = Field(
        default=None, min_length=3, max_length=3, exclude_if=_is_none
    )
    footnote: str | None = Field(
        default=None, min_length=1, max_length=120, exclude_if=_is_none
    )
    count_unit: str | None = Field(
        default=None, min_length=1, max_length=40, exclude_if=_is_none
    )


class FactoryMetricCardDefaultView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: FactoryCardSize | None = Field(default=None, exclude_if=_is_none)
    chart: FactoryCardChart | None = Field(default=None, exclude_if=_is_none)
    window: Literal["24h", "7d", "30d", "all"] | None = Field(
        default=None, exclude_if=_is_none
    )
    group_by: Literal["none", "hour", "day", "week"] | None = Field(
        default=None, exclude_if=_is_none
    )
    headline: FactoryCardHeadline | None = Field(default=None, exclude_if=_is_none)
    per: Literal["hour", "day", "week"] | None = Field(
        default=None, exclude_if=_is_none
    )
    rate_of: OutcomeAggregation | None = Field(default=None, exclude_if=_is_none)
    compare: Literal["previous_window"] | None = Field(
        default=None, exclude_if=_is_none
    )
    max_rows: int | None = Field(
        default=None, ge=1, le=MAX_TABLE_ROWS, exclude_if=_is_none
    )

    def bucket_error(self) -> str | None:
        """Why a chart or last-full-bucket headline has no buckets, if it has none.

        Both are drawn from the points of a time series, which only `group_by`
        asks for. Only meaningful on a whole view (a declaration's, or one
        layered over it): a saved option alone does not say which `group_by`
        it will meet.
        """
        if self.group_by not in (None, "none"):
            return None
        if self.chart not in (None, "none"):
            return f"A {self.chart} chart needs group_by to have buckets to draw"
        if self.headline == "last_full_bucket":
            return "A last_full_bucket headline needs group_by to have buckets to read"
        return None


class FactorySpecPluginMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    repo_path: str | None = None
    requested_ref: str | None = None
    resolved_ref: str | None = None


class FactorySpecAutomationPluginMetadata(FactorySpecPluginMetadata):
    same_repository: bool = False


class FactorySpecAutomationMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factory_automation_key: str
    automation_id: uuid.UUID
    plugin: FactorySpecAutomationPluginMetadata
    config_template: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class AggregateMetricCardQuery(BaseModel):
    """One aggregation of one outcome key: a plain metric, or a ratio operand."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=100)
    stream_name: str | None = Field(
        default=None, min_length=1, max_length=50, exclude_if=_is_none
    )
    operation: OutcomeAggregation

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        return validate_outcome_key(value)

    @field_validator("stream_name")
    @classmethod
    def validate_stream_name(cls, value: str | None) -> str | None:
        return validate_outcome_stream_name(value) if value is not None else None


class RatioMetricCardQuery(BaseModel):
    """`numerator / denominator`, each read as its own aggregation."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["ratio"]
    numerator: AggregateMetricCardQuery
    denominator: AggregateMetricCardQuery


MetricCardQuery = Annotated[
    AggregateMetricCardQuery | RatioMetricCardQuery,
    Field(discriminator="operation"),
]


class TableMetricCardQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=100)
    stream_name: str | None = Field(
        default=None, min_length=1, max_length=50, exclude_if=_is_none
    )
    headline_key: str | None = Field(
        default=None, min_length=1, max_length=100, exclude_if=_is_none
    )

    @field_validator("key", "headline_key")
    @classmethod
    def validate_key(cls, value: str | None) -> str | None:
        return validate_outcome_key(value) if value is not None else None

    @field_validator("stream_name")
    @classmethod
    def validate_stream_name(cls, value: str | None) -> str | None:
        return validate_outcome_stream_name(value) if value is not None else None


class BaseMetricCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64, pattern=CARD_ID_PATTERN)
    title: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500, exclude_if=_is_none)
    display: FactoryMetricCardDisplay | None = Field(default=None, exclude_if=_is_none)
    default_view: FactoryMetricCardDefaultView | None = Field(
        default=None, exclude_if=_is_none
    )

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("title must not be blank")
        return stripped


class ScalarMetricCard(BaseMetricCard):
    type: Literal["metric"]
    query: MetricCardQuery
    link: FactoryMetricCardLink | None = Field(default=None, exclude_if=_is_none)
    sizes: list[FactoryCardSize] | None = Field(
        default=None, min_length=1, max_length=4, exclude_if=_is_none
    )

    @model_validator(mode="after")
    def check_sizes(self) -> Self:
        if self.sizes is None:
            return self
        if len(set(self.sizes)) != len(self.sizes):
            raise ValueError("sizes must not repeat a size")
        size = self.default_view.size if self.default_view else None
        if size is not None and size not in self.sizes:
            raise ValueError(
                f"default_view.size {size!r} is not one of the card's sizes"
            )
        return self


class TableMetricCard(BaseMetricCard):
    type: Literal["table"]
    query: TableMetricCardQuery


MetricCard = Annotated[
    ScalarMetricCard | TableMetricCard,
    Field(discriminator="type"),
]


class FactoryMetrics(BaseModel):
    """The cards a factory declares, as written in its manifest and as stored."""

    model_config = ConfigDict(extra="forbid")

    cards: list[MetricCard] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_card_ids(self) -> Self:
        seen: set[str] = set()
        duplicates: list[str] = []
        for card in self.cards:
            if card.id in seen:
                duplicates.append(card.id)
            seen.add(card.id)
        if duplicates:
            raise ValueError(
                "Duplicate metric card id(s): " + ", ".join(sorted(set(duplicates)))
            )
        return self


class FactorySpecMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["factory_spec"]
    identifier: str
    factory_plugin: FactorySpecPluginMetadata
    inputs: dict[str, Any] = Field(default_factory=dict)
    manifest: dict[str, Any]
    automations: list[FactorySpecAutomationMetadata] = Field(default_factory=list)
    metrics: FactoryMetrics | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class FactoryUnreadableMetricCard(BaseModel):
    """A stored card this release cannot read.

    It keeps the card's place: its id, type and title, so a client draws the
    card where it was placed, and its reads answer `metrics_declaration_invalid`
    with `error`. The card's other declared fields are left out.
    """

    id: str
    type: Literal["metric", "table"]
    title: str
    error: str = Field(..., description="Why the stored card does not load.")


StoredMetricCard = MetricCard | FactoryUnreadableMetricCard

_METRIC_CARD_ADAPTER: TypeAdapter[ScalarMetricCard | TableMetricCard] = TypeAdapter(
    MetricCard
)
# Union tags pydantic puts in an error's location: the card type and the query
# operation. They name no field, so a message leaves them out.
_CARD_UNION_TAGS: Final[frozenset[str]] = frozenset(
    {"metric", "table", "ratio", *get_args(OutcomeAggregation)}
)


def _card_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        location = ".".join(
            str(part) for part in error["loc"] if part not in _CARD_UNION_TAGS
        )
        parts.append(f"{location}: {error['msg']}" if location else error["msg"])
    return "; ".join(parts)


def _unreadable_card(
    raw: object, exc: ValidationError
) -> FactoryUnreadableMetricCard | None:
    card_id = raw.get("id") if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or not isinstance(card_id, str) or not card_id:
        # Without an id no placement can name the card.
        return None
    title = raw.get("title")
    card_type = raw.get("type")
    return FactoryUnreadableMetricCard(
        id=card_id,
        type=card_type if card_type in ("metric", "table") else "metric",
        title=title.strip() if isinstance(title, str) and title.strip() else card_id,
        error=_card_error(exc),
    )


def stored_metric_cards(spec_metadata: dict[str, Any] | None) -> list[StoredMetricCard]:
    """The cards a factory declared, as stored, one by one.

    Rows come from validated manifests, so every card loads unless the row was
    edited by hand or a limit was tightened after it was written. A card that
    does not load comes back as a `FactoryUnreadableMetricCard` in its place,
    so the other cards still read, the factory still lists, and a client keeps
    the card's placement. A repeated id keeps its first card.
    """
    if not spec_metadata:
        return []
    raw = spec_metadata.get("metrics")
    if raw is None:
        manifest = spec_metadata.get("manifest")
        raw = manifest.get("metrics") if isinstance(manifest, dict) else None
    if raw is None:
        return []
    try:
        return list(FactoryMetrics.model_validate(raw).cards)
    except ValidationError:
        pass
    raw_cards = raw.get("cards") if isinstance(raw, dict) else None
    if not isinstance(raw_cards, list):
        return []
    cards: list[StoredMetricCard] = []
    seen: set[str] = set()
    for raw_card in raw_cards:
        try:
            card: StoredMetricCard | None = _METRIC_CARD_ADAPTER.validate_python(
                raw_card
            )
        except ValidationError as exc:
            card = _unreadable_card(raw_card, exc)
        if card is None or card.id in seen:
            continue
        seen.add(card.id)
        cards.append(card)
    return cards


def _read_spec_metadata(factory: "FactoryRow") -> FactorySpecMetadata | None:
    """The factory's stored spec metadata, without metrics that do not load.

    The metrics are left out only when one of their cards does not load;
    `Factory.metric_cards` then carries each card, readable or not. Anything
    else that is wrong in the row is still an error.
    """
    raw = factory.spec_metadata
    if raw is None:
        return None
    try:
        return FactorySpecMetadata.model_validate(raw)
    except ValidationError:
        if "metrics" not in raw:
            raise
        without_metrics = {key: value for key, value in raw.items() if key != "metrics"}
        return FactorySpecMetadata.model_validate(without_metrics)


class Factory(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    spec_identifier: str | None = None
    spec_metadata: FactorySpecMetadata | None = None
    spec_managed: bool = False
    outcome_keys: dict[str, OutcomeKeyDefinition] = Field(default_factory=dict)
    unsupported_outcome_keys: list[UnsupportedOutcomeKey] = Field(
        default_factory=list,
        description=(
            "Stored keys this release cannot read. Their facts stay listable. "
            "Submits and aggregate reads on them are refused."
        ),
    )
    metric_cards: list[StoredMetricCard] = Field(
        default_factory=list,
        description=(
            "Installed factory metric card descriptors ordered by manifest order. "
            "A stored card this release cannot read is listed in its place with "
            "only its id, type, title and error."
        ),
    )
    automation_count: int = Field(
        ..., description="Live (not soft-deleted) automations in this factory"
    )
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @classmethod
    def from_factory(cls, factory: "FactoryRow", automation_count: int) -> Self:
        from openhands.automation.outcome_key_registry import OutcomeKeys

        outcome_keys = OutcomeKeys.read(factory.outcome_keys)
        spec_metadata = _read_spec_metadata(factory)
        metric_cards: list[StoredMetricCard] = []
        if spec_metadata and spec_metadata.metrics:
            metric_cards = list(spec_metadata.metrics.cards)
        elif spec_metadata and "metrics" in (factory.spec_metadata or {}):
            # The stored metrics did not load: list each card, readable or not.
            metric_cards = stored_metric_cards(factory.spec_metadata)
            logger.warning(
                "Factory %s has stored metric cards this release cannot read: %s",
                factory.id,
                "; ".join(
                    f"{card.id} ({card.error})"
                    for card in metric_cards
                    if isinstance(card, FactoryUnreadableMetricCard)
                )
                or "the metrics block does not load",
            )
        return cls(
            id=factory.id,
            name=factory.name,
            description=factory.description,
            spec_identifier=factory.spec_identifier,
            spec_metadata=spec_metadata,
            spec_managed=spec_metadata is not None,
            outcome_keys=outcome_keys.supported,
            unsupported_outcome_keys=outcome_keys.unsupported,
            metric_cards=metric_cards,
            automation_count=automation_count,
            created_at=factory.created_at,
            updated_at=factory.updated_at,
        )


FactoryResponse = Factory


# A card the factory declares ("merged-prs"), a platform card ("platform:runs"),
# or a Canvas sample card ("sample:merged-prs-per-day"). A declared id has no
# colon, so they cannot clash.
PLACED_CARD_ID_PATTERN: Final[str] = (
    r"^(?:(?:platform|sample):)?[a-z0-9]+(?:-[a-z0-9]+)*$"
)
MAX_PAGE_CARDS: Final[int] = 100
MAX_PAGE_CARD_TITLE_LENGTH: Final[int] = 80
# The version column is a 32-bit integer, and a save stores the sent version plus one.
MAX_PAGE_VERSION: Final[int] = 2_147_483_646


class FactoryPagePlacementView(FactoryMetricCardDefaultView):
    """A placed card's view: a declaration's fields, and the title and footer
    someone chose for it."""

    title: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                min_length=1,
                max_length=MAX_PAGE_CARD_TITLE_LENGTH,
            ),
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    footer: Literal["count", "total", "as_of", "none"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


# What a placement's view holds that is not layout. They are saved per placement
# in ``factory_page_card_options``; the layout keeps only ``size``.
PLACEMENT_OPTION_FIELDS: Final[frozenset[str]] = frozenset(
    FactoryPagePlacementView.model_fields
) - {"size"}


class FactoryPagePlacement(BaseModel):
    """One card on a page. ``view`` holds only the settings someone changed.

    It has the fields of a declaration's ``default_view``, plus display fields
    such as ``title`` and ``footer``. ``placement_id`` tells two placements of one
    card apart. It has the shape of a card id, so a placement saved without one
    is known by its ``card_id``.
    """

    model_config = ConfigDict(extra="forbid")

    # 64 for a declared id, 9 more for the longest prefix (`platform:`).
    card_id: str = Field(..., max_length=73, pattern=PLACED_CARD_ID_PATTERN)
    placement_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=73,
        pattern=PLACED_CARD_ID_PATTERN,
        exclude_if=lambda value: value is None,
    )
    view: FactoryPagePlacementView = Field(
        default_factory=FactoryPagePlacementView,
        description=(
            "`size` is the layout's. Every other field is deprecated here: it is "
            "a card option, saved per placement through `PATCH .../card-options/"
            "{placement_id}`. A layout save still accepts them, for older "
            "clients: one sent with a value is saved as the placement's option, "
            "one sent as null clears it, and one left out keeps the saved option. "
            "A read returns the saved options in `view`."
        ),
    )

    @property
    def key(self) -> str:
        return self.placement_id or self.card_id


class FactoryPageUpdate(BaseModel):
    """The whole layout, in order. ``cards: null`` goes back to the default."""

    model_config = ConfigDict(extra="forbid")

    cards: list[FactoryPagePlacement] | None = Field(..., max_length=MAX_PAGE_CARDS)
    version: int = Field(
        ...,
        ge=0,
        le=MAX_PAGE_VERSION,
        description="The version this edit started from",
    )

    @field_validator("cards")
    @classmethod
    def each_placement_once(
        cls, value: list[FactoryPagePlacement] | None
    ) -> list[FactoryPagePlacement] | None:
        ids = [card.key for card in value or []]
        if len(ids) != len(set(ids)):
            raise ValueError("a placement id can be used only once on a page")
        return value


class FactoryPage(BaseModel):
    """The factory's page. ``cards`` is null until someone saves a layout.

    The placements are returned as stored, so a setting this release no longer
    knows does not fail the read. The caller skips what it cannot draw.
    """

    id: str = "default"
    name: str = "Default"
    cards: list[dict[str, Any]] | None
    version: int = Field(..., description="0 until the first save")


class FactoryListResponse(BaseModel):
    factories: list[Factory]
    total: int


class FactoryLookupItem(BaseModel):
    id: uuid.UUID
    org_id: uuid.UUID


class FactoryLookupResponse(BaseModel):
    """The factory ids that exist, for Enterprise's service-key lookup."""

    factories: list[FactoryLookupItem]


class AllHandsLookupResponse(BaseModel):
    """Whether members may follow up on a run's conversation, for Enterprise."""

    enabled: bool = Field(
        description=(
            "The run belongs to a live automation of the org that runs as a "
            "service account and has All Hands Mode on."
        )
    )
    run_as_user_id: uuid.UUID | None = Field(
        default=None,
        description="The service account the automation runs as, when enabled.",
    )
    run_active: bool = Field(
        default=False,
        description=(
            "The run is still pending or running, so its runner still drives "
            "the conversation."
        ),
    )


class AutomationTagCount(BaseModel):
    tag: str
    count: int = Field(..., description="Live automations carrying this tag")


class AutomationTagsResponse(BaseModel):
    """The org's tags, most-used first, for a list filter."""

    tags: list[AutomationTagCount]


class UsageResponse(BaseModel):
    """Totals across every organization, for the OpenHands server's usage report."""

    automations: int = Field(
        ..., description="Live (not soft-deleted) automations in every org"
    )


class CreateAutomationDraftRequest(BaseModel):
    """Create a server-backed automation setup draft."""

    model_config = ConfigDict(extra="forbid")

    endpoint: DraftEndpoint
    draft: dict[str, Any] = Field(default_factory=dict)
    name: str | None = Field(default=None, min_length=1, max_length=500)
    source_automation_id: uuid.UUID | None = None


class UpdateAutomationDraftRequest(BaseModel):
    """Partially update a server-backed automation setup draft."""

    model_config = ConfigDict(extra="forbid")

    endpoint: DraftEndpoint | None = None
    draft: dict[str, Any] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=500)


class AutomationDraftResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    org_id: uuid.UUID
    endpoint: DraftEndpoint
    name: str | None
    draft: dict[str, Any] = Field(validation_alias="draft_body")
    validation_errors: list[dict[str, Any]] | None = None
    dispatchable: bool
    source_automation_id: uuid.UUID | None = None
    materialized_automation_id: uuid.UUID | None = None
    last_test_run_id: uuid.UUID | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class AutomationDraftListResponse(BaseModel):
    drafts: list[AutomationDraftResponse]
    total: int


class DraftDispatchRequest(BaseModel):
    """Optional body for dispatching a draft as a test run.

    ``event_payload`` lets an authenticated user supply a synthetic webhook
    payload for event-triggered draft automations, bypassing signature
    verification — the caller is already authenticated, so the payload is
    trusted as test input rather than a real delivery.
    """

    model_config = ConfigDict(extra="forbid")

    event_payload: dict[str, Any] | None = None


# --- Run schemas ---


class RunCompleteRequest(BaseModel):
    """Payload sent by the SDK's OpenHandsCloudWorkspace on context manager exit."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["COMPLETED", "FAILED"]
    run_id: str | None = None
    conversation_id: str | None = None
    error: str | ConversationErrorEvent | dict[str, Any] | None = None
    cost: float | None = None
    blocking_factor: dict[str, Any] | None = None
    task_outcome: dict[str, Any] | None = None

    @field_validator("error", mode="before")
    @classmethod
    def parse_sdk_conversation_error(cls, value: Any) -> Any:
        """Coerce typed SDK callback errors while preserving legacy payloads."""
        if not isinstance(value, dict):
            return value
        try:
            return ConversationErrorEvent.model_validate(value)
        except ValueError:
            return value


class RunPhaseRequest(BaseModel):
    """Live progress phase reported by the automation entrypoint."""

    model_config = ConfigDict(extra="forbid")

    phase: str = Field(..., min_length=1, max_length=200)

    @field_validator("phase", mode="before")
    @classmethod
    def normalize_phase(cls, v: Any) -> Any:
        if not isinstance(v, str):
            return v
        # Collapse control chars/newlines and runs of whitespace; strip ends.
        return " ".join(_PHASE_CONTROL_CHARS_RE.sub(" ", v).split())


class PoolWait(BaseModel):
    """A read-time signal. Only managers can see organization-wide usage."""

    name: str | None = None
    running_count: int | None = None
    max_concurrent_runs: int | None = None


class AutomationRunResponse(BaseModel):
    """Response for a single automation run."""

    id: uuid.UUID
    automation_id: uuid.UUID
    status: RunStatus
    trigger_source: str | None = None
    triggered_by_user_id: uuid.UUID | None = None
    error_detail: str | None
    status_detail: dict[str, Any] | None = None
    current_phase: str | None = None
    pool_wait: PoolWait | None = None
    # Set only while a run blocked by a transient limit waits to be retried.
    deferred_until: UtcDatetime | None = None
    conversation_id: str | None
    cost: float | None = None
    # The cap the run was created with; null for an uncapped run.
    max_budget_per_run: float | None = None
    timeout_at: UtcDatetime | None
    sandbox_id: str | None
    bash_command_id: str | None = None
    observability_associations: dict[str, Any] | None = None
    run_metadata: dict[str, Any] | None = None
    resolved_runtime: dict[str, Any] | None = None
    created_at: UtcDatetime
    started_at: UtcDatetime | None
    completed_at: UtcDatetime | None

    model_config = {"from_attributes": True}


class AutomationRunListResponse(BaseModel):
    """Response for listing automation runs (Phase 1b)."""

    runs: list[AutomationRunResponse]
    total: int
    # Lifetime run counts by status, unaffected by pagination. Sparse: only
    # statuses with at least one run appear, so a missing key means zero.
    status_counts: dict[RunStatus, int] = Field(default_factory=dict)


class ChangeRunAsRequest(BaseModel):
    """Make an automation run as a service account, or as the caller."""

    model_config = ConfigDict(extra="forbid")

    to: Literal["service", "self"]
    service_account_id: uuid.UUID | None = Field(
        default=None,
        description="Required when `to` is `service`; not allowed otherwise.",
    )

    @model_validator(mode="after")
    def _service_account_matches_target(self) -> "ChangeRunAsRequest":
        if (self.to == "service") != (self.service_account_id is not None):
            raise ValueError(
                "service_account_id is required when to is 'service' and "
                "not allowed when to is 'self'"
            )
        return self


class AutomationChangeResponse(BaseModel):
    """One audited change to an automation (field names only, no values)."""

    id: uuid.UUID
    actor_user_id: uuid.UUID | None
    actor_kind: Literal["user", "service", "git_sync", "system"]
    action: str
    changed_fields: list[str]
    created_at: UtcDatetime

    model_config = {"from_attributes": True}


class AutomationChangeListResponse(BaseModel):
    """Response for listing an automation's changes."""

    changes: list[AutomationChangeResponse]
    total: int


# --- Capability and Preflight Schemas ---


class _SetupContractModel(BaseModel):
    """Base for the extension-owned setup contract, which is camelCase.

    The rest of this service is snake_case. These two endpoints answer a
    contract authored in OpenHands/extensions, whose catalog, schema and
    TypeScript types are camelCase throughout.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class CronCapabilities(_SetupContractModel):
    """Deployment constraints on cron triggers."""

    min_interval_seconds: int = Field(
        ...,
        description="Shortest gap between fire times this deployment can honour",
    )
    timezones: list[str] = Field(..., description="Accepted IANA timezone names")


class EventCapabilities(_SetupContractModel):
    """Deployment constraints on event triggers."""

    filter_language: Literal["jmespath"] = "jmespath"
    filter_functions: list[str] = Field(
        ..., description="Functions a filter expression may call"
    )


class TriggerCapabilities(_SetupContractModel):
    """Per-trigger-kind constraints. A kind is present only when supported."""

    cron: CronCapabilities | None = None
    event: EventCapabilities | None = None


class EventOption(_SetupContractModel):
    """Human-readable metadata for a key accepted by an event trigger."""

    key: str
    label: str
    group: str
    kind: Literal["event", "pattern"]


class CapabilitiesResponse(_SetupContractModel):
    """What this deployment supports, discovered before a setup form renders."""

    ready: bool = Field(..., description="Whether the service can accept new work")
    max_automation_timeout_seconds: int = Field(
        ...,
        description="Maximum timeout the service accepts for an automation run",
    )
    trigger_kinds: list[str]
    event_sources: list[str]
    event_types: list[str] = Field(
        ...,
        description=(
            "Event key patterns matched with the same wildcard syntax a "
            "trigger's 'on' field uses. Only sources publishing a known "
            "catalog contribute; a custom webhook's keys come from its own "
            "event_key_expr. Kept to GitHub's patterns for older clients; "
            "eventTypesBySource covers every source."
        ),
    )
    event_types_by_source: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "Event key patterns per offered event source, for each source "
            "that publishes a catalog. A source missing here accepts any key."
        ),
    )
    event_options_by_source: dict[str, list[EventOption]] = Field(
        default_factory=dict,
        description="Display metadata for known event keys, scoped to offered sources.",
    )
    triggers: TriggerCapabilities
    features: list[str]
    repo_providers: list[str] = Field(
        default_factory=list,
        description=(
            "Git providers whose repositories a run clones with the user's "
            "token, as RepoSource provider names (github, gitlab, ...)."
        ),
    )


class DraftValidationError(_SetupContractModel):
    """A single problem with a draft, addressed to the field that caused it."""

    field: str | None = Field(
        ...,
        description=(
            "Dotted path into the draft, e.g. 'trigger.schedule' or "
            "'repos[0].url'. Null when the problem spans the whole draft."
        ),
    )
    code: str
    message: str


class ValidateDraftRequest(_SetupContractModel):
    """Request to validate a draft automation without creating it."""

    model_config = ConfigDict(extra="forbid")

    endpoint: Literal["/v1", "/v1/preset/prompt", "/v1/preset/plugin"] = Field(
        ...,
        description=(
            "Creation endpoint the draft will be sent to. '/v1' is the raw path, "
            "which an entry shipping its own tarball uses."
        ),
    )
    draft: dict[str, Any] = Field(
        ..., description="The request body that would be sent to that endpoint"
    )
    automation_id: str | None = Field(
        default=None,
        max_length=255,
        description="Catalog entry the draft came from, logged for correlation only",
    )
    sample_event: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Raw provider payload to test an event trigger against, as the "
            "webhook endpoint would receive it."
        ),
    )


class ValidateDraftResponse(_SetupContractModel):
    """Outcome of validating a draft. An invalid draft is still a 200."""

    valid: bool
    errors: list[DraftValidationError] = Field(default_factory=list)
    sample_event_matched: bool | None = Field(
        default=None,
        description=(
            "Whether the sample event would fire this trigger. Null when no "
            "sample event was supplied or the trigger is not event-based."
        ),
    )
