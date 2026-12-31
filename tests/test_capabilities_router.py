"""Tests for the capabilities and preflight validation endpoints."""

import dataclasses
import json
import uuid

import httpx
import pytest

from openhands.automation.app import app
from openhands.automation.auth import authenticate_request
from openhands.automation.config import clear_config_cache
from openhands.automation.models import ConcurrencyPool, CustomWebhook
from openhands.automation.schemas import CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR
from openhands.workspace import GitProvider, RepoSource


# Test UUID matching mock_authenticated_user fixture
TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")

CAPABILITIES_URL = "/api/automation/v1/capabilities"
VALIDATE_URL = "/api/automation/v1/validate"

CRON_DRAFT = {
    "name": "PR reviewer",
    "prompt": "Review open pull requests.",
    "repos": [
        {"url": "OpenHands/agent-server-gui", "ref": "main", "provider": "github"}
    ],
    "trigger": {"type": "cron", "schedule": "*/15 * * * *", "timezone": "UTC"},
}

EVENT_DRAFT = {
    "name": "Mention responder",
    "prompt": "Reply to the comment that mentioned us.",
    "trigger": {
        "type": "event",
        "source": "github",
        "on": "issue_comment.created",
        "filter": "icontains(comment.body, '@openhands')",
    },
}

SLACK_TEAM_ID = "T12345678"
SLACK_BOT_USER_ID = "U87654321"


def slack_apps_env(org_id: uuid.UUID = TEST_ORG_ID) -> str:
    return json.dumps(
        [
            {
                "org_id": str(org_id),
                "app_token": "xapp-1",
                "bot_token": "xoxb-1",
                "team_id": SLACK_TEAM_ID,
                "bot_user_id": SLACK_BOT_USER_ID,
            }
        ]
    )


def slack_mention_event(text: str = "<@U87654321> hello") -> dict:
    return {
        "team_id": SLACK_TEAM_ID,
        "event_id": "Ev123",
        "event": {
            "type": "app_mention",
            "user": "U111",
            "channel": "C222",
            "ts": "1700000000.000100",
            "text": text,
        },
    }


BUNDLE_DRAFT = {
    "name": "PR reviewer",
    "tarball_path": "oh-internal://uploads/12345678-1234-1234-1234-123456789abc",
    "entrypoint": "uv run main.py",
    "trigger": {"type": "cron", "schedule": "*/15 * * * *", "timezone": "UTC"},
}

GITHUB_USER = {"id": 3, "login": "someone"}


def with_trigger(draft: dict, **overrides: str) -> dict:
    """Copy a draft with individual trigger fields replaced."""
    return {**draft, "trigger": {**draft["trigger"], **overrides}}


def preflight(draft: dict, **extra: object) -> dict:
    """Build a preflight request body, defaulting to the prompt-preset endpoint."""
    return {
        "automationId": "github-pr-reviewer",
        "endpoint": "/v1/preset/prompt",
        "draft": draft,
        **extra,
    }


def comment_event(body: str) -> dict:
    """A GitHub issue_comment payload carrying the given comment text."""
    return {
        "action": "created",
        "issue": {"number": 7, "title": "A bug", "state": "open", "user": GITHUB_USER},
        "comment": {"id": 1, "body": body, "user": GITHUB_USER},
        "repository": {
            "id": 2,
            "name": "agent-server-gui",
            "full_name": "OpenHands/agent-server-gui",
            "private": False,
        },
        "sender": GITHUB_USER,
    }


def addressed_errors(body: dict) -> list[tuple[str | None, str]]:
    """The field and code of every reported error, in order."""
    return [(error["field"], error["code"]) for error in body["errors"]]


@pytest.fixture(autouse=True)
def reset_config_cache():
    """Configuration is cached, so each test reads it fresh and leaves it clean."""
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture
def ready_deployment(monkeypatch):
    """A deployment that can mint the API key every run needs.

    Nothing is advertised at all without it, so a test asserting on what a
    deployment offers has to say so rather than inherit it from the environment.
    """
    monkeypatch.setenv("AUTOMATION_SERVICE_KEY", "service-key")
    clear_config_cache()


@pytest.fixture
def configured_deployment(ready_deployment, monkeypatch):
    """A deployment that receives webhooks, mints API keys, and stores state."""
    monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "webhook-secret")
    monkeypatch.setenv("AUTOMATION_KV_SECRET", "kv-secret")
    clear_config_cache()


class TestGetCapabilities:
    """Tests for GET /v1/capabilities endpoint."""

    async def test_agent_profiles_are_offered_without_an_agent_server(
        self, async_client, ready_deployment, monkeypatch
    ):
        """In cloud mode the OpenHands app server resolves the profile."""
        monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        assert "agentProfiles" in response.json()["features"]
        assert "pluginSpecAgentProfiles" in response.json()["features"]
        assert "presetAgentProfiles" in response.json()["features"]

    async def test_configured_deployment_advertises_event_support(
        self, async_client, configured_deployment
    ):
        """A deployment that can receive webhooks offers both trigger kinds."""
        response = await async_client.get(CAPABILITIES_URL)

        assert response.status_code == 200
        body = response.json()
        assert body["ready"] is True
        assert body["triggerKinds"] == ["cron", "event"]
        assert body["eventSources"] == [
            "azure_devops",
            "bitbucket_data_center",
            "github",
            "jira_dc",
        ]
        assert body["eventTypes"] == [
            "check_run.*",
            "check_suite.*",
            "issue_comment.*",
            "issues.*",
            "pull_request.*",
            "pull_request_review.*",
            "push",
            "release.*",
            "status",
            "workflow_run.*",
        ]
        by_source = body["eventTypesBySource"]
        assert set(by_source) == {
            "azure_devops",
            "bitbucket_data_center",
            "github",
            "jira_dc",
        }
        assert by_source["github"] == body["eventTypes"]
        assert by_source["azure_devops"] == [
            "git.pullrequest.created",
            "git.pullrequest.merged",
            "git.pullrequest.updated",
            "ms.vss-code.git-pullrequest-comment-event",
            "workitem.commented",
        ]
        assert "comment_created" in by_source["jira_dc"]
        assert "jira:issue_updated" in by_source["jira_dc"]
        assert "pr:opened" in by_source["bitbucket_data_center"]
        assert "pr:comment:added" in by_source["bitbucket_data_center"]
        assert body["triggers"]["event"]["filterLanguage"] == "jmespath"
        assert "icontains" in body["triggers"]["event"]["filterFunctions"]
        assert "UTC" in body["triggers"]["cron"]["timezones"]
        assert "webhookDelivery" in body["features"]
        assert "kvStore" in body["features"]
        assert "customTarball" in body["features"]
        assert "factories" in body["features"]
        assert "concurrencyPools" in body["features"]
        assert "factoryPageCardDisplay" in body["features"]
        assert "factoryPageCardOptions" in body["features"]
        assert "factoryPageSampleCards" in body["features"]
        assert "factoryMetricCardReads" in body["features"]
        assert "outcomes" in body["features"]
        assert "automationDescription" in body["features"]
        assert "repoUpdate" in body["features"]
        assert "pluginConfigUpdate" in body["features"]
        assert "serviceAccountRunAs" in body["features"]
        assert "automationVisibility" in body["features"]
        assert "allHandsMode" in body["features"]
        # The list follows the pinned SDK's providers, so an SDK bump that adds
        # one (Azure DevOps in 1.58.0) is advertised without a change here.
        assert body["repoProviders"] == sorted(p.value for p in GitProvider)
        assert "github" in body["repoProviders"]
        # A client sends an advertised name back as a repo's provider, so each
        # one must be a value RepoSource accepts.
        for name in body["repoProviders"]:
            assert RepoSource(url="https://example.com/org/repo", provider=name)

    async def test_event_options_are_scoped_and_match_real_trigger_keys(
        self, async_client, configured_deployment
    ):
        from openhands.automation.event_schemas.catalog import pattern_can_match

        body = (await async_client.get(CAPABILITIES_URL)).json()
        catalogs = body["eventOptionsBySource"]
        assert set(catalogs) == set(body["eventTypesBySource"])
        for source, options in catalogs.items():
            keys = [option["key"] for option in options]
            assert len(keys) == len(set(keys))
            assert set(body["eventTypesBySource"][source]) <= set(keys)
            assert all(pattern_can_match(source, key) for key in keys)
            assert all(option["label"] and option["group"] for option in options)
        github = {option["key"]: option for option in catalogs["github"]}
        assert github["pull_request.closed"]["label"] == "Pull request closed"
        assert "pull_request.merged" not in github
        assert github["pull_request.*"]["kind"] == "pattern"
        assert github["pull_request.opened"]["kind"] == "event"

    async def test_advertises_the_configured_timeout_ceiling(
        self, async_client, ready_deployment, monkeypatch
    ):
        """The setup client learns the same maximum the API enforces."""
        monkeypatch.setenv("AUTOMATION_MAX_RUN_DURATION", "900")
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        assert response.status_code == 200
        assert response.json()["maxAutomationTimeoutSeconds"] == 900

    async def test_configured_stream_source_advertises_event_support(
        self, async_client, ready_deployment, monkeypatch
    ):
        """A Slack Socket Mode app can deliver events without webhook config."""
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
        monkeypatch.setenv("AUTOMATION_SLACK_APPS", slack_apps_env())
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        body = response.json()
        assert body["triggerKinds"] == ["cron", "event"]
        assert body["eventSources"] == ["slack"]
        assert "webhookDelivery" not in body["features"]

    async def test_validate_accepts_configured_stream_source(
        self, async_client, ready_deployment, monkeypatch
    ):
        """Preflight uses the stream event key shape for Slack Socket Mode."""
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
        monkeypatch.setenv("AUTOMATION_SLACK_APPS", slack_apps_env())
        clear_config_cache()
        draft = with_trigger(
            EVENT_DRAFT,
            source="slack",
            on="app_mention",
            filter=f"team_id == '{SLACK_TEAM_ID}'",
        )

        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(draft, sampleEvent=slack_mention_event()),
        )

        body = response.json()
        assert body["valid"] is True
        assert body["sampleEventMatched"] is True

    async def test_the_cost_cap_is_advertised_in_cloud_and_local_mode(
        self, async_client, ready_deployment, monkeypatch
    ):
        """Each capped run checks its agent server budget capability before dispatch."""
        monkeypatch.delenv("AUTOMATION_AGENT_SERVER_URL", raising=False)
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert "maxBudgetPerRun" in body["features"]

        monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "http://localhost:3000")
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert body["ready"] is True
        assert "maxBudgetPerRun" in body["features"]

    async def test_outcomes_are_advertised_only_when_kv_is_configured(
        self, async_client, ready_deployment, monkeypatch
    ):
        monkeypatch.delenv("AUTOMATION_KV_SECRET", raising=False)
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert "kvStore" not in body["features"]
        assert "outcomes" not in body["features"]

        monkeypatch.setenv("AUTOMATION_KV_SECRET", "kv-secret")
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert "kvStore" in body["features"]
        assert "outcomes" in body["features"]

    async def test_factory_metric_card_reads_follow_expensive_reads_config(
        self, async_client, ready_deployment, monkeypatch
    ):
        monkeypatch.delenv("AUTOMATION_EXPENSIVE_READS_ENABLED", raising=False)
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert "factoryMetricCardReads" in body["features"]

        monkeypatch.setenv("AUTOMATION_EXPENSIVE_READS_ENABLED", "false")
        clear_config_cache()

        body = (await async_client.get(CAPABILITIES_URL)).json()

        assert "factoryMetricCardReads" not in body["features"]

    async def test_deployment_without_webhook_secret_withdraws_event_support(
        self, async_client, ready_deployment, monkeypatch
    ):
        """No webhook secret means no event can arrive, so none is offered."""
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        body = response.json()
        assert body["triggerKinds"] == ["cron"]
        assert body["eventSources"] == []
        assert body["eventTypes"] == []
        assert body["eventTypesBySource"] == {}
        assert body["eventOptionsBySource"] == {}
        assert "event" not in body["triggers"]
        assert "webhookDelivery" not in body["features"]

    async def test_only_enabled_custom_sources_are_advertised(
        self, async_client, async_session, ready_deployment, monkeypatch
    ):
        """An organization's own webhooks make event triggers available again."""
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
        clear_config_cache()
        async_session.add_all(
            [
                CustomWebhook(
                    org_id=TEST_ORG_ID,
                    name="Linear",
                    source="linear",
                    webhook_secret="linear-secret",
                ),
                CustomWebhook(
                    org_id=TEST_ORG_ID,
                    name="Retired",
                    source="retired",
                    webhook_secret="retired-secret",
                    enabled=False,
                ),
            ]
        )
        await async_session.commit()

        response = await async_client.get(CAPABILITIES_URL)

        body = response.json()
        assert body["eventSources"] == ["linear"]
        assert body["triggerKinds"] == ["cron", "event"]
        assert "webhookDelivery" in body["features"]

    async def test_cloud_deployment_without_service_key_is_not_ready(
        self, async_client, monkeypatch
    ):
        """Runs cannot execute without the key that mints their credentials."""
        monkeypatch.setenv("AUTOMATION_SERVICE_KEY", "")
        monkeypatch.setenv("AUTOMATION_AGENT_SERVER_URL", "")
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        body = response.json()
        assert body["ready"] is False
        assert body["triggerKinds"] == []
        assert body["features"] == []
        assert body["repoProviders"] == []
        assert body["triggers"] == {}

    async def test_advertised_cron_floor_follows_the_scheduler_interval(
        self, async_client, ready_deployment, monkeypatch
    ):
        """A slower scheduler raises the shortest interval it can honour."""
        monkeypatch.setenv("AUTOMATION_SCHEDULER_INTERVAL_SECONDS", "300")
        clear_config_cache()

        response = await async_client.get(CAPABILITIES_URL)

        assert response.json()["triggers"]["cron"]["minIntervalSeconds"] == 300


class TestValidateDraft:
    """Tests for POST /v1/validate endpoint."""

    async def test_valid_draft_reports_no_errors(self, async_client):
        """A draft the service would accept passes preflight."""
        response = await async_client.post(VALIDATE_URL, json=preflight(CRON_DRAFT))

        assert response.status_code == 200
        assert response.json() == {
            "valid": True,
            "errors": [],
            "sampleEventMatched": None,
        }

    async def test_description_is_valid_in_preflight(self, async_client):
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                {**CRON_DRAFT, "description": "Summarizes weekly support trends."}
            ),
        )

        assert response.status_code == 200
        assert response.json()["valid"] is True
        assert response.json()["errors"] == []

    @pytest.mark.parametrize(
        ("draft", "expected_error"),
        [
            pytest.param(
                {key: value for key, value in CRON_DRAFT.items() if key != "name"},
                ("name", "missing"),
                id="missing-required-field",
            ),
            pytest.param(
                {**CRON_DRAFT, "unexpected": "value"},
                ("unexpected", "extra_forbidden"),
                id="unknown-field",
            ),
            pytest.param(
                with_trigger(CRON_DRAFT, schedule="0 0 31 2 *"),
                ("trigger.schedule", "value_error"),
                id="field-inside-the-trigger-union",
            ),
            pytest.param(
                {**CRON_DRAFT, "repos": [{"url": "OpenHands/agent-server-gui"}]},
                ("repos[0]", "value_error"),
                id="item-inside-a-list",
            ),
        ],
    )
    async def test_schema_violations_are_addressed_to_their_field(
        self, async_client, draft, expected_error
    ):
        """An invalid draft is a 200 naming the path the caller can highlight."""
        response = await async_client.post(VALIDATE_URL, json=preflight(draft))

        assert response.status_code == 200
        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [expected_error]

    async def test_schedule_faster_than_the_deployment_floor_is_rejected(
        self, async_client
    ):
        """Only the deployment knows how often it can actually fire an automation."""
        draft = with_trigger(CRON_DRAFT, schedule="*/10 * * * * *")

        response = await async_client.post(VALIDATE_URL, json=preflight(draft))

        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [("trigger.schedule", "interval_too_short")]

    @pytest.mark.parametrize(
        ("event_pattern", "expected_errors"),
        [
            pytest.param(
                "pull_request_review_comment.created",
                [("trigger.on", "event_type_not_delivered")],
                id="type-the-deployment-cannot-parse",
            ),
            pytest.param("pull_request.*", [], id="wildcard-over-supported-types"),
            pytest.param("workflow_run.completed", [], id="workflow-run-completed"),
            pytest.param("status", [], id="type-without-an-action"),
        ],
    )
    async def test_event_types_are_checked_against_what_the_deployment_parses(
        self, async_client, configured_deployment, event_pattern, expected_errors
    ):
        """An event that cannot be parsed would never fire the automation."""
        draft = with_trigger(EVENT_DRAFT, on=event_pattern)

        response = await async_client.post(VALIDATE_URL, json=preflight(draft))

        body = response.json()
        assert addressed_errors(body) == expected_errors
        assert body["valid"] == (expected_errors == [])

    @pytest.mark.parametrize(
        ("source", "event_pattern", "expected_errors"),
        [
            pytest.param("jira_dc", "comment_created", [], id="jira-dc-comment"),
            pytest.param("jira_dc", "jira:issue_*", [], id="jira-dc-wildcard"),
            pytest.param(
                "jira_dc",
                "jira:worklog_updated",
                [("trigger.on", "event_type_not_delivered")],
                id="jira-dc-unsubscribed",
            ),
            pytest.param(
                "bitbucket_data_center", "pr:opened", [], id="bitbucket-dc-pr"
            ),
            pytest.param(
                "bitbucket_data_center",
                "pull_request.opened",
                [("trigger.on", "event_type_not_delivered")],
                id="bitbucket-dc-github-key",
            ),
            # Azure DevOps keys are dotted, so the whole pattern is compared.
            pytest.param(
                "azure_devops", "git.pullrequest.created", [], id="azure-devops-pr"
            ),
            pytest.param(
                "azure_devops", "git.pullrequest.*", [], id="azure-devops-wildcard"
            ),
            pytest.param(
                "azure_devops",
                "pr.*",
                [("trigger.on", "event_type_not_delivered")],
                id="azure-devops-bitbucket-key",
            ),
            pytest.param(
                "azure_devops",
                "git.push",
                [("trigger.on", "event_type_not_delivered")],
                id="azure-devops-no-hook",
            ),
        ],
    )
    async def test_data_center_event_types_are_checked_against_their_catalog(
        self,
        async_client,
        configured_deployment,
        source,
        event_pattern,
        expected_errors,
    ):
        """Each source's own catalog decides which event keys can fire."""
        draft = with_trigger(EVENT_DRAFT, source=source, on=event_pattern)

        response = await async_client.post(VALIDATE_URL, json=preflight(draft))

        body = response.json()
        assert addressed_errors(body) == expected_errors
        assert body["valid"] == (expected_errors == [])

    async def test_event_trigger_for_an_undeliverable_source_is_rejected(
        self, async_client, monkeypatch
    ):
        """Without a webhook configuration the trigger could never fire."""
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", "")
        clear_config_cache()

        response = await async_client.post(VALIDATE_URL, json=preflight(EVENT_DRAFT))

        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [
            ("trigger.source", "event_source_not_configured")
        ]

    @pytest.mark.parametrize(
        ("comment_body", "expected_match"),
        [
            pytest.param("please look at this @openhands", True, id="matches-filter"),
            pytest.param("nothing to see here", False, id="fails-filter"),
        ],
    )
    async def test_sample_event_reports_whether_it_would_fire_the_trigger(
        self, async_client, configured_deployment, comment_body, expected_match
    ):
        """A real payload answers the question the filter expression asks."""
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(EVENT_DRAFT, sampleEvent=comment_event(comment_body)),
        )

        body = response.json()
        assert body["valid"] is True
        assert body["sampleEventMatched"] is expected_match

    async def test_unparseable_sample_event_is_reported_as_an_error(
        self, async_client, configured_deployment
    ):
        """A payload the service cannot recognise answers nothing."""
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(EVENT_DRAFT, sampleEvent={"unrecognised": True}),
        )

        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [("sampleEvent", "unparseable_sample_event")]
        assert body["sampleEventMatched"] is None

    async def test_unknown_model_profile_is_reported_against_the_model_field(
        self, async_client, mock_authenticated_user
    ):
        """A profile the user cannot use is caught before an automation exists."""
        user = dataclasses.replace(
            mock_authenticated_user, model_profile_names=frozenset({"fast"})
        )
        app.dependency_overrides[authenticate_request] = lambda: user

        response = await async_client.post(
            VALIDATE_URL, json=preflight({**CRON_DRAFT, "model": "missing-profile"})
        )

        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [("model", "model_profile_not_found")]

    async def test_valid_bundle_draft_reports_no_errors(self, async_client):
        """A catalog entry shipping its own tarball can preflight its draft too."""
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(BUNDLE_DRAFT, endpoint="/v1"),
        )

        assert response.status_code == 200
        assert response.json()["valid"] is True

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"tags": []},
            {"tags": [" Example Tag ", "example-tag", "Another\tTag"]},
            {"tags": ["a" * 50] + [f"tag-{i}" for i in range(9)]},
            {"tags": ["duplicate"] * 11},
        ],
        ids=["omitted", "empty", "normalized", "limits", "duplicates"],
    )
    async def test_raw_draft_tags_are_valid(self, async_client, fields):
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight({**BUNDLE_DRAFT, **fields}, endpoint="/v1"),
        )

        assert response.status_code == 200
        assert response.json()["valid"] is True
        assert response.json()["errors"] == []

    @pytest.mark.parametrize(
        ("tags", "field", "code"),
        [
            ([f"tag-{i}" for i in range(11)], "tags", "value_error"),
            (["a" * 51], "tags", "value_error"),
            (["Bad Tag!"], "tags", "value_error"),
            ([" "], "tags", "value_error"),
            ("example-tag", "tags", "list_type"),
            (None, "tags", "list_type"),
            ([123], "tags[0]", "string_type"),
        ],
    )
    async def test_raw_draft_tags_errors(self, async_client, tags, field, code):
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight({**BUNDLE_DRAFT, "tags": tags}, endpoint="/v1"),
        )

        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert addressed_errors(response.json()) == [(field, code)]

    async def test_raw_draft_tags_do_not_allow_unknown_fields(self, async_client):
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                {**BUNDLE_DRAFT, "tags": [], "unexpected": "value"}, endpoint="/v1"
            ),
        )

        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert addressed_errors(response.json()) == [("unexpected", "extra_forbidden")]

    @pytest.mark.parametrize("endpoint", ["/v1/preset/prompt", "/v1/preset/plugin"])
    async def test_preset_draft_tags_remain_forbidden(self, async_client, endpoint):
        draft = {**CRON_DRAFT, "tags": ["example-tag"]}
        if endpoint == "/v1/preset/plugin":
            draft["plugins"] = [{"source": "github:OpenHands/extensions"}]
        response = await async_client.post(
            VALIDATE_URL, json=preflight(draft, endpoint=endpoint)
        )

        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert addressed_errors(response.json()) == [("tags", "extra_forbidden")]

    async def test_bundle_draft_reports_schema_errors(self, async_client):
        """A body the raw create endpoint would 422 is caught before creation."""
        draft = {**BUNDLE_DRAFT}
        del draft["entrypoint"]

        response = await async_client.post(
            VALIDATE_URL, json=preflight(draft, endpoint="/v1")
        )

        body = response.json()
        assert body["valid"] is False
        assert ("entrypoint", "missing") in addressed_errors(body)

    async def test_bundle_draft_is_checked_against_the_cron_floor(self, async_client):
        """Trigger checks are model-agnostic, so a bundle gets them unchanged."""
        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                with_trigger(BUNDLE_DRAFT, schedule="*/10 * * * * *"), endpoint="/v1"
            ),
        )

        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [("trigger.schedule", "interval_too_short")]

    async def test_accepts_a_profile_of_the_callers_organization(
        self, async_client, agent_profiles_api
    ):
        """A setup form with a profile selected gets past preflight."""
        draft = {**BUNDLE_DRAFT, "agent_profile_id": agent_profiles_api.profile_id}

        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(draft, endpoint="/v1"),
            headers=agent_profiles_api.caller_auth,
        )

        assert response.json()["valid"] is True

    async def test_a_profile_already_seen_is_not_looked_up_again(
        self, async_client, agent_profiles_api
    ):
        """A form validates on every edit, so a known selection costs one lookup."""
        draft = {**BUNDLE_DRAFT, "agent_profile_id": agent_profiles_api.profile_id}
        body = preflight(draft, endpoint="/v1")

        responses = [
            await async_client.post(
                VALIDATE_URL, json=body, headers=agent_profiles_api.caller_auth
            )
            for _ in range(3)
        ]

        assert all(response.json()["valid"] for response in responses)
        assert len(agent_profiles_api.requests) == 1

    async def test_reports_a_profile_the_organization_does_not_have(
        self, async_client, agent_profiles_api
    ):
        draft = {**BUNDLE_DRAFT, "agent_profile_id": str(uuid.uuid4())}

        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(draft, endpoint="/v1"),
            headers=agent_profiles_api.caller_auth,
        )

        body = response.json()
        assert addressed_errors(body) == [("agent_profile_id", "invalid_agent_profile")]

    async def test_keeps_its_other_verdicts_when_profiles_cannot_be_checked(
        self, async_client, agent_profiles_api
    ):
        """An OpenHands API failure leaves the profile unjudged, not the draft."""
        agent_profiles_api.response = httpx.Response(500)
        draft = {
            **with_trigger(BUNDLE_DRAFT, schedule="*/10 * * * * *"),
            "agent_profile_id": agent_profiles_api.profile_id,
        }

        response = await async_client.post(
            VALIDATE_URL,
            json=preflight(draft, endpoint="/v1"),
            headers=agent_profiles_api.caller_auth,
        )

        assert response.status_code == 200
        assert addressed_errors(response.json()) == [
            ("trigger.schedule", "interval_too_short")
        ]

    @pytest.mark.parametrize(
        ("endpoint", "draft"),
        [
            ("/v1/preset/prompt", CRON_DRAFT),
            (
                "/v1/preset/plugin",
                {**CRON_DRAFT, "plugins": [{"source": "github:acme/review"}]},
            ),
        ],
    )
    async def test_checks_a_presets_profile(
        self, async_client, agent_profiles_api, endpoint, draft
    ):
        known = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                {**draft, "agent_profile_id": agent_profiles_api.profile_id},
                endpoint=endpoint,
            ),
            headers=agent_profiles_api.caller_auth,
        )
        unknown = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                {**draft, "agent_profile_id": str(uuid.uuid4())}, endpoint=endpoint
            ),
            headers=agent_profiles_api.caller_auth,
        )
        with_model = await async_client.post(
            VALIDATE_URL,
            json=preflight(
                {
                    **draft,
                    "agent_profile_id": agent_profiles_api.profile_id,
                    "model": "active-profile",
                },
                endpoint=endpoint,
            ),
            headers=agent_profiles_api.caller_auth,
        )

        assert known.json()["valid"] is True
        assert addressed_errors(unknown.json()) == [
            ("agent_profile_id", "invalid_agent_profile")
        ]
        assert addressed_errors(with_model.json()) == [
            ("agent_profile_id", "invalid_agent_profile")
        ]

    @pytest.mark.parametrize(
        ("endpoint", "draft"),
        [
            ("/v1", BUNDLE_DRAFT),
            ("/v1/preset/prompt", CRON_DRAFT),
            (
                "/v1/preset/plugin",
                {**CRON_DRAFT, "plugins": [{"source": "github:acme/review"}]},
            ),
        ],
    )
    async def test_continued_conversation_cannot_opt_out_of_keep_alive(
        self, async_client, endpoint, draft
    ):
        """Every creation endpoint refuses the draft its create call would."""
        draft = {
            **draft,
            "trigger": {
                "type": "event",
                "source": "github",
                "on": "issue_comment.created",
                "destination": "continue_conversation",
                "subject_key_expr": "issue.number",
            },
            "keep_alive": False,
        }

        response = await async_client.post(
            VALIDATE_URL, json=preflight(draft, endpoint=endpoint)
        )

        assert response.status_code == 200
        body = response.json()
        assert addressed_errors(body) == [(None, "value_error")]
        assert CONTINUE_CONVERSATION_KEEP_ALIVE_ERROR in body["errors"][0]["message"]

    async def test_unknown_creation_endpoint_is_rejected(self, async_client):
        """Preflight only validates drafts for the endpoints it may name."""
        response = await async_client.post(
            VALIDATE_URL, json={"endpoint": "/v1/anything", "draft": CRON_DRAFT}
        )

        assert response.status_code == 422

    async def test_validate_reports_an_unknown_or_other_org_concurrency_pool(
        self, async_client, async_session
    ):
        foreign = ConcurrencyPool(
            org_id=uuid.UUID("11111111-2222-4333-8444-555555555555"),
            name="theirs",
            max_concurrent_runs=1,
        )
        async_session.add(foreign)
        await async_session.commit()

        unknown = await async_client.post(
            VALIDATE_URL,
            json=preflight({**CRON_DRAFT, "concurrency_pool_id": str(uuid.uuid4())}),
        )
        other_org = await async_client.post(
            VALIDATE_URL,
            json=preflight({**CRON_DRAFT, "concurrency_pool_id": str(foreign.id)}),
        )

        for response in (unknown, other_org):
            assert response.status_code == 200
            body = response.json()
            assert body["valid"] is False
            assert addressed_errors(body) == [
                ("concurrency_pool_id", "concurrency_pool_id_404")
            ]

    async def test_validate_accepts_a_usable_concurrency_pool(
        self, async_client, async_session
    ):
        pool = ConcurrencyPool(org_id=TEST_ORG_ID, name="agents", max_concurrent_runs=2)
        async_session.add(pool)
        await async_session.commit()

        response = await async_client.post(
            VALIDATE_URL,
            json=preflight({**CRON_DRAFT, "concurrency_pool_id": str(pool.id)}),
        )

        assert response.status_code == 200
        assert response.json() == {
            "valid": True,
            "errors": [],
            "sampleEventMatched": None,
        }

    async def test_validate_reports_a_member_setting_a_concurrency_pool(
        self, readonly_client, async_session
    ):
        pool = ConcurrencyPool(
            org_id=TEST_ORG_ID, name="member-pool", max_concurrent_runs=1
        )
        async_session.add(pool)
        await async_session.commit()

        response = await readonly_client.post(
            VALIDATE_URL,
            json=preflight({**CRON_DRAFT, "concurrency_pool_id": str(pool.id)}),
        )

        assert response.status_code == 200
        body = response.json()
        assert body["valid"] is False
        assert addressed_errors(body) == [
            ("concurrency_pool_id", "concurrency_pool_id_403")
        ]
