"""Tests for server-backed automation drafts."""

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select

from openhands.automation.app import app
from openhands.automation.models import (
    Automation,
    AutomationDraft,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
    AutomationState,
    AutomationVisibility,
    ConcurrencyPool,
    CustomWebhook,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.storage import get_file_store


TEST_USER_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")

TEST_ORG_ID = uuid.UUID("87654321-4321-8765-4321-876543218765")

OTHER_USER_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


@pytest.fixture
async def draft_file_store():
    store = MagicMock()
    store._storage = {}

    async def write_stream(
        path: str,
        stream: AsyncIterator[bytes],
        max_size: int | None = None,
        content_type: str = "application/octet-stream",
    ) -> int:
        content = b""
        async for chunk in stream:
            content += chunk
        store._storage[path] = content
        return len(content)

    store.write_stream = AsyncMock(side_effect=write_stream)
    store.delete = MagicMock(side_effect=lambda path: store._storage.pop(path, None))
    app.dependency_overrides[get_file_store] = lambda: store
    yield store
    app.dependency_overrides.pop(get_file_store, None)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, []),
        ({"tags": []}, []),
        (
            {"tags": [" Example Tag ", "example-tag", "Another\tTag"]},
            ["example-tag", "another-tag"],
        ),
    ],
    ids=["omitted", "empty", "normalized"],
)
async def test_raw_draft_tags_persist(async_client, async_session, fields, expected):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1", "draft": {"name": "Tagged draft", **fields}},
    )

    assert response.status_code == 201
    data = response.json()
    assert data["draft"]["tags"] == expected
    async_session.expire_all()
    stored = await async_session.get(AutomationDraft, uuid.UUID(data["id"]))
    assert stored is not None
    assert stored.draft_body["tags"] == expected
    fetched = await async_client.get(f"/api/automation/v1/drafts/{data['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["draft"]["tags"] == expected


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
async def test_raw_draft_tags_rejected(async_client, async_session, tags, field, code):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1", "draft": {"name": "Invalid tags", "tags": tags}},
    )

    assert response.status_code == 422
    errors = response.json()["detail"]["errors"]
    assert [(error["field"], error["code"]) for error in errors] == [(field, code)]
    assert await async_session.scalar(select(func.count(AutomationDraft.id))) == 0


async def test_create_incomplete_draft_saves_partial_body(async_client, async_session):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {"name": "Half-filled draft"},
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["draft"] == {"name": "Half-filled draft"}
    assert data["name"] == "Half-filled draft"
    assert data["dispatchable"] is False
    assert data["validation_errors"]

    draft = await async_session.get(AutomationDraft, uuid.UUID(data["id"]))
    assert draft is not None
    assert draft.materialized_automation_id is None


async def test_prompt_draft_accepts_description(async_client):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Described draft",
                "description": "Summarizes weekly support trends.",
            },
        },
    )

    assert response.status_code == 201
    assert response.json()["draft"]["description"] == (
        "Summarizes weekly support trends."
    )


async def test_create_draft_rejects_unknown_endpoint_fields(async_client):
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {"name": "Draft", "unexpected": "value"},
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["message"] == "Draft body does not match endpoint schema"
    assert detail["errors"] == [
        {
            "field": "unexpected",
            "code": "extra_forbidden",
            "message": "Extra inputs are not permitted",
        }
    ]


async def test_update_draft_rejects_body_invalid_for_endpoint(async_client):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1/preset/prompt", "draft": {"name": "Draft"}},
    )

    response = await async_client.patch(
        f"/api/automation/v1/drafts/{created.json()['id']}",
        json={"draft": {"name": "Draft", "tarball_path": "oh-internal://uploads/x"}},
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["message"] == "Draft body does not match endpoint schema"
    assert detail["errors"][0]["field"] == "tarball_path"
    assert detail["errors"][0]["code"] == "extra_forbidden"


async def test_raw_draft_with_missing_upload_is_not_dispatchable(
    async_client, async_session
):
    missing_upload = uuid.uuid4()
    response = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1",
            "draft": {
                "name": "Raw draft",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                "tarball_path": f"oh-internal://uploads/{missing_upload}",
                "entrypoint": "python main.py",
            },
        },
    )

    assert response.status_code == 201
    data = response.json()
    assert data["dispatchable"] is False
    assert data["validation_errors"] == [
        {
            "field": "tarball_path",
            "code": "tarball_path_404",
            "message": "Upload not found",
        }
    ]

    draft = await async_session.get(AutomationDraft, uuid.UUID(data["id"]))
    assert draft is not None
    assert draft.materialized_automation_id is None


async def test_incomplete_draft_dispatch_returns_validation_errors(
    async_client, async_session
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1/preset/prompt", "draft": {"name": "Incomplete"}},
    )
    draft_id = created.json()["id"]

    response = await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["message"] == "Draft is not dispatchable"
    assert detail["errors"]
    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    assert draft is not None
    assert draft.materialized_automation_id is None


@pytest.mark.parametrize(
    "draft_body",
    [
        pytest.param({}, id="prompt"),
        pytest.param({"plugins": [{"source": "github:owner/plugin"}]}, id="plugin"),
    ],
)
async def test_continuing_preset_draft_follows_the_keep_alive_rule(
    async_client, async_session, draft_file_store, draft_body
):
    """A preset draft settles keep_alive the way its create endpoint does."""
    endpoint = "/v1/preset/plugin" if draft_body else "/v1/preset/prompt"
    async_session.add(
        CustomWebhook(
            org_id=TEST_ORG_ID,
            name="Custom",
            source="custom-test",
            webhook_secret="whsec_test",
            event_key_expr="type",
            signature_header="X-Signature-256",
        )
    )
    await async_session.commit()
    body = {
        "name": "Continuing draft",
        "prompt": "Reply to the issue.",
        "trigger": {
            "type": "event",
            "source": "custom-test",
            "on": "issue.created",
            "destination": "continue_conversation",
            "subject_key_expr": "id",
        },
        **draft_body,
    }

    refused = await async_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": endpoint, "draft": {**body, "keep_alive": False}},
    )
    created = await async_client.post(
        "/api/automation/v1/drafts", json={"endpoint": endpoint, "draft": body}
    )
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch",
        json={"event_payload": {"type": "issue.created", "id": "1"}},
    )

    assert refused.status_code == 201
    assert refused.json()["dispatchable"] is False
    assert [e["code"] for e in refused.json()["validation_errors"]] == ["value_error"]
    assert dispatched.status_code == 201, dispatched.text
    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    automation = await async_session.get(Automation, draft.materialized_automation_id)
    assert automation is not None
    assert automation.keep_alive is True


async def test_dispatchable_prompt_draft_materializes_disabled_draft_and_manual_run(
    async_client, async_session, draft_file_store
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Runnable draft",
                "description": "Summarizes weekly support trends.",
                "prompt": "Write a short greeting.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    assert created.status_code == 201
    assert created.json()["dispatchable"] is True

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch",
        headers={"X-OpenHands-Telemetry-Distinct-Id": "ph-draft-test"},
    )

    assert response.status_code == 201
    run_data = response.json()
    assert run_data["status"] == "PENDING"
    assert run_data["trigger_source"] == "manual"

    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    assert draft.last_test_run_id == uuid.UUID(run_data["id"])
    assert draft.materialized_automation_id is not None

    automation = await async_session.get(Automation, draft.materialized_automation_id)
    assert automation is not None
    assert automation.enabled is False
    assert automation.state == AutomationState.DRAFT
    assert automation.description == "Summarizes weekly support trends."
    assert automation.prompt == "Write a short greeting."
    assert automation.tarball_path.startswith("oh-internal://uploads/")

    run = await async_session.get(AutomationRun, uuid.UUID(run_data["id"]))
    assert run is not None
    assert run.automation_id == automation.id
    assert run.trigger_source == "manual"
    assert run.triggered_by_user_id == TEST_USER_ID
    assert run_data["triggered_by_user_id"] == str(TEST_USER_ID)
    assert draft_file_store.write_stream.await_count == 1


async def test_dispatch_event_draft_with_synthetic_payload(
    async_client, async_session, draft_file_store
):
    """An event-triggered draft can be test-dispatched with a user-supplied
    synthetic payload, bypassing webhook signature verification."""
    from openhands.automation.models import CustomWebhook

    webhook = CustomWebhook(
        org_id=TEST_ORG_ID,
        name="Custom",
        source="custom-test",
        webhook_secret="whsec_test",
        event_key_expr="type",
        signature_header="X-Signature-256",
    )
    async_session.add(webhook)
    await async_session.commit()

    synthetic = {"type": "issue.created", "action": "opened"}

    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Event Draft",
                "prompt": "Summarize the issue.",
                "trigger": {
                    "type": "event",
                    "source": "custom-test",
                    "on": "issue.created",
                },
            },
        },
    )
    assert created.status_code == 201
    assert created.json()["dispatchable"] is True

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch",
        json={"event_payload": synthetic},
    )

    assert response.status_code == 201
    run_data = response.json()
    assert run_data["status"] == "PENDING"
    assert run_data["trigger_source"] == "manual"

    run = await async_session.get(AutomationRun, uuid.UUID(run_data["id"]))
    assert run is not None
    assert run.event_payload == synthetic


async def test_dispatch_complete_draft_again_reuses_and_overwrites_materialized_draft(
    async_client, async_session, draft_file_store
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Repeatable draft",
                "prompt": "First prompt.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    first_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert first_dispatch.status_code == 201

    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    first_automation_id = draft.materialized_automation_id
    assert first_automation_id is not None

    updated = await async_client.patch(
        f"/api/automation/v1/drafts/{created.json()['id']}",
        json={
            "draft": {
                "name": "Repeatable draft",
                "prompt": "Second prompt.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            }
        },
    )
    assert updated.status_code == 200
    assert updated.json()["dispatchable"] is True

    second_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert second_dispatch.status_code == 201

    await async_session.refresh(draft)
    assert draft.materialized_automation_id == first_automation_id
    assert draft.last_test_run_id == uuid.UUID(second_dispatch.json()["id"])

    automation = await async_session.get(Automation, first_automation_id)
    assert automation is not None
    assert automation.prompt == "Second prompt."
    assert automation.state == AutomationState.DRAFT
    assert automation.enabled is False
    assert draft_file_store.write_stream.await_count == 2


async def test_edit_materialized_draft_incomplete_keeps_projection_and_dispatch_fails(
    async_client, async_session, draft_file_store
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Completable draft",
                "prompt": "Complete prompt.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    first_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert first_dispatch.status_code == 201

    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    automation_id = draft.materialized_automation_id
    assert automation_id is not None

    updated = await async_client.patch(
        f"/api/automation/v1/drafts/{created.json()['id']}",
        json={"draft": {"name": "Now incomplete"}},
    )
    assert updated.status_code == 200
    assert updated.json()["dispatchable"] is False

    second_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert second_dispatch.status_code == 422

    normal_dispatch = await async_client.post(
        f"/api/automation/v1/{automation_id}/dispatch"
    )
    assert normal_dispatch.status_code == 422
    assert normal_dispatch.json()["detail"] == second_dispatch.json()["detail"]

    normal_activate = await async_client.patch(
        f"/api/automation/v1/{automation_id}", json={"state": "ACTIVE"}
    )
    assert normal_activate.status_code == 422
    assert normal_activate.json()["detail"] == second_dispatch.json()["detail"]

    await async_session.refresh(draft)
    assert draft.materialized_automation_id == automation_id
    assert draft.last_test_run_id == uuid.UUID(first_dispatch.json()["id"])

    automation = await async_session.get(Automation, automation_id)
    assert automation is not None
    assert automation.prompt == "Complete prompt."
    assert draft_file_store.write_stream.await_count == 1


async def test_dispatch_draft_does_not_overwrite_linked_non_draft_automation(
    async_client, async_session, draft_file_store
):
    active = Automation(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        name="Finalized automation",
        prompt="Do not overwrite.",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="python main.py",
        enabled=True,
        state=AutomationState.ACTIVE,
    )
    draft = AutomationDraft(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        endpoint="/v1/preset/prompt",
        name="Draft linked to finalized automation",
        draft_body={
            "name": "Draft linked to finalized automation",
            "prompt": "New draft prompt.",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
        },
    )
    async_session.add_all([active, draft])
    await async_session.flush()
    draft.materialized_automation_id = active.id
    await async_session.commit()

    response = await async_client.post(f"/api/automation/v1/drafts/{draft.id}/dispatch")

    assert response.status_code == 201
    await async_session.refresh(draft)
    await async_session.refresh(active)
    assert draft.materialized_automation_id != active.id
    assert active.prompt == "Do not overwrite."
    assert active.state == AutomationState.ACTIVE
    assert active.deleted_at is None

    new_automation = await async_session.get(
        Automation, draft.materialized_automation_id
    )
    assert new_automation is not None
    assert new_automation.prompt == "New draft prompt."
    assert new_automation.state == AutomationState.DRAFT


async def test_delete_draft_soft_deletes_materialized_draft_automation_and_run(
    async_client, async_session, draft_file_store
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Deletable draft",
                "prompt": "Test prompt.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert dispatched.status_code == 201

    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    automation = await async_session.get(Automation, draft.materialized_automation_id)
    run = await async_session.get(AutomationRun, uuid.UUID(dispatched.json()["id"]))
    assert automation is not None
    assert run is not None

    response = await async_client.delete(f"/api/automation/v1/drafts/{draft.id}")

    assert response.status_code == 204
    await async_session.refresh(draft)
    await async_session.refresh(automation)
    await async_session.refresh(run)
    assert draft.deleted_at is not None
    assert automation.deleted_at == draft.deleted_at
    assert automation.state == AutomationState.DRAFT
    assert automation.enabled is False
    assert run.status == AutomationRunStatus.SKIPPED
    assert run.completed_at == draft.deleted_at
    assert run.status_detail["detail"] == "Automation draft deleted by user"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/api/automation/v1",
            {
                "tarball_path": "s3://bucket/path/to/bundle.tar.gz",
                "entrypoint": "uv run main.py",
            },
        ),
        ("/api/automation/v1/preset/prompt", {"prompt": "Real prompt."}),
    ],
    ids=["bundle", "preset-prompt"],
)
async def test_template_create_after_draft_test_leaves_draft_artifact_alone(
    async_client, async_session, draft_file_store, path, payload
):
    """A draft test's DRAFT artifact is not a template install (#735)."""
    template = {"id": "tpl-draft-tested", "version": "1"}
    trigger = {"type": "cron", "schedule": "0 9 * * *"}
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Template draft",
                "prompt": "Test prompt.",
                "trigger": trigger,
                "template": template,
            },
        },
    )
    assert created.json()["dispatchable"] is True
    draft_id = created.json()["id"]
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert dispatched.status_code == 201
    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    assert draft is not None
    artifact_id = draft.materialized_automation_id

    real = await async_client.post(
        path,
        json={**payload, "name": "Real", "trigger": trigger, "template": template},
    )

    assert real.status_code == 201
    assert real.json()["id"] != str(artifact_id)
    assert real.json()["state"] == "ACTIVE"
    artifact = await async_client.get(f"/api/automation/v1/{artifact_id}")
    assert artifact.json()["state"] == "DRAFT"
    assert artifact.json()["enabled"] is False

    deleted = await async_client.delete(f"/api/automation/v1/drafts/{draft_id}")

    assert deleted.status_code == 204
    gone = await async_client.get(f"/api/automation/v1/{artifact_id}")
    assert gone.status_code == 404
    again = await async_client.post(
        path,
        json={**payload, "name": "Again", "trigger": trigger, "template": template},
    )
    assert again.status_code == 200
    assert again.json()["id"] == real.json()["id"]


async def test_delete_draft_does_not_delete_linked_non_draft_automation(
    async_client, async_session
):
    active = Automation(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        name="Finalized automation",
        prompt="Keep me.",
        trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
        tarball_path="s3://bucket/code.tar.gz",
        entrypoint="python main.py",
        enabled=True,
        state=AutomationState.ACTIVE,
    )
    draft = AutomationDraft(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        endpoint="/v1/preset/prompt",
        name="Linked to active automation",
        draft_body={"name": "Linked to active automation"},
    )
    async_session.add_all([active, draft])
    await async_session.flush()
    draft.materialized_automation_id = active.id
    await async_session.commit()

    response = await async_client.delete(f"/api/automation/v1/drafts/{draft.id}")

    assert response.status_code == 204
    await async_session.refresh(draft)
    await async_session.refresh(active)
    assert draft.deleted_at is not None
    assert active.deleted_at is None
    assert active.enabled is True
    assert active.state == AutomationState.ACTIVE


async def test_member_can_save_edit_test_and_delete_own_draft(
    readonly_client, async_session, draft_file_store
):
    """Members can create automations, so they can use drafts of their own."""
    created = await readonly_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Member draft",
                "prompt": "Summarize open PRs.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["user_id"] == str(TEST_USER_ID)
    draft_id = created.json()["id"]

    updated = await readonly_client.patch(
        f"/api/automation/v1/drafts/{draft_id}", json={"name": "Renamed draft"}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "Renamed draft"

    dispatched = await readonly_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert dispatched.status_code == 201, dispatched.text
    automation = await async_session.get(
        Automation, uuid.UUID(dispatched.json()["automation_id"])
    )
    assert automation is not None
    assert automation.user_id == TEST_USER_ID
    assert automation.state == AutomationState.DRAFT

    deleted = await readonly_client.delete(f"/api/automation/v1/drafts/{draft_id}")
    assert deleted.status_code == 204, deleted.text
    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    assert draft is not None
    assert draft.deleted_at is not None


async def test_member_cannot_change_another_users_draft(readonly_client, async_session):
    draft = AutomationDraft(
        user_id=OTHER_USER_ID,
        org_id=TEST_ORG_ID,
        endpoint="/v1/preset/prompt",
        name="Another user's draft",
        draft_body={"name": "Another user's draft"},
    )
    async_session.add(draft)
    await async_session.commit()
    path = f"/api/automation/v1/drafts/{draft.id}"

    responses = [
        await readonly_client.patch(path, json={"name": "Taken over"}),
        await readonly_client.post(f"{path}/dispatch"),
        await readonly_client.delete(path),
    ]

    for response in responses:
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Automation draft not found"
    await async_session.refresh(draft)
    assert draft.name == "Another user's draft"
    assert draft.deleted_at is None


PROMPT_DRAFT = {
    "name": "Daily digest",
    "prompt": "Summarize open PRs.",
    "trigger": {"type": "cron", "schedule": "0 9 * * *"},
}


def _teammates_draft(**body) -> AutomationDraft:
    return AutomationDraft(
        user_id=OTHER_USER_ID,
        org_id=TEST_ORG_ID,
        endpoint="/v1/preset/prompt",
        name="Teammate's draft",
        draft_body={"name": "Teammate's draft", **body},
    )


async def test_member_sees_only_their_own_drafts(readonly_client, async_session):
    own = AutomationDraft(
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        endpoint="/v1/preset/prompt",
        name="My draft",
        draft_body={"name": "My draft"},
    )
    shared = _teammates_draft()
    private = _teammates_draft(visibility="private")
    async_session.add_all([own, shared, private])
    await async_session.commit()

    listed = await readonly_client.get("/api/automation/v1/drafts")
    fetched = [
        await readonly_client.get(f"/api/automation/v1/drafts/{draft.id}")
        for draft in (shared, private)
    ]

    assert listed.json()["total"] == 1
    assert [draft["id"] for draft in listed.json()["drafts"]] == [str(own.id)]
    assert [response.status_code for response in fetched] == [404, 404]


async def test_manager_does_not_see_another_users_draft(async_client, async_session):
    async_session.add(_teammates_draft())
    await async_session.commit()

    response = await async_client.get("/api/automation/v1/drafts")

    assert response.json() == {"drafts": [], "total": 0}


async def test_private_draft_test_run_automation_is_private(
    readonly_client, async_session, draft_file_store
):
    created = await readonly_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "visibility": "private"},
        },
    )

    dispatched = await readonly_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )

    assert dispatched.status_code == 201, dispatched.text
    automation = await async_session.get(
        Automation, uuid.UUID(dispatched.json()["automation_id"])
    )
    assert automation is not None
    assert automation.visibility == AutomationVisibility.PRIVATE


async def test_making_a_tested_draft_private_hides_its_test_run_automation(
    readonly_client, async_session, draft_file_store
):
    created = await readonly_client.post(
        "/api/automation/v1/drafts",
        json={"endpoint": "/v1/preset/prompt", "draft": PROMPT_DRAFT},
    )
    path = f"/api/automation/v1/drafts/{created.json()['id']}"
    dispatched = await readonly_client.post(f"{path}/dispatch")

    updated = await readonly_client.patch(
        path, json={"draft": {**PROMPT_DRAFT, "visibility": "private"}}
    )

    assert updated.status_code == 200, updated.text
    automation = await async_session.get(
        Automation, uuid.UUID(dispatched.json()["automation_id"])
    )
    assert automation is not None
    assert automation.visibility == AutomationVisibility.PRIVATE


SA_ID = uuid.UUID("99999999-9999-9999-9999-999999999998")


async def _create_sa_prompt_draft(async_client, **draft_overrides):
    return await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "SA draft",
                "prompt": "Write a short greeting.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                "run_as_user_id": str(SA_ID),
                **draft_overrides,
            },
        },
    )


async def test_sa_draft_dispatch_materializes_sa_owned_automation(
    async_client, async_session, draft_file_store, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    created = await _create_sa_prompt_draft(async_client)
    assert created.status_code == 201
    assert created.json()["dispatchable"] is True

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )

    assert response.status_code == 201
    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    automation = await async_session.get(Automation, draft.materialized_automation_id)
    assert automation is not None
    assert automation.user_id == SA_ID
    assert automation.run_as_kind == AutomationRunAsKind.SERVICE
    assert automation.created_by_user_id == TEST_USER_ID
    # The draft stays the caller's; only the automation belongs to the SA.
    assert draft.user_id == TEST_USER_ID
    upload_id = automation.tarball_path.rsplit("/", 1)[-1]
    upload = await async_session.get(TarballUpload, uuid.UUID(upload_id))
    assert upload is not None
    assert upload.user_id == SA_ID


async def test_sa_caller_cannot_dispatch_a_draft(
    service_account_client, async_session, draft_file_store
):
    created = await service_account_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {
                "name": "Draft by a service account",
                "prompt": "Write a short greeting.",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            },
        },
    )
    assert created.status_code == 201

    response = await service_account_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )

    assert response.status_code == 403
    assert (await async_session.scalar(select(func.count(Automation.id)))) == 0


async def test_sa_draft_dispatch_verifies_the_service_account_once(
    async_client, async_session, draft_file_store, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    created = await _create_sa_prompt_draft(async_client)
    enterprise_api.requests.clear()

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )

    assert response.status_code == 201
    assert len(enterprise_api.requests) == 1


async def test_redispatch_sa_draft_reuses_materialized_automation(
    async_client, async_session, draft_file_store, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    created = await _create_sa_prompt_draft(async_client)
    draft_id = created.json()["id"]
    first = await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")
    assert first.status_code == 201
    second = await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")
    assert second.status_code == 201

    rows = (await async_session.execute(select(Automation))).scalars().all()
    assert len(rows) == 1


async def test_deleting_sa_draft_deletes_its_materialized_automation(
    async_client, async_session, draft_file_store, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    created = await _create_sa_prompt_draft(async_client)
    draft_id = created.json()["id"]
    await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")

    response = await async_client.delete(f"/api/automation/v1/drafts/{draft_id}")

    assert response.status_code == 204
    automation = (await async_session.execute(select(Automation))).scalars().one()
    await async_session.refresh(automation)
    assert automation.deleted_at is not None


async def test_changing_run_as_on_a_dispatched_draft_deletes_the_old_automation(
    async_client, async_session, draft_file_store, enterprise_api
):
    # The materialized automation runs as the old identity and is no longer the
    # draft's: it is soft-deleted, so a re-dispatch does not leave it behind.
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    created = await _create_sa_prompt_draft(async_client)
    draft_id = created.json()["id"]
    await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")
    old = (await async_session.execute(select(Automation))).scalars().one()
    draft_body = {**created.json()["draft"]}
    del draft_body["run_as_user_id"]

    response = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}", json={"draft": draft_body}
    )
    redispatched = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )

    assert response.status_code == 200
    assert redispatched.status_code == 201
    await async_session.refresh(old)
    assert old.deleted_at is not None
    live = (
        (
            await async_session.execute(
                select(Automation).where(Automation.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    assert [automation.user_id for automation in live] == [TEST_USER_ID]


async def test_raw_sa_draft_with_an_upload_another_automation_uses_returns_409(
    async_client, async_session, enterprise_api
):
    from openhands.automation.utils.tarball_validation import (
        build_internal_url,
        build_upload_storage_path,
    )

    enterprise_api.add_member(SA_ID, TEST_ORG_ID)
    upload_id = uuid.uuid4()
    upload = TarballUpload(
        id=upload_id,
        user_id=TEST_USER_ID,
        org_id=TEST_ORG_ID,
        name="shared-upload",
        status=UploadStatus.COMPLETED,
        storage_path=build_upload_storage_path(TEST_ORG_ID, TEST_USER_ID, upload_id),
    )
    tarball_path = build_internal_url(upload_id)
    async_session.add(upload)
    async_session.add(
        Automation(
            user_id=TEST_USER_ID,
            org_id=TEST_ORG_ID,
            name="Uses the upload",
            trigger={"type": "cron", "schedule": "0 9 * * *", "timezone": "UTC"},
            tarball_path=tarball_path,
            entrypoint="python main.py",
        )
    )
    await async_session.commit()
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1",
            "draft": {
                "name": "Raw SA draft",
                "trigger": {"type": "cron", "schedule": "0 9 * * *"},
                "tarball_path": tarball_path,
                "entrypoint": "python main.py",
                "run_as_user_id": str(SA_ID),
            },
        },
    )

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )

    assert response.status_code == 409
    await async_session.refresh(upload)
    assert upload.user_id == TEST_USER_ID


async def test_sa_draft_with_non_sa_run_as_is_not_dispatchable(
    async_client, enterprise_api
):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID, account_type="human", role="member")

    created = await _create_sa_prompt_draft(async_client)

    assert created.status_code == 201
    assert created.json()["dispatchable"] is False
    assert [e["code"] for e in created.json()["validation_errors"]] == [
        "run_as_user_id_422"
    ]


async def test_private_sa_draft_is_not_dispatchable(async_client):
    created = await _create_sa_prompt_draft(async_client, visibility="private")

    assert created.status_code == 201
    assert created.json()["dispatchable"] is False
    assert [e["field"] for e in created.json()["validation_errors"]] == ["visibility"]


async def test_sa_draft_keeps_all_hands_mode(async_client, enterprise_api):
    enterprise_api.add_member(SA_ID, TEST_ORG_ID)

    created = await _create_sa_prompt_draft(async_client, all_hands_mode=True)

    assert created.status_code == 201
    assert created.json()["dispatchable"] is True
    assert created.json()["draft"]["all_hands_mode"] is True


async def test_all_hands_draft_that_runs_as_the_caller_is_not_dispatchable(
    async_client,
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "all_hands_mode": True},
        },
    )

    assert created.status_code == 201
    assert created.json()["dispatchable"] is False
    assert [e["field"] for e in created.json()["validation_errors"]] == [
        "all_hands_mode"
    ]


def _profile_draft(profile_id: str, **extra: object) -> dict:
    return {
        "endpoint": "/v1/preset/prompt",
        "draft": {
            "name": "Profiled draft",
            "prompt": "Write a short greeting.",
            "trigger": {"type": "cron", "schedule": "0 9 * * *"},
            "agent_profile_id": profile_id,
            **extra,
        },
    }


async def test_a_draft_test_runs_with_its_agent_profile(
    async_client, async_session, draft_file_store, agent_profiles_api
):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json=_profile_draft(agent_profiles_api.profile_id),
        headers=agent_profiles_api.caller_auth,
    )
    assert created.status_code == 201
    assert created.json()["dispatchable"] is True
    assert created.json()["draft"]["agent_profile_id"] == agent_profiles_api.profile_id

    response = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch",
        headers=agent_profiles_api.caller_auth,
    )

    assert response.status_code == 201
    draft = await async_session.get(AutomationDraft, uuid.UUID(created.json()["id"]))
    assert draft is not None
    automation = await async_session.get(Automation, draft.materialized_automation_id)
    assert automation is not None
    assert automation.agent_profile_id == uuid.UUID(agent_profiles_api.profile_id)
    assert automation.model is None


@pytest.mark.parametrize(
    ("profile", "extra"),
    [
        pytest.param("known", {"model": "fast"}, id="with-a-model"),
        pytest.param(str(uuid.uuid4()), {}, id="unknown-profile"),
    ],
)
async def test_a_draft_with_an_invalid_agent_profile_is_not_dispatchable(
    async_client, agent_profiles_api, profile, extra
):
    profile_id = agent_profiles_api.profile_id if profile == "known" else profile

    created = await async_client.post(
        "/api/automation/v1/drafts",
        json=_profile_draft(profile_id, **extra),
        headers=agent_profiles_api.caller_auth,
    )

    assert created.status_code == 201
    assert created.json()["dispatchable"] is False
    assert [
        (error["field"], error["code"]) for error in created.json()["validation_errors"]
    ] == [("agent_profile_id", "invalid_agent_profile")]


async def _seed_pool(session, name: str = "agents", limit: int = 2) -> ConcurrencyPool:
    pool = ConcurrencyPool(org_id=TEST_ORG_ID, name=name, max_concurrent_runs=limit)
    session.add(pool)
    await session.commit()
    return pool


async def test_prompt_draft_with_pool_rematerializes_assignment(
    async_client, async_session, draft_file_store
):
    first = await _seed_pool(async_session, "first")
    second = await _seed_pool(async_session, "second")
    second_id = second.id
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(first.id)},
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["dispatchable"] is True
    assert created.json()["draft"]["concurrency_pool_id"] == str(first.id)
    draft_id = created.json()["id"]

    first_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert first_dispatch.status_code == 201, first_dispatch.text
    automation_id = first_dispatch.json()["automation_id"]
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert automation is not None
    assert automation.concurrency_pool_id == first.id

    updated = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}",
        json={
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(second.id)},
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["dispatchable"] is True

    second_dispatch = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert second_dispatch.status_code == 201, second_dispatch.text
    assert second_dispatch.json()["automation_id"] == automation_id
    async_session.expire_all()
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert automation is not None
    assert automation.concurrency_pool_id == second_id


async def test_draft_with_unknown_pool_is_not_dispatchable(async_client, async_session):
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(uuid.uuid4())},
        },
    )

    assert created.status_code == 201, created.text
    assert created.json()["dispatchable"] is False
    assert [
        (error["field"], error["code"]) for error in created.json()["validation_errors"]
    ] == [("concurrency_pool_id", "concurrency_pool_id_404")]
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert dispatched.status_code == 422, dispatched.text
    assert await async_session.scalar(select(func.count(Automation.id))) == 0


async def test_member_draft_with_pool_is_not_dispatchable(
    readonly_client, async_session
):
    pool = await _seed_pool(async_session, "agents")

    created = await readonly_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(pool.id)},
        },
    )

    assert created.status_code == 201, created.text
    assert created.json()["dispatchable"] is False
    assert [
        (error["field"], error["code"]) for error in created.json()["validation_errors"]
    ] == [("concurrency_pool_id", "concurrency_pool_id_403")]


async def test_deleting_a_pool_makes_an_unmaterialized_draft_stale(
    async_client, async_session
):
    pool = await _seed_pool(async_session, "agents")
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(pool.id)},
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["dispatchable"] is True
    draft_id = created.json()["id"]

    deleted = await async_client.delete(
        f"/api/automation/v1/concurrency-pools/{pool.id}"
    )
    assert deleted.status_code == 204, deleted.text

    patched = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}", json={"name": "Renamed draft"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["dispatchable"] is False
    assert [
        (error["field"], error["code"]) for error in patched.json()["validation_errors"]
    ] == [("concurrency_pool_id", "concurrency_pool_id_404")]
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert dispatched.status_code == 422, dispatched.text
    assert await async_session.scalar(select(func.count(Automation.id))) == 0
    draft = await async_session.get(AutomationDraft, uuid.UUID(draft_id))
    assert draft is not None
    assert draft.materialized_automation_id is None


async def test_hidden_draft_automation_pool_cannot_be_changed_directly(
    async_client, async_session, draft_file_store
):
    first = await _seed_pool(async_session, "first")
    first_id = first.id
    second = await _seed_pool(async_session, "second")
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(first.id)},
        },
    )
    assert created.status_code == 201, created.text
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{created.json()['id']}/dispatch"
    )
    assert dispatched.status_code == 201, dispatched.text
    automation_id = dispatched.json()["automation_id"]

    changed = await async_client.patch(
        f"/api/automation/v1/{automation_id}",
        json={"concurrency_pool_id": str(second.id)},
    )
    detached = await async_client.patch(
        f"/api/automation/v1/{automation_id}",
        json={"concurrency_pool_id": None},
    )

    assert changed.status_code == 409, changed.text
    assert detached.status_code == 409, detached.text
    async_session.expire_all()
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert automation is not None
    assert automation.concurrency_pool_id == first_id


async def test_rematerializing_a_draft_cannot_change_pool_while_run_is_running(
    async_client, async_session, draft_file_store
):
    first = await _seed_pool(async_session, "first")
    first_id = first.id
    second = await _seed_pool(async_session, "second")
    created = await async_client.post(
        "/api/automation/v1/drafts",
        json={
            "endpoint": "/v1/preset/prompt",
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(first.id)},
        },
    )
    assert created.status_code == 201, created.text
    draft_id = created.json()["id"]
    dispatched = await async_client.post(
        f"/api/automation/v1/drafts/{draft_id}/dispatch"
    )
    assert dispatched.status_code == 201, dispatched.text
    automation_id = dispatched.json()["automation_id"]
    run = await async_session.scalar(
        select(AutomationRun).where(
            AutomationRun.automation_id == uuid.UUID(automation_id)
        )
    )
    assert run is not None
    run.status = AutomationRunStatus.RUNNING
    await async_session.flush()

    updated = await async_client.patch(
        f"/api/automation/v1/drafts/{draft_id}",
        json={
            "draft": {**PROMPT_DRAFT, "concurrency_pool_id": str(second.id)},
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["dispatchable"] is True

    refused = await async_client.post(f"/api/automation/v1/drafts/{draft_id}/dispatch")

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "Cannot change concurrency pool while runs are running"
    )
    async_session.expire_all()
    automation = await async_session.get(Automation, uuid.UUID(automation_id))
    assert automation is not None
    assert automation.concurrency_pool_id == first_id
