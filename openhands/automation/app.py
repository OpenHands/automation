"""FastAPI application entrypoint."""

import asyncio
import logging
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from openhands.automation.audit_forwarder import audit_forward_loop
from openhands.automation.auth import create_http_client
from openhands.automation.capabilities_router import router as capabilities_router
from openhands.automation.config import ServiceSettings, get_config, get_settings
from openhands.automation.db import (
    create_engine,
    create_read_engine,
    create_session_factory,
    is_sqlite_url,
    normalize_url_for_alembic,
    set_sqlite_mode,
)
from openhands.automation.dispatcher import dispatcher_loop
from openhands.automation.draft_router import router as draft_router
from openhands.automation.event_router import router as event_router
from openhands.automation.factory.card_options import (
    router as factory_card_options_router,
)
from openhands.automation.factory.metrics import router as factory_metrics_router
from openhands.automation.factory.router import router as factory_router
from openhands.automation.git_sync import git_sync_loop
from openhands.automation.git_sync.router import router as git_sync_router
from openhands.automation.kv_router import router as kv_router
from openhands.automation.logger import setup_all_loggers
from openhands.automation.middleware import (
    ApiKeyAwareCORSMiddleware,
    TelemetryContextMiddleware,
)
from openhands.automation.observability import init_observability
from openhands.automation.outcome_router import router as outcome_router
from openhands.automation.preset_router import router as preset_router
from openhands.automation.router import router
from openhands.automation.runtime_policy import refresh_policy, runtime_policy_loop
from openhands.automation.scheduler import scheduler_loop
from openhands.automation.service_router import router as service_router
from openhands.automation.streams import stream_supervisor_loop
from openhands.automation.telemetry import (
    close_telemetry_http_client,
    get_telemetry_http_client,
)
from openhands.automation.telemetry_router import router as telemetry_router
from openhands.automation.uploads import router as uploads_router
from openhands.automation.usage_router import (
    require_service_key,
    router as usage_router,
)
from openhands.automation.utils.timeout import resolve_deployment_timeout_seconds
from openhands.automation.utils.version import get_sdk_version, get_server_version_info
from openhands.automation.watchdog import watchdog_loop
from openhands.automation.webhook_router import router as webhook_router


logger = logging.getLogger("automation.app")


def _find_migrations_path() -> Path:
    # When installed via pip/uvx, migrations are bundled inside
    # automation/migrations.
    package_dir = Path(__file__).parent
    migrations_path = package_dir / "migrations"
    if migrations_path.is_dir():
        return migrations_path
    # Fallback: a source checkout keeps migrations at the repo root --
    # two levels up from openhands/automation, not one.
    repo_root_migrations = package_dir.parent.parent / "migrations"
    if repo_root_migrations.is_dir():
        return repo_root_migrations
    msg = (
        f"Migrations directory not found. "
        f"Checked: {migrations_path}, {repo_root_migrations}"
    )
    raise RuntimeError(msg)


async def run_migrations(settings: ServiceSettings) -> None:
    """Run ``alembic upgrade head`` against the configured database."""
    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config()
    alembic_cfg.set_main_option("script_location", str(_find_migrations_path()))
    if is_sqlite_url(settings.db_url):
        # Set the database URL for Alembic to use (sync version)
        db_url = normalize_url_for_alembic(settings.db_url)
        alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    logger.info("Applying database migrations")
    try:
        # On PostgreSQL the advisory lock in migrations/env.py can wait for
        # another replica, so keep the synchronous upgrade off the event loop.
        await asyncio.to_thread(command.upgrade, alembic_cfg, "head")
    except Exception as e:
        logger.error(f"Failed to apply database migrations: {e}")
        msg = f"Database migration failed. Database may be inconsistent: {e}"
        raise RuntimeError(msg) from e
    logger.info("Database migrations applied successfully")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup/shutdown lifecycle."""
    # Startup
    settings = get_settings()

    # Apply the repo-wide JSON structured-logging convention
    setup_all_loggers()
    init_observability()

    # Silence noisy third-party loggers
    for noisy_logger in (
        "ddtrace",
        "httpx",
        "httpcore",
        "sqlalchemy.engine",  # Suppress SQL statement logging
    ):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    logger.info(
        "Starting OpenHands Automations Service",
        extra={"kv_store_configured": get_config().kv.enabled},
    )

    # Create shared httpx client for auth (stored in app.state for DI)
    app.state.http_client = create_http_client()
    get_telemetry_http_client()

    # Create engine and session factory, store in app.state
    engine_result = await create_engine(settings)
    app.state.engine_result = engine_result
    app.state.engine = engine_result.engine
    app.state.session_factory = create_session_factory(engine_result.engine)

    read_engine_result = await create_read_engine(settings)
    app.state.read_engine_result = read_engine_result
    if read_engine_result is None:
        app.state.read_session_factory = app.state.session_factory
        logger.info("Read-only database not configured; using primary database")
    else:
        app.state.read_session_factory = create_session_factory(
            read_engine_result.engine
        )
        logger.info("Read-only database configured; using separate read engine")

    # Set SQLite mode flag for scheduler/dispatcher to use
    set_sqlite_mode(engine_result.is_sqlite)

    # SQLite always migrates on startup. PostgreSQL migrates here only when
    # AUTOMATION_RUN_MIGRATIONS_ON_STARTUP is set; otherwise run
    # `alembic upgrade head` separately.
    if engine_result.is_sqlite or settings.run_migrations_on_startup:
        await run_migrations(settings)

    # Start the background scheduler and dispatcher
    shutdown_event = asyncio.Event()
    app.state.shutdown_event = shutdown_event
    runtime_policy_task = None
    if settings.uses_runtime_timeout_policy:
        await refresh_policy(app.state.http_client, settings)
        runtime_policy_task = asyncio.create_task(
            runtime_policy_loop(app.state.http_client, settings, shutdown_event)
        )

    # Scheduler: polls automations and creates PENDING runs
    scheduler_task = asyncio.create_task(
        scheduler_loop(
            app.state.session_factory,
            interval_seconds=settings.scheduler_interval_seconds,
            shutdown_event=shutdown_event,
        )
    )
    app.state.scheduler_task = scheduler_task
    logger.info("Background scheduler started")

    # Dispatcher: picks up PENDING runs and dispatches them
    if not settings.base_url:
        logger.warning(
            "AUTOMATION_BASE_URL not set — using localhost. "
            "Sandboxes in the cloud won't be able to reach this URL."
        )
    dispatcher_task = asyncio.create_task(
        dispatcher_loop(
            app.state.session_factory,
            settings=settings,
            interval_seconds=settings.dispatcher_interval_seconds,
            shutdown_event=shutdown_event,
        )
    )
    app.state.dispatcher_task = dispatcher_task
    logger.info("Background dispatcher started")

    # Watchdog: marks stale RUNNING runs as FAILED and runs periodic janitors
    watchdog_task = asyncio.create_task(
        watchdog_loop(
            app.state.session_factory,
            settings=settings,
            shutdown_event=shutdown_event,
        )
    )
    app.state.watchdog_task = watchdog_task
    logger.info("Background watchdog started")

    # Git sync: mirrors each org's automations to/from its own git repo.
    config = get_config()
    if config.git_sync.git_sync_repo_url:
        # Only once a repo exists: without one the loop is idle, and warning
        # about pushing to a repo that isn't configured is noise on the start
        # of every deployment.
        if settings.is_local_mode:
            logger.warning(
                "Git sync is enabled — automation prompts and metadata will be "
                "pushed to %s. Make sure that repo is private, since it may "
                "contain sensitive automation content.",
                config.git_sync.git_sync_repo_url,
            )
        else:
            logger.warning(
                "AUTOMATION_GIT_SYNC_REPO_URL is set but the service is not in "
                "local mode; env-level repo config is ignored there. Each "
                "organization configures its own repo from the Git Sync page."
            )
    # Started in every deployment, configured or not: each org's repo comes
    # from the UI, and gating on it left the loop (and mark_git_sync_dirty)
    # off for the process lifetime, reporting a healthy sync while exporting
    # nothing.
    #
    # Started even while every org is manual-only, since this task is what
    # notices a newly set interval. It idles without syncing until then.
    git_sync_task = asyncio.create_task(
        git_sync_loop(app.state.session_factory, shutdown_event=shutdown_event)
    )
    app.state.git_sync_task = git_sync_task
    logger.info("Background git sync started")

    # Audit forwarder: sends each automation change to the enterprise Audit
    # Log. It exits at once in local mode or without a service key.
    audit_forward_task = asyncio.create_task(
        audit_forward_loop(
            app.state.session_factory,
            app.state.http_client,
            settings,
            shutdown_event,
        )
    )

    # Stream sources: long-lived inbound connections (Slack Socket Mode),
    # one supervised task each. Starts only once an app is configured.
    streams_task = None
    if config.streams.enabled:
        streams_task = asyncio.create_task(
            stream_supervisor_loop(
                app.state.session_factory,
                shutdown_event=shutdown_event,
            )
        )
        app.state.streams_task = streams_task
        logger.info("Background stream supervisor started")

    yield

    # Shutdown
    logger.info("Shutting down background tasks...")
    shutdown_event.set()

    # Wait for all tasks to exit gracefully
    shutdown_tasks: list[tuple[str, asyncio.Task]] = [
        ("scheduler", scheduler_task),
        ("dispatcher", dispatcher_task),
        ("watchdog", watchdog_task),
        ("git_sync", git_sync_task),
        ("audit_forwarder", audit_forward_task),
    ]
    if runtime_policy_task is not None:
        shutdown_tasks.append(("runtime_policy", runtime_policy_task))
    if streams_task is not None:
        shutdown_tasks.append(("streams", streams_task))

    for task_name, task in shutdown_tasks:
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except TimeoutError:
            logger.warning("%s did not exit in time, cancelling", task_name)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    await app.state.http_client.aclose()
    await close_telemetry_http_client()
    if app.state.read_engine_result is not None:
        await app.state.read_engine_result.dispose()
    await app.state.engine_result.dispose()
    logger.info("Automations service shut down")


def _build_cors_origins() -> list[str]:
    """Build the list of allowed CORS origins from settings."""
    settings = get_settings()
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if not origins:
        origins = [settings.openhands_api_base_url]
    return origins


def _create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    # Serve OpenAPI docs under the base path so they're accessible when the app
    # is mounted at /api/automation (e.g., /api/automation/docs).
    base_path = get_settings().base_path
    return FastAPI(
        title="OpenHands Automations Service",
        description=(
            "Scheduled and event-driven automation execution for OpenHands Cloud"
        ),
        version="2.4.0",  # x-release-please-version
        lifespan=lifespan,
        docs_url=f"{base_path}/docs",
        openapi_url=f"{base_path}/openapi.json",
        redoc_url=f"{base_path}/redoc",
    )


app = _create_app()


app.add_middleware(TelemetryContextMiddleware)

# API-key requests (e.g. the local agent-server GUI calling directly from the
# browser) get permissive CORS; cookie/session requests keep the strict
# allowlist below. Mirrors the main cloud API's ApiKeyAwareCORSMiddleware.
app.add_middleware(
    ApiKeyAwareCORSMiddleware,
    allow_origins=_build_cors_origins(),
)

_base_path = get_settings().base_path

# Include specific routers BEFORE main router to avoid route conflict.
# The main router has /v1/{automation_id} which would match any /v1/<path>
# and fail UUID validation.
app.include_router(uploads_router, prefix=_base_path)
app.include_router(capabilities_router, prefix=_base_path)
app.include_router(preset_router, prefix=_base_path)
app.include_router(draft_router, prefix=_base_path)
app.include_router(event_router, prefix=_base_path)
app.include_router(webhook_router, prefix=_base_path)
app.include_router(factory_card_options_router, prefix=_base_path)
app.include_router(factory_metrics_router, prefix=_base_path)
app.include_router(factory_router, prefix=_base_path)
app.include_router(service_router, prefix=_base_path)
app.include_router(telemetry_router, prefix=_base_path)
app.include_router(usage_router, prefix=_base_path)
app.include_router(git_sync_router, prefix=_base_path)

app.include_router(kv_router, prefix=_base_path)
app.include_router(outcome_router, prefix=_base_path)
app.include_router(router, prefix=_base_path)


# Static /health and /ready paths are a convenience for k8s probes — the fixed
# path requires less templating.  Base-path endpoints are still available for
# publicly-routed traffic like integration tests.
@app.get("/health")
@app.get(f"{_base_path}/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
@app.get(f"{_base_path}/ready")
async def readiness():
    """Readiness probe — checks DB connectivity.

    Returns 503 when the DB is unreachable so Kubernetes stops routing traffic.
    """
    try:
        async with app.state.engine.connect():
            pass
    except Exception as e:
        failure = (type(e), str(e))
        # No await between comparing and updating the last probe result.
        if failure != getattr(app.state, "readiness_failure", None):
            app.state.readiness_failure = failure
            logger.error("Readiness check failed: %s", e, exc_info=True)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "error": "database unavailable"},
        )

    if getattr(app.state, "readiness_failure", None) is not None:
        app.state.readiness_failure = None
        logger.info("Readiness check recovered")
    return {"status": "ready"}


@app.get("/sdk-version")
@app.get(f"{_base_path}/sdk-version")
async def sdk_version():
    """Return the SDK version this service is running.

    Called by setup.sh inside every automation sandbox to determine which
    openhands-sdk version to install.  No authentication required — the
    version string is not sensitive and must be readable before credentials
    are available in the sandbox.
    """
    try:
        version = get_sdk_version()
    except PackageNotFoundError:
        return JSONResponse(
            status_code=503,
            content={"error": "openhands-sdk package not found"},
        )
    return {"version": version}


@app.get("/server_info")
@app.get(f"{_base_path}/server_info")
async def server_info():
    """Return public metadata about the automation service."""
    try:
        return get_server_version_info()
    except PackageNotFoundError:
        return JSONResponse(
            status_code=503,
            content={"error": "openhands-sdk package not found"},
        )


class DeploymentTimeouts(BaseModel):
    default_run_duration: int
    max_run_duration: int


@app.get(
    f"{_base_path}/v1/service/deployment-timeouts",
    tags=["Service"],
    dependencies=[Depends(require_service_key)],
)
async def get_deployment_timeouts() -> DeploymentTimeouts:
    """Report the inherited run times when no Super Admin overrides are set."""
    return DeploymentTimeouts(
        default_run_duration=resolve_deployment_timeout_seconds(None),
        max_run_duration=get_config().sandbox.max_run_duration,
    )
