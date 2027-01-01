"""Sending another turn to a conversation the agent server already holds.

`run` appends the message and, when true, starts the loop if it is not already
running. A trigger can set it false to leave the turn unanswered, making the
conversation an ordered, durable buffer the script drains on its own terms.
Every failure returns False so the caller starts a run instead -- a reaped
sandbox is ordinary, not an error.

A continue does not run the automation's script, so `compose_turn` is the only
thing the agent sees of the event. It renders the message a human actually
wrote; the verbatim payload is the last resort, not the default.
"""

import asyncio
import json
import logging
import time
from typing import Any, Final

import httpx

from openhands.automation.backends import get_backend
from openhands.automation.config import get_config
from openhands.automation.models import AutomationRun
from openhands.automation.utils.log_context import log_extra
from openhands.automation.utils.sandbox import get_sandbox_agent_url, resume_sandbox


logger = logging.getLogger("automation.conversation_turn")

# Short: the caller holds the subject's row lock for the length of this call.
TURN_TIMEOUT_SECONDS: Final[int] = 15

# An idle sandbox is paused, not deleted, so the conversation is still there.
# Waiting for it costs lock time; losing the thread's memory costs the user
# more. Past the budget we give up and the caller starts a run, as before.
RESUME_WAIT_SECONDS: Final[int] = 20
RESUME_POLL_SECONDS: Final[int] = 2

# The sandbox answers before the script has opened the derived conversation, so
# an append landing in that gap 404s. Waiting it out is what stops a follow-up
# arriving mid-startup from forking a second run. Only a run that has not
# finished can still be opening it.
CONVERSATION_WAIT_SECONDS: Final[int] = 10
CONVERSATION_POLL_SECONDS: Final[int] = 2


# Where a human-authored message sits in a payload, most specific first.
# `turn_text_expr` covers whatever these miss.
# The subset of _BODY_PATHS that really is somebody commenting.
_COMMENT_BODY_PATHS = ("comment.body", "review.body")
_BODY_PATHS = (
    "comment.body",
    "review.body",
    "issue.body",
    "pull_request.body",
    "discussion.body",
    "event.text",
    "message.text",
    "text",
)
_AUTHOR_PATHS = (
    "comment.user.login",
    "review.user.login",
    "sender.login",
    "issue.user.login",
    "pull_request.user.login",
    "event.user",
    "user",
)
_URL_PATHS = (
    "comment.html_url",
    "review.html_url",
    "issue.html_url",
    "pull_request.html_url",
    "discussion.html_url",
)
_NUMBER_PATHS = ("issue.number", "pull_request.number", "discussion.number")


def _dig(node: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _first_hit(
    payload: dict[str, Any], paths: tuple[str, ...]
) -> tuple[Any, str | None]:
    """First non-empty hit and the path that produced it.

    Typed sources (GitHub) reach here wrapped as {"event_key", "payload"};
    Slack arrives as the bare envelope. Probing both spares the caller the
    difference.

    Paths drive the outer loop: `paths` is ordered most-specific-first, and
    that ordering is the point. Rooting the outer loop instead would let a
    generic key at the top level beat the specific one nested under `payload`.
    """
    roots = [payload]
    inner = payload.get("payload")
    if isinstance(inner, dict):
        roots.append(inner)
    for path in paths:
        for root in roots:
            value = _dig(root, path)
            if isinstance(value, str) and value.strip():
                return value.strip(), path
            if isinstance(value, int) and not isinstance(value, bool):
                return value, path
    return None, None


def _first(payload: dict[str, Any], paths: tuple[str, ...]) -> Any:
    """`_first_hit` for callers that do not care which path matched."""
    return _first_hit(payload, paths)[0]


def _comment_location(payload: dict[str, Any]) -> str | None:
    """Where in the diff an inline comment sits, or None for any other comment."""
    path = _first(payload, ("comment.path",))
    if not isinstance(path, str):
        return None
    side = _first(payload, ("comment.side",))
    suffix = " before the change" if side == "LEFT" else ""
    # GitHub drops `line` once the thread is outdated; the original one remains.
    for prefix, label in (("", ""), ("original_", "original ")):
        end = _first(payload, (f"comment.{prefix}line",))
        if not isinstance(end, int):
            continue
        start = _first(payload, (f"comment.{prefix}start_line",))
        if isinstance(start, int) and start != end:
            return f"`{path}`, {label}lines {start}-{end}{suffix}"
        return f"`{path}`, {label}line {end}{suffix}"
    return f"`{path}`"


def _render_message(
    source: str,
    event_key: str,
    payload: dict[str, Any],
) -> str | None:
    """The event as the message a human wrote, or None if none is recognisable."""
    body, body_path = _first_hit(payload, _BODY_PATHS)
    if not isinstance(body, str):
        return None

    author = _first(payload, _AUTHOR_PATHS)
    repo = _first(payload, ("repository.full_name",))
    number = _first(payload, _NUMBER_PATHS)
    url = _first(payload, _URL_PATHS)

    who = f"@{author}" if author else "Someone"
    # Only a comment was commented. Anything else keeps its event key, which is
    # the one word that says what actually happened -- an opened pull request
    # announced as a comment misleads the agent about what it is answering.
    what = "commented on" if body_path in _COMMENT_BODY_PATHS else f"(`{event_key}`) on"
    if repo and number:
        header = f"{who} {what} {repo}#{number}"
    elif repo:
        header = f"{who} {what} {repo}"
    else:
        header = f"{who} sent a new `{source}` message (`{event_key}`)"
    if body_path == "comment.body" and (location := _comment_location(payload)):
        header += f" ({location})"

    parts = [f"{header}:", "", body]
    if url:
        parts += ["", str(url)]
    return "\n".join(parts)


def compose_turn(
    source: str,
    event_key: str,
    event_payload: dict[str, Any] | None,
    *,
    override: str | None = None,
) -> str:
    """Render an event as the text of a follow-up turn.

    The trigger's own `turn_text_expr` wins; then the message the payload
    obviously carries; and only a shape nothing recognises falls back to the
    verbatim JSON. Dumping the payload unconditionally buried the one line a
    human wrote under ~15 KB of webhook metadata, every turn.
    """
    if override:
        return override
    if event_payload:
        rendered = _render_message(source, event_key, event_payload)
        if rendered is not None:
            return rendered
    body = json.dumps(event_payload or {}, indent=2, sort_keys=True, default=str)
    return (
        f"A new `{source}` event (`{event_key}`) arrived on the same subject as "
        f"this conversation.\n\n```json\n{body}\n```"
    )


async def _resolve_agent_server(
    run: AutomationRun,
    client: httpx.AsyncClient,
) -> tuple[str, str] | None:
    """Find the agent server holding this run's conversation."""
    backend = get_backend(run)
    if backend.is_local_mode:
        # Side-effect free here; the cloud backend's version creates a sandbox.
        ctx = await backend.get_execution_context(client)
        return ctx.agent_url, ctx.session_key

    if not run.sandbox_id:
        return None
    api_key = await backend.get_api_key()
    api_url = get_config().service.openhands_api_base_url
    resolved = await get_sandbox_agent_url(client, api_url, api_key, run.sandbox_id)
    if resolved is not None:
        return resolved
    # Not RUNNING. It may be paused rather than gone, in which case the
    # conversation survives and only the sandbox has to come back.
    return await _resume_and_wait(client, api_url, api_key, run.sandbox_id)


async def _resume_and_wait(
    client: httpx.AsyncClient,
    api_url: str,
    api_key: str,
    sandbox_id: str,
) -> tuple[str, str] | None:
    """Resume a paused sandbox and wait for its agent server, within a budget."""
    if not await resume_sandbox(client, api_url, api_key, sandbox_id):
        return None

    deadline = time.monotonic() + RESUME_WAIT_SECONDS
    while True:
        resolved = await get_sandbox_agent_url(client, api_url, api_key, sandbox_id)
        if resolved is not None:
            logger.info("Resumed sandbox %s to continue its conversation", sandbox_id)
            return resolved
        if time.monotonic() >= deadline:
            logger.info(
                "Sandbox %s did not come back within %.0fs; falling back to a run",
                sandbox_id,
                RESUME_WAIT_SECONDS,
            )
            return None
        await asyncio.sleep(RESUME_POLL_SECONDS)


async def send_conversation_turn(
    run: AutomationRun,
    conversation_id: str,
    text: str,
    *,
    wake_agent: bool = True,
) -> bool:
    """Append a user message to an existing conversation.

    True only when the agent server accepted the turn. `wake_agent` decides
    whether the message is also acted on now; False still costs a resume,
    because appending at all needs the agent server up.
    """
    extra = log_extra(run_id=str(run.id), sandbox_id=run.sandbox_id)
    try:
        async with httpx.AsyncClient(timeout=TURN_TIMEOUT_SECONDS) as client:
            resolved = await _resolve_agent_server(run, client)
            if resolved is None:
                logger.info(
                    "No agent server for conversation %s; falling back to a run",
                    conversation_id,
                    extra=extra,
                )
                return False

            agent_url, session_key = resolved
            deadline = time.monotonic() + (
                CONVERSATION_WAIT_SECONDS if run.completed_at is None else 0
            )
            while True:
                response = await client.post(
                    f"{agent_url.rstrip('/')}/api/conversations/"
                    f"{conversation_id}/events",
                    json={
                        "role": "user",
                        "content": [{"type": "text", "text": text}],
                        # False leaves the message in history unanswered. It
                        # does not stop a loop already running from reading it.
                        "run": wake_agent,
                    },
                    headers={"X-Session-API-Key": session_key},
                )
                if response.status_code != 404 or time.monotonic() >= deadline:
                    break
                logger.info(
                    "Conversation %s is not open yet; waiting for it",
                    conversation_id,
                    extra=extra,
                )
                await asyncio.sleep(CONVERSATION_POLL_SECONDS)
            response.raise_for_status()
    except Exception as exc:
        logger.info(
            "Could not send a turn to conversation %s: %s",
            conversation_id,
            exc,
            extra=extra,
        )
        return False

    logger.info(
        "Sent a turn to conversation %s (wake_agent=%s)",
        conversation_id,
        wake_agent,
        extra=extra,
    )
    return True
