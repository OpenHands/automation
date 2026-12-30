"""Plugin-spec conversation runner — runs inside an OpenHands execution environment.

This script is auto-generated from a plugin automation manifest whose entrypoint
uses the stock conversation runner. Plugin-spec conversation runs are launched
through an Agent Profile selected by the Automation Service from the plugin
manifest's runtime.agent_profile requirement.

The script:
  1. Detects mode from AUTOMATION_RUN_MODE (exported by the execution backend).
  2. Opens the workspace context early so failures trigger the completion callback.
  3. Loads skills already available to the agent server.
  4. Reads plugin sources, prompt text, and event context.
  5. Creates a RemoteConversation through StartConversationRequest with the
     selected agent_profile_id and all plugin sources.
  6. Sends the assembled prompt and runs the conversation.
  7. On context manager exit, the workspace sends a completion callback.

Env vars (Cloud mode - all required):
  OPENHANDS_API_KEY          - per-user automation API key
  OPENHANDS_CLOUD_API_URL    - SaaS API base URL
  SANDBOX_ID                 - this sandbox's Cloud API identifier
  OH_SESSION_API_KEYS_0      - session key for sandbox settings auth
                               (legacy fallback: SESSION_API_KEY)

Env vars (Local mode):
  AGENT_SERVER_URL           - local agent server URL (local mode only); it never
                               picks the mode
  OH_SESSION_API_KEYS_0      - API key for agent server auth (optional)
                               (legacy fallback: SESSION_API_KEY)

Common env vars:
  AUTOMATION_RUN_MODE         - "cloud" or "local", exported by the execution backend;
                                decides the mode. Without it (a service from 1.27.0 or
                                earlier), SANDBOX_ID means cloud and no SANDBOX_ID local.
  AUTOMATION_CALLBACK_URL     - completion callback endpoint (optional)
  AUTOMATION_ID               - automation ID for observability correlation (optional)
  AUTOMATION_NAME             - automation name for observability correlation (optional)
  AUTOMATION_RUN_ID           - run ID for the callback payload (optional)
  AUTOMATION_USER_ID          - observability attribution ID (optional): the owner's
                                user ID in cloud mode, this installation's ID in local mode
  AUTOMATION_ORG_ID           - owner org ID for observability context (optional)
  AUTOMATION_TRIGGER_SOURCE   - trigger source for observability context (optional)
  AUTOMATION_EVENT_PAYLOAD    - JSON with trigger info and event payload (optional)
  AUTOMATION_AGENT_PROFILE_ID - required selected Agent Profile id
  AUTOMATION_AGENT_PROFILE_NAME - selected Agent Profile name
  AUTOMATION_CONVERSATION_ID  - the conversation to use (optional)
  AUTOMATION_CONVERSATION_STARTED - "app_server" when the service already started
                                AUTOMATION_CONVERSATION_ID from the profile through
                                the app server, plugins included; the script attaches
  AUTOMATION_WORKSPACE_DIR    - the folder of this run's conversation in a sandbox
                                shared with other conversations (optional;
                                otherwise /workspace/project)

Runtime-injected secrets (via conversation.update_secrets after creation):
  AUTOMATION_SESSION_URL      - direct URL to this conversation in Agent Canvas
                                (Cloud mode only; built from conversation.id)
"""

import inspect
import json
import os
import sys
import uuid

from outcome_prompt import outcome_secret_env


def _detect_execution_mode(environ) -> tuple[str, str]:
    """Return ("cloud" | "local", the signal that decided it).

    The execution backend exports AUTOMATION_RUN_MODE, and it decides.
    AGENT_SERVER_URL never does, whether it is set or not: reading it as
    "local" made cloud runs fetch their LLM, secrets and MCP servers from the
    sandbox's own agent-server, which holds none of them (#688). Only a service
    from before AUTOMATION_RUN_MODE (1.27.0 and earlier) leaves it out; its cloud
    sandboxes carry SANDBOX_ID and its local backend does not.
    """
    explicit = environ.get("AUTOMATION_RUN_MODE", "").strip().lower()
    if explicit in ("cloud", "local"):
        return explicit, "AUTOMATION_RUN_MODE"
    if environ.get("SANDBOX_ID"):
        return "cloud", "SANDBOX_ID (no AUTOMATION_RUN_MODE)"
    return "local", "no SANDBOX_ID (no AUTOMATION_RUN_MODE)"


# Keep _detect_execution_mode in sync with presets/prompt and presets/plugin.
EXECUTION_MODE, MODE_SIGNAL = _detect_execution_mode(os.environ)
IS_LOCAL_MODE = EXECUTION_MODE == "local"
agent_server_url = os.environ.get("AGENT_SERVER_URL", "").rstrip("/")


def _attaches_to_started_conversation(environ) -> bool:
    """Whether the service already started this run's conversation.

    On OpenHands Cloud/Enterprise the sandbox's agent server cannot resolve an
    enterprise agent profile, so the service asks the app server to start the
    conversation from the profile in this sandbox, plugins included. The script
    then attaches. A derived id alone (``continue_conversation``) still means
    create.
    """
    return (
        bool(environ.get("AUTOMATION_CONVERSATION_ID"))
        and environ.get("AUTOMATION_CONVERSATION_STARTED") == "app_server"
    )


ATTACHES_TO_STARTED_CONVERSATION = _attaches_to_started_conversation(os.environ)


def _attach_started_conversation(workspace, conversation_id: str, callbacks=None):
    """Attach to the conversation the service started, as this run's conversation.

    RemoteConversation.attach() does not register the conversation with the
    workspace the way create() does. The completion callback reports only a
    registered one, and without it the run loses its link to the conversation
    and its finish result.
    """
    conversation = RemoteConversation.attach(
        workspace, uuid.UUID(conversation_id), callbacks=callbacks
    )
    register = getattr(workspace, "register_conversation", None)
    if callable(register):
        register(str(conversation.id))
    return conversation

# Cloud mode env vars
api_key = os.environ.get("OPENHANDS_API_KEY", "")
api_url = os.environ.get("OPENHANDS_CLOUD_API_URL", "").rstrip("/")
sandbox_id = os.environ.get("SANDBOX_ID", "")
# Prefer OH_SESSION_API_KEYS_0 — the canonical agent-server env var that is
# inherited unmodified by bash subprocesses. The legacy SESSION_API_KEY name
# is stripped by the SDK's sanitized_env() defense-in-depth filter, so it
# may be missing here even when the agent-server has a valid session key.
# We still fall back to SESSION_API_KEY for compatibility with cloud-mode
# deployments and older agent-server versions that only set the bare name.
session_key = os.environ.get("OH_SESSION_API_KEYS_0") or os.environ.get(
    "SESSION_API_KEY", ""
)
agent_profile_id = os.environ.get("AUTOMATION_AGENT_PROFILE_ID") or None
agent_profile_name = os.environ.get("AUTOMATION_AGENT_PROFILE_NAME") or None
agent_profile_kind = os.environ.get("AUTOMATION_AGENT_PROFILE_KIND") or None
automation_user_id = os.environ.get("AUTOMATION_USER_ID") or None

print("=== EXECUTION MODE ===")
print(f"  mode: {'LOCAL' if IS_LOCAL_MODE else 'CLOUD'} (decided by {MODE_SIGNAL})")

print("\n=== ENV VARS ===")
if IS_LOCAL_MODE:
    # Local mode: AGENT_SERVER_URL required
    print(f"  AGENT_SERVER_URL: {'OK' if agent_server_url else 'MISSING'}")
    print(f"  OH_SESSION_API_KEYS_0: {'OK' if session_key else 'NONE (may fail auth)'}")
    if not agent_server_url:
        print("FAIL: AGENT_SERVER_URL not set for local mode", file=sys.stderr)
        sys.exit(1)
else:
    # Cloud mode: all Cloud env vars are required
    for name, val in [
        ("OPENHANDS_API_KEY", api_key),
        ("OPENHANDS_CLOUD_API_URL", api_url),
        ("SANDBOX_ID", sandbox_id),
        ("OH_SESSION_API_KEYS_0", session_key),
    ]:
        print(f"  {name}: {'OK' if val else 'MISSING'}")
        if not val:
            print(f"FAIL: {name} not set", file=sys.stderr)
            sys.exit(1)

print(
    f"  AUTOMATION_CALLBACK_URL: {os.environ.get('AUTOMATION_CALLBACK_URL') or 'NONE'}"
)
print(f"  AUTOMATION_USER_ID: {'OK' if automation_user_id else 'NONE'}")
print(f"  AUTOMATION_ORG_ID: {'OK' if os.environ.get('AUTOMATION_ORG_ID') else 'NONE'}")
print(f"  AUTOMATION_RUN_ID: {os.environ.get('AUTOMATION_RUN_ID') or 'NONE'}")

# --- Early conversation registration (best-effort, never fatal) -------------
# Keep this block in sync with presets/prompt/sdk_main.py and
# presets/plugin/sdk_main.py.
AUTOMATION_CONVERSATION_CALLBACK_URL = os.environ.get(
    "AUTOMATION_CONVERSATION_CALLBACK_URL", ""
)
_CALLBACK_TOKEN = (
    os.environ.get("AUTOMATION_CALLBACK_API_KEY")
    or os.environ.get("OPENHANDS_API_KEY")
    or ""
)


def report_conversation(conversation_id) -> None:
    """Link this run to its conversation now, not only at completion.

    The run then shows its conversation while it runs, and keeps it if it is
    ended without a completion callback. Services before this endpoint do not
    set the URL. Never raises: the completion callback still reports the id.
    """
    if not AUTOMATION_CONVERSATION_CALLBACK_URL or not _CALLBACK_TOKEN:
        return
    try:
        import httpx  # an SDK dependency

        httpx.post(
            AUTOMATION_CONVERSATION_CALLBACK_URL,
            json={"conversation_id": str(conversation_id)},
            headers={"Authorization": f"Bearer {_CALLBACK_TOKEN}"},
            timeout=5.0,
        )
    except Exception:
        pass


# SDK imports (before workspace context so import errors are caught)
from openhands.sdk import Conversation, RemoteConversation
from openhands.sdk.automation import automation_conversation_kwargs
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.workspace.local import LocalWorkspace

from openhands.sdk.plugin import PluginSource
from prompt_builder import build_user_prompt
from openhands.sdk.workspace.remote.base import RemoteWorkspace
from openhands.workspace import OpenHandsCloudWorkspace


def _conversation_supports_user_id() -> bool:
    try:
        return "user_id" in inspect.signature(Conversation.__new__).parameters
    except (TypeError, ValueError):
        return False


# Workspace base directory (for RemoteWorkspace working_dir)
# Expand ~ to home directory before validation
workspace_base = os.path.expanduser(os.environ.get("WORKSPACE_BASE", "/workspace"))

# Validate workspace_base path (after expansion) - fail fast with clear errors
if not os.path.isabs(workspace_base):
    print(
        f"ERROR: WORKSPACE_BASE must be absolute path, got: {workspace_base}",
        file=sys.stderr,
    )
    sys.exit(1)
if IS_LOCAL_MODE and not os.path.isdir(workspace_base):
    print(
        f"ERROR: WORKSPACE_BASE directory does not exist: {workspace_base}",
        file=sys.stderr,
    )
    sys.exit(1)

# Create workspace based on mode
# Both workspace types share the same interface for repos/skills/LLM/secrets/MCP
print("\n=== SDK WORKSPACE ===")
if IS_LOCAL_MODE:
    # Local mode: use RemoteWorkspace connected to local agent server
    print(f"  using RemoteWorkspace at {agent_server_url}")
    print(f"  working_dir: {workspace_base}")
    workspace_ctx = RemoteWorkspace(
        host=agent_server_url,
        api_key=session_key if session_key else None,
        working_dir=workspace_base,
    )
else:
    # Cloud mode: use OpenHandsCloudWorkspace connected to sandbox's agent server
    print(f"  using OpenHandsCloudWorkspace at {api_url}")
    # In a sandbox shared with other conversations the service names the
    # folder of this run's conversation. Repositories are cloned there.
    workspace_dir = os.environ.get("AUTOMATION_WORKSPACE_DIR")
    workspace_ctx = OpenHandsCloudWorkspace(
        local_agent_server_mode=True,
        cloud_api_url=api_url,
        cloud_api_key=api_key,
        keep_alive=True,
        **({"working_dir": workspace_dir} if workspace_dir else {}),
    )

# Enter workspace context EARLY - any exception from here on triggers callback
with workspace_ctx as workspace:
    # -- All remaining setup happens inside the workspace context --
    # This ensures failures trigger the __exit__ callback

    # Parse event payload if present (for event-triggered automations)
    event_context = None
    if event_payload_json := os.environ.get("AUTOMATION_EVENT_PAYLOAD"):
        try:
            event_context = json.loads(event_payload_json)
        except json.JSONDecodeError as e:
            print(
                f"ERROR: Failed to parse AUTOMATION_EVENT_PAYLOAD: {e}", file=sys.stderr
            )

    SCRIPT_DIR = os.path.dirname(__file__)

    print("\n=== LOAD SKILLS ===")
    loaded_skills, _agent_context = workspace.load_skills_from_agent_server()
    print(f"  loaded {len(loaded_skills)} skills")

    # Load configuration files
    PLUGINS_CONFIG_FILE = os.path.join(SCRIPT_DIR, "plugins_config.json")
    PROMPT_FILE = os.path.join(SCRIPT_DIR, "prompt.txt")

    with open(PLUGINS_CONFIG_FILE) as f:
        plugins_config = json.load(f)

    with open(PROMPT_FILE) as f:
        USER_PROMPT = build_user_prompt(f.read(), event_context)

    # Deserialize plugin sources using Pydantic validation
    plugin_sources = [PluginSource.model_validate(p) for p in plugins_config]

    print("\n=== PLUGINS CONFIG ===")
    print(f"  loading {len(plugin_sources)} plugin(s):")
    for ps in plugin_sources:
        ref_str = f"@{ps.ref}" if ps.ref else ""
        path_str = f" ({ps.repo_path})" if ps.repo_path else ""
        print(f"    - {ps.source}{ref_str}{path_str}")

    print("\n=== AGENT PROFILE ===")
    print(f"  profile id: {agent_profile_id or 'UNKNOWN'}")
    print(f"  profile name: {agent_profile_name or 'UNKNOWN'}")
    print(f"  profile kind: {agent_profile_kind or 'UNKNOWN'}")

    automation_conversation_id = os.environ.get("AUTOMATION_CONVERSATION_ID")
    secrets = {}
    if ATTACHES_TO_STARTED_CONVERSATION:
        # The app server started this conversation from the profile, with the
        # owner's LLM key, MCP servers, scoped secrets and these plugins.
        # Attach to it; recreating it here would lose all of that.
        print("\n=== CONVERSATION ===")
        conversation = _attach_started_conversation(
            workspace, automation_conversation_id
        )
        print(f"  attached to conversation {conversation.id} (started by app server)")
    else:
        # Get secrets via workspace. The agent-server applies the selected
        # profile's secret_refs when agent_profile_id is present.
        print("\n=== GET_SECRETS ===")
        try:
            secrets = workspace.get_secrets(agent_profile_id=agent_profile_id)
            print(f"  profile: {agent_profile_name or agent_profile_id or 'DEFAULT'}")
            print(f"  available: {list(secrets.keys()) or '(none)'}")
        except Exception as e:
            # Not a hard failure — user may not have secrets configured
            print(f"  get_secrets() failed (ok if no secrets): {e}")

        if not agent_profile_id:
            raise RuntimeError(
                "Plugin-spec conversation runner requires an agent profile"
            )

        # Create conversation with plugins
        print("\n=== CONVERSATION ===")

        conversation_kwargs = {
            "workspace": workspace,
            "plugins": plugin_sources,  # All plugins loaded here
            **automation_conversation_kwargs(),
        }
        if automation_user_id and _conversation_supports_user_id():
            conversation_kwargs["user_id"] = automation_user_id
        # A `continue_conversation` run must use the derived id: RemoteConversation
        # attaches to that conversation if it exists, and creates it if it does not.
        if automation_conversation_id:
            conversation_kwargs["conversation_id"] = uuid.UUID(
                automation_conversation_id
            )

        request_kwargs = {
            **conversation_kwargs,
            "workspace": LocalWorkspace(working_dir=workspace.working_dir),
            "agent_profile_id": uuid.UUID(agent_profile_id),
        }
        conversation = RemoteConversation.create(
            workspace, StartConversationRequest(**request_kwargs)
        )
        assert isinstance(conversation, RemoteConversation)
        print(f"  conversation created: {type(conversation).__name__}")
        print(f"  plugins loaded: {len(plugin_sources)}")

    report_conversation(conversation.id)

    # Inject secrets into the conversation (auto-exported as env vars in bash)
    if secrets:
        conversation.update_secrets(secrets)
        print(f"  injected {len(secrets)} secrets into conversation")

    # Build session URL from conversation ID and inject as a secret so
    # the agent can use $AUTOMATION_SESSION_URL in bash commands.
    if not IS_LOCAL_MODE and api_url:
        session_url = f"{api_url}/canvas/conversations/{conversation.id}"
        conversation.update_secrets({"AUTOMATION_SESSION_URL": session_url})
        print(f"  session URL: {session_url}")
    if outcome_env := outcome_secret_env(os.environ):
        conversation.update_secrets(outcome_env)

    try:
        print("  sending prompt")
        conversation.send_message(USER_PROMPT)
        conversation.run()
    finally:
        try:
            conversation.close()
        except Exception as e:
            print(f"  WARNING: conversation.close() failed (non-fatal): {e}")

    print("  conversation completed successfully")

    print("\n=== RESULT ===")
    print("ALL_OK")
