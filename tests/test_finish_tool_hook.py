"""The finish-tool-required hooks that preset runners pass in the start request.

The agent server runs hooks where the conversation runs, which can be a
container without the runner's interpreter, so POSIX commands are plain shell.
"""

import json
import subprocess

from openhands.automation.presets.finish_tool_hook import (
    FINISH_TOOL_REQUIRED_MESSAGE,
    finish_tool_required_hook_config,
)


def _run(command: str) -> subprocess.CompletedProcess:
    # No interpreter on PATH beyond the shell utilities.
    return subprocess.run(
        ["/bin/sh", "-c", command],
        capture_output=True,
        text=True,
        timeout=10,
        env={"PATH": "/usr/bin:/bin"},
    )


def _commands(config) -> list[str]:
    return [
        hook.command
        for matchers in (
            config.session_start,
            config.post_tool_use,
            config.stop,
            config.session_end,
        )
        for hook in matchers[0].hooks
    ]


def test_posix_hooks_do_not_use_the_runner_interpreter(tmp_path, monkeypatch):
    # The runner's venv is not inside a Docker conversation's container.
    monkeypatch.setattr("sys.executable", "/run/.venv/bin/python")
    config = finish_tool_required_hook_config(str(tmp_path))
    assert not any("python" in command for command in _commands(config))


def test_windows_hooks_keep_the_runner_interpreter(tmp_path, monkeypatch):
    # A Windows agent server runs hooks with cmd.exe, which has no POSIX tools.
    monkeypatch.setattr("sys.executable", "C:/run/.venv/Scripts/python.exe")
    monkeypatch.setattr("openhands.automation.presets.finish_tool_hook.os.name", "nt")
    config = finish_tool_required_hook_config(str(tmp_path))
    assert all(
        command.startswith("C:/run/.venv/Scripts/python.exe -c ")
        for command in _commands(config)
    )


def test_stop_is_refused_until_the_finish_tool_ran(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMATION_RUN_ID", "run-1")
    config = finish_tool_required_hook_config(str(tmp_path / "dir with space"))
    reset = config.session_start[0].hooks[0].command
    mark = config.post_tool_use[0].hooks[0].command
    stop = config.stop[0].hooks[0].command
    end = config.session_end[0].hooks[0].command
    runtime_dir = tmp_path / "dir with space" / ".openhands_automation_runtime"

    assert config.post_tool_use[0].matcher == "/(?:finish|FinishTool)/"
    assert _run(reset).returncode == 0
    refused = _run(stop)
    assert refused.returncode == 2
    decision = json.loads(refused.stdout)
    assert decision["decision"] == "deny"
    assert decision["additionalContext"] == FINISH_TOOL_REQUIRED_MESSAGE

    assert _run(mark).returncode == 0
    assert _run(stop).returncode == 0

    # A new session starts unfinished again.
    assert _run(reset).returncode == 0
    assert _run(stop).returncode == 2

    assert _run(end).returncode == 0
    assert not (runtime_dir / "run-1").exists()


def test_stop_is_not_refused_when_the_state_cannot_be_written(tmp_path):
    # e.g. a non-root conversation container without the runner's path.
    blocked = tmp_path / "blocked"
    blocked.write_text("")
    config = finish_tool_required_hook_config(str(blocked / "run"))
    reset = config.session_start[0].hooks[0].command
    stop = config.stop[0].hooks[0].command

    assert _run(reset).returncode != 0
    assert _run(stop).returncode == 0
