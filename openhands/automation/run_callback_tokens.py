"""Run- and purpose-scoped callback tokens for brokered Automation attempts."""

import time
from enum import StrEnum
from uuid import UUID

import jwt


ISSUER = "openhands-automation"
TOKEN_TYPE = "oh-run-callback+jwt"
ALGORITHM = "HS256"
MAX_TTL_SECONDS = 3 * 60 * 60


class CallbackPurpose(StrEnum):
    PHASE = "openhands-automation:run-phase"
    COMPLETE = "openhands-automation:run-complete"


class InvalidRunCallbackToken(Exception):
    """The callback credential does not authorize this operation."""


def _check_key(key: bytes) -> None:
    if len(key) < 32:
        raise ValueError("Run callback signing key must contain at least 32 bytes")


def mint_run_callback_token(
    *,
    key: bytes,
    run_id: UUID,
    sandbox_id: str,
    purpose: CallbackPurpose,
    ttl_seconds: int,
) -> str:
    _check_key(key)
    if not sandbox_id or not 0 < ttl_seconds <= MAX_TTL_SECONDS:
        raise ValueError("Run callback token requires a sandbox and a bounded lifetime")
    issued_at = int(time.time())
    return jwt.encode(
        {
            "iss": ISSUER,
            "aud": purpose.value,
            "iat": issued_at,
            "exp": issued_at + ttl_seconds,
            "run": str(run_id),
            "sandbox": sandbox_id,
        },
        key,
        algorithm=ALGORITHM,
        headers={"typ": TOKEN_TYPE},
    )


def verify_run_callback_token(
    token: str,
    *,
    key: bytes,
    expected_run_id: UUID,
    expected_sandbox_id: str | None,
    purpose: CallbackPurpose,
) -> None:
    """Validate against trusted values from the persisted run."""

    _check_key(key)
    if not expected_sandbox_id or not token or len(token) > 2048:
        raise InvalidRunCallbackToken("Invalid run callback credential")
    try:
        decoded = jwt.decode_complete(
            token,
            key,
            algorithms=[ALGORITHM],
            audience=purpose.value,
            issuer=ISSUER,
            options={
                "require": ["iss", "aud", "iat", "exp", "run", "sandbox"],
                "strict_aud": True,
            },
        )
    except (jwt.InvalidTokenError, OverflowError, TypeError, ValueError):
        raise InvalidRunCallbackToken("Invalid run callback credential") from None

    claims = decoded["payload"]
    issued_at, expires_at = claims["iat"], claims["exp"]
    if (
        decoded["header"].get("typ") != TOKEN_TYPE
        or claims["run"] != str(expected_run_id)
        or claims["sandbox"] != expected_sandbox_id
        or type(issued_at) is not int
        or type(expires_at) is not int
        or not 0 < expires_at - issued_at <= MAX_TTL_SECONDS
    ):
        raise InvalidRunCallbackToken("Invalid run callback credential")
