"""A run that ends before it starts must give its conversation subject back.

`continue_conversation` folds a new event into any unreleased run that has not
started, because that run is about to open the conversation. A run cancelled or
skipped while still PENDING never will, so it has to release the subject in the
same terminal write; otherwise every later event on the subject is swallowed
(issue #472). Runs on PostgreSQL and SQLite.
"""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from openhands.automation.models import AutomationRun, AutomationRunStatus
from tests.test_conversations import (
    TEAM,
    _mention,
    continuing_trigger,
    make_automation,
    slack_envelope,
    subject_runs,
)


SUBJECT = f"{TEAM}/C123/1755000000.000100"


@pytest.fixture
async def async_engine(dual_db_engine: AsyncEngine) -> AsyncEngine:
    return dual_db_engine


@pytest.fixture
def org_id(mock_authenticated_user) -> uuid.UUID:
    return mock_authenticated_user.org_id


async def _queue_subject_run(session, org_id, user_id):
    """An event-driven continue_conversation automation with one queued run."""
    automation = make_automation(org_id, user_id, continuing_trigger())
    session.add(automation)
    await session.commit()

    first = await _mention(session, org_id, slack_envelope(), "Ev1")
    await session.commit()
    assert len(first.run_ids) == 1
    run = await session.get(AutomationRun, uuid.UUID(first.run_ids[0]))
    assert run is not None
    assert run.status == AutomationRunStatus.PENDING
    assert run.started_at is None
    assert run.subject_key == SUBJECT
    return automation, run


async def _reply_starts_a_new_run(session, org_id, dead_run_id: uuid.UUID) -> None:
    reply = slack_envelope(ts="1755000009.000900", thread_ts="1755000000.000100")
    second = await _mention(session, org_id, reply, "Ev2")
    await session.commit()

    assert len(second.run_ids) == 1
    assert second.run_ids != [str(dead_run_id)]
    owners = await subject_runs(session)
    assert [str(r.id) for r in owners] == second.run_ids


@pytest.mark.asyncio
async def test_cancelling_a_queued_subject_run_releases_the_subject(
    org_id, async_client, async_session, mock_authenticated_user
):
    _, run = await _queue_subject_run(
        async_session, org_id, mock_authenticated_user.user_id
    )

    resp = await async_client.post(f"/api/automation/v1/runs/{run.id}/cancel")
    assert resp.status_code == 200
    await async_session.commit()

    await _reply_starts_a_new_run(async_session, org_id, run.id)

    await async_session.refresh(run)
    assert run.status == AutomationRunStatus.CANCELLED
    assert run.subject_released_at is not None
    # The key stays as the record of what the run was about.
    assert run.subject_key == SUBJECT


@pytest.mark.asyncio
async def test_cancelling_an_ordinary_run_claims_no_subject(
    org_id, async_client, async_session, mock_authenticated_user
):
    automation = make_automation(
        org_id,
        mock_authenticated_user.user_id,
        {"type": "event", "source": "slack", "on": "app_mention"},
    )
    async_session.add(automation)
    await async_session.commit()
    run = AutomationRun(automation_id=automation.id)
    async_session.add(run)
    await async_session.commit()

    resp = await async_client.post(f"/api/automation/v1/runs/{run.id}/cancel")
    assert resp.status_code == 200
    await async_session.commit()

    await async_session.refresh(run)
    assert run.status == AutomationRunStatus.CANCELLED
    assert run.subject_key is None
    assert run.subject_released_at is None


@pytest.mark.asyncio
async def test_disabling_with_a_queued_subject_run_releases_the_subject(
    org_id, async_client, async_session, mock_authenticated_user
):
    automation, run = await _queue_subject_run(
        async_session, org_id, mock_authenticated_user.user_id
    )

    resp = await async_client.patch(
        f"/api/automation/v1/{automation.id}", json={"enabled": False}
    )
    assert resp.status_code == 200
    await async_session.commit()

    resp = await async_client.patch(
        f"/api/automation/v1/{automation.id}", json={"enabled": True}
    )
    assert resp.status_code == 200
    await async_session.commit()

    await _reply_starts_a_new_run(async_session, org_id, run.id)

    await async_session.refresh(run)
    assert run.status == AutomationRunStatus.SKIPPED
    assert run.subject_released_at is not None
    assert run.subject_key == SUBJECT
