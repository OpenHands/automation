# Automations Service

Self-contained microservice that schedules and dispatches automation runs inside OpenHands sandboxes.

## Cross-Repository Boundaries

This repository owns the Automation Service: automation definitions, cron scheduling, webhooks, run history, dispatch, and sandbox lifecycle orchestration. It manages when work runs and dispatches conversations to the Agent Server/SDK, which owns agent/tool behavior, conversations, workspaces, events, and API endpoints.

Related repositories have different responsibilities:

- [`OpenHands/software-agent-sdk`](https://github.com/OpenHands/software-agent-sdk) owns the Python SDK, Agent Server, canonical API, execution behavior, and the browser-compatible TypeScript client under `clients/typescript/`.
- [`OpenHands/OpenHands`](https://github.com/OpenHands/OpenHands) owns Agent Canvas UI, frontend integration, and local-stack orchestration.
- [`OpenHands/extensions`](https://github.com/OpenHands/extensions) owns reusable skills, plugins, automations, and integrations.

If a PR is opened in the wrong repository, explicitly recommend closing and moving it to the repository that owns the change rather than merging it here. PRs must follow the repository's contribution and applicable code-review guidance.

For issue triage, read [the review guide](.agents/skills/custom-codereview-guide.md#issue-triage-ownership-and-scope)
for ownership and scope; PR evidence is not an issue-readiness requirement.

## Review-Facing Implementation Checklist

Before opening a PR that changes scheduling, dispatch, run state, or sandbox
lifecycle:

- Enumerate the affected run-state transitions and competing actors (scheduler,
  dispatcher, callback, watchdog, retry, and cleanup). Make claims and terminal
  writes idempotent, release leases on every exit, and make persisted status
  reflect the real sandbox or process outcome.
- Compare maximum duration, schedule interval, retry policy, and per-user sandbox
  capacity. Prevent self-overlap or apply explicit backpressure without pausing
  or evicting the user's interactive sandbox.
- Authorize organization, automation, upload, callback, and execution ownership
  independently. Forward only the secrets required by the sandboxed workload and
  validate webhook, tarball, entrypoint, and git-sync paths before filesystem use.
- Keep PostgreSQL and SQLite behavior aligned. A schema change should use one
  coherent migration with one Alembic head and a complete upgrade path from the
  released schema.
- Trace schema, environment, preset, callback, and catalog changes through their
  real producer and consumer in the SDK, Canvas, or extensions repository. Do
  not document or test against variables and endpoints production never supplies.

## Repository Structure

```
automation/
├── openhands/
│   └── automation/          # Main application package (openhands.automation namespace)
│       ├── app.py              # FastAPI app, lifespan, background tasks
│       ├── audit_forwarder.py  # Sends automation changes to the enterprise Audit Log
│       ├── auth.py             # Auth via OpenHands /api/v1/users/me (API key + cookie)
│       ├── capabilities_router.py  # Capability discovery and preflight validation
│       ├── config.py           # Pydantic settings (AppConfig sections, env prefix AUTOMATION_)
│       ├── constants.py        # Timeouts, polling intervals, sandbox constants
│       ├── conversations.py    # Routes an event to its subject's conversation
│       ├── db.py               # Database engine and session factory (asyncpg / Cloud SQL)
│       ├── dispatcher.py       # Polls PENDING runs, dispatches to sandbox (fire-and-forget)
│       ├── draft_router.py     # Saved setup draft CRUD and test dispatch routes
│       ├── draft_schemas.py    # Draft body validation and normalization
│       ├── event_router.py     # Receives webhook events, triggers automations
│       ├── factory/            # Factory CRUD, specs, protections, and run token helpers
│       │   ├── router.py       # Factory CRUD (named groups of automations)
│       │   ├── specs.py        # Factory-spec manifest preflight and preview logic
│       │   └── token.py        # Factory run token signing helpers
│       ├── exceptions.py       # Transient vs terminal failure exceptions
│       ├── execution.py        # Sandbox lifecycle: create → upload → execute → delete
│       ├── filter_eval.py      # JMESPath-based filter evaluation for event matching
│       ├── ingest.py           # Transport-neutral event ingestion (accept_event)
│       ├── kv_router.py        # Per-automation KV store API (+ kv_helpers/kv_metrics/kv_schemas)
│       ├── logger.py           # JSON structured logging configuration
│       ├── middleware.py       # ASGI middleware
│       ├── models.py           # SQLAlchemy models (Automation, AutomationRun, TarballUpload)
│       ├── preset_router.py    # Preset-based automation creation
│       ├── providers.py        # Event provider descriptors and signature verifiers
│       ├── router.py           # API routes (CRUD, trigger, callback, runs list)
│       ├── scheduler.py        # Cron scheduler — polls automations, creates PENDING runs
│       ├── schemas.py          # Pydantic request/response schemas
│       ├── service_router.py   # Service-key routes for Enterprise (factory lookup)
│       ├── subjects.py         # Maps an external subject to a conversation id
│       ├── telemetry.py        # PostHog product telemetry (+ telemetry_router.py)
│       ├── trigger_matcher.py  # Trigger matching for event-based automations
│       ├── uploads.py          # Tarball upload router
│       ├── usage_router.py     # Instance-wide totals for the OpenHands server's usage report
│       ├── watchdog.py         # Staleness watchdog — marks hung runs as FAILED
│       ├── webhook_router.py   # Custom webhook CRUD
│       ├── backends/           # Execution backends (Cloud, Local)
│       ├── event_schemas/      # Typed event payloads (GitHub, Jira DC, Bitbucket DC, custom)
│       ├── git_sync/           # Bidirectional git sync, one repo per org (see below)
│       │   ├── client.py       # Async `git` CLI wrapper (clone/pull/commit/push)
│       │   ├── config_override.py  # Per-org runtime config overrides
│       │   ├── loop.py         # Sync cycle, background loop, mark_git_sync_dirty hook
│       │   ├── router.py       # Git sync status/trigger API
│       │   ├── schemas.py      # Git sync request/response schemas
│       │   ├── secret_store.py # At-rest encryption for org tokens/keys
│       │   └── serializer.py   # Automation <-> git file-tree (de)serializer
│       ├── presets/            # Preset tarball templates (prompt/, plugin/)
│       ├── streams/            # Stream sources (Slack Socket Mode, see below)
│       │   ├── base.py         # StreamProvider protocol, per-source health
│       │   ├── slack.py        # Slack Socket Mode provider
│       │   └── supervisor.py   # Source registry, supervised task per source
│       ├── storage/            # File storage abstraction
│       │   ├── file_store.py   # Abstract base class for file storage
│       │   ├── factory.py      # Storage backend selection
│       │   ├── google_cloud.py # GCS implementation
│       │   ├── local.py        # Local filesystem implementation
│       │   └── s3.py           # S3 implementation
│       └── utils/              # Utility modules
│           ├── api_key.py      # Per-user API key minting via service key
│           ├── change_events.py  # Audit hook: one change row per automation write (before_flush)
│           ├── cron.py         # Cron schedule utilities (next/prev fire time)
│           ├── enterprise_client.py  # Enterprise service API: org membership / account type
│           ├── run_as.py       # Run-as identity: resolve on create, check on change, move uploads
│           ├── run.py          # Run status transitions (create, mark, update)
│           ├── sandbox.py      # Sandbox verification and cleanup
│           ├── tarball_validation.py  # Tarball path validation (internal/external)
│           ├── time.py         # UTC time helpers
│           ├── visibility.py   # Which automations a user may see (private vs organization)
│           └── ...             # agent_server, kv, log_context, templates, webhook, ...
├── containers/
│   └── Dockerfile          # Container image definition
├── docs/                    # Design docs (KV store, run-phase reporting)
├── migrations/              # Alembic migrations
├── scripts/
│   ├── test_automation.py  # E2E test (sandbox lifecycle with live streaming)
│   ├── test_kv_e2e.py      # KV store E2E test
│   └── test_tarball/       # Tarball contents uploaded to sandbox during test
│       ├── main.py         # Test script run inside sandbox (SDK workspace test)
│       └── setup.sh        # Installs SDK inside sandbox
├── tests/                   # Unit and container-backed integration tests
│   ├── test_auth.py
│   ├── test_dispatcher.py
│   ├── test_execution.py
│   ├── test_router.py
│   ├── test_scheduler.py
│   └── ...
└── pyproject.toml
```

## Configuration

Configuration is centralized in `config.py` using a composed `AppConfig` with typed sections:

```python
from openhands.automation.config import get_config

config = get_config()
config.service.db_host          # ServiceSettings (AUTOMATION_ prefix)
config.storage.file_store       # StorageSettings (no prefix, SDK conventions)
config.http.auth_cache_ttl      # HttpSettings (AUTOMATION_ prefix)
config.sandbox.max_run_duration # SandboxSettings (AUTOMATION_ prefix)
config.kv.kv_secret             # KVSettings (AUTOMATION_ prefix)
config.git_sync.git_sync_repo_url # GitSyncSettings (AUTOMATION_ prefix)
config.log.log_level            # LogSettings (no prefix)
```

**Key principles:**
- Use `get_config().<section>` instead of deprecated `get_settings()`
- All environment variables documented in config class docstrings
- Protocol constants (WORK_DIR, TARBALL_PATH) in `constants.py` - these cannot be changed without breaking compatibility
- Shared logging context via `log_extra()` from `automation.utils`

## Build & Test Commands

```bash
# Pre-commit (run from repo root)
uv run pre-commit run --all-files --show-diff-on-failure

# Test suite (requires Docker for the PostgreSQL fixture; some tests also use MinIO or fake-gcs-server containers)
uv run python -m pytest tests/

# E2E test script (requires OPENHANDS_API_KEY and a live sandbox service)
OPENHANDS_API_KEY=sk-oh-... uv run python scripts/test_automation.py --api-url https://staging.all-hands.dev
```

## Product Telemetry Identity

- Cloud product events use the server-authoritative Cloud user ID as the PostHog `distinct_id`; never trust a client telemetry header as Cloud identity.
- Local Agent Canvas requests carry their consented PostHog identity in `X-OpenHands-Telemetry-Distinct-Id`. Store that value on newly created automations and runs so asynchronous lifecycle events retain the same identity.
- `AUTOMATION_TELEMETRY_DEPLOYMENT_MODE` (`local` | `cloud` | `self_hosted`) overrides the `deployment_mode` / `deployment_kind` event labels; self-hosted Enterprise runs in cloud mode but must report `self_hosted` / `local`. Every `automation_created` capture also carries `automation_name` and `is_first_automation_in_org` (see `automation_created_properties`). Self-hosted deployments send it as `ohe_automation_created` (see `automation_created_event`).
- Local events with no Canvas attribution fall back to the DB-backed automation backend ID. Keep `automation_backend_id` as an event property for installation analysis rather than substituting it for a known person identity.
- Local consent is stored per frontend distinct ID. Attributed events require consent for their resolved identity; only unattributed backend-level events use the aggregate installation consent.

## PR-Specific Documents

When working on a PR that requires design documents, live-test logs, development-only scripts, or other temporary artifacts that should not remain on `main`, store them in a `.pr/` directory at the repository root.

```bash
mkdir -p .pr

.pr/
├── design.md       # Design decisions and architecture notes
├── analysis.md     # Investigation or debugging notes
└── notes.md        # Any other PR-specific content
```

The `PR Artifacts` workflow warns reviewers when a PR adds or changes files under `.pr/`. After a same-repository or fork PR merges to `main`, the next release PR update removes the directory from `main` in the same push as its version bump (`cleanup-pr-artifacts` in `.github/workflows/release.yml`). No separate cleanup PR is opened, and the source PR is not modified.

Important notes:

- Do not put anything in `.pr/` that needs to be preserved.
- The `.pr/` check is informational during development; it posts a notice rather than blocking the PR.
- Release-please PRs fail the required `unit-tests` check while their committed tree contains `.pr/`. Refresh the release PR by rerunning the latest `release` workflow on its target branch, then let the check rerun before merging.


## Dispatch Pipeline

The dispatcher uses a **fire-and-forget** model. For each PENDING run:

1. **Fetch per-user API key** — `get_api_key_for_automation_run()` mints a key via the service key
2. **Resolve tarball** — Internal (`oh-internal://`) downloads from GCS; external (HTTP) URLs are downloaded inside the sandbox. A prompt or plugin preset tarball gets the service's current runner (`main.py`, `setup.sh`, `finish_tool_hook.py`) in place of the one baked in at creation (`with_current_preset_runner`); the stored tarball is not rewritten
3. **Create sandbox** — `POST /api/v1/sandboxes` (Cloud API, Bearer token auth); a run that selects an agent profile calls `POST /api/v1/sandboxes/start-with-agent-profile` instead, so the sandbox uses that profile's sandbox spec. An app server without that route answers 404/405 and the run fails without a sandbox. When the app server will also start the run's conversation (step 6) and the run does not continue a conversation, the request carries `allow_shared_sandbox`, so the profile's sandbox option applies as it does to a chat (see Following the Agent Profile's sandbox option)
4. **Wait for RUNNING** — Poll `GET /api/v1/sandboxes?id=<id>` until status=RUNNING
5. **Upload/download tarball** — `POST /api/file/upload/<path>` (agent-server) or `curl` inside sandbox
6. **Start the conversation through the app server** (cloud mode; prompt and plugin presets, plugin-spec conversation runs) — `POST /api/v1/app-conversations` with the run's `sandbox_id`, the automation's `agent_profile_id` (else the owner's active profile), the run tags and, for plugin runs, the plugins. Presets also pass a finish-required plugin the service writes onto the sandbox's workspace volume (the conversation loads it again after a paused sandbox resumes) and, when their runner supports it, the repositories the app server can clone (`selected_repository`, `additional_repositories`): those on a provider and host the owner is connected to, from `provider_tokens_set` in `GET /api/v1/settings`. The runner clones the rest, and all of them if that read fails. The app server applies the owner's profile, MCP servers and secrets as it does for a chat, and the service checks `launched_agent_profile`. An app server without this contract (a missing route or a body it cannot validate) logs `conversation_start_fallback` and the runner creates the conversation as before, unless the automation selected an agent profile: only the app server can launch one, so that run fails with `agent_profile_unsupported`. Any other refusal fails the run. Local mode and custom tarballs skip this step. A prompt preset run with `max_budget_per_run` also sends it as the start request's top-level `max_budget_per_run`, then reads it back from the sandbox's agent server before the runner sends the prompt (see Per-Run Cost Cap); it never takes the `conversation_start_fallback`.
7. **Start entrypoint** — `POST /api/bash/start_bash_command` (agent-server)
   - Extracts tarball, runs the setup script (the automation's `setup_script_path`; the default root `setup.sh` is skipped when absent, any other path must exist), exports env vars, runs entrypoint. Plugin-spec runs always use the bundle's root `setup.sh` wrapper
   - Native Windows local mode (the run's work dir is a drive path): the agent-server runs commands with cmd.exe, so the tarball, a JSON spec (env vars + entrypoint) and `windows_runner.py` are uploaded into the work dir and `uv run --no-project python <runner> <spec>` does the same steps, running `setup.py` instead of `setup.sh`
8. **Return immediately** — Dispatcher does not wait for completion

Completion is handled asynchronously:
- **Conversation link**: the run's `conversation_id` is written as soon as the conversation exists, not only at completion: by the dispatcher when the app server starts it, otherwise by the runner through `POST /v1/runs/{id}/conversation` (`AUTOMATION_CONVERSATION_CALLBACK_URL`). Neither replaces an id already stored, so a run the watchdog ends still names its conversation
- **Happy path**: SDK inside sandbox POSTs to `POST /v1/runs/{id}/complete` on the service (injected as `AUTOMATION_CALLBACK_URL`; the service serves it under the `/api/automation` base path)
- **Fallback**: Watchdog scans for runs past their `timeout_at` deadline, verifies status via sandbox bash history, and marks as COMPLETED or FAILED

### Env Vars Injected Into Sandbox

| Variable | Source | Purpose |
|----------|--------|---------|
| `OPENHANDS_API_KEY` | Per-user key issued via service key (cloud) | SDK auth for get_llm()/get_secrets() |
| `OPENHANDS_CLOUD_API_URL` | Config (`openhands_api_base_url`, cloud) | Cloud API base URL |
| `AUTOMATION_RUN_MODE` | Both backends (`cloud` / `local`), and `run_automation()` (`cloud`) | Tells the preset scripts which workspace to use. `AGENT_SERVER_URL` never decides this, whether it is set or not. Without the variable (a service from 1.27.0 or earlier) the presets treat `SANDBOX_ID` as cloud and its absence as local |
| `AGENT_SERVER_URL` | Local backend only; never exported into a cloud sandbox | Agent-server URL from the sandbox's point of view. Scripts stored in existing automations (catalog bundles, scripts written from the openhands-automation skill, preset runners from 1.27.0 and earlier) read its presence as "local Agent Canvas", so a cloud run must not get it |
| `AUTOMATION_CALLBACK_API_KEY` | Local backend, when configured; cloud dispatcher and `run_automation()` (the per-user key) | Key for signing the completion callback (local: the automation service key, not the agent-server session key; cloud: the same key as `OPENHANDS_API_KEY`) |
| `SANDBOX_ID` | Cloud sandbox creation response | SDK reads for settings API calls |
| `SESSION_API_KEY` | Cloud sandbox creation response or local backend | SDK reads for settings API auth |
| `AUTOMATION_FACTORY_TOKEN` | Dispatcher, cloud mode only, when the automation belongs to a factory and the service key is set | Run token naming the run's factory, for services that hold the service key (see Factory references from other services). Absent in local mode, for an automation with no factory, and without a service key; the run starts anyway |
| `AUTOMATION_CALLBACK_URL` | Constructed by dispatcher | SDK posts completion status here |
| `AUTOMATION_CONVERSATION_CALLBACK_URL` | Constructed by dispatcher (`/v1/runs/{id}/conversation`) | The stock runners post `{"conversation_id": ...}` here as soon as they create or attach to the run's conversation, signed like the phase callback. It only links the RUNNING run to its conversation (no status, cost or cleanup change), so the run shows it while running and keeps it if the watchdog ends the run. Best effort; the completion callback still reports the id. When the app server starts the conversation, the dispatcher has already recorded it |
| `AUTOMATION_RUN_ID` | Run ID | Included in callback payload |
| `AUTOMATION_EVENT_PAYLOAD` | Trigger context JSON | Available to user's script; preset scripts also use it to set a descriptive conversation title |
| `AUTOMATION_CONVERSATION_ID` | Derived by the service for `continue_conversation` runs; the started conversation's id when the app server started it | The id the script must give its conversation, so a later event on the same subject reaches it. A custom script that ignores it gets a fresh conversation per event |
| `AUTOMATION_CONVERSATION_STARTED` | `app_server`, cloud mode, when the service started the conversation | The stock runners attach to `AUTOMATION_CONVERSATION_ID` with `RemoteConversation.attach` instead of building an agent and creating it, and register it with the workspace so the completion callback reports it as the run's conversation. Absent otherwise |
| `AUTOMATION_MAX_BUDGET_PER_RUN` | Dispatcher, when `automation_runs.max_budget_per_run` is set | USD cap runners must pass to any conversations they create; stock preset runners fail instead of creating an uncapped fallback conversation when it is set and they are not attaching |
| `AUTOMATION_RUNNER_REPOS` | JSON list, set with `AUTOMATION_CONVERSATION_STARTED` when the app server cloned some of a preset's repositories | The repositories the preset runner still clones itself; without it the runner clones every entry of `repos_config.json` |
| `AUTOMATION_WORKSPACE_DIR` | The conversation's folder, cloud mode, only in a sandbox shared with other conversations | The stock runners use it as their workspace folder, so they clone repositories next to the ones the app server cloned. Absent otherwise |

The SDK's `OpenHandsCloudWorkspace(local_agent_server_mode=True)` reads `SANDBOX_ID`, `SESSION_API_KEY`, and `AGENT_SERVER_PORT` from env vars automatically.

## Per-Run Cost Cap

`automations.max_budget_per_run` (nullable, USD) caps the accumulated LLM cost
of each run's fresh conversation. It must be positive and finite; null means
uncapped, and PATCH `null` clears it. `automation_runs.max_budget_per_run`
snapshots the automation value when the run is created, so later PATCHes cannot
change a waiting run's cap.

The cap is incompatible with `continue_conversation` event triggers because
later events are added to an existing conversation with no fresh start where the
cap can be applied. Creation, PATCH, drafts, plugin specs, and git sync all use
`max_budget_per_run_conflict` for that validation. In git sync, a missing
`max_budget_per_run` key keeps the stored cap; explicit `null` clears it.

Dispatch fails closed. If a run has a subject key, `_budget_mode_conflict` fails
it before sandbox creation. Otherwise the dispatcher exports
`AUTOMATION_MAX_BUDGET_PER_RUN` for runner-created conversations. For stock
preset tarballs with the stock preset entrypoint/setup, the service also sends
the cap in `POST /api/v1/app-conversations` and verifies the sandbox agent
server advertises conversation-budget support before the runner sends the
prompt. If app-server conversation start is unavailable for a capped preset, the
run fails instead of falling back to an uncapped runner-created conversation.

The agent server enforces the cap after each agent step, so the final step can
overshoot. `MaxBudgetReached` is treated as a normal permanent quota failure: it
can disable an automation through the existing unhealthy-automation rules.
`GET /v1/capabilities` advertises `maxBudgetPerRun` when the automation service
is otherwise ready.

## Callback & Race Condition Handling

- **Callback auth**: The completion endpoint (`/runs/{id}/complete`) uses `authenticate_request`. Cloud runs use the per-user `OPENHANDS_API_KEY`; local runs use `AUTOMATION_CALLBACK_API_KEY` when configured (the service's local API key, not the agent-server session key). The authenticated user must own the run's parent automation.
- **Optimistic locking**: Both callback endpoint and watchdog use `UPDATE ... WHERE status = 'RUNNING'` and check `CursorResult.rowcount` to handle races. Returns 409 on conflict.
- **Sandbox cleanup**: On callback (unless `keep_alive=True`), the sandbox keeps running for `AUTOMATION_SANDBOX_EVENT_FLUSH_GRACE_SECONDS` (default 35) so its agent server can post the conversation's last buffered events to the app server (it flushes a partial batch only after 30 s idle). The watchdog then deletes it once `automation_runs.sandbox_cleanup_due_at` passes; when `AUTOMATION_SANDBOX_CLEANUP_DELAY_SECONDS` > 0 it is paused after the grace period and deleted after the delay. With both at 0 it is deleted at once. On dispatch failure, the dispatcher deletes the sandbox immediately. A sandbox shared with other conversations (`automation_runs.sandbox_shared`) is never deleted or paused for a run.

### Following the Agent Profile's sandbox option

An Agent Profile says where a new conversation starts: in a new sandbox, or in a new workspace in an existing sandbox. A cloud run follows its profile when the service starts its conversation through the app server (prompt and plugin presets, plugin-spec conversation runs) and the run does not continue a conversation. Runs without an Agent Profile, custom tarballs, `continue_conversation` runs and local mode always get a sandbox of their own.

- The app server decides. The service sends `allow_shared_sandbox: true` and reads `shared` and `reused` from the answer. An app server that predates the flag ignores it and starts a sandbox for the run alone.
- `shared` means other conversations may use the sandbox, now or later, including one this request had to start. The run is recorded with `sandbox_shared = true` and its conversation id.
- In a shared sandbox the run's files go to `/workspace/.automation/runs/<run_id>` (removed when the command exits) instead of `/workspace/project`, and the runner works in the folder the app server gave the conversation (`AUTOMATION_WORKSPACE_DIR`). A run that cannot get that folder, or whose runner does not read the variable, fails instead of writing into the sandbox's project root.
- The service never deletes or pauses a shared sandbox: not on completion, dispatch failure, cancellation or timeout. Cancelling or timing out stops the run's command and pauses its conversation (`CloudSandboxBackend._stop_run_work`). The platform's idle pause and retention clean the sandbox up.
- A shared run without a recorded command is not verified from the sandbox's command history, which may hold another run's commands.

## Database

Supports **PostgreSQL** (cloud) and **SQLite** (local/self-hosted).

| Feature | PostgreSQL | SQLite |
|---------|------------|--------|
| Config | `AUTOMATION_DB_HOST`, `AUTOMATION_DB_PORT`, etc. | `AUTOMATION_DB_URL=sqlite+aiosqlite:///path.db` |
| Driver | asyncpg | aiosqlite |
| Row locking | `FOR UPDATE SKIP LOCKED` | Skipped (single-process) |
| Migrations | `alembic upgrade head`, or on startup with `AUTOMATION_RUN_MIGRATIONS_ON_STARTUP=true` | Auto-run on startup |

### Writing Migrations

Migrations must be **cross-database compatible**:

```python
# ✅ DO: Import and use generic SQLAlchemy types
from sqlalchemy import Column, JSON, Uuid
Column("id", Uuid, primary_key=True)
Column("data", JSON, nullable=False)

# ❌ DON'T: Use PostgreSQL-specific types
from sqlalchemy.dialects.postgresql import UUID, JSONB
Column("id", UUID(as_uuid=True), ...)  # Won't work on SQLite
Column("data", JSONB, ...)             # Won't work on SQLite
```

For PostgreSQL-only features (partial indexes, advisory locks), use conditionals:

```python
def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"

def upgrade() -> None:
    # ... create tables ...
    if not _is_sqlite():
        op.create_index("ix_partial", "table", ["col"], postgresql_where=...)
```

- **Locking patterns**: `FOR UPDATE SKIP LOCKED` in scheduler/dispatcher — check `using_sqlite()` to skip on SQLite

## Automation Visibility

`automations.visibility` is `organization` (default) or `private`. A private
automation is seen only by whoever may modify it (`_assert_can_manage`):
holders of `manage_automations`, and the person it runs as.

- `visible_to(user)` (`utils/visibility.py`) is the one filter. Every read of
  an automation for a user goes through it: the list, `_get_org_automation`
  (so a hidden automation is a 404 on every `/v1/{id}` route), the tag counts,
  the KV store's user path, a draft's `source_automation_id`, and a factory's
  outcome values and aggregates (a hidden automation's rows are left out).
- Only an automation that runs as a person can be private. The create schemas
  refuse `private` together with `run_as_user_id` (422), `PATCH` refuses it on
  an automation that runs as a service account, and `POST /v1/{id}/run-as` to a
  service account resets it to `organization`.
- A draft is seen only by the factory automation who saved it (`_draft_visible_to`),
  whatever its `visibility` and the caller's permissions; for anyone else it
  is a 404. Its hidden test-run automation is kept as private as the draft
  says.
- Not covered: a factory's `automation_count` includes private automations,
  Git Sync exports them (see Git Sync), and the app server still lets org
  members open a run's conversation by its link.

## All Hands Mode

`automations.all_hands_mode` (default off) lets every member of the
organization send follow-up messages to the conversations the automation's runs
start. The app server owns those conversations and enforces it; this service
only stores the setting and answers the app server's lookup.

- Only an automation that runs as a service account can turn it on. The create
  schemas refuse it without `run_as_user_id` (422), `PATCH` refuses it on an
  automation that runs as a person, and `POST /v1/{id}/run-as` to a person
  turns it off. Only holders of `manage_automations` can change it, as for
  every other field of such an automation (`_assert_can_manage`).
- Members follow up after the run ended, so its sandbox must outlive the run:
  `all_hands_keep_alive` forces `keep_alive` to true on every create and update
  path, next to `continue_conversation_keep_alive`. Turning the mode off leaves
  `keep_alive` as it is.
- `GET /v1/service/all-hands` (service key) tells the app server whether the
  run of a conversation belongs to such an automation, which service account it
  runs as, and whether the run is still pending or running.
- Not covered: a draft's hidden test-run automation never has the mode on, and
  Git Sync does not carry the setting (see Git Sync).

## Factories

A factory is a named group of automations: `factories` (`id`, `org_id`, `name`,
timestamps) plus a nullable `automations.factory_id` (`ON DELETE SET
NULL`). Zero factories is a valid state; there is no default factory.

- Factories are addressed by id (`/v1/factories/{id}`), like automations. Names
  need not be unique and there is no slug. A rename changes only `name`.
- `id` is never reused. Other services keep it as a plain reference with no
  foreign key, because their data lives in other databases.
- Read routes need `view_automations`; creating, renaming and deleting a
  factory, and *changing* an automation's factory, need `manage_automations`.
  `authorize_factory_change` is the one check (403 without the permission, 404
  for an unknown or other-org factory): `POST /v1`, `/v1/plugin-spec`,
  `/v1/preset/prompt` and `/v1/preset/plugin` run it when `factory_id` is set,
  `PATCH /v1/{id}` only when the value differs from the stored one (resending
  it or `null` on an automation with no factory is not a change), and the draft
  validators report it as a `factory_id_403`/`factory_id_404` error. Drafts store
  `factory_id`, but their hidden test-run automation never gets it.
- Membership gives an automation access to its factory's data, so the creator
  exception of `_assert_can_manage` stops at the factory: any `PATCH` of an
  automation that is in a factory needs `manage_automations`. A draft's hidden
  test-run automation cannot be put in a factory (`PATCH` returns 409).
- Re-enabling an installed template (`template` on a create endpoint) returns
  the existing automation unchanged; if the request names a `factory_id` the
  automation is not in, it is `409` rather than silently ignored. Move it with
  `PATCH`.
- Deleting a factory returns `409` while a live automation belongs to it.
  Otherwise one transaction detaches its soft-deleted automations (through the
  ORM, so the change audit records it) and removes the row with a single
  conditional `DELETE ... WHERE NOT EXISTS (live member)`.
- Assigning takes `lock_factory_for_assignment` right before the write, not
  before the slow lookups: `FOR KEY SHARE` on PostgreSQL (conflicts with the
  delete's `FOR UPDATE`, not with a rename), a no-op write on SQLite to take its
  write lock. The delete-versus-assign race is tested with per-request sessions
  (`race_client` in `tests/test_factories.py`); the shared-session `async_client`
  cannot show it.
- Git sync neither writes nor reads `factory_id`: a factory's id is
  local to an install. The `PATCH` rule above is enforced at the API only. Git
  sync, plugin refs and external tarball URLs are trusted as the source of an
  automation's code, so whoever controls them controls what runs in a factory.

### Ratio metric cards

A scalar metric card query is either one aggregation (`key`, `stream_name`,
`operation`) or `{"operation": "ratio", "numerator": {...}, "denominator":
{...}}`, each operand being such an aggregation. A ratio has no `key` or
`stream_name` of its own; code that needs a card's keys goes through
`metric_card_queries`, so both operands are checked. Release the schema and
preflight change together with the read support: with only the first, a ratio
card installs and every read answers `operation_not_supported`. Both operands
must be reported the same way (both for each event, or both by period of the
same grain; `ratio_alignment_error`): a periods key counts at the start of its
period and an events key at each event, so over one rolling window they cover
different hours.

A ratio read divides the operands' totals, never the bucket ratios. A ratio
with a `group_by` returns its per-bucket points plus `window_value`, the ratio
of the two totals over the covered window: a client must show that as the
headline, because summing or averaging the points is wrong. An operand with no
report is unknown, not 0 (a ratio over it is `null`); only a count or sum of an
events key reads 0 when nothing happened.

Rolling back is unsafe once a ratio card is installed. The stored
`spec_metadata` of that factory no longer validates against the previous
release's models, so `GET /v1/factories` and `GET /v1/factories/{id}` answer
500 for it, and one such factory breaks the whole list. A release cannot be
made tolerant after it shipped, so before rolling back, reinstall every factory
spec that declares a ratio card without it (or remove the card and re-save the
spec).

### Factory references from other services

Other services keep a factory's id as a plain reference with no foreign key,
because their data lives in other databases. This service supplies the three
things such a holder needs. The first consumer is worklogs (append-only logs
scoped to a factory), which the OpenHands server stores and serves
(OpenHands/enterprise#1297); nothing here is specific to them.

- **Run token** (`factory/token.py`): the dispatcher injects
  `AUTOMATION_FACTORY_TOKEN` next to `AUTOMATION_KV_TOKEN`. It is an HS256 JWT
  signed with a key derived from `AUTOMATION_SERVICE_KEY` by HKDF-SHA256 (zero
  salt, 32 bytes, info `openhands-factory-run-token-v1`); the raw service key
  never signs. Claims: `aud` `factory`, `org_id`, `factory_id`,
  `automation_id`, `automation_name` (at most 256 characters), `run_id`, `iat`,
  `exp` (24 hours by default; `AUTOMATION_FACTORY_TOKEN_TTL_SECONDS` changes it
  and Enterprise reads only `exp`; keep it above the longest possible run). The
  token is never stored, logged or put in `AUTOMATION_EVENT_PAYLOAD`. A run
  keeps the factory named in its token until it expires, even if its automation
  is moved to another factory mid-run, and even if the factory is deleted:
  deleting a factory only needs no live factory automations, so a RUNNING run of a
  soft-deleted or moved automation can still write under the old id after the
  `deleted` notification, until the receiver's orphan purge runs. A run
  sends it as a Bearer token to a route of a service that accepts it, which
  decides what the factory may do (Enterprise's worklog routes are the first).
  The token carries the authority of the automation's code: whoever controls
  what a factory automation runs can use it. `PATCH` of a factory automation needs
  `manage_automations` (see Factories), but git sync, plugin refs and external
  tarball URLs are trusted as the source of that code. A draft's hidden
  test-run automation cannot be in a factory, so it never gets a token.
  Only a service that holds the service key can verify it. The tests in
  `tests/test_factory_token.py` commit the contract test vector that
  Enterprise's tests also commit; if the two differ, the enterprise issue is
  authoritative.
- **Factory lookup**: `GET /v1/service/factories?org_id=&id=...` (up to 100
  ids), authenticated with `X-Service-API-Key` like `usage_router`. It tells a
  service that stores a factory id whether the factory exists.
- **Delete notification**: so a service can remove its data for a deleted
  factory. After a factory delete commits, `POST
  {openhands_api_base_url}/api/service/orgs/{org_id}/factories/{factory_id}/deleted`
  (`notify_factory_deleted`). Worklogs are the only consumer today. Any answer
  but 204, or any failure to send, is a warning naming the org, the factory
  and the URL; it never blocks the delete. Skipped in local mode. Enterprise's
  maintenance task repairs a missed notification, so there is no retry queue.

## Audit Log

Every change to an automation is one `automation_change_events` row, written by
the `before_flush` hook in `utils/change_events.py` (field names only, never
values). `GET /v1/{id}/changes` reads them. The rows also feed the Audit Log of
the OpenHands server (OpenHands Enterprise):

- A new row is `audit_pending`. `audit_forward_loop` (`audit_forwarder.py`)
  sends the pending rows, oldest first, every 10 seconds to
  `POST {openhands_api_base_url}/api/service/audit-events` with the service
  key, and clears the flag when the server answers 204.
- The row id is the event id, and the server ignores an id it already has. Any
  other answer, or none, leaves the row pending, and it is sent again: a server
  that is down, or that does not have the route yet, loses nothing. The one
  exception is 422. The server then refuses the event itself, so the row is
  logged and dropped instead of holding up the rows behind it.
- Actions: `automation.created`, `automation.updated`, `automation.enabled`,
  `automation.disabled`, `automation.deleted` and `automation.run_as_changed`.
  An edit lists the changed field names; the other actions send none.
- The server reads the actor's email address and role from `actor_user_id`. A
  change that no user made is sent with `actor_type` instead: `system` for the
  service's own disables, `git_sync` for Git sync.
- Not sent: rows from before migration 051, and the changes of a draft's
  hidden test-run automation (`_is_draft`).
- An event has no IP address. A change row does not keep the caller's address,
  and the image trusts forwarded headers from every peer
  (`FORWARDED_ALLOW_IPS`), so the address a request reports is not proof of
  where it came from.
- The loop does not run in local mode or without a service key. On PostgreSQL
  it claims rows with `FOR UPDATE SKIP LOCKED`, so two replicas do not send the
  same row.

## Preset-Based Automation Creation

Presets are ready-to-use automation configurations where users provide arguments (like a prompt) instead of writing SDK scripts.

### Prompt Preset

The `/v1/preset/prompt` endpoint allows creating automations by simply providing a prompt, without manually creating and uploading a tarball.

#### How It Works

1. User sends `POST /v1/preset/prompt` with `name`, `prompt`, and `trigger`
2. Service generates SDK boilerplate code with the user's prompt
3. Creates a tarball containing:
   - `main.py` - SDK boilerplate that loads and executes the prompt
   - `prompt.txt` - The user's prompt text
   - `setup.sh` - SDK installation script
4. Uploads the tarball to storage (creates `TarballUpload` record)
5. Creates the `Automation` record referencing the internal upload

Each run swaps in the current `main.py`, `setup.sh` and `finish_tool_hook.py`, so an automation created on an earlier release runs today's runner with its own prompt and repository configuration.

#### Files

- `openhands/automation/preset_router.py` - Endpoint and tarball generation logic
- `openhands/automation/presets/prompt/sdk_main.py` - SDK boilerplate that fetches LLM, secrets, and MCP config
- `openhands/automation/presets/prompt/setup.sh` - SDK installation script (installs from PyPI)

#### Request Schema

```json
{
  "name": "My Automation",
  "prompt": "Create a file called hello.txt with 'Hello World' inside",
  "trigger": {"type": "cron", "schedule": "0 9 * * 1", "timezone": "UTC"},
  "timeout": 300  // optional
}
```

### Notes

- The `presets/` directory is excluded from ruff and pyright linting since it contains SDK code that runs in the sandbox, not application code
- Generated presets use `.venv/bin/python main.py` on POSIX (`.venv/Scripts/python.exe main.py` on Windows) as the entrypoint and `setup.sh` as the setup script
- Prompt and plugin preset tarballs created on Windows also carry `presets/setup.py`, the Python counterpart of their `setup.sh`; keep the two in step
- Prompt and plugin presets live in separate subdirectories under `openhands/automation/presets/`

## Private Plugin Sources

A plugin-spec automation (and a plugin preset pinned for a service account)
can use a plugin from a private repository. The source names its credential
with a `${NAME}` placeholder as the URL user name or password, for example
`https://x-access-token:${GITHUB_TOKEN}@github.com/org/plugins.git`. It is
stored and returned with the placeholder; literal credentials are rejected
(`AutomationPluginSource.validate_source`), and so are placeholders anywhere
else in the source or in `ref`.

- Every fetch resolves `NAME` for the identity the automation runs as and
  hands the SDK `LookupSecret` references, never a value
  (`plugin_secrets.py`): the create and PATCH preflight, the dispatch preflight,
  `validate_required_plugins`, and the agent server's `POST /api/plugins/fetch`
  (fresh references, after the sandbox starts).
- Local mode resolves through the agent server's secret store,
  `/api/settings/secrets/{name}`; the agent server's own reference uses
  `AUTOMATION_SANDBOX_AGENT_SERVER_URL` when set.
- Cloud mode asks the app server for short-lived references,
  `POST /api/service/users/{user_id}/orgs/{org_id}/secret-lookups` with the
  service key. A server without that route answers 404 `Not Found`, and the
  source is refused with "not supported on this deployment yet".
- `missing_secret`, `auth_failed`, `invalid_source` and refused lookups are
  permanent and disable the automation; an unreachable lookup is transient.
  Errors name the secret, never its value.
- A conversation-runner run then has the app server start its conversation
  with the same plugin spec, placeholder included (`_conversation_start`). The
  sandbox's agent server fills the placeholder from the conversation's secrets,
  which the app server may scope to the agent profile, and uses the checkout
  the fetch pinned.

## Catalog Bundles

A catalog entry in `OpenHands/extensions` normally ships a prompt, created
through a preset endpoint. An entry whose automation is deterministic machinery
— polling, dedupe, state, fixed API calls — ships a **script tarball** instead,
which the host uploads (`POST /v1/uploads`) and creates from (`POST /v1`).

Execution is unchanged: a bundle run is an ordinary tarball run. What the raw
path gained is the catalog contract the presets already had:

- **`template` provenance** (`TemplateProvenance` in `schemas.py`), accepted by
  all three creation endpoints and stored under `preset_metadata["template"]`.
  `find_existing_template_automation` (`utils/templates.py`) is consulted first,
  so a factory automation enabling an entry twice gets their existing non-draft automation
  back with a 200 (a draft test's hidden DRAFT artifact is not an install).
  The lookup is per factory automation (`created_by_user_id`), not per org: another
  factory automation enabling the same entry gets their own automation, running as them.
  It also skips an install the factory automation can no longer see (`visible_to`) or that
  no longer runs for them (a manager moved it to run as themselves; a service
  account counts only for a `manage_automations` caller), so they get a new
  install. A re-enable that names a `visibility` or `run_as_user_id` the
  install does not have is `409`, like a `factory_id` mismatch.
  `record_first_run_outcome` keys on the same value, so bundles get first-run
  telemetry for free.
- **Preflight**: `POST /v1/validate` accepts `"endpoint": "/v1"`. It validates
  the body, not the upload — `tarball_path` ownership is checked at creation.
- **`customTarball`** in `GET /v1/capabilities` `features`, so an entry can
  require it and a client can tell whether a bundle card is runnable here.

`CreateAutomationRequest` has no `repos`, so a bundle cannot ask the service to
clone; it fetches what it needs itself.

## Git Sync

Deployments can mirror automations to a git repo for visibility, versioning,
and backup — see issue #300. Sync is **scoped to an organization**: each org
syncs its own automations to its own repo, configured from the Git Sync page
by an org admin/owner (`manage_automations`) and stored on that org's
`automation_git_sync_org_config` row. Local mode is the same code path with
exactly one org, the deterministic local org from `auth.py`'s
`_get_local_user()`.

- Configuring a repo is what enables sync for an org — there is no separate
  feature flag. In local mode the repo URL may also come from
  `AUTOMATION_GIT_SYNC_REPO_URL`; outside local mode the env-level repo URL,
  token and encryption key are ignored (`base_git_sync_settings` in
  `git_sync/config_override.py`), since a shared deployment must not sync
  every org into one repo. The background loop and the `dirty` CRUD hook run
  in every deployment, idle until an org is configured, so a repo configured
  from the UI syncs without a restart. See `GitSyncSettings` in `config.py`
  for the env vars.
- The loop ticks every 15 s, reads every org's config, and runs a cycle for
  the orgs that are enabled, have a positive interval and are due — their
  interval has elapsed since their last success *or* failure, so a broken
  repo isn't retried every tick. Orgs sync one after another within a tick.
- **Cross-replica lease**: the cloud runs several replicas, each with the
  loop, and none shares a disk. A cycle first claims the org's
  `sync_started_at` with a conditional UPDATE and clears it in `finally`; a
  replica that loses the race skips (`SyncCycleResult.skipped`). A crashed
  cycle's lease expires after `max(300 s, 5 × git timeout)`. `GET /status`
  reads the same column for `sync_in_progress`, so every replica reports the
  same thing, and `POST /sync` returns `triggered: false` while it is live —
  that cycle covers everything the new one would.
- Each org's checkout lives at `{workspace_base}/git-sync/{org_id}` (local
  mode keeps the historical `{workspace_base}/git-sync`, or
  `AUTOMATION_GIT_SYNC_LOCAL_WORKDIR`). It is a cache: cloud pods have no
  persistent disk, so a fresh pod re-clones on its first cycle.
- Each automation is stored under `{git_sync_path}/{slug}/` as `automation.yaml`
  (metadata) plus its tarball contents extracted under `tarball/**`. Those are
  the only paths the exporter owns (`is_generated_path`): other files committed
  in the same directory are left alone. `automation.yaml` carries a
  `tarball_executables` list when any tarball factory automation is executable, since the
  extracted files are committed as plain content and the mode would otherwise
  be lost on the way back in. Slugs are unique per org
  (`AutomationGitSyncState`, `(org_id, slug)`), not globally.
- Plugin-spec automations also store `plugin_spec` (source, config and pinned required plugins) in `automation.yaml`, with `plugin-spec://runtime` as the source marker and no tarball files. Import validates the stored shape; execution preflight still fetches the manifest and validates its config schema using the run identity. Existing profile and secret references must be available on the destination. Older exports missing the spec are repaired from the live record on the next sync.
- `git_sync_path` is validated by `normalize_git_sync_path`: repo-relative, no
  `..`, no leading/trailing slashes, never empty. It is joined onto the local
  checkout and passed to `git add -- <path>`, and each slug directory under it
  is pruned during export, so a traversing value would delete host directories.
- `git_sync/router.py` exposes `GET /v1/git-sync/status`,
  `PUT /v1/git-sync/config`, `POST /v1/git-sync/sync` (manual trigger), and
  `POST /v1/git-sync/check`. Every endpoint acts on the caller's org
  (`user.org_id`); status needs `view_automations`, the rest
  `manage_automations`.
- `POST /v1/git-sync/check` takes the same body as `PUT /config` and reports
  whether *that* configuration can reach its repo, without saving it or
  syncing: `resolve_candidate_git_sync_settings` merges the update in memory,
  and `check_remote_access` runs a single `git ls-remote`. Keep it that way —
  validating by running a cycle would clone, import whatever the repo holds
  into the org's automations, and push every dirty automation to a URL nobody
  has vetted yet, which for a mistyped URL is the damage rather than the
  diagnosis. It proves read access only: a token with no write scope passes
  and still fails at push time, and the encryption key is never exercised. A
  branch that doesn't exist yet is reported as `branch_exists: false`, not a
  failure — the first cycle creates it. A bad configuration comes back as
  `200 {"ok": false, "detail": ...}`, since the request itself succeeded.
- **Sync is manual by default**: an org's interval defaults to `0`, meaning a
  cycle runs only when `POST /v1/git-sync/sync` is called. Set a positive
  `interval_seconds` via `PUT /v1/git-sync/config` (the UI) to also sync
  automatically. Unlike every other git-sync setting it has **no environment
  variable** — it is runtime-only config, stored with the org's other
  overrides (see `DEFAULT_SYNC_INTERVAL_SECONDS` in
  `git_sync/config_override.py`). The background loop always runs so a
  newly-set interval takes effect without a restart. Either way one cycle is
  the same bidirectional pull → import → export → push; there's no way to run
  a single direction.
- Conflict policy: an automation is marked `dirty` (in `AutomationGitSyncState`)
  on every create/update/delete via the API; the sync loop treats a dirty
  automation as authoritative over a conflicting git-side change for the same
  cycle — the service always wins until its change has been pushed. The import
  skips a dirty slug and the export then compares against what is actually on
  disk, not against `state.content_hash`: a git-side edit leaves the DB row
  untouched, so a hash comparison would skip the write and strand the two
  versions.
- **Keeping activation local**: with an org's `keep_activation_local` on
  (`PUT /v1/git-sync/config`; default off, env default
  `AUTOMATION_GIT_SYNC_KEEP_ACTIVATION_LOCAL`), whether an automation is ACTIVE
  or INACTIVE stays out of the repo. A change that only switches it on or off
  (`mark_git_sync_dirty(..., activation_only=True)`: the PATCH toggle and the
  automatic disables) does not mark it dirty; the export omits `enabled` and
  `state`; and the import keeps an existing automation's status and starts a
  new folder INACTIVE, whatever the YAML says. Drafts are exempt from all
  three: DRAFT exports, imports and validates as before. Turning the option
  off marks the org's automations dirty, so the next cycle writes their
  current status back; turning it on rewrites nothing, and activation lines
  already in the repo are ignored until that automation is next exported.
- Automations that predate git sync being switched on have no state row, and the
  export only reads dirty ones. `_backfill_missing_states` creates them (dirty)
  for the org at the start of every cycle, so the first sync exports everything
  rather than reporting success against an empty repo.
- Automations created directly in git (e.g. via a PR) are imported into the org
  and stamped with the user who last saved the org's Git Sync config
  (`configured_by_user_id`), who is also their `created_by_user_id`. They run
  as that user — in cloud mode that means minting their API key, so they must
  stay a factory automation of the org; re-saving the config re-stamps the owner. Local mode falls back to `_get_local_user()`.
  Outside local mode an org row that was never saved from the UI has no such
  user, so new directories are skipped (logged) while already-synced
  automations keep updating. Anything pushed to the configured repo becomes an
  automation that runs under that user: treat write access to the repo like
  admin access to the org.
- A git edit cannot move an existing DRAFT automation out of DRAFT, with or
  without `keep_activation_local`; REST answers 409 for the same change. The
  import skips that directory with a warning, and other edits to a draft that
  keep it in DRAFT still import.
- Known limit: Git Sync updates do not check `run_as_kind`. A push to the repo
  can enable an automation that runs as a service account, or change its plugin
  refs, and the automation then runs with the service account's API key. The
  `manage_automations` check covers the API only.
- Known limit: Git Sync ignores `visibility`. A private automation is exported
  to the org's repository like any other, and an automation imported from the
  repository is visible to the organization.
- Known limit: Git Sync ignores `all_hands_mode`. It is not exported, and an
  automation imported from the repository has it off.
- **Encryption**: set the org's encryption key (or, in local mode,
  `AUTOMATION_GIT_SYNC_ENCRYPTION_KEY`) to encrypt file contents (via the
  SDK's Fernet-based `Cipher`, same primitive as the KV store) before they're
  committed. Reading a repo written before encryption was turned on still
  works — plaintext files pass through unchanged. Setting, changing or
  clearing the key via `PUT /v1/git-sync/config` marks every synced
  automation dirty (`apply_git_sync_config_override`), and the export treats
  a plaintext file as stale while a key is set, so the next cycle rewrites
  them all in one commit instead of leaving HEAD readable.
- **Runtime config**: `PUT /v1/git-sync/config` configures, reconfigures or
  pauses/resumes the org's sync (repo/branch/path/token/encryption key/author)
  without a restart, via `git_sync/config_override.py` (overrides stored as
  JSON on the org's `automation_git_sync_org_config` row). Setting a repo URL
  there enables sync without a restart. It is refused with a 409 when another
  org already syncs the same repository, branch and path — each org's export
  writes `{path}/{slug}/` and its import reads every directory there, so the
  two would import each other's automations. That check is a read followed
  by a write, so on PostgreSQL the request first takes a transaction-scoped
  advisory lock on the repo identity (`lock_repo_identity`); a concurrent
  save of the same repo by another org waits for the commit and then sees
  the row. It is refused with a 503 when no wrapping secret is available
  (below). `POST /sync` returns 503 while the org's sync
  is not enabled.
- The token and encryption key in that blob are encrypted at rest by
  `git_sync/secret_store.py`, wrapped with `AUTOMATION_GIT_SYNC_SECRET`,
  falling back to `AUTOMATION_KV_SECRET`, and in local mode only to a key
  generated into a 0600 file under the workspace. Cloud mode requires one of
  the env secrets: replicas don't share a disk, so a per-pod key file would
  make a token stored by one pod unreadable on the others. If no key can be
  obtained, `PUT /config` fails with a 503 rather than storing the secret in
  the clear.
  To rotate the wrapping secret, list the previous value in
  `AUTOMATION_GIT_SYNC_SECRET_FALLBACKS` (or `AUTOMATION_KV_SECRET_FALLBACKS`
  when the KV secret is the wrapping key). Stored secrets under it stay
  readable, and new writes use the current secret.
- `GET /v1/git-sync/status` also reports `last_error`/`last_error_at` from
  the org's most recent failed cycle, cleared on the next successful one.

## Stream Sources

Events that arrive over a connection this service holds open instead of an
inbound HTTP request — today only Slack Socket Mode. Past `emit()` nothing is
special: the event goes through `accept_event()` like any webhook, so it
matches **unmodified automation definitions** and is deduplicated on the
provider's delivery id.

- **Configuring an app is the switch**: the supervisor starts when
  `AUTOMATION_SLACK_APPS` is non-empty, so a deployment that configures none is
  unchanged and there is no second var to flip. `AUTOMATION_STREAMS_ENABLED`
  defaults on and exists only as a kill switch. Self-hosted only: Slack does
  not allow Socket Mode apps in its public Marketplace, and a pinned connection
  does not fit a stateless autoscaled tier.
- **Configured from the environment**, not a table — `AUTOMATION_SLACK_APPS`,
  a JSON list of `{org_id, app_token, bot_token, team_id, bot_user_id}`. Per-org
  socket configuration is a multi-tenant requirement; taking it now would cost
  a migration and a credential-encryption surface first. See `StreamSettings`.
- **A provider owns its loop.** `run(emit, shutdown)` holds the connection and
  pushes events out; it is not polled, because `slack_sdk` already reconnects
  correctly and a `receive()` shape would reimplement that badly.
- **The supervisor catches per source**, restarting with exponential backoff,
  so one bad provider cannot take down the others or any other loop. A
  `StreamConfigError` is terminal — nothing a restart can fix.
- **Slack rules**: ack before any other work (unacked envelopes are
  redelivered), drop the bot's own messages (`bot_id`/`subtype`), check
  `team_id` on every envelope, and assert `team_id` *and* `bot_user_id` against
  `auth.test` before connecting, so a mis-pasted token fails loudly instead of
  bridging the wrong workspace.
- **Health** is process-local (`stream_health()`): `last_connected_at`,
  `last_event_at`, `consecutive_failures`. Nothing renders it yet.
- Slack distributes payloads across up to 10 connections per app, so this one
  provider is safe active-active — a Slack guarantee, not a general one, hence
  `Capabilities.tolerates_multiple_connections` in `providers.py`.

## Release Procedure

Releases are driven by [release-please](https://github.com/googleapis/release-please)
via the centralized reusable workflows in
[`OpenHands/release-actions`](https://github.com/OpenHands/release-actions). You do
**not** bump versions or push tags by hand — release-please does both from the
Conventional Commit history. (The old manual `Prepare Release` workflow has been
removed.)

### Day-to-day flow

1. Open a PR against `main` with a [Conventional Commit](https://www.conventionalcommits.org)
   title (`feat: …`, `fix: …`, `docs: …`, …). The `pr` workflow lints the title and
   applies a `type: <type>` label.
2. Squash-merge it. The **PR title becomes the commit message** release-please reads,
   so the repo is configured to squash-merge with `PR_TITLE` as the commit title.
3. On merge, release-please opens/updates a `chore(main): release X.Y.Z` PR that:
   - bumps the version everywhere it is embedded (see table below), derived from the
     merged commit types — `fix` → patch, `feat` → minor, breaking → major;
   - aggregates the GitHub release notes (grouped by `type:` label via
     `.github/release.yml`).
4. **Merging that release PR publishes the release**: it tags the commit (e.g. `1.1.0`,
   no `v` prefix) and publishes the GitHub release. The tag then triggers the publish
   workflows below, and shipped PRs are back-labeled `released: X.Y.Z`.

### Versions release-please keeps in sync

A single repo version is applied to every embedded location (configured in
`release-please-config.json`):

| File | How it is updated |
|------|-------------------|
| `pyproject.toml` (`[project].version`) | native `python` release-type |
| `uv.lock` (root package) | `toml` updater (`$.package[?(@.name.value=='openhands-automation')].version`) |
| `openhands/automation/__init__.py` (`__version__`) | `generic` updater (`# x-release-please-version`) |
| `openhands/automation/app.py` (FastAPI `version=`) | `generic` updater (`# x-release-please-version`) |

The lock file is bumped so the release PR's own CI (`uv sync --frozen`)
stays green. Keep the `# x-release-please-version` annotations on the `__init__.py`
and `app.py` version lines.

### What the release tag triggers

| Workflow | File | Action |
|----------|------|--------|
| Publish PyPI Package | `pypi-release.yml` | Builds and publishes `openhands-automation` to PyPI via OIDC trusted publishing |
| Tag Docker images | `tag-image.yml` | Aliases the existing `sha-<commit>` GHCR image to the release tag plus `X.Y` / `X` / `latest` (the `ghcr-build.yml` build for that commit must have run first) |

> Prerequisites (one-time, org/repo settings — not in this repo): the org secrets
> `RELEASE_APP_ID` / `RELEASE_APP_PRIVATE_KEY` (the GitHub App release-please uses —
> required so the release tag triggers the publish workflows above), and squash-merge
> configured with `PR_TITLE` as the commit title.

### SDK dependency bumps

The `bump-pins` workflow (`.github/workflows/bump-pins.yml`, a caller of the
reusable workflow in `OpenHands/release-actions`) opens a `fix: bump SDK to <ver>`
PR from the `bump-pins` branch when a newer SDK release is on PyPI, and rebuilds
that branch when the next one is. Run it by hand from the Actions tab if needed.

To bump the `openhands-sdk` / `openhands-workspace` pins by hand instead:
1. Update both versions in `pyproject.toml` dependencies.
2. Run `uv lock` to regenerate `uv.lock`.
3. Open a Conventional Commit PR (e.g. `fix: bump SDK to <ver>`) and squash-merge it —
   release-please handles the version bump and release.

## Dependency release-age policy

- Wait at least seven days after publication before adding or updating a
  third-party npm or PyPI version, including transitive lockfile changes.
  A weekly update schedule alone does not enforce this minimum age.
- Keep Dependabot `cooldown.default-days: 7` for npm and Python version
  updates, and preserve `tool.uv.exclude-newer = "7 days"` where configured.
  Existing named first-party exceptions do not exempt their third-party
  dependencies. Do not add broad exemptions or disable the cutoff to make a
  resolver succeed.
- Verify the exact version's publication/upload time from npm or PyPI metadata
  (or artifact `upload-time` in `uv.lock`), not the package's creation date.
  If age cannot be established, report the missing evidence rather than guess.
- Security updates can bypass Dependabot cooldown. An urgent exception needs
  explicit maintainer approval recorded in the PR with the package, version,
  advisory/reason, and publication time. Agents must not grant themselves an
  exception. Keep overrides narrow and remove temporary exceptions afterward.
- Use the committed lock for reproducible installs; review newly resolved
  artifacts before committing a lock update.

Use uv >= 0.9.25 for this policy. Older versions cannot parse the boolean
first-party exemptions and can discard the entire `[tool.uv]` table, including
`required-version`. The committed lock rejects those versions; the Makefile
also checks the version before syncing. Check `uv --version` before direct
`uv sync` or `uv lock` use, especially when recreating a missing lock.

## SDK dependency compatibility

- `pyproject.toml` pins SDK/workspace 1.66.0 and declares LiteLLM
  `>=1.108.3,<1.113`; `uv.lock` currently resolves LiteLLM 1.108.12. Check
  the SDK's constraints when updating these dependencies, and keep the security
  floor `filelock>=4.2.1` when resolving.
- The lockfile currently resolves Pydantic 2.14.4. Use pyright >=1.1.414
  rather than ignoring Trigger argument errors or forcing an incompatible
  Pydantic downgrade. Explicit TTLCache constructor generics keep cachetools
  inference consistent with that checker.
- All-files pre-commit launches multiple pyright processes. On memory-constrained
  hosts, run whole-project `uv run pyright` once and lint checks sequentially.
