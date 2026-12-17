import pytest

from openhands.automation.config import GitSyncSettings, clear_config_cache
from openhands.automation.git_sync.secret_store import (
    decrypt_secret_fields,
    encrypt_secret_fields,
)


OLD = "old-git-sync-secret-for-tests"
NEW = "new-git-sync-secret-for-tests"
FIELD = "git_sync_token"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "AUTOMATION_GIT_SYNC_SECRET",
        "AUTOMATION_GIT_SYNC_SECRET_FALLBACKS",
        "AUTOMATION_KV_SECRET",
        "AUTOMATION_KV_SECRET_FALLBACKS",
    ):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _configure(monkeypatch, **env: str) -> None:
    for name, value in env.items():
        monkeypatch.setenv("AUTOMATION_" + name, value)
    clear_config_cache()


def _wrap_under(monkeypatch, **env: str) -> str:
    _configure(monkeypatch, **env)
    return encrypt_secret_fields({FIELD: "ghp_example"})[FIELD]


class TestGitSyncSecretFallbacks:
    def test_read_tries_the_current_key_then_each_fallback(self, monkeypatch):
        from unittest.mock import patch

        from openhands.automation.git_sync import secret_store

        token = _wrap_under(monkeypatch, GIT_SYNC_SECRET=OLD)
        _configure(
            monkeypatch, GIT_SYNC_SECRET=NEW, GIT_SYNC_SECRET_FALLBACKS=f"other,{OLD}"
        )
        with patch.object(secret_store, "Cipher", wraps=secret_store.Cipher) as cipher:
            assert FIELD in decrypt_secret_fields({FIELD: token})
        cipher.assert_called_once_with(NEW, previous_keys=("other", OLD))

    def test_dedicated_key_excludes_kv_fallbacks(self, monkeypatch):
        token = _wrap_under(monkeypatch, KV_SECRET=OLD)
        _configure(
            monkeypatch, GIT_SYNC_SECRET=NEW, KV_SECRET="other", KV_SECRET_FALLBACKS=OLD
        )
        assert FIELD not in decrypt_secret_fields({FIELD: token})

    def test_value_wrapped_under_old_secret_reads_with_fallback(self, monkeypatch):
        token = _wrap_under(monkeypatch, GIT_SYNC_SECRET=OLD)
        _configure(monkeypatch, GIT_SYNC_SECRET=NEW, GIT_SYNC_SECRET_FALLBACKS=OLD)

        assert decrypt_secret_fields({FIELD: token})[FIELD] == "ghp_example"

    def test_value_wrapped_under_old_secret_is_dropped_without_fallback(
        self, monkeypatch
    ):
        token = _wrap_under(monkeypatch, GIT_SYNC_SECRET=OLD)
        _configure(monkeypatch, GIT_SYNC_SECRET=NEW)

        assert FIELD not in decrypt_secret_fields({FIELD: token})

    def test_new_values_are_wrapped_under_the_primary_secret(self, monkeypatch):
        token = _wrap_under(
            monkeypatch, GIT_SYNC_SECRET=NEW, GIT_SYNC_SECRET_FALLBACKS=OLD
        )
        _configure(monkeypatch, GIT_SYNC_SECRET=NEW)
        assert decrypt_secret_fields({FIELD: token})[FIELD] == "ghp_example"

        _configure(monkeypatch, GIT_SYNC_SECRET=OLD)
        assert FIELD not in decrypt_secret_fields({FIELD: token})

    def test_plain_values_pass_through(self, monkeypatch):
        _configure(monkeypatch, GIT_SYNC_SECRET=NEW, GIT_SYNC_SECRET_FALLBACKS=OLD)

        assert decrypt_secret_fields({FIELD: "plain"})[FIELD] == "plain"


class TestKVSecretAsWrappingKey:
    def test_value_wrapped_under_old_kv_secret_reads_with_kv_fallback(
        self, monkeypatch
    ):
        token = _wrap_under(monkeypatch, KV_SECRET=OLD)
        _configure(monkeypatch, KV_SECRET=NEW, KV_SECRET_FALLBACKS=OLD)

        assert decrypt_secret_fields({FIELD: token})[FIELD] == "ghp_example"

    def test_git_sync_fallbacks_do_not_apply_to_the_kv_secret(self, monkeypatch):
        token = _wrap_under(monkeypatch, KV_SECRET=OLD)
        _configure(monkeypatch, KV_SECRET=NEW, GIT_SYNC_SECRET_FALLBACKS=OLD)

        assert FIELD not in decrypt_secret_fields({FIELD: token})


class TestFallbackSetting:
    def test_blanks_and_the_current_secret_are_dropped(self):
        settings = GitSyncSettings(
            git_sync_secret=NEW, git_sync_secret_fallbacks=f" {OLD} , ,{NEW},"
        )

        assert settings.git_sync_secret_fallback_keys == (OLD,)

    def test_empty_setting_has_no_fallbacks(self):
        assert GitSyncSettings(git_sync_secret=NEW).git_sync_secret_fallback_keys == ()
