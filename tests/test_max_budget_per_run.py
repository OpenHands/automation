"""``max_budget_per_run``: a per-run USD cap for automation conversations.

The cap is stored on the automation and snapshotted on each run. Service-started
conversations receive it in the start request; custom SDK code receives it in
``AUTOMATION_MAX_BUDGET_PER_RUN`` and must pass it to conversations it starts.
These tests cover the definition (API, drafts, git sync), the snapshot, the
agent-server capability/readback helpers, and structured budget-stop callbacks.
The dispatch sequence is in ``test_conversation_start.py``.
"""

import io
import math
import tarfile
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError

from openhands.automation.dispatcher import _budget_mode_conflict
from openhands.automation.draft_router import _materialize_prompt_draft
from openhands.automation.exceptions import ConversationStartError
from openhands.automation.git_sync.loop import _Owner, _validate_and_resolve_fields
from openhands.automation.git_sync.serializer import (
    DeserializedAutomation,
    serialize_automation,
)
from openhands.automation.models import (
    Automation,
    AutomationRun,
    AutomationRunStatus,
    AutomationState,
)
from openhands.automation.preset_router import (
    CreatePromptAutomationRequest,
    _generate_plugin_tarball,
    _generate_tarball,
    stock_prompt_tarball,
)
from openhands.automation.schemas import (
    MAX_BUDGET_PER_RUN_CONTINUE_CONVERSATION_ERROR,
    UpdateAutomationRequest,
    max_budget_per_run_conflict,
    validate_max_budget_per_run,
)
from openhands.automation.utils import conversation_outcome as outcome_module
from openhands.automation.utils.conversation_budget import (
    BUDGET_UNSUPPORTED,
    BUDGET_UNVERIFIED,
    CONVERSATION_BUDGET_CAPABILITY,
    CONVERSATION_ERROR_EVENT_KIND,
    budget_matches,
    fetch_latest_conversation_error,
    verify_agent_server_budget_capability,
    verify_conversation_budget,
)
from openhands.automation.utils.run import create_pending_run
from openhands.automation.utils.tarball_validation import build_internal_url
from openhands.automation.utils.webhook import create_automation_run
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.plugin import PluginSource
from openhands.workspace import RepoSource


TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")
CONVERSATION_ID = "9f1b2c3d-0000-4000-8000-00000000cccc"
CRON = {"type": "cron", "schedule": "0 9 * * 1", "timezone": "UTC"}
CONTINUED = {
    "type": "event",
    "source": "qa-src",
    "on": "qa.*",
    "destination": "continue_conversation",
    "subject_key_expr": "id",
}
INVALID_CAPS = [0, -1, -0.01, math.inf, -math.inf, math.nan, "abc"]


def _prompt_request(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Capped", "prompt": "hi", "trigger": CRON}
    body.update(overrides)
    return body


def _prompt_automation(**overrides: Any) -> Automation:
    values: dict[str, Any] = {
        "user_id": TEST_USER_ID,
        "org_id": TEST_ORG_ID,
        "name": "Capped prompt",
        "prompt": "hi",
        "preset_metadata": {"preset_type": "prompt", "prompt": "hi"},
        "trigger": CRON,
        "tarball_path": "s3://bucket/code.tar.gz",
        "entrypoint": ".venv/bin/python main.py",
        "setup_script_path": "setup.sh",
        "enabled": True,
        "state": AutomationState.ACTIVE,
    }
    values.update(overrides)
    return Automation(**values)


# --- Definition: validation -------------------------------------------------


class TestValidation:
    """The same constraints as the agent server's StartConversationRequest."""

    @pytest.mark.parametrize("cap", [0.01, 1, 2.5, 1e6])
    def test_a_positive_finite_cap_is_accepted(self, cap):
        body = CreatePromptAutomationRequest.model_validate(
            _prompt_request(max_budget_per_run=cap)
        )
        assert body.max_budget_per_run == float(cap)
        assert validate_max_budget_per_run(cap) == float(cap)

    @pytest.mark.parametrize("cap", INVALID_CAPS)
    def test_zero_negative_and_non_finite_caps_are_refused(self, cap):
        with pytest.raises(ValidationError):
            CreatePromptAutomationRequest.model_validate(
                _prompt_request(max_budget_per_run=cap)
            )
        with pytest.raises(ValidationError):
            UpdateAutomationRequest.model_validate({"max_budget_per_run": cap})
        with pytest.raises(ValueError):
            validate_max_budget_per_run(cap)

    def test_no_cap_is_the_default(self):
        body = CreatePromptAutomationRequest.model_validate(_prompt_request())
        assert body.max_budget_per_run is None
        assert validate_max_budget_per_run(None) is None

    def test_a_continued_conversation_cannot_be_capped(self):
        with pytest.raises(ValidationError, match="continue_conversation"):
            CreatePromptAutomationRequest.model_validate(
                _prompt_request(trigger=CONTINUED, max_budget_per_run=1)
            )
        # Uncapped, it is accepted as before.
        CreatePromptAutomationRequest.model_validate(_prompt_request(trigger=CONTINUED))

    def test_patch_null_is_a_clear_and_omission_is_no_change(self):
        cleared = UpdateAutomationRequest.model_validate({"max_budget_per_run": None})
        assert "max_budget_per_run" in cleared.model_dump(exclude_unset=True)
        untouched = UpdateAutomationRequest.model_validate({"name": "x"})
        assert "max_budget_per_run" not in untouched.model_dump(exclude_unset=True)

    @pytest.mark.parametrize(
        ("preset_type", "plugin_spec", "trigger", "expected"),
        [
            ("prompt", None, CRON, None),
            ("plugin", None, CRON, None),
            ("plugin_spec", {"plugin": {}}, CRON, None),
            (None, None, CRON, None),
            ("prompt", None, CONTINUED, MAX_BUDGET_PER_RUN_CONTINUE_CONVERSATION_ERROR),
        ],
    )
    def test_only_continued_conversations_reject_budget_caps(
        self, preset_type, plugin_spec, trigger, expected
    ):
        assert (
            max_budget_per_run_conflict(
                1.0, trigger=trigger, preset_type=preset_type, plugin_spec=plugin_spec
            )
            == expected
        )
        # No cap never conflicts: uncapped automations are unchanged.
        assert (
            max_budget_per_run_conflict(
                None, trigger=trigger, preset_type=preset_type, plugin_spec=plugin_spec
            )
            is None
        )


# --- Definition: API --------------------------------------------------------


@pytest.mark.asyncio
class TestApi:
    @pytest.fixture(autouse=True)
    def file_store(self):
        from openhands.automation.app import app
        from openhands.automation.storage import get_file_store

        store = MagicMock()

        async def write_stream(
            path: str,
            stream: AsyncIterator[bytes],
            max_size: int | None = None,
            content_type: str = "application/octet-stream",
        ) -> int:
            return sum([len(chunk) async for chunk in stream])

        store.write_stream = AsyncMock(side_effect=write_stream)
        store.delete = MagicMock()
        app.dependency_overrides[get_file_store] = lambda: store
        yield store
        app.dependency_overrides.pop(get_file_store, None)

    async def test_a_prompt_preset_stores_and_reports_its_cap(
        self, async_client, async_session
    ):
        response = await async_client.post(
            "/api/automation/v1/preset/prompt",
            json=_prompt_request(max_budget_per_run=2.5),
        )

        assert response.status_code == 201, response.text
        assert response.json()["max_budget_per_run"] == 2.5
        automation = await async_session.get(
            Automation, uuid.UUID(response.json()["id"])
        )
        assert automation is not None
        assert automation.max_budget_per_run == 2.5

    async def test_an_uncapped_prompt_preset_reports_null(self, async_client):
        response = await async_client.post(
            "/api/automation/v1/preset/prompt", json=_prompt_request()
        )

        assert response.status_code == 201, response.text
        assert response.json()["max_budget_per_run"] is None

    @pytest.mark.parametrize("cap", [0, -1])
    async def test_an_invalid_cap_is_a_422(self, async_client, cap):
        response = await async_client.post(
            "/api/automation/v1/preset/prompt",
            json=_prompt_request(max_budget_per_run=cap),
        )
        assert response.status_code == 422

    async def test_raw_custom_automation_stores_and_reports_its_cap(self, async_client):
        response = await async_client.post(
            "/api/automation/v1",
            json={
                "name": "Custom",
                "trigger": CRON,
                "tarball_path": "s3://bucket/code.tar.gz",
                "entrypoint": "uv run main.py",
                "max_budget_per_run": 1,
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["max_budget_per_run"] == 1

    async def test_patch_sets_preserves_and_clears_the_cap(
        self, async_client, async_session
    ):
        automation = _prompt_automation()
        async_session.add(automation)
        await async_session.commit()
        url = f"/api/automation/v1/{automation.id}"

        set_ = await async_client.patch(url, json={"max_budget_per_run": 3})
        assert set_.status_code == 200, set_.text
        assert set_.json()["max_budget_per_run"] == 3

        renamed = await async_client.patch(url, json={"name": "Renamed"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["max_budget_per_run"] == 3

        cleared = await async_client.patch(url, json={"max_budget_per_run": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["max_budget_per_run"] is None
        await async_session.refresh(automation)
        assert automation.max_budget_per_run is None

    async def test_patch_sets_a_cap_on_a_custom_tarball(
        self, async_client, async_session
    ):
        automation = _prompt_automation(preset_metadata=None, prompt=None)
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"max_budget_per_run": 1}
        )

        assert response.status_code == 200, response.text
        assert response.json()["max_budget_per_run"] == 1
        cleared = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"max_budget_per_run": None}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["max_budget_per_run"] is None

    async def test_patch_refuses_a_cap_on_a_continued_conversation(
        self, async_client, async_session
    ):
        automation = _prompt_automation(trigger=CONTINUED, keep_alive=True)
        async_session.add(automation)
        await async_session.commit()

        response = await async_client.patch(
            f"/api/automation/v1/{automation.id}", json={"max_budget_per_run": 1}
        )

        assert response.status_code == 422
        assert "continue_conversation" in response.text
        await async_session.refresh(automation)
        assert automation.max_budget_per_run is None


# --- Run snapshot -----------------------------------------------------------


@pytest.mark.asyncio
class TestRunSnapshot:
    async def test_scheduled_and_manual_runs_keep_the_cap_they_were_created_with(
        self, async_session
    ):
        automation = _prompt_automation(max_budget_per_run=4.0)
        async_session.add(automation)
        await async_session.commit()

        run = await create_pending_run(async_session, automation)
        await async_session.commit()
        automation.max_budget_per_run = None
        await async_session.commit()
        await async_session.refresh(run)

        assert run.max_budget_per_run == 4.0

    async def test_event_runs_take_the_cap(self, async_session):
        automation = _prompt_automation(max_budget_per_run=0.5)
        async_session.add(automation)
        await async_session.commit()

        run = await create_automation_run(automation, async_session, event_payload={})
        await async_session.commit()

        assert run.max_budget_per_run == 0.5

    async def test_uncapped_automations_create_uncapped_runs(self, async_session):
        automation = _prompt_automation()
        async_session.add(automation)
        await async_session.commit()

        run = await create_pending_run(async_session, automation)

        assert run.max_budget_per_run is None


# --- Readback from the owning agent server ----------------------------------


def _agent_server(info: dict[str, Any] | None, status: int = 200):
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if info is None:
            return httpx.Response(status, json={"detail": "Not Found"})
        return httpx.Response(status, json=info)

    return requests, httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _agent_server_info(info: dict[str, Any] | None, status: int = 200):
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if info is None:
            return httpx.Response(status, json={"detail": "Not Found"})
        return httpx.Response(status, json=info)

    return requests, httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
class TestReadback:
    async def test_a_matching_cap_passes(self):
        requests, client = _agent_server(
            {"id": CONVERSATION_ID, "max_budget_per_run": 2.5}
        )
        async with client:
            await verify_conversation_budget(
                client, "http://agent.test/", "sk-session", CONVERSATION_ID, 2.5
            )

        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == (
            f"http://agent.test/api/conversations/{CONVERSATION_ID}"
        )
        assert request.headers["X-Session-API-Key"] == "sk-session"

    @pytest.mark.parametrize(
        "info",
        [
            # An agent server without conversation budgets.
            {"id": CONVERSATION_ID},
            # An app server that dropped the field: the conversation is uncapped.
            {"id": CONVERSATION_ID, "max_budget_per_run": None},
            {"id": CONVERSATION_ID, "max_budget_per_run": 5.0},
            {"id": CONVERSATION_ID, "max_budget_per_run": "2.5"},
            {"id": CONVERSATION_ID, "max_budget_per_run": True},
        ],
    )
    async def test_anything_else_fails_closed(self, info):
        _, client = _agent_server(info)
        async with client:
            with pytest.raises(ConversationStartError) as raised:
                await verify_conversation_budget(
                    client, "http://agent.test", "sk", CONVERSATION_ID, 2.5
                )
        assert raised.value.code == BUDGET_UNVERIFIED
        assert raised.value.transient is False

    async def test_a_missing_conversation_is_final(self):
        _, client = _agent_server(None, status=404)
        async with client:
            with pytest.raises(ConversationStartError) as raised:
                await verify_conversation_budget(
                    client, "http://agent.test", "sk", CONVERSATION_ID, 2.5
                )
        assert raised.value.code == BUDGET_UNVERIFIED
        assert raised.value.transient is False
        assert raised.value.status_code == 404

    async def test_an_unavailable_agent_server_is_transient(self):
        _, client = _agent_server({"detail": "down"}, status=503)
        async with client:
            with pytest.raises(ConversationStartError) as raised:
                await verify_conversation_budget(
                    client, "http://agent.test", "sk", CONVERSATION_ID, 2.5
                )
        assert raised.value.code == BUDGET_UNVERIFIED
        assert raised.value.transient is True

        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as down:
            with pytest.raises(ConversationStartError) as raised:
                await verify_conversation_budget(
                    down, "http://agent.test", "sk", CONVERSATION_ID, 2.5
                )
        assert raised.value.transient is True

    def test_budget_matches_tolerates_only_float_noise(self):
        assert budget_matches(0.1 + 0.2, 0.3)
        assert budget_matches(3, 3.0)
        assert not budget_matches(3.01, 3.0)
        assert not budget_matches(math.inf, math.inf)
        assert not budget_matches(None, 1.0)


# --- How a budget stop is recorded ------------------------------------------


def _budget_error_event() -> dict[str, Any]:
    return ConversationErrorEvent(
        source="environment",
        code="MaxBudgetReached",
        detail=(
            "Agent reached maximum budget limit ($1.0000); accumulated cost $1.0420."
        ),
    ).model_dump(mode="json")


async def _capped_running_run(
    session: Any,
    automation: Automation,
    *,
    capped_conversation_id: str | None = CONVERSATION_ID,
) -> AutomationRun:
    """A capped run as the dispatcher leaves it once its cap is verified."""
    run = AutomationRun(
        automation_id=automation.id,
        status=AutomationRunStatus.RUNNING,
        max_budget_per_run=automation.max_budget_per_run,
        run_metadata=(
            {"capped_conversation_id": capped_conversation_id}
            if capped_conversation_id is not None
            else None
        ),
    )
    session.add(run)
    await session.commit()
    return run


@pytest.mark.asyncio
class TestBudgetCapabilityGate:
    async def test_agent_server_capability_allows_capped_dispatch(self):
        requests, client = _agent_server_info(
            {"capabilities": [CONVERSATION_BUDGET_CAPABILITY]}
        )
        async with client:
            await verify_agent_server_budget_capability(
                client, "http://agent.test/", "sk-session"
            )

        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "http://agent.test/server_info"
        assert request.headers["X-Session-API-Key"] == "sk-session"

    @pytest.mark.parametrize(
        "info",
        [
            {},
            {"capabilities": []},
            {"capabilities": ["other"]},
        ],
    )
    async def test_missing_capability_fails_closed(self, info):
        _, client = _agent_server_info(info)
        async with client:
            with pytest.raises(ConversationStartError) as raised:
                await verify_agent_server_budget_capability(
                    client, "http://agent.test", "sk"
                )
        assert raised.value.code == BUDGET_UNSUPPORTED
        assert raised.value.transient is False

    async def test_unavailable_capability_route_is_transient(self):
        _, client = _agent_server_info({"detail": "down"}, status=503)
        async with client:
            with pytest.raises(ConversationStartError) as raised:
                await verify_agent_server_budget_capability(
                    client, "http://agent.test", "sk"
                )
        assert raised.value.code == BUDGET_UNSUPPORTED
        assert raised.value.transient is True


@pytest.mark.asyncio
class TestBudgetStop:
    async def test_reads_the_latest_conversation_error(self):
        event = _budget_error_event()
        requests: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"items": [event]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            found = await fetch_latest_conversation_error(
                client, "http://agent.test", "sk", CONVERSATION_ID
            )

        assert found == event
        (request,) = requests
        assert request.url.path == f"/api/conversations/{CONVERSATION_ID}/events/search"
        assert request.url.params["kind"] == CONVERSATION_ERROR_EVENT_KIND
        assert request.url.params["sort_order"] == "TIMESTAMP_DESC"
        assert request.headers["X-Session-API-Key"] == "sk"

    async def test_only_a_capped_run_is_looked_up(self, monkeypatch):
        fetch = AsyncMock(return_value=_budget_error_event())
        monkeypatch.setattr(outcome_module, "_fetch_from_run_agent_server", fetch)
        run = cast(AutomationRun, SimpleNamespace(id="r", max_budget_per_run=None))

        assert (
            await outcome_module.fetch_budget_stop_error_for_run(run, CONVERSATION_ID)
            is None
        )
        fetch.assert_not_awaited()

    async def test_a_capped_run_gets_the_typed_event(self, monkeypatch):
        monkeypatch.setattr(
            outcome_module,
            "_fetch_from_run_agent_server",
            AsyncMock(return_value=_budget_error_event()),
        )
        run = cast(AutomationRun, SimpleNamespace(id="r", max_budget_per_run=1.0))

        event = await outcome_module.fetch_budget_stop_error_for_run(
            run, CONVERSATION_ID
        )

        assert isinstance(event, ConversationErrorEvent)
        assert event.code == "MaxBudgetReached"

    async def test_another_error_is_not_a_budget_stop(self, monkeypatch):
        other = {**_budget_error_event(), "code": "LLMAuthenticationError"}
        monkeypatch.setattr(
            outcome_module,
            "_fetch_from_run_agent_server",
            AsyncMock(return_value=other),
        )
        run = cast(AutomationRun, SimpleNamespace(id="r", max_budget_per_run=1.0))

        assert (
            await outcome_module.fetch_budget_stop_error_for_run(run, CONVERSATION_ID)
            is None
        )

    async def test_the_callback_records_a_typed_budget_stop(
        self, async_client, async_session
    ):
        """A structured SDK callback error is the authoritative budget stop."""
        automation = _prompt_automation(max_budget_per_run=1.0)
        async_session.add(automation)
        await async_session.commit()
        run = await _capped_running_run(async_session, automation)
        claimed = _budget_error_event()

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": CONVERSATION_ID,
                "error": claimed,
            },
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(run)
        assert run.status == AutomationRunStatus.FAILED
        detail = cast(dict, run.status_detail)
        assert detail["code"] == "MaxBudgetReached"
        assert detail["kind"] == "quota"
        assert detail["transient"] is False
        assert detail["budget_stop"] is True
        assert detail["budget_stop_event_id"] == claimed["id"]
        assert "maximum budget" in (run.error_detail or "")

    @pytest.mark.parametrize(
        "callback_conversation_id",
        ["9f1b2c3d-0000-4000-8000-00000000dddd", None],
        ids=["another-conversation", "none"],
    )
    async def test_the_structured_budget_stop_is_not_bound_to_readback_conversation(
        self, async_client, async_session, callback_conversation_id
    ):
        automation = _prompt_automation(max_budget_per_run=1.0)
        async_session.add(automation)
        await async_session.commit()
        run = await _capped_running_run(async_session, automation)

        body: dict[str, Any] = {"status": "FAILED", "error": _budget_error_event()}
        if callback_conversation_id is not None:
            body["conversation_id"] = callback_conversation_id
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete", json=body
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(run)
        detail = cast(dict, run.status_detail)
        assert detail["budget_stop"] is True
        assert detail["code"] == "MaxBudgetReached"

    async def test_a_string_budget_error_is_recorded_without_budget_marker(
        self, async_client, async_session
    ):
        automation = _prompt_automation(max_budget_per_run=1.0)
        async_session.add(automation)
        await async_session.commit()
        run = await _capped_running_run(async_session, automation)

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": CONVERSATION_ID,
                "error": "Conversation run failed: MaxBudgetReached: ...",
            },
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(run)
        detail = cast(dict, run.status_detail)
        assert "budget_stop" not in detail
        assert run.error_detail == "Conversation run failed: MaxBudgetReached: ..."

    async def test_a_typed_error_that_is_not_a_budget_stop_is_unmarked(
        self, async_client, async_session
    ):
        automation = _prompt_automation(max_budget_per_run=1.0)
        async_session.add(automation)
        await async_session.commit()
        run = await _capped_running_run(async_session, automation)
        other = {**_budget_error_event(), "code": "LLMAuthenticationError"}

        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": CONVERSATION_ID,
                "error": other,
            },
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(run)
        detail = cast(dict, run.status_detail)
        assert detail["code"] == "LLMAuthenticationError"
        assert "budget_stop" not in detail

    async def test_an_uncapped_failure_is_recorded_as_before(
        self, async_client, async_session, monkeypatch
    ):
        automation = _prompt_automation()
        async_session.add(automation)
        await async_session.commit()
        run = AutomationRun(
            automation_id=automation.id, status=AutomationRunStatus.RUNNING
        )
        async_session.add(run)
        await async_session.commit()
        monkeypatch.setattr(
            "openhands.automation.router.fetch_latest_finish_tool_response_for_run",
            AsyncMock(return_value=None),
        )
        response = await async_client.post(
            f"/api/automation/v1/runs/{run.id}/complete",
            json={
                "status": "FAILED",
                "conversation_id": CONVERSATION_ID,
                "error": "boom",
            },
        )

        assert response.status_code == 200, response.text
        await async_session.refresh(run)
        assert run.error_detail == "boom"
        assert cast(dict, run.status_detail)["kind"] == "execution_error"


# --- Dispatch: the stock runner ---------------------------------------------


def _tar(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _tar_files(tarball: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        return {
            m.name: cast(Any, tar.extractfile(m)).read().decode()
            for m in tar.getmembers()
            if m.isfile()
        }


class TestStockRunner:
    def test_keeps_only_the_prompt_and_repositories(self):
        stored = _tar_files(
            _generate_tarball("hi", [RepoSource(url="https://github.com/a/b")])
        )
        stored.update({"json.py": "raise SystemExit", "finish_tool_hook.py": "x"})

        rebuilt = stock_prompt_tarball(_tar(stored))

        assert rebuilt is not None
        files = _tar_files(rebuilt)
        assert set(files) == {
            "main.py",
            "outcome_prompt.py",
            "finish_tool_hook.py",
            "setup.sh",
            "prompt.txt",
            "repos_config.json",
        }
        assert files["prompt.txt"] == "hi"
        assert files["repos_config.json"] == stored["repos_config.json"]
        assert files["finish_tool_hook.py"] != "x"
        assert files["main.py"] == _tar_files(_generate_tarball("hi"))["main.py"]

    @pytest.mark.parametrize(
        "stored",
        [
            _tar({"main.py": "print('mine')\n", "prompt.txt": "hi"}),
            _tar({"run.sh": "echo"}),
            b"not a tarball",
        ],
        ids=["custom-main", "no-preset-files", "not-a-tarball"],
    )
    def test_anything_but_a_prompt_preset_is_refused(self, stored):
        assert stock_prompt_tarball(stored) is None

    def test_a_plugin_preset_is_refused(self):
        stored = _generate_plugin_tarball(
            [PluginSource(source="github:acme/plugin")], "hi", []
        )
        assert stock_prompt_tarball(stored) is None

    @pytest.mark.asyncio
    async def test_a_prompt_draft_passes_the_dispatch_gate(self, monkeypatch):
        """The draft's hidden test-run automation is a stock prompt preset."""
        written: dict[str, bytes] = {}
        upload_path = build_internal_url(uuid.uuid4())

        async def write(**kwargs: Any) -> str:
            written["tarball"] = kwargs["tarball_content"]
            return upload_path

        monkeypatch.setattr(
            "openhands.automation.draft_router._write_generated_tarball", write
        )
        monkeypatch.setattr(
            "openhands.automation.draft_router.resolve_model_profile_for_user",
            lambda model, user: model,
        )
        body = CreatePromptAutomationRequest.model_validate(
            _prompt_request(max_budget_per_run=1.5)
        )

        fields = await _materialize_prompt_draft(
            body, MagicMock(), MagicMock(), MagicMock(), MagicMock()
        )

        automation = cast(
            Automation,
            SimpleNamespace(
                plugin_spec=None,
                preset_metadata=fields["preset_metadata"],
                tarball_path=fields["tarball_path"],
                entrypoint=fields["entrypoint"],
                setup_script_path=fields["setup_script_path"],
            ),
        )
        run = cast(
            AutomationRun,
            SimpleNamespace(
                max_budget_per_run=fields["max_budget_per_run"], subject_key=None
            ),
        )
        backend = cast(Any, SimpleNamespace(is_local_mode=False))
        assert _budget_mode_conflict(automation, run, backend) is None
        assert stock_prompt_tarball(written["tarball"]) is not None


# --- Git sync ---------------------------------------------------------------


def _synced_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": "Capped prompt",
        "entrypoint": ".venv/bin/python main.py",
        "setup_script_path": "setup.sh",
        "trigger": CRON,
        "prompt": "hi",
        "preset_metadata": {"preset_type": "prompt", "prompt": "hi"},
        "tarball_source": {"type": "external", "url": "https://example.com/c.tar.gz"},
        "state": "ACTIVE",
    }
    fields.update(overrides)
    return fields


async def _resolve(
    session, fields: dict[str, Any], existing: Automation | None = None
) -> dict[str, Any]:
    return await _validate_and_resolve_fields(
        session,
        fields,
        DeserializedAutomation(fields=fields, tarball_bytes=None),
        "capped-prompt",
        [],
        _Owner(TEST_USER_ID, TEST_ORG_ID),
        existing=existing,
    )


class TestGitSync:
    def test_export_writes_a_cap_and_omits_none(self):
        import yaml

        capped = _prompt_automation(
            id=uuid.uuid4(), max_budget_per_run=2.5, tarball_path="https://e.com/c.tgz"
        )
        uncapped = _prompt_automation(
            id=uuid.uuid4(), tarball_path="https://e.com/c.tgz"
        )

        def exported(automation: Automation) -> dict[str, Any]:
            files = serialize_automation(automation, None)
            return yaml.safe_load(files["automation.yaml"])

        assert exported(capped)["max_budget_per_run"] == 2.5
        assert "max_budget_per_run" not in exported(uncapped)

    @pytest.mark.asyncio
    async def test_a_missing_key_keeps_the_live_cap(self, async_session):
        existing = _prompt_automation(max_budget_per_run=2.5)
        async_session.add(existing)
        await async_session.commit()

        values = await _resolve(async_session, _synced_fields(), existing)

        assert values["max_budget_per_run"] == 2.5

    @pytest.mark.asyncio
    async def test_an_explicit_value_or_null_is_applied(self, async_session):
        existing = _prompt_automation(max_budget_per_run=2.5)
        async_session.add(existing)
        await async_session.commit()

        raised = await _resolve(
            async_session, _synced_fields(max_budget_per_run=7), existing
        )
        cleared = await _resolve(
            async_session, _synced_fields(max_budget_per_run=None), existing
        )

        assert raised["max_budget_per_run"] == 7.0
        assert cleared["max_budget_per_run"] is None

    @pytest.mark.asyncio
    async def test_a_new_folder_without_the_key_is_uncapped(self, async_session):
        values = await _resolve(async_session, _synced_fields())
        assert values["max_budget_per_run"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cap", [0, -1, "abc"])
    async def test_an_invalid_cap_skips_the_directory(self, async_session, cap):
        with pytest.raises(ValueError, match="max_budget_per_run"):
            await _resolve(async_session, _synced_fields(max_budget_per_run=cap))

    @pytest.mark.asyncio
    async def test_a_conflicting_change_skips_the_directory_and_keeps_the_cap(
        self, async_session
    ):
        """A git edit that turns a capped automation into a continued
        conversation is refused, rather than silently dropping the cap."""
        existing = _prompt_automation(max_budget_per_run=2.5)
        async_session.add(existing)
        await async_session.commit()

        with pytest.raises(ValueError, match="continue_conversation"):
            await _resolve(
                async_session,
                _synced_fields(trigger=CONTINUED, keep_alive=True),
                existing,
            )
        with pytest.raises(ValueError, match="prompt preset"):
            await _resolve(
                async_session,
                _synced_fields(preset_metadata={"preset_type": "plugin"}),
                existing,
            )
        assert existing.max_budget_per_run == 2.5
