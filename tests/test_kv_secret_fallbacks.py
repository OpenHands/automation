import uuid

import jwt
import pytest

from openhands.automation.config import KVSettings, split_secret_list
from openhands.automation.utils.kv import (
    KVEncryptionError,
    KVTokenError,
    create_kv_token,
    decrypt_value,
    encrypt_value,
    verify_kv_token,
)


OLD = "old-kv-secret-for-tests"
NEW = "new-kv-secret-for-tests"
AUTOMATION_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


class TestDecryptFallbacks:
    def test_value_reads_with_second_fallback(self):
        token = encrypt_value(OLD, {"a": 1})
        assert decrypt_value(NEW, token, fallbacks=("other", OLD)) == {"a": 1}

    def test_value_made_under_old_secret_reads_with_fallback(self):
        token = encrypt_value(OLD, {"a": 1})
        assert decrypt_value(NEW, token, fallbacks=(OLD,)) == {"a": 1}

    def test_value_made_under_old_secret_fails_without_fallback(self):
        token = encrypt_value(OLD, {"a": 1})
        with pytest.raises(KVEncryptionError):
            decrypt_value(NEW, token)

    def test_unrelated_fallback_does_not_decrypt(self):
        token = encrypt_value(OLD, {"a": 1})
        with pytest.raises(KVEncryptionError):
            decrypt_value(NEW, token, fallbacks=("some-other-secret",))

    def test_new_values_use_the_primary_secret(self):
        token = encrypt_value(NEW, {"a": 1})
        assert decrypt_value(NEW, token) == {"a": 1}
        with pytest.raises(KVEncryptionError):
            decrypt_value(OLD, token)


class TestTokenFallbacks:
    def test_signing_keys_follow_configured_order(self, monkeypatch):
        token = create_kv_token(OLD, AUTOMATION_ID)
        attempts = []
        decode = jwt.decode

        def record_attempt(token, key, **kwargs):
            attempts.append(key)
            return decode(token, key, **kwargs)

        monkeypatch.setattr(jwt, "decode", record_attempt)
        claims = verify_kv_token(NEW, token, fallbacks=("other", OLD))
        assert claims.automation_id == AUTOMATION_ID
        assert attempts == [NEW, "other", OLD]

    def test_token_signed_with_old_secret_verifies_with_fallback(self):
        token = create_kv_token(OLD, AUTOMATION_ID)
        assert verify_kv_token(NEW, token, fallbacks=(OLD,)).automation_id == (
            AUTOMATION_ID
        )

    def test_token_signed_with_old_secret_fails_without_fallback(self):
        token = create_kv_token(OLD, AUTOMATION_ID)
        with pytest.raises(KVTokenError):
            verify_kv_token(NEW, token)

    def test_token_signed_with_unknown_secret_fails(self):
        token = create_kv_token("unknown-secret", AUTOMATION_ID)
        with pytest.raises(KVTokenError):
            verify_kv_token(NEW, token, fallbacks=(OLD,))

    def test_token_signed_with_primary_verifies_without_fallbacks(self):
        token = create_kv_token(NEW, AUTOMATION_ID)
        assert verify_kv_token(NEW, token).automation_id == AUTOMATION_ID

    def test_expired_token_is_rejected_even_when_a_fallback_matches(self, monkeypatch):
        monkeypatch.setattr(
            "openhands.automation.utils.kv.KV_TOKEN_EXPIRATION_HOURS", -1
        )
        token = create_kv_token(OLD, AUTOMATION_ID)
        with pytest.raises(KVTokenError, match="expired"):
            verify_kv_token(NEW, token, fallbacks=(OLD,))


class TestFallbackSetting:
    def test_split_drops_blanks_and_whitespace(self):
        assert split_secret_list(" a , ,b,, c ") == ("a", "b", "c")

    def test_split_drops_the_excluded_secret(self):
        assert split_secret_list("a,b,a", exclude="a") == ("b",)

    def test_empty_setting_has_no_fallbacks(self):
        assert KVSettings(kv_secret=NEW).kv_secret_fallback_keys == ()

    def test_setting_reads_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("AUTOMATION_KV_SECRET", NEW)
        monkeypatch.setenv("AUTOMATION_KV_SECRET_FALLBACKS", f"{OLD},{NEW}")
        assert KVSettings().kv_secret_fallback_keys == (OLD,)
