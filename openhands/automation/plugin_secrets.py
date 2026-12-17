"""Secrets for plugin sources that name a credential with a ``${NAME}`` placeholder.

A plugin can live in a private repository. Its source then carries a
placeholder in the URL user info, for example
``https://x-access-token:${GITHUB_TOKEN}@github.com/acme/plugins.git``. The
source is stored as written; the credential is resolved for each fetch, for
the identity the automation runs as, and handed to the SDK as a
``LookupSecret`` reference:

- local mode (Agent Canvas): the agent server's secret store,
  ``/api/settings/secrets/{name}``;
- cloud mode (SaaS, OHE): short-lived lookup references the OpenHands app
  server signs for the run-as user and org
  (``POST /api/service/users/{user_id}/orgs/{org_id}/secret-lookups``).

A plugin is fetched twice: by this service's own preflight, and by the agent
server (``POST /api/plugins/fetch``). Each gets references it can resolve. The
service never logs or stores a value, and the SDK masks resolved values in its
errors.

In cloud mode each fetch asks for its own references (OHE-4328): the preflight
for references bound to this service, the agent-server fetch for references
bound to that run's sandbox. The app server signs the binding into GitLab
provider references only; this service adds the matching proof (its service
key, or the sandbox's session key) only when the app server confirms it.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from openhands.automation.config import get_config
from openhands.automation.plugin_specs import PluginSecretLookup, PluginSpecError
from openhands.sdk.secret import LookupSecret, SecretValue


SECRET_LOOKUPS_PATH = "/api/service/users/{user_id}/orgs/{org_id}/secret-lookups"
# Where the app server redeems a reference. A reference bound to this service
# carries the service key, so it is only sent to this fixed path on the
# configured app server origin.
SECRET_LOOKUP_PATH = "/api/v1/webhooks/secrets"
LOCAL_SECRET_PATH = "/api/settings/secrets/{name}"
SERVICE_KEY_HEADER = "X-Service-API-Key"
SESSION_KEY_HEADER = "X-Session-API-Key"
# Proof headers are this service's to add, never the app server's to supply.
_PROOF_HEADERS = frozenset({SERVICE_KEY_HEADER.lower(), SESSION_KEY_HEADER.lower()})

SecretLookupConsumer = Literal["service", "sandbox"]
UNSUPPORTED_MESSAGE = (
    "Private plugin sources are not supported on this deployment yet: the "
    "OpenHands server cannot resolve secrets for plugin sources"
)


@dataclass(frozen=True)
class PluginSourceSecrets:
    """References for some secret names, for each place a plugin is fetched."""

    # Resolved by this service, for its own preflight.
    preflight: dict[str, LookupSecret] = field(default_factory=dict)
    # Sent with ``POST /api/plugins/fetch``; resolved by the agent server.
    fetch: dict[str, LookupSecret] = field(default_factory=dict)

    def fetch_request_secrets(self, names: Collection[str]) -> dict[str, Any]:
        """The ``secrets`` field of an agent-server fetch for ``names``.

        Headers are sent in plain text: the agent server needs them to resolve
        the reference. The payload is never logged or stored.
        """
        return {
            name: self.fetch[name].model_dump(
                mode="json", context={"expose_secrets": "plaintext"}
            )
            for name in names
            if name in self.fetch
        }


def local_plugin_source_secrets(
    names: Collection[str],
    *,
    agent_server_url: str,
    api_key: str,
    sandbox_agent_server_url: str | None = None,
) -> PluginSourceSecrets:
    """References to secrets in the local agent server's store.

    The agent server resolves its own reference against the URL it serves
    itself, which differs from the service's in split setups
    (``sandbox_agent_server_url``).
    """
    headers = {"X-Session-API-Key": api_key} if api_key else {}
    service_base = agent_server_url.rstrip("/")
    fetch_base = (sandbox_agent_server_url or agent_server_url).rstrip("/")
    return PluginSourceSecrets(
        preflight={
            name: LookupSecret(
                url=service_base + LOCAL_SECRET_PATH.format(name=name),
                headers=headers,
            )
            for name in names
        },
        fetch={
            name: LookupSecret(
                url=fetch_base + LOCAL_SECRET_PATH.format(name=name),
                headers=headers,
            )
            for name in names
        },
    )


def _route_missing(response: httpx.Response) -> bool:
    """Whether the app server answered for a route it does not have."""
    if response.status_code == 405:
        return True
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return True
    return detail == "Not Found"


def _names(names: Collection[str]) -> str:
    return ", ".join(sorted(names))


def _server_headers(headers: Any) -> dict[str, str]:
    """A reference's headers exactly as the app server sent them."""
    result = dict(headers)
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in result.items()):
        raise TypeError("reference headers must be strings")
    return result


def _with_proof(headers: Mapping[str, str], proof: Mapping[str, str]) -> dict[str, str]:
    """A confirmed bound reference's headers with this service's own proof.

    Any proof header the app server sent is replaced, never kept: proof on a
    bound reference comes only from this service. Unbound references are
    passed on exactly as sent, as before OHE-4328.
    """
    return {
        **{k: v for k, v in headers.items() if k.lower() not in _PROOF_HEADERS},
        **proof,
    }


async def cloud_plugin_source_secrets(
    client: httpx.AsyncClient,
    names: Collection[str],
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    automation_id: uuid.UUID | None = None,
    consumer: SecretLookupConsumer | None = None,
    sandbox_id: str | None = None,
    session_key: str | None = None,
) -> PluginSourceSecrets:
    """Lookup references the app server signs for ``user_id`` in ``org_id``.

    ``consumer`` names who redeems GitLab provider references (OHE-4328):
    ``service`` for this service's preflight (the result has no ``fetch``
    references), ``sandbox`` for the agent server of ``sandbox_id`` (no
    ``preflight`` references). Proof goes only on references the app server
    marks as bound, and only when its response confirms the binding: the
    service key on preflight references, which go to the fixed lookup path
    on the configured origin; ``session_key`` on that sandbox's fetch
    references. Without ``consumer``, or from an app server that predates
    it, references are unbound and judged by the existing policy.

    Raises:
        ValueError: ``sandbox_id`` and ``session_key`` given without a
            ``sandbox`` consumer, or missing with one.
        PluginSpecError: ``missing_secret`` (422) for names the identity does
            not have; ``private_source_unsupported`` (422) when the app server
            has no secret lookup route; ``secret_lookup_failed`` for a
            permanent refusal, with its status; ``secret_unavailable`` with a
            retryable status for an outage.
    """
    if consumer == "sandbox":
        if not sandbox_id or not session_key:
            raise ValueError("A sandbox consumer needs its sandbox_id and session key")
    elif sandbox_id is not None or session_key is not None:
        raise ValueError("sandbox_id and session_key are only for a sandbox consumer")
    config = get_config()
    settings = config.service
    base_url = settings.openhands_api_base_url.rstrip("/")
    body: dict[str, Any] = {"names": sorted(names), "purpose": "plugin_source"}
    if automation_id is not None:
        body["automation_id"] = str(automation_id)
    if consumer is not None:
        body["automation_consumer"] = consumer
    if consumer == "sandbox":
        body["sandbox_id"] = sandbox_id
    try:
        response = await client.post(
            base_url + SECRET_LOOKUPS_PATH.format(user_id=user_id, org_id=org_id),
            json=body,
            headers={SERVICE_KEY_HEADER: settings.service_key},
            timeout=config.http.http_timeout,
            follow_redirects=False,
        )
    except httpx.RequestError as exc:
        raise PluginSpecError(
            f"Could not reach the OpenHands API to resolve secret(s) "
            f"{_names(names)} for the plugin source: {type(exc).__name__}",
            code="secret_unavailable",
            status_code=503,
        ) from exc

    status_code = response.status_code
    if status_code in (404, 405) and _route_missing(response):
        raise PluginSpecError(
            UNSUPPORTED_MESSAGE, code="private_source_unsupported", status_code=422
        )
    if status_code in (408, 429) or status_code >= 500:
        raise PluginSpecError(
            f"The OpenHands API could not resolve secret(s) {_names(names)} for "
            f"the plugin source (HTTP {status_code})",
            code="secret_unavailable",
            status_code=status_code,
        )
    if status_code == 404:
        raise PluginSpecError(
            f"Could not resolve secret(s) {_names(names)} for the plugin source "
            "(HTTP 404): the user or service account the automation runs as is "
            "not an active member of the organization",
            code="secret_lookup_failed",
            status_code=404,
        )
    if status_code != 200:
        raise PluginSpecError(
            f"The OpenHands API refused to resolve secret(s) {_names(names)} for "
            f"the plugin source (HTTP {status_code})",
            code="secret_lookup_failed",
            status_code=status_code,
        )

    try:
        data = response.json()
        missing = list(data.get("missing") or [])
        lookup_url = str(data["lookup_url"])
        lookup_path = str(data["lookup_path"])
        references = data["secrets"]
        found = {
            name: _server_headers(references[name]["headers"])
            for name in names
            if name in references
        }
        # An app server that predates the binding ignores the request fields
        # and echoes no marker: then no reference gets proof.
        confirmed = consumer is not None and data.get("consumer_binding") == consumer
        bound = {
            name
            for name in found
            if confirmed and references[name].get("consumer") == consumer
        }
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PluginSpecError(
            "Unexpected response from the OpenHands API secret lookup",
            code="secret_unavailable",
            status_code=502,
        ) from exc
    if consumer == "service" and bound and lookup_path != SECRET_LOOKUP_PATH:
        raise PluginSpecError(
            "The OpenHands API returned an unexpected secret lookup path for a "
            "reference bound to this service",
            code="secret_lookup_failed",
            status_code=502,
        )
    missing += [name for name in names if name not in found and name not in missing]
    if missing:
        raise PluginSpecError(
            f"Missing secret: {_names(missing)}. Add it under Settings > Secrets "
            "for the user or service account the automation runs as, or connect "
            "the git provider it names.",
            code="missing_secret",
            status_code=422,
        )
    proof: dict[str, str] = {}
    if consumer == "service":
        proof = {SERVICE_KEY_HEADER: settings.service_key}
    elif consumer == "sandbox" and session_key:
        proof = {SESSION_KEY_HEADER: session_key}
    # Preflight references only for this service, fetch references only for
    # a sandbox: the service key never reaches an agent server.
    preflight = (
        {}
        if consumer == "sandbox"
        else {
            name: LookupSecret(
                url=base_url + lookup_path,
                headers=_with_proof(headers, proof) if name in bound else headers,
            )
            for name, headers in found.items()
        }
    )
    fetch = (
        {}
        if consumer == "service"
        else {
            name: LookupSecret(
                url=lookup_url,
                headers=_with_proof(headers, proof) if name in bound else headers,
            )
            for name, headers in found.items()
        }
    )
    return PluginSourceSecrets(preflight=preflight, fetch=fetch)


async def plugin_source_secrets(
    client: httpx.AsyncClient,
    names: Collection[str],
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    automation_id: uuid.UUID | None = None,
    consumer: Literal["service"] | None = None,
) -> PluginSourceSecrets:
    """References for ``names``, for the identity an automation runs as.

    ``consumer="service"`` asks cloud mode for references bound to this
    service's preflight; local mode ignores it.
    """
    if not names:
        return PluginSourceSecrets()
    settings = get_config().service
    if settings.is_local_mode:
        return local_plugin_source_secrets(
            names,
            agent_server_url=settings.agent_server_url,
            api_key=settings.agent_server_api_key,
            sandbox_agent_server_url=settings.sandbox_agent_server_url or None,
        )
    return await cloud_plugin_source_secrets(
        client,
        names,
        user_id=user_id,
        org_id=org_id,
        automation_id=automation_id,
        consumer=consumer,
    )


def preflight_secret_lookup(
    client: httpx.AsyncClient,
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    automation_id: uuid.UUID | None = None,
) -> PluginSecretLookup:
    """A lookup for this service's preflight, for one run-as identity."""

    async def lookup(names: Collection[str]) -> Mapping[str, SecretValue]:
        if not names:
            return {}
        secrets = await plugin_source_secrets(
            client,
            names,
            user_id=user_id,
            org_id=org_id,
            automation_id=automation_id,
            consumer="service",
        )
        return secrets.preflight

    return lookup
