"""Tests for custom webhook CRUD endpoints."""

import uuid

import pytest
from pydantic import ValidationError

from openhands.automation.models import CustomWebhook
from openhands.automation.schemas import (
    RESERVED_SOURCES,
    CustomWebhookCreate,
    CustomWebhookUpdate,
)


class TestCustomWebhookCreateSchema:
    """Tests for CustomWebhookCreate validation."""

    def test_valid_create(self):
        """Valid webhook creation data."""
        data = CustomWebhookCreate(
            name="Stripe Payments",
            source="stripe",
            event_key_expr="type",
        )
        assert data.name == "Stripe Payments"
        assert data.source == "stripe"
        assert data.event_key_expr == "type"
        assert data.signature_header == "X-Signature-256"  # default
        assert data.webhook_secret is None  # optional

    def test_source_normalized_to_lowercase(self):
        """Source should be normalized to lowercase."""
        data = CustomWebhookCreate(name="Test", source="MySource")
        assert data.source == "mysource"

    def test_source_with_hyphens(self):
        """Source can contain hyphens."""
        data = CustomWebhookCreate(name="Test", source="my-custom-source")
        assert data.source == "my-custom-source"

    def test_source_with_numbers(self):
        """Source can contain numbers."""
        data = CustomWebhookCreate(name="Test", source="service123")
        assert data.source == "service123"

    def test_single_char_source(self):
        """Single character source is valid."""
        data = CustomWebhookCreate(name="Test", source="s")
        assert data.source == "s"

    def test_reserved_source_github_rejected(self):
        """Reserved source 'github' should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="github")
        assert "reserved source name" in str(exc_info.value)

    def test_reserved_source_azure_devops_rejected(self):
        """Reserved source 'azure_devops' should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="azure_devops")
        assert "reserved source name" in str(exc_info.value)

    def test_reserved_source_jira_dc_rejected(self):
        """Reserved source 'jira_dc' should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="jira_dc")
        assert "reserved source name" in str(exc_info.value)

    def test_reserved_source_bitbucket_data_center_rejected(self):
        """Reserved source 'bitbucket_data_center' should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="bitbucket_data_center")
        assert "reserved source name" in str(exc_info.value)

    def test_reserved_source_case_insensitive(self):
        """Reserved source check is case-insensitive."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="GitHub")
        assert "reserved source name" in str(exc_info.value)

    def test_source_cannot_start_with_hyphen(self):
        """Source cannot start with hyphen."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="-invalid")
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_source_cannot_end_with_hyphen(self):
        """Source cannot end with hyphen."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="invalid-")
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_source_no_special_chars(self):
        """Source cannot contain special characters."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="my_source")
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_source_too_long(self):
        """Source longer than 50 chars is rejected."""
        with pytest.raises(ValidationError):
            CustomWebhookCreate(name="Test", source="a" * 51)

    def test_invalid_event_key_expr(self):
        """Invalid JMESPath expression is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(name="Test", source="test", event_key_expr="[invalid")
        assert "JMESPath" in str(exc_info.value)

    def test_valid_complex_event_key_expr(self):
        """Complex JMESPath expressions are valid."""
        data = CustomWebhookCreate(
            name="Test",
            source="test",
            event_key_expr="event.type || metadata.action",
        )
        assert data.event_key_expr == "event.type || metadata.action"

    def test_default_event_key_expr(self):
        """Default event_key_expr is 'type'."""
        data = CustomWebhookCreate(name="Test", source="test")
        assert data.event_key_expr == "type"

    def test_custom_signature_header(self):
        """Custom signature header can be specified."""
        data = CustomWebhookCreate(
            name="Stripe",
            source="stripe",
            signature_header="Stripe-Signature",
        )
        assert data.signature_header == "Stripe-Signature"

    def test_signature_header_validation(self):
        """Signature header must be valid HTTP header name."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(
                name="Test",
                source="test",
                signature_header="Invalid Header!",
            )
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_signature_header_cannot_start_with_number(self):
        """Signature header must start with a letter."""
        with pytest.raises(ValidationError):
            CustomWebhookCreate(
                name="Test",
                source="test",
                signature_header="123-Header",
            )

    def test_event_id_header_defaults_to_none(self):
        """A webhook that names no delivery header opts out of deduplication."""
        assert CustomWebhookCreate(name="Test", source="test").event_id_header is None

    def test_event_id_header_is_validated(self):
        """A configured delivery header can be named, but must be a valid one."""
        data = CustomWebhookCreate(
            name="Canvas",
            source="github-events",
            event_id_header="X-GitHub-Delivery",
        )
        assert data.event_id_header == "X-GitHub-Delivery"

        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(
                name="Test", source="test", event_id_header="Invalid Header!"
            )
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_event_key_header_is_validated(self):
        """event_key_header must be a valid HTTP header name."""
        data = CustomWebhookCreate(
            name="Test", source="test", event_key_header="X-Event-Key"
        )
        assert data.event_key_header == "X-Event-Key"

        with pytest.raises(ValidationError):
            CustomWebhookCreate(
                name="Test", source="test", event_key_header="Invalid Header!"
            )

    def test_user_provided_secret(self):
        """User can provide their own webhook secret."""
        data = CustomWebhookCreate(
            name="External Service",
            source="external",
            webhook_secret="my-external-service-secret-key",
        )
        assert data.webhook_secret == "my-external-service-secret-key"

    def test_user_provided_secret_min_length(self):
        """User-provided secret must be at least 8 characters."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookCreate(
                name="Test",
                source="test",
                webhook_secret="short",
            )
        assert "8" in str(exc_info.value)


class TestCustomWebhookUpdateSchema:
    """Tests for CustomWebhookUpdate validation."""

    def test_all_fields_optional(self):
        """All fields are optional for update."""
        data = CustomWebhookUpdate()
        assert data.name is None
        assert data.event_key_expr is None
        assert data.signature_header is None
        assert data.enabled is None

    def test_partial_update(self):
        """Partial updates work."""
        data = CustomWebhookUpdate(name="New Name")
        assert data.name == "New Name"
        assert data.event_key_expr is None

    def test_disable_webhook(self):
        """Can disable a webhook."""
        data = CustomWebhookUpdate(enabled=False)
        assert data.enabled is False

    def test_invalid_event_key_expr_update(self):
        """Invalid JMESPath in update is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookUpdate(event_key_expr="[invalid")
        assert "JMESPath" in str(exc_info.value)

    def test_update_signature_header(self):
        """Can update signature header."""
        data = CustomWebhookUpdate(signature_header="X-Custom-Sig")
        assert data.signature_header == "X-Custom-Sig"

    def test_invalid_signature_header_update(self):
        """Invalid signature header in update is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookUpdate(signature_header="Invalid Header!")
        assert "alphanumeric" in str(exc_info.value).lower()

    def test_event_id_header_set_clear_and_omit(self):
        """Omitted leaves it alone, a name sets it, null clears it."""
        assert "event_id_header" not in CustomWebhookUpdate(name="W").model_dump(
            exclude_unset=True
        )
        assert (
            CustomWebhookUpdate(event_id_header="X-GitHub-Delivery").event_id_header
            == "X-GitHub-Delivery"
        )
        assert CustomWebhookUpdate(event_id_header=None).model_dump(
            exclude_unset=True
        ) == {"event_id_header": None}

    def test_invalid_event_id_header_update(self):
        """An invalid delivery header in update is rejected."""
        with pytest.raises(ValidationError) as exc_info:
            CustomWebhookUpdate(event_id_header="Invalid Header!")
        assert "alphanumeric" in str(exc_info.value).lower()


class TestReservedSources:
    """Tests for reserved source names."""

    def test_github_is_reserved(self):
        """GitHub should be reserved."""
        assert "github" in RESERVED_SOURCES

    def test_builtin_sources_reserved(self):
        """Built-in sources should be reserved."""
        assert RESERVED_SOURCES == {
            "azure_devops",
            "bitbucket_data_center",
            "github",
            "jira_dc",
        }


class TestWebhookSecretGeneration:
    """Tests for webhook secret generation."""

    def test_secret_format(self):
        """Generated secrets should have correct format."""
        from openhands.automation.webhook_router import _generate_webhook_secret

        secret = _generate_webhook_secret()
        assert secret.startswith("whsec_")
        # Base64 URL-safe encoding of 32 bytes = ~43 chars
        assert len(secret) > 40

    def test_secrets_are_unique(self):
        """Each generated secret should be unique."""
        from openhands.automation.webhook_router import _generate_webhook_secret

        secrets = [_generate_webhook_secret() for _ in range(100)]
        assert len(set(secrets)) == 100


class TestWebhookUrlGeneration:
    """Tests for webhook URL generation."""

    def test_url_format_with_base_url(self, monkeypatch):
        """Generated URLs use base_url when set."""
        from openhands.automation.webhook_router import _build_webhook_url

        monkeypatch.setenv("AUTOMATION_BASE_URL", "https://automation.example.com")

        # Clear cached settings
        from openhands.automation.config import clear_config_cache

        clear_config_cache()

        org_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        url = _build_webhook_url(org_id, "stripe")

        assert url == (
            "https://automation.example.com/api/automation/v1/events/"
            "12345678-1234-5678-1234-567812345678/stripe"
        )

        # Restore cache
        clear_config_cache()

    def test_url_fallback_to_localhost(self, monkeypatch):
        """Falls back to localhost when base_url not set."""
        from openhands.automation.webhook_router import _build_webhook_url

        monkeypatch.setenv("AUTOMATION_BASE_URL", "")
        monkeypatch.setenv("AUTOMATION_SERVER_PORT", "8000")

        # Clear cached settings
        from openhands.automation.config import clear_config_cache

        clear_config_cache()

        org_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        url = _build_webhook_url(org_id, "stripe")

        assert url == (
            "http://localhost:8000/api/automation/v1/events/"
            "12345678-1234-5678-1234-567812345678/stripe"
        )

        # Restore cache
        clear_config_cache()

    def test_url_trailing_slash_removed(self, monkeypatch):
        """Trailing slash in base URL should be removed."""
        from openhands.automation.webhook_router import _build_webhook_url

        monkeypatch.setenv("AUTOMATION_BASE_URL", "https://automation.example.com/")

        # Clear cached settings
        from openhands.automation.config import clear_config_cache

        clear_config_cache()

        org_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
        url = _build_webhook_url(org_id, "stripe")

        # Should not have double slash
        assert "//" not in url.replace("https://", "")

        # Restore cache
        clear_config_cache()


@pytest.mark.asyncio
async def test_event_id_header_flows_through_the_api(async_client):
    """Create persists it, PATCH sets it, and explicit null clears it."""
    created = await async_client.post(
        "/api/automation/v1/webhooks",
        json={
            "name": "Canvas GitHub Events",
            "source": "github-events",
            "event_id_header": "X-GitHub-Delivery",
        },
    )
    assert created.status_code == 201
    assert created.json()["event_id_header"] == "X-GitHub-Delivery"
    webhook_id = created.json()["id"]

    cleared = await async_client.patch(
        f"/api/automation/v1/webhooks/{webhook_id}",
        json={"event_id_header": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["event_id_header"] is None

    invalid = await async_client.post(
        "/api/automation/v1/webhooks",
        json={"name": "Bad", "source": "bad", "event_id_header": "Invalid Header!"},
    )
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_event_key_header_flows_through_the_api(async_client):
    """Create persists it, omitting it keeps it, and explicit null clears it."""
    url = "/api/automation/v1/webhooks"
    created = await async_client.post(
        url,
        json={
            "name": "Bitbucket Cloud",
            "source": "bitbucket-cloud",
            "event_key_header": "X-Event-Key",
        },
    )
    assert created.status_code == 201
    assert created.json()["event_key_header"] == "X-Event-Key"
    webhook_url = f"{url}/{created.json()['id']}"

    kept = await async_client.patch(webhook_url, json={"name": "Renamed"})
    assert kept.json()["event_key_header"] == "X-Event-Key"

    invalid = await async_client.patch(
        webhook_url, json={"event_key_header": "Invalid Header!"}
    )
    assert invalid.status_code == 422

    # The default signature header, in another case: neither side may move onto
    # the other.
    collision = await async_client.patch(
        webhook_url, json={"event_key_header": "x-signature-256"}
    )
    assert collision.status_code == 422
    collision = await async_client.patch(
        webhook_url, json={"signature_header": "x-event-key"}
    )
    assert collision.status_code == 422
    collision = await async_client.post(
        url,
        json={
            "name": "Same header",
            "source": "same-header",
            "signature_header": "X-Hub-Signature",
            "event_key_header": "X-Hub-Signature",
        },
    )
    assert collision.status_code == 422

    cleared = await async_client.patch(webhook_url, json={"event_key_header": None})
    assert cleared.status_code == 200
    assert cleared.json()["event_key_header"] is None
    # The payload expression was kept and applies again.
    assert cleared.json()["event_key_expr"] == "type"

    default = await async_client.post(url, json={"name": "Plain", "source": "plain"})
    assert default.json()["event_key_header"] is None


async def _stored_webhook(session_factory, webhook_id: str) -> CustomWebhook:
    """Read the row back through a fresh session, not the request's."""
    async with session_factory() as session:
        webhook = await session.get(CustomWebhook, uuid.UUID(webhook_id))
        assert webhook is not None
        return webhook


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["name", "enabled", "event_key_expr", "signature_header"]
)
async def test_patch_null_on_required_field_is_422(
    async_client, async_session_factory, field
):
    """A NOT NULL field refuses explicit null with 422 and leaves the row alone."""
    created = await async_client.post(
        "/api/automation/v1/webhooks",
        json={"name": "Null Guard", "source": f"null-{field.replace('_', '-')}"},
    )
    assert created.status_code == 201
    before = created.json()
    url = f"/api/automation/v1/webhooks/{before['id']}"
    stored_before = getattr(
        await _stored_webhook(async_session_factory, before["id"]), field
    )

    response = await async_client.patch(url, json={field: None})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", field]
    stored = await _stored_webhook(async_session_factory, before["id"])
    assert getattr(stored, field) is not None
    assert getattr(stored, field) == stored_before
    after = await async_client.get(url)
    assert after.json()[field] == before[field]


@pytest.mark.asyncio
async def test_patch_omitted_fields_kept_and_nullable_fields_cleared(
    async_client, async_session_factory
):
    """Omitting a field keeps it; nullable fields store NULL when sent null."""
    created = await async_client.post(
        "/api/automation/v1/webhooks",
        json={
            "name": "Keep Me",
            "source": "null-nullable",
            "signature_scheme": "standard_webhooks",
            "event_id_header": "X-GitHub-Delivery",
        },
    )
    assert created.status_code == 201, created.text
    webhook_id = created.json()["id"]
    url = f"/api/automation/v1/webhooks/{webhook_id}"

    response = await async_client.patch(
        url, json={"signature_scheme": None, "event_id_header": None}
    )

    assert response.status_code == 200, response.text
    stored = await _stored_webhook(async_session_factory, webhook_id)
    assert stored.signature_scheme is None
    assert stored.event_id_header is None
    assert stored.name == "Keep Me"
    assert stored.enabled is True
    fetched = (await async_client.get(url)).json()
    # A NULL scheme is served as the default verifier.
    assert fetched["signature_scheme"] == "hmac_sha256_hex"
    assert fetched["event_id_header"] is None
    assert fetched["name"] == "Keep Me"
    assert fetched["enabled"] is True
