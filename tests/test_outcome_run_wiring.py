import importlib
import io
import json
import tarfile
import uuid
from pathlib import Path

from openhands.automation.dispatcher import outcome_run_env
from openhands.automation.plugin_specs import _load_plugin_spec_preset_files
from openhands.automation.preset_router import (
    _generate_plugin_tarball,
    _generate_tarball,
)
from openhands.automation.presets.outcome_prompt import (
    outcome_context_section,
    outcome_secret_env,
    worklog_context_section,
    worklog_secret_env,
)


def test_outcome_env_is_factory_gated_and_uses_scoped_outcome_token():
    factory_id = uuid.uuid4()
    parser = {"key": "score", "expression": "result.score", "value_type": "number"}
    assert outcome_run_env(None, [parser], "https://api.example", "run-token") == {}
    assert outcome_run_env(factory_id, [parser], "https://api.example", None) == {}
    assert outcome_run_env(factory_id, None, "https://api.example", "run-token") == {
        "AUTOMATION_OUTCOME_TOKEN": "run-token",
        "AUTOMATION_OUTCOME_URL": "https://api.example/v1/outcomes",
    }
    env = outcome_run_env(factory_id, [parser], "https://api.example/", "run-token")
    schema = json.loads(env["AUTOMATION_OUTCOME_SCHEMA"])
    assert schema["properties"]["payload"]["x-openhands-outcome-values"][
        "required"
    ] == ["score"]


def test_prompt_guidance_is_credential_safe_and_describes_both_workflows(monkeypatch):
    preset_dir = Path(__file__).resolve().parents[1] / "openhands/automation/presets"
    monkeypatch.syspath_prepend(str(preset_dir))
    build_user_prompt = importlib.import_module(
        "openhands.automation.presets.plugin_spec.prompt_builder"
    ).build_user_prompt
    env = {
        "AUTOMATION_OUTCOME_URL": "https://api.example/v1/outcomes",
        "AUTOMATION_OUTCOME_TOKEN": "very-secret",
        "AUTOMATION_ID": "automation-1",
    }
    assert outcome_context_section({}) is None
    assert (
        outcome_context_section(
            {"AUTOMATION_OUTCOME_URL": env["AUTOMATION_OUTCOME_URL"]}
        )
        is None
    )
    assert outcome_secret_env({}) == {}
    assert outcome_secret_env(env) == {
        "AUTOMATION_OUTCOME_URL": env["AUTOMATION_OUTCOME_URL"],
        "AUTOMATION_OUTCOME_TOKEN": env["AUTOMATION_OUTCOME_TOKEN"],
    }
    section = outcome_context_section(env)
    assert section is not None
    assert "very-secret" not in section
    assert '"values"' in section
    assert '"payload"' in section
    assert "flat JSON object" in section
    assert "$AUTOMATION_OUTCOME_TOKEN" in section
    env["AUTOMATION_OUTCOME_SCHEMA"] = '{"required":["payload"]}'
    section = outcome_context_section(env)
    assert section is not None
    assert '"payload"' in section
    assert '"required"' in section
    assert (
        outcome_secret_env(env)["AUTOMATION_OUTCOME_SCHEMA"]
        == env["AUTOMATION_OUTCOME_SCHEMA"]
    )
    assert "## Outcome Reporting API" in build_user_prompt("Do the work", None, env)
    assert "very-secret" not in build_user_prompt("Do the work", None, env)
    assert build_user_prompt("Do the work", None, {}) == "Do the work"


WORKLOG_ENV = {
    "AUTOMATION_FACTORY_TOKEN": "factory-run-token",
    "OPENHANDS_CLOUD_API_URL": "https://app.example/",
}


def test_worklog_env_needs_a_factory_token_and_a_server_url():
    assert worklog_secret_env({}) == {}
    assert worklog_secret_env({"AUTOMATION_FACTORY_TOKEN": "t"}) == {}
    assert worklog_secret_env({"OPENHANDS_CLOUD_API_URL": "https://app.example"}) == {}
    assert worklog_secret_env(WORKLOG_ENV) == {
        "AUTOMATION_FACTORY_TOKEN": "factory-run-token",
        "AUTOMATION_WORKLOG_URL": "https://app.example/api/service/worklog",
    }


def test_worklog_guidance_names_the_factory_token_and_hides_its_value(monkeypatch):
    preset_dir = Path(__file__).resolve().parents[1] / "openhands/automation/presets"
    monkeypatch.syspath_prepend(str(preset_dir))
    build_user_prompt = importlib.import_module(
        "openhands.automation.presets.plugin_spec.prompt_builder"
    ).build_user_prompt
    assert worklog_context_section({}) is None
    section = worklog_context_section(WORKLOG_ENV)
    assert section is not None
    assert "factory-run-token" not in section
    assert "$AUTOMATION_FACTORY_TOKEN" in section
    assert "$AUTOMATION_WORKLOG_URL/entries" in section
    assert "$AUTOMATION_OUTCOME_TOKEN" not in section
    prompt = build_user_prompt("Do the work", None, WORKLOG_ENV)
    assert "## Worklog API" in prompt
    assert "factory-run-token" not in prompt
    assert "## Outcome Reporting API" not in prompt
    assert build_user_prompt("Do the work", None, {}) == "Do the work"


def test_each_conversation_preset_wires_the_worklog_helpers():
    presets = Path(__file__).resolve().parents[1] / "openhands/automation/presets"
    for name in ("prompt", "plugin", "plugin_spec"):
        source = (presets / name / "sdk_main.py").read_text()
        assert "worklog_secret_env(os.environ)" in source, name
    for name in ("prompt", "plugin"):
        source = (presets / name / "sdk_main.py").read_text()
        assert "worklog_context_section(os.environ)" in source, name


def test_each_conversation_preset_bundles_shared_prompt_helper():
    for tarball in (
        _generate_tarball("Do it"),
        _generate_plugin_tarball([], "Do it"),
    ):
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            assert "outcome_prompt.py" in tar.getnames()
    assert "outcome_prompt.py" in _load_plugin_spec_preset_files()
