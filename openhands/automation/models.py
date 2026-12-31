"""SQLAlchemy ORM models for the automations service."""

import enum
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from openhands.automation.outcome_values import (
    OutcomeGrain,
    OutcomeKind,
    OutcomeReporting,
    OutcomeShape,
)
from openhands.automation.providers import DEFAULT_VERIFIER as DEFAULT_SIGNATURE_SCHEME
from openhands.automation.utils import utcnow


class Base(DeclarativeBase):
    pass


class UploadStatus(enum.Enum):
    """Status of a tarball upload."""

    UPLOADING = "UPLOADING"  # Upload in progress
    COMPLETED = "COMPLETED"  # Upload successful
    FAILED = "FAILED"  # Upload failed (e.g., size limit exceeded)


class AutomationRunStatus(enum.Enum):
    """Status of an automation run."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    SKIPPED = "SKIPPED"


class AutomationState(StrEnum):
    """State of an automation definition."""

    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    DRAFT = "DRAFT"


class AutomationRunAsKind(StrEnum):
    """What kind of identity an automation runs as (``Automation.user_id``)."""

    USER = "user"
    SERVICE = "service"


class AutomationVisibility(StrEnum):
    """Who in the organization can see an automation."""

    ORGANIZATION = "organization"
    # Only the person it runs as, and holders of ``manage_automations``.
    PRIVATE = "private"


class AutomationChangeActorKind(StrEnum):
    """Who made a recorded change to an automation."""

    USER = "user"
    SERVICE = "service"
    GIT_SYNC = "git_sync"
    # The service itself: the scheduler, the watchdog, the unhealthy check.
    SYSTEM = "system"


class ConcurrencyPool(Base):
    """A shared cap on concurrent runs for automations assigned to it."""

    __tablename__ = "concurrency_pools"
    __table_args__ = (
        CheckConstraint(
            "max_concurrent_runs > 0",
            name="ck_concurrency_pools_max_concurrent_runs_positive",
        ),
        UniqueConstraint("org_id", "name", name="uq_concurrency_pools_org_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    max_concurrent_runs: Mapped[int] = mapped_column(Integer, nullable=False)


class Factory(Base):
    """A named group of automations.

    Other services keep a factory's ``id`` as a plain reference with no foreign
    key, because their data lives in other databases, so an id is never reused.
    """

    __tablename__ = "factories"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    spec_identifier: Mapped[str | None] = mapped_column(String(255), nullable=True)
    spec_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # key -> {"type": ...}; the object leaves room for more fields per key.
    outcome_keys: Mapped[dict[str, dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    @property
    def outcome_key_types(self) -> dict[str, str]:
        return {
            key: spec["type"]
            for key, spec in (self.outcome_keys or {}).items()
            if isinstance(spec, dict) and "type" in spec
        }

    def outcome_contract(
        self, key: str
    ) -> tuple[OutcomeKind, OutcomeReporting, OutcomeGrain | None]:
        """What the key's number means, how it is reported, and its period grain."""
        spec = (self.outcome_keys or {}).get(key, {})
        return (
            spec.get("kind", "flow"),
            spec.get("reporting", "events"),
            spec.get("grain"),
        )

    def outcome_shape(
        self, key: str
    ) -> tuple[OutcomeShape | None, list[dict[str, Any]] | None]:
        """The named shape of a json key and its table columns, if declared."""
        spec = (self.outcome_keys or {}).get(key, {})
        return spec.get("shape"), spec.get("columns")


Index(
    "ix_factories_spec_identifier",
    Factory.org_id,
    Factory.spec_identifier,
    unique=True,
)


class FactoryPage(Base):
    """The saved layout of one page of a factory. No row means nobody saved it."""

    __tablename__ = "factory_pages"

    factory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("factories.id", ondelete="CASCADE"), primary_key=True
    )
    page_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    # NULL: never arranged, or reset. []: emptied on purpose.
    cards: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )


class FactoryPageCardOptions(Base):
    """The settings someone changed on one placement of a card on a factory page.

    A placement is known by its ``placement_id``, or by its ``card_id`` when the
    layout gave it none. ``options`` holds only what was changed, and a placement
    nobody changed has no row.
    """

    __tablename__ = "factory_page_card_options"

    factory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("factories.id", ondelete="CASCADE"), primary_key=True
    )
    page_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    placement_id: Mapped[str] = mapped_column(String(73), primary_key=True)
    # Kept so a card a spec update removed can take its options with it.
    card_id: Mapped[str] = mapped_column(String(73), nullable=False)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )


class Automation(Base):
    """An automation definition: what to run and when to trigger it."""

    __tablename__ = "automations"
    __table_args__ = (
        Index(
            "ix_automations_factory_spec_automation_key",
            "factory_id",
            "factory_spec_automation_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # SERVICE: user_id is a service account of the org. Managers (not the
    # service account itself) may then edit and enable the automation.
    run_as_kind: Mapped[AutomationRunAsKind] = mapped_column(
        Enum(AutomationRunAsKind, native_enum=False, length=16),
        nullable=False,
        default=AutomationRunAsKind.USER,
        server_default=AutomationRunAsKind.USER.name,  # ORM stores member names
    )
    # The person who created the automation. Set once on create; a run-as
    # change keeps it. Every create path sets it; the default (the run-as user)
    # is right for an automation created to run as its creator.
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        nullable=False,
        default=lambda ctx: ctx.get_current_parameters()["user_id"],
    )
    # Always ORGANIZATION for an automation that runs as a service account.
    visibility: Mapped[AutomationVisibility] = mapped_column(
        Enum(AutomationVisibility, native_enum=False, length=16),
        nullable=False,
        default=AutomationVisibility.ORGANIZATION,
        server_default=AutomationVisibility.ORGANIZATION.name,  # member names
    )
    # Every member of the organization may send follow-up messages to the
    # conversations its runs start. Only for an automation that runs as a
    # service account, which then stores keep_alive=True.
    all_hands_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    telemetry_distinct_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )

    # Optional prompt (set when created via preset endpoints)
    prompt: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Preset-specific metadata (populated by preset endpoints; NULL for custom
    # SDK automations).
    # Uses generic JSON type for cross-database compatibility (PostgreSQL + SQLite)
    preset_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Model profile name to use for automation runs.
    # None is only used for legacy/local fallback.
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Profile IDs belong to the configured Agent Server, not to this database.
    agent_profile_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    # Hard ceiling in USD on the accumulated LLM cost of each run's fresh
    # conversation. NULL means no cap. The agent server checks it after every
    # agent step, so the final step can overshoot.
    max_budget_per_run: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Executable plugin-backed automation spec. When set, the dispatcher fetches
    # the plugin source at run time and packages it as the run tarball.
    plugin_spec: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Trigger config — for MVP, only cron is supported.
    # Uses generic JSON type for cross-database compatibility (PostgreSQL + SQLite)
    trigger: Mapped[dict] = mapped_column(JSON, nullable=False)

    # Optional high-cardinality trace associations. Keys are observability
    # metadata names; values are JMESPath expressions evaluated against the
    # triggering event payload when an event run is created.
    observability_associations: Mapped[dict[str, str] | None] = mapped_column(
        JSON, nullable=True
    )
    outcome_parsers: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    outcome_stream_name: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # User-facing labels for grouping and filtering, normalized by tags.py.
    # Never NULL, so the tag facet query can expand every row.
    tags: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )

    # The factory this automation belongs to. NULL means none. The database
    # clears it when the factory row is deleted.
    factory_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("factories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # The concurrency pool this automation belongs to. NULL means no pool. The
    # database clears it when the pool row is deleted.
    concurrency_pool_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("concurrency_pools.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    factory_spec_automation_key: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )
    factory_spec_metadata: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )

    # Path to SDK code tarball (e.g., S3 or GCS URL)
    tarball_path: Mapped[str] = mapped_column(Text, nullable=False)

    # Relative path inside tarball to setup script (e.g., setup.sh)
    setup_script_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Command to execute the automation (e.g., "uv run script.py")
    entrypoint: Mapped[str] = mapped_column(Text, nullable=False)

    # Maximum execution time in seconds (None = use system default)
    timeout: Mapped[int | None] = mapped_column(nullable=True)

    # If True, the automation service leaves the sandbox for the runtime TTL
    # reaper instead of explicitly deleting it after a terminal run. Null/False
    # means the automation service owns explicit cleanup.
    keep_alive: Mapped[bool | None] = mapped_column(default=None, nullable=True)

    # Deprecated: use state instead. Kept for backwards
    # compatibility; only ACTIVE rows have enabled=True. Will be removed in a
    # future release.
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)

    state: Mapped[AutomationState] = mapped_column(
        Enum(AutomationState, native_enum=False, length=20),
        nullable=False,
        default=AutomationState.ACTIVE,
        server_default=AutomationState.ACTIVE.value,
        index=True,
    )

    # Current disabled-state metadata. AutomationDisableEvent keeps history.
    disabled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    disabled_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    disabled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Soft delete timestamp (NULL = not deleted)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Last time the scheduler fired this automation
    last_triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Last time the scheduler polled/checked this automation
    last_polled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Every created_at in this module is written from Python (utcnow, with
    # microseconds); CURRENT_TIMESTAMP is only the fallback for raw SQL. SQLite
    # stores the server default in whole seconds, so same-second rows would tie
    # in newest-first lists and compare wrongly against another table's
    # created_at (e.g. runs vs. the last disable event in utils/unhealthy.py).
    # Keep one clock for all of them.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    # Relationship to runs
    runs: Mapped[list["AutomationRun"]] = relationship(
        "AutomationRun", back_populates="automation", cascade="all, delete-orphan"
    )
    disable_events: Mapped[list["AutomationDisableEvent"]] = relationship(
        "AutomationDisableEvent",
        back_populates="automation",
        cascade="all, delete-orphan",
    )


class AutomationOutcomeValue(Base):
    """One typed automation outcome value submitted by a run or agent."""

    __tablename__ = "automation_outcome_values"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    factory_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    automation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="agent", server_default="agent"
    )
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    stream_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    value_type: Mapped[str] = mapped_column(String(20), nullable=False)
    numeric_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    text_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    boolean_value: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    datetime_value: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    json_value: Mapped[Any | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    # When the fact counts: the start of its period (totals), the time it
    # happened, or created_at. Reads bucket and filter on this, not created_at.
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda context: context.get_current_parameters()["created_at"],
        nullable=False,
    )
    # Facts with the same key and dedupe_key are one fact. Null never matches.
    dedupe_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # A later total replaces an earlier one only with the same automation,
    # period and dimensions. Stored with sorted keys so equal sets compare equal.
    dimensions: Mapped[dict[str, str] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "source IN ('agent', 'user', 'platform')", name="outcome_source"
        ),
        CheckConstraint(
            "length(key) BETWEEN 1 AND 100 AND "
            "trim(key, 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            "0123456789_.-') = ''",
            name="outcome_key",
        ),
        CheckConstraint(
            "stream_name IS NULL OR (length(stream_name) BETWEEN 1 AND 50 AND "
            "stream_name NOT LIKE '-%' AND stream_name NOT LIKE '%-' AND "
            "stream_name NOT LIKE '%--%' AND "
            "trim(stream_name, 'abcdefghijklmnopqrstuvwxyz0123456789-') = '')",
            name="outcome_stream_name",
        ),
        CheckConstraint(
            " OR ".join(
                f"(value_type = '{kind}' AND "
                + " AND ".join(
                    f"{column} IS {'NOT ' if column == selected else ''}NULL"
                    for column in (
                        "numeric_value",
                        "text_value",
                        "boolean_value",
                        "datetime_value",
                        "json_value",
                    )
                )
                + ")"
                for kind, selected in (
                    ("number", "numeric_value"),
                    ("string", "text_value"),
                    ("boolean", "boolean_value"),
                    ("datetime", "datetime_value"),
                    ("json", "json_value"),
                )
            ),
            name="outcome_typed_value",
        ),
        Index("ix_outcomes_factory_key_created", "factory_id", "key", "created_at"),
        Index(
            "ix_outcomes_factory_key_stream_created",
            "factory_id",
            "key",
            "stream_name",
            "created_at",
        ),
        Index("ix_outcomes_org_factory_created", "org_id", "factory_id", "created_at"),
        Index(
            "ix_outcomes_factory_automation_created",
            "factory_id",
            "automation_id",
            "created_at",
        ),
        Index("ix_outcomes_run_id", "run_id"),
        Index(
            "ix_outcomes_factory_key_effective",
            "factory_id",
            "key",
            "effective_at",
        ),
        Index(
            "ux_outcomes_dedupe_key",
            "factory_id",
            "key",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
            sqlite_where=text("dedupe_key IS NOT NULL"),
        ),
    )


class AutomationRun(Base):
    """A single execution of an automation.

    This table doubles as the event queue — the poller picks up PENDING rows
    and dispatches them to SaaS for execution.
    """

    __tablename__ = "automation_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    automation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    telemetry_distinct_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )

    status: Mapped[AutomationRunStatus] = mapped_column(
        Enum(AutomationRunStatus, native_enum=False, length=20),
        nullable=False,
        default=AutomationRunStatus.PENDING,
    )

    # Error details if status is FAILED
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Structured current/last run lifecycle detail. Unlike error_detail, this
    # can describe non-terminal transient infrastructure issues while the run
    # remains PENDING/RUNNING.
    status_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # Human-readable live progress phase ("Cloning repositories", tool-call
    # summaries, ...) written by the dispatcher and by the run's entrypoint
    # via POST /v1/runs/{id}/phase. Only written while PENDING/RUNNING, and
    # deliberately never cleared on completion (unlike status_detail) — the
    # UI renders it only for in-flight runs.
    current_phase: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # Conversation created by the SDK script (set by completion callback)
    conversation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Accumulated LLM cost in USD (set by completion callback).
    # NULL means "unknown" — e.g. runs that predate cost tracking, or that were
    # force-terminated by the watchdog / cancelled so no callback ever fired.
    cost: Mapped[float | None] = mapped_column(Float, nullable=True)

    # The automation's max_budget_per_run when the run was created, so a PATCH
    # while the run waits for dispatch cannot change or drop the cap it runs
    # with. NULL means the run is uncapped.
    max_budget_per_run: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Pre-computed deadline: started_at + max_duration. Set when transitioning
    # to RUNNING, used by the staleness watchdog for efficient indexed queries.
    timeout_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # The sandbox ID used for execution (for status verification)
    sandbox_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # True when the sandbox may hold other conversations (the run's Agent
    # Profile asks for a new workspace in an existing sandbox). The service
    # then never deletes or pauses it for this run. Null for every other run.
    sandbox_shared: Mapped[bool | None] = mapped_column(default=None, nullable=True)

    # The external subject this run is about (a Slack thread, a PR). Finds the
    # sandbox holding the conversation; the conversation id itself is derived.
    subject_key: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # When this run stopped being the subject's routing target -- its sandbox
    # was deleted, or a turn could not reach it. The key itself stays for the
    # historical record, so lookups filter on this instead of on its absence.
    subject_released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # When the janitor should delete this run's sandbox. Stamped on the
    # terminal transition instead of deleting at once when the service runs
    # with a cleanup delay; the sandbox is paused meanwhile so the run's
    # conversation can be resumed. NULL when cleanup was immediate or is done.
    sandbox_cleanup_due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # When a run blocked by a transient limit (org concurrency cap, daily
    # sandbox quota) may be dispatched again. NULL on every other run. A
    # deferred run stays PENDING with this set in the future; the dispatch poll
    # skips it until the timestamp passes. Cleared when the run is claimed.
    deferred_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # How many times this run has been deferred by a transient limit. Drives
    # the bounded exponential backoff between deferrals. Reset to 0 on the
    # RUNNING transition would lose it, so it lives on the row, not in
    # status_detail (which is cleared when the run starts).
    deferral_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # The agent-server BashCommand id for this run's dispatched bash chain.
    # Stored so the verifier can filter BashOutput events by this specific
    # command and avoid sampling output from concurrent bash activity on a
    # shared agent server (e.g., the agent's TerminalTool or other runs in
    # local mode). Set immediately after `_start_bash` returns.
    bash_command_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # How this run was created: manual, cron, event, or null for legacy rows.
    trigger_source: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )

    # The person who started a manual run. Null for cron and event runs, and
    # for runs from before it was recorded.
    triggered_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    # Integration event row that created this run, for event-triggered runs.
    trigger_event_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("integration_events.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Serialized Laminar span context captured from the triggering event, so the
    # asynchronous dispatcher can continue the same trace when it picks up the run.
    observability_parent_span_context: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )

    # Evaluated high-cardinality observability associations for this run. These
    # are attached once to the run-created span for trace searchability.
    observability_associations: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )

    # Event payload for event-triggered runs (JSON)
    # Contains the webhook payload that triggered this run.
    # For GitHub events: model_dump() of the parsed Pydantic event
    # For custom webhooks: the raw payload dict
    # Uses generic JSON type for cross-database compatibility (PostgreSQL + SQLite)
    event_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Additional metadata captured during run execution.
    # For preset automations this may include the semantic task outcome parsed
    # from the final conversation action.
    run_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Runtime attributes resolved during dispatch, such as mutable plugin refs
    # pinned to commit SHAs and the manifest used for this specific run.
    resolved_runtime: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationship back to automation
    automation: Mapped["Automation"] = relationship("Automation", back_populates="runs")

    __table_args__ = (
        # Partial index for efficient PENDING polling.
        # This service uses PostgreSQL exclusively in all environments.
        Index(
            "ix_automation_runs_pending",
            "created_at",
            postgresql_where=(status == AutomationRunStatus.PENDING),
        ),
        Index("ix_automation_runs_status", "status"),
        # Partial: NULL on nearly every row (only limit-deferred runs stamp it),
        # so a full index would be almost all NULLs.
        Index(
            "ix_automation_runs_deferred_until",
            "deferred_until",
            postgresql_where=(deferred_until.isnot(None)),
            sqlite_where=(deferred_until.isnot(None)),
        ),
        Index("ix_automation_runs_status_created_at", "status", "created_at"),
        Index("ix_automation_runs_status_timeout_at", "status", "timeout_at"),
        Index("ix_automation_runs_status_trigger_source", "status", "trigger_source"),
        # Partial: only live subjects are ever looked up, and only
        # `continue_conversation` runs set one.
        Index(
            "ix_automation_runs_subject",
            "automation_id",
            "subject_key",
            "created_at",
            postgresql_where=(subject_key.isnot(None))
            & (subject_released_at.is_(None)),
            sqlite_where=(subject_key.isnot(None)) & (subject_released_at.is_(None)),
        ),
        # Partial: NULL on nearly every row (immediate cleanup never stamps,
        # and the sweep clears it), so a full index would be almost all NULLs.
        Index(
            "ix_automation_runs_sandbox_cleanup_due",
            "sandbox_cleanup_due_at",
            postgresql_where=(sandbox_cleanup_due_at.isnot(None)),
            sqlite_where=(sandbox_cleanup_due_at.isnot(None)),
        ),
    )


class AutomationDraft(Base):
    """Editable automation setup state, including incomplete form drafts."""

    __tablename__ = "automation_drafts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)

    # Creation endpoint this draft body targets: /v1, /v1/preset/prompt, etc.
    endpoint: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Partial request body owned by the setup UI. It may be incomplete and is
    # only promoted to an Automation after full endpoint-schema validation.
    draft_body: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    validation_errors: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    dispatchable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    source_automation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("automations.id", ondelete="SET NULL"), nullable=True
    )
    materialized_automation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("automations.id", ondelete="SET NULL"), nullable=True
    )
    last_test_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("automation_runs.id", ondelete="SET NULL"), nullable=True
    )

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    __table_args__ = (
        Index("ix_automation_drafts_org_updated_at", "org_id", "updated_at"),
        Index("ix_automation_drafts_org_deleted_at", "org_id", "deleted_at"),
        Index("ix_automation_drafts_source_automation_id", "source_automation_id"),
        Index(
            "ix_automation_drafts_materialized_automation_id",
            "materialized_automation_id",
        ),
        Index("ix_automation_drafts_last_test_run_id", "last_test_run_id"),
    )


class AutomationDisableEvent(Base):
    """Historical record of an automation being disabled."""

    __tablename__ = "automation_disable_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    automation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("automation_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
        index=True,
    )

    automation: Mapped["Automation"] = relationship(
        "Automation",
        back_populates="disable_events",
    )
    run: Mapped["AutomationRun | None"] = relationship("AutomationRun")


class AutomationChangeEvent(Base):
    """Audit record of who changed an automation and which fields.

    Holds field NAMES only, never values, so a prompt, secret or URL cannot
    leak through the audit trail. One row per automation per transaction,
    written by the ``before_flush`` hook in ``utils/change_events.py``: every
    ORM insert, update and soft delete is recorded, with no call at the write
    site. Core ``update(Automation)`` statements bypass the hook; the two that
    disable an automation call ``record_core_disable``.

    ``automation_id`` has no foreign key, so a row outlives its automation.
    ``org_id`` is copied from the automation, so reads stay org-scoped without
    a join.

    A row is also what the enterprise Audit Log is fed from: it stays
    ``audit_pending`` until ``audit_forwarder.py`` has sent it there.
    """

    __tablename__ = "automation_change_events"
    __table_args__ = (
        Index(
            "ix_automation_change_events_automation_created",
            "automation_id",
            "created_at",
        ),
        # Partial on PostgreSQL: a row is pending only until the Audit Log
        # has it.
        Index(
            "ix_automation_change_events_audit_pending",
            "created_at",
            postgresql_where=text("audit_pending"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    automation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # NULL for Git sync, which has no acting user.
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    actor_kind: Mapped[AutomationChangeActorKind] = mapped_column(
        Enum(AutomationChangeActorKind, native_enum=False, length=16),
        nullable=False,
    )
    # create | update | enable | disable | run_as_change | delete, git_sync_ prefixed
    # for Git sync, or the label a session set (utils/change_events.py)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    changed_fields: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    # True until the enterprise Audit Log has this change. Never set for a row
    # from before the forwarding existed, or for a draft's test-run automation.
    audit_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Each flush sets its own microsecond value, so a create and an update in
    # the same second still list newest first (see Automation.created_at).
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )


class TarballUpload(Base):
    """A tarball upload for automation code.

    Stores metadata about uploaded tarballs. The actual file content
    is stored in GCS at the path specified in storage_path.
    """

    __tablename__ = "tarball_uploads"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)

    # User-provided metadata
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Upload status
    status: Mapped[UploadStatus] = mapped_column(
        Enum(UploadStatus, native_enum=False, length=20),
        nullable=False,
        default=UploadStatus.UPLOADING,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # File metadata
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    # Soft delete
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )


class CustomWebhook(Base):
    """A custom webhook integration for an organization.

    Note: Built-in integrations (github) don't use this table.
    This is only for custom/generic webhook sources where users configure
    their own webhook URLs and secrets.

    The event_key_expr field specifies a JMESPath expression to extract the
    event identifier from the incoming payload. Examples:
    - "type" -> payload["type"]
    - "event.type" -> payload["event"]["type"]
    - "type || event.name" -> try payload["type"], then payload["event"]["name"]

    The signature_header field specifies which HTTP header contains the HMAC
    signature. Different providers use different headers:
    - Stripe: "Stripe-Signature"
    - Slack: "X-Slack-Signature"
    - Generic: "X-Signature-256" (default)

    The event_id_header field names the HTTP header carrying the provider's own
    delivery id, used to drop redeliveries. Alternatively, event_id_expr extracts
    an ID from the verified body. With neither configured, events are recorded
    and routed but never deduplicated. admission_expr optionally rejects a
    verified delivery before storage; acknowledgement selects a fixed response.
    """

    __tablename__ = "custom_webhooks"

    # Primary key for the custom webhook record
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)

    # Organization that owns this webhook integration
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)

    # Human-readable display name (e.g., "Stripe Production", "Slack Alerts")
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Webhook source identifier used in URL routing and trigger matching.
    # Must be unique per org. Forms part of the webhook endpoint URL:
    # POST /v1/events/{org_id}/{source}
    source: Mapped[str] = mapped_column(String(100), nullable=False)

    # Shared secret for HMAC-SHA256 signature verification.
    # The webhook provider signs payloads with this secret; we verify
    # the signature to ensure authenticity and integrity.
    webhook_secret: Mapped[str] = mapped_column(String(255), nullable=False)

    # Whether this webhook integration is active. Disabled webhooks
    # reject incoming events with 404 (as if the source doesn't exist).
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)

    # JMESPath expression to extract the event type identifier from the
    # incoming payload. The extracted value is matched against the trigger's
    # `on` patterns. Default "type" works for many webhooks (e.g., Stripe
    # sends {"type": "payment.completed", ...}). Supports JMESPath
    # alternatives: "type || event.name" tries multiple paths in order.
    event_key_expr: Mapped[str] = mapped_column(
        String(500), nullable=False, default="type"
    )

    # HTTP header name containing the HMAC signature. Different providers
    # use different headers (e.g., Stripe: "Stripe-Signature",
    # Slack: "X-Slack-Signature"). Defaults to "X-Signature-256".
    signature_header: Mapped[str] = mapped_column(
        String(100), nullable=False, default="X-Signature-256"
    )

    # Names a verifier in `providers.VERIFIERS`. Nullable because a PATCH may
    # clear it; NULL reads as the default.
    signature_scheme: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
        default=DEFAULT_SIGNATURE_SCHEME,
        server_default=DEFAULT_SIGNATURE_SCHEME,
    )

    # HTTP header naming the provider's own delivery id, used to drop
    # redeliveries (e.g. GitHub's "X-GitHub-Delivery"). Without this or a body-ID
    # expression, events are recorded and routed but never deduplicated.
    # Optional so a webhook can opt in to the existing
    # `integration_events` dedupe path without the router hard-coding a source.
    event_id_header: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Optional verified-body ID and source admission expressions. NULL retains
    # legacy header-only deduplication and per-automation routing filters.
    event_id_expr: Mapped[str | None] = mapped_column(String(500), nullable=True)
    admission_expr: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # NULL selects the existing event metadata response.
    acknowledgement: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # Timestamp when the webhook integration was created
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )

    # Timestamp of the last update; auto-set on modification
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    __table_args__ = (
        Index("ix_custom_webhooks_org_source", "org_id", "source", unique=True),
    )


class IntegrationEvent(Base):
    """One accepted delivery, written in the same transaction as its runs.

    The dedupe key for redeliveries, and the only trace an event that matched
    nothing leaves.
    """

    __tablename__ = "integration_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    # Provider slug, matching AutomationRun's trigger source: "github" for a
    # builtin, or the custom webhook's own source name.
    source: Mapped[str] = mapped_column(String(255), nullable=False)

    # The provider's id for this delivery, when the transport can supply one:
    # GitHub's X-GitHub-Delivery, Slack's envelope event_id. NULL for providers
    # and custom webhooks that send none -- those events are still recorded,
    # they are just not deduplicated. See the partial index below.
    provider_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    event_key: Mapped[str] = mapped_column(String(255), nullable=False)

    # The payload trigger filters ran against, kept verbatim so a mismatched
    # JMESPath filter can be evaluated against the real thing after the fact.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    # How many automations this event started a run for. Zero is the
    # interesting value: the event arrived and matched nothing.
    matched_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )

    __table_args__ = (
        # Deduplication key. Partial, because a NULL provider_event_id means
        # "this provider does not identify its deliveries" rather than "the id
        # is unknown" -- under a plain unique index every such event past the
        # first would collide with the others.
        #
        # Scoped by org, unlike the sketch in #361: `source` is only unique per
        # org for custom webhooks (see ix_custom_webhooks_org_source), so two
        # orgs each running a webhook they both call "ci" would deduplicate
        # against each other's ids. No provider is weakened by the extra
        # column, since a delivery belongs to exactly one org either way.
        Index(
            "ix_integration_events_dedupe",
            "org_id",
            "source",
            "provider_event_id",
            unique=True,
            postgresql_where=text("provider_event_id IS NOT NULL"),
            sqlite_where=text("provider_event_id IS NOT NULL"),
        ),
        # Drives pruning, which is the only query this phase issues.
        Index("ix_integration_events_received_at", "received_at"),
    )


class AutomationServiceMetadata(Base):
    """Service-level metadata shared by all automation deployment modes."""

    __tablename__ = "automation_service_metadata"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )


class AutomationKVMeta(Base):
    """Per-automation metadata row for the KV store.

    One row per automation, holding the single global ``version`` counter that
    backs the API's ``$version`` / ``if_version`` optimistic concurrency
    semantics. It is deliberately a separate row from the per-key values so
    that every write to an automation's state can take a single, well-known
    lock first (see ``AutomationKV`` and ``openhands/automation/kv_router.py``).

    The row is created lazily on the automation's first write.
    """

    __tablename__ = "automation_kv_meta"

    automation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("automations.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # Global per-automation state version. Incremented once per successful
    # write (batch or single-key) and returned to clients as ``$version``.
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )


class AutomationKV(Base):
    """Per-key state store for automation persistence.

    One row per ``(automation_id, key)`` pair, holding that key's value as an
    encrypted JSON document. The API exposes an independent key-value
    interface, so the storage scales by key: a value is limited by
    ``KVSettings.kv_max_value_size`` on its own, never by the combined size of
    every key an automation owns.

    Concurrency and atomicity:
        A write takes the automation's ``AutomationKVMeta`` row lock first, then
        locks the affected key rows in sorted-key order. Locking the metadata
        row first serializes all writers for one automation, and the sorted key
        order gives multi-key batch operations a deterministic lock order, so
        batch writes stay all-or-nothing and deadlock-safe without collapsing
        every value into one document.

    Storage Design:
        We store each encrypted value as a Fernet token (URL-safe base64 text)
        produced by the SDK's :class:`Cipher`. See
        ``openhands/automation/utils/kv.py`` for the full encryption rationale.
    """

    __tablename__ = "automation_kv"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    automation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The user-visible KV key (1-255 chars). System keys such as ``$version``
    # live on AutomationKVMeta.version, not here.
    key: Mapped[str] = mapped_column(String(255), nullable=False)

    # Fernet token (URL-safe base64 text) containing this key's value as JSON.
    # Produced by openhands.sdk.utils.cipher.Cipher.encrypt and consumed by
    # Cipher.decrypt. Decrypted example: {"database": {"host": "localhost"}}
    value_encrypted: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    __table_args__ = (
        # One row per (automation, key) and the index that drives point reads,
        # range scans and paginated key listings for one automation.
        Index(
            "ix_automation_kv_automation_id_key",
            "automation_id",
            "key",
            unique=True,
        ),
    )


class AutomationGitSyncState(Base):
    """Per-automation git sync bookkeeping, one row per synced automation.

    See ``openhands/automation/git_sync/``. Tracks the repo directory name and
    whether the DB side has changed since it was last written to git.

    ``dirty`` is a plain boolean column, not a JSON field, so the sync loop can
    query ``WHERE dirty = true`` identically on SQLite and PostgreSQL.
    """

    __tablename__ = "automation_git_sync_state"

    automation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("automations.id", ondelete="CASCADE"),
        primary_key=True,
    )

    # Denormalized from the automation so the sync loop can select one org's
    # rows without a join, and so the slug uniqueness below is per org.
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)

    # Directory name within the sync path, e.g. "automations/{slug}/" in the
    # repo. Stable once assigned. Unique per org, not globally: each org syncs
    # to its own repo, so two orgs may both have a "daily-standup".
    slug: Mapped[str] = mapped_column(String(255), nullable=False)

    # SHA-256 of the last-synced content (metadata + tarball files), used to
    # detect no-op sync cycles.
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Git commit SHA this automation was last reconciled against.
    last_synced_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Set on every API create/update/delete, cleared once the export is
    # pushed. While dirty, the DB side wins over a conflicting git-side change.
    dirty: Mapped[bool] = mapped_column(default=True, nullable=False, index=True)

    # Bumped whenever `dirty` is set, so clearing it after a push can tell
    # whether the row was marked again while that push was running.
    dirty_generation: Mapped[int] = mapped_column(
        default=0, server_default=text("0"), nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )

    __table_args__ = (
        Index("ix_automation_git_sync_state_org_slug", "org_id", "slug", unique=True),
    )


class AutomationGitSyncOrgConfig(Base):
    """One organization's git sync: runtime config plus sync bookkeeping.

    See ``openhands/automation/git_sync/``. Sync is org-scoped -- each org
    mirrors its own automations to its own repo -- so everything that used to
    be service-wide (the config override blob and the last commit/run/error)
    lives here, keyed by ``org_id``. Local mode has exactly one row, for the
    deterministic local org from ``auth.py``.

    ``overrides`` is the JSON blob of runtime config saved from the Git Sync
    page (``git_sync/config_override.py``), merged over the env defaults at
    read time. Its secret fields are wrapped at rest (``secret_store.py``).

    ``sync_started_at`` doubles as a cross-replica lease: a cycle claims it
    with a conditional UPDATE and clears it when done, so two replicas never
    sync the same org at once and every replica reports the same
    ``sync_in_progress``. A crash mid-cycle leaves it set; the loop treats it
    as expired after its lease TTL rather than blocking the org forever.
    """

    __tablename__ = "automation_git_sync_org_config"

    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    overrides: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", server_default="{}"
    )

    # Who last saved the config. Automations imported from git are created as
    # this user: an automation runs as its owner, and in cloud mode that means
    # minting the owner's API key, so it has to be a real member of the org.
    configured_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    last_synced_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sync_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Consecutive GitAuthError cycles; reset by a success, a transient failure,
    # or a change to the repo URL, branch or token. Drives the retry backoff and
    # the quiet-after-N-auth-failures logging in `git_sync/loop.py`.
    consecutive_auth_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=utcnow,
        nullable=False,
    )
