"""Tests for the lifecycle hook commands shared by the automation presets."""

import os
import shlex
import subprocess
import sys

import pytest

from openhands.automation.presets import finish_tool_hook


def _run(command: str) -> subprocess.CompletedProcess[str]:
    # Same call shape as the SDK hook executor: a string run by the platform shell.
    return subprocess.run(
        command, shell=True, capture_output=True, text=True, timeout=30
    )


def _commands(script_dir) -> dict[str, str]:
    config = finish_tool_hook.finish_tool_required_hook_config(str(script_dir))
    return {
        event: getattr(config, event)[0].hooks[0].command
        for event in ("session_start", "post_tool_use", "stop", "session_end")
    }


def test_hooks_run_in_the_platform_shell(tmp_path, monkeypatch):
    """Repeated runs, each in its own workspace, enforce the finish tool."""
    for run_id in ("run-1", "run-2"):
        monkeypatch.setenv("AUTOMATION_RUN_ID", run_id)
        script_dir = tmp_path / "First Last" / run_id
        script_dir.mkdir(parents=True)
        runtime_dir = script_dir / ".openhands_automation_runtime" / run_id
        commands = _commands(script_dir)

        started = _run(commands["session_start"])
        assert started.returncode == 0, started.stderr
        assert runtime_dir.is_dir()

        denied = _run(commands["stop"])
        assert denied.returncode == 2, denied.stderr
        assert '"decision": "deny"' in denied.stdout

        marked = _run(commands["post_tool_use"])
        assert marked.returncode == 0, marked.stderr
        allowed = _run(commands["stop"])
        assert allowed.returncode == 0, allowed.stderr

        ended = _run(commands["session_end"])
        assert ended.returncode == 0, ended.stderr
        assert not runtime_dir.exists()


@pytest.mark.skipif(os.name != "nt", reason="needs cmd.exe")
def test_posix_quoting_fails_in_cmd():
    """The failure this guards against: cmd.exe rejects a single-quoted path."""
    result = _run(f"'{sys.executable}' -c 'pass'")
    assert result.returncode != 0


def test_windows_command_is_one_line_and_double_quoted(monkeypatch):
    """cmd.exe has no single-quote quoting and stops at a newline."""
    python = r"C:\Users\First Last\python.exe"
    with monkeypatch.context() as patch:
        patch.setattr(finish_tool_hook.os, "name", "nt")
        patch.setattr(finish_tool_hook.sys, "executable", python)
        command = finish_tool_hook._python_hook_command("import sys\nsys.exit(0)\n")

    assert command.startswith(f'"{python}" -c "')
    assert command.endswith('"')
    assert "\n" not in command


@pytest.mark.skipif(os.name == "nt", reason="POSIX quoting")
def test_posix_command_is_unchanged():
    code = "import sys\nsys.exit(0)\n"
    assert finish_tool_hook._python_hook_command(code) == (
        f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    )
