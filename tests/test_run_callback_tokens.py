"""Synthetic callback verification. No endpoints or live services."""

from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from openhands.automation.run_callback_tokens import (
    CallbackPurpose,
    InvalidRunCallbackToken,
    mint_run_callback_token,
    verify_run_callback_token,
)


SIGNING_KEY = b"synthetic-signing-key-for-test-only"
RUN_ID = uuid4()
SANDBOX_ID = "synthetic-sandbox"


@pytest.mark.parametrize("purpose", list(CallbackPurpose))
def test_allows_exact_run_sandbox_and_purpose(purpose):
    token = mint_run_callback_token(
        key=SIGNING_KEY,
        run_id=RUN_ID,
        sandbox_id=SANDBOX_ID,
        purpose=purpose,
        ttl_seconds=60,
    )
    verify_run_callback_token(
        token,
        key=SIGNING_KEY,
        expected_run_id=RUN_ID,
        expected_sandbox_id=SANDBOX_ID,
        purpose=purpose,
    )


@pytest.mark.parametrize(
    ("run_id", "sandbox_id", "purpose"),
    [
        (uuid4(), SANDBOX_ID, CallbackPurpose.COMPLETE),
        (RUN_ID, "replacement-sandbox", CallbackPurpose.COMPLETE),
        (RUN_ID, None, CallbackPurpose.COMPLETE),
        (RUN_ID, SANDBOX_ID, CallbackPurpose.PHASE),
    ],
    ids=["other-run", "stale-attempt", "no-sandbox", "phase-credential-required"],
)
def test_rejects_other_run_attempt_or_purpose(run_id, sandbox_id, purpose):
    token = mint_run_callback_token(
        key=SIGNING_KEY,
        run_id=RUN_ID,
        sandbox_id=SANDBOX_ID,
        purpose=CallbackPurpose.COMPLETE,
        ttl_seconds=60,
    )
    with pytest.raises(InvalidRunCallbackToken):
        verify_run_callback_token(
            token,
            key=SIGNING_KEY,
            expected_run_id=run_id,
            expected_sandbox_id=sandbox_id,
            purpose=purpose,
        )


def test_rejects_expired_credential(monkeypatch):
    monkeypatch.setattr(
        "openhands.automation.run_callback_tokens.time",
        SimpleNamespace(time=lambda: time() - 120),
    )
    token = mint_run_callback_token(
        key=SIGNING_KEY,
        run_id=RUN_ID,
        sandbox_id=SANDBOX_ID,
        purpose=CallbackPurpose.COMPLETE,
        ttl_seconds=60,
    )
    with pytest.raises(InvalidRunCallbackToken):
        verify_run_callback_token(
            token,
            key=SIGNING_KEY,
            expected_run_id=RUN_ID,
            expected_sandbox_id=SANDBOX_ID,
            purpose=CallbackPurpose.COMPLETE,
        )
