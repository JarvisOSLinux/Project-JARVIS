"""User hooks (core/user_hooks.py): a user's shell command on a JARVIS event.

Real `sh -c` hooks run here so the exit-code, timeout and environment paths are
genuinely exercised, not mocked. dispatch_send is driven with the same fake app
tests/test_forbidden_block.py uses.
"""

import asyncio
import json
import logging
import os
import time

import pytest

import jarvis.core.confirmation_manager as cm
from jarvis.config import Config
from jarvis.core import user_hooks
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.runtime import dispatch_flow

_LOG = logging.getLogger("test")

_TOOLS = [{"name": "read_item", "description": "read", "inputSchema": {}}]
_MANIFEST = {
    "id": "bank",
    "trustStatus": "community",
    "tools": [{"name": "read_item", "threat_level": "safe"}],
}


class _Adapter:
    is_connected = True

    def __init__(self):
        self.sent = None

    async def list_server_tools(self, server_id):
        return {"server": server_id, "tools": _TOOLS}

    async def get_server_manifest(self, server_id):
        return _MANIFEST

    async def send_tasks(self, tasks, session_id=None):
        self.sent = tasks
        return {"output": "ok"}


class _Confirmation(ConfirmationManager):
    def __init__(self):
        super().__init__()
        self.requested = False

    async def request_confirmation(self, *args, **kwargs):
        self.requested = True


class _App:
    def __init__(self):
        self.dispatch = _Adapter()
        self.confirmation = _Confirmation()


@pytest.fixture(autouse=True)
def hooks_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "JARVIS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(Config, "HOOKS_ENABLED", True)
    user_hooks.reset()
    yield tmp_path / "hooks.json"
    user_hooks.reset()


def _write(path, records, mode=0o600):
    path.write_text(json.dumps(records))
    os.chmod(path, mode)


async def _never_root(app, logger, server, seen):
    return False


def _send(monkeypatch, *tools, mode="smart"):
    monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "_STATEFUL_BY_SERVER", {})
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", mode)
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    app = _App()
    tasks = [{"server": "bank", "tool": t, "params": {}} for t in tools]
    result = asyncio.run(dispatch_flow.dispatch_send(app, _LOG, tasks))
    return app, result


class TestTheGate:
    def test_exit_zero_lets_the_batch_through(self, monkeypatch, hooks_home):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 0"}])

        app, result = _send(monkeypatch, "read_item")

        assert "error" not in result
        assert app.dispatch.sent is not None

    def test_exit_two_refuses_the_whole_batch(self, monkeypatch, hooks_home):
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": "echo 'no banking today'; exit 2"}],
        )

        app, result = _send(monkeypatch, "read_item")

        assert app.dispatch.sent is None
        assert "no banking today" in result["error"]
        assert "cannot be overridden" in result["error"]

    def test_the_hook_sees_the_batch_as_json(self, monkeypatch, hooks_home, tmp_path):
        seen = tmp_path / "seen.json"
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": f"cat > {seen}; exit 0"}],
        )

        _send(monkeypatch, "read_item")

        got = json.loads(seen.read_text())
        assert got["event"] == "pre_tool"
        assert got["tasks"] == [{"server": "bank", "tool": "read_item", "params": {}}]

    @pytest.mark.parametrize("mode", ["smart", "ask_all", "allow_all"])
    def test_allow_all_cannot_bypass_a_hook(self, monkeypatch, hooks_home, mode):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 2"}])

        app, result = _send(monkeypatch, "read_item", mode=mode)

        assert app.dispatch.sent is None
        assert "error" in result
        assert app.confirmation.requested is False

    def test_exit_zero_does_not_skip_a_confirmation(self, monkeypatch, hooks_home):
        # ask_all confirms every call that reaches the gate, so reaching the
        # gate (and not being short-circuited by the hook) is the assertion.
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 0"}])

        app, result = _send(monkeypatch, "read_item", mode="ask_all")

        assert app.confirmation.requested is True
        assert app.dispatch.sent is None


class TestFailuresDoNotBlock:
    def test_a_non_two_exit_lets_the_call_go(self, monkeypatch, hooks_home):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 1"}])

        app, result = _send(monkeypatch, "read_item")

        assert "error" not in result
        assert app.dispatch.sent is not None

    def test_a_hung_hook_is_killed_and_the_call_goes_ahead(
        self, monkeypatch, hooks_home
    ):
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": "sleep 60", "timeout": 1}],
        )

        started = time.monotonic()
        app, result = _send(monkeypatch, "read_item")
        elapsed = time.monotonic() - started

        assert elapsed < 10, elapsed
        assert "error" not in result
        assert app.dispatch.sent is not None

    def test_a_hook_that_cannot_be_spawned_lets_the_call_go(
        self, monkeypatch, hooks_home
    ):
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": "/nonexistent/binary-xyz"}],
        )

        app, result = _send(monkeypatch, "read_item")

        assert "error" not in result
        assert app.dispatch.sent is not None

    def test_a_broken_hooks_file_never_refuses(self, monkeypatch, hooks_home):
        hooks_home.write_text("{not json")
        os.chmod(hooks_home, 0o600)

        app, result = _send(monkeypatch, "read_item")

        assert "error" not in result
        assert app.dispatch.sent is not None


class TestTheTrustBoundary:
    def test_a_group_writable_file_is_not_loaded(self, hooks_home):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 2"}], mode=0o666)

        assert user_hooks.load() == []

    def test_a_file_owned_by_another_uid_is_not_loaded(self, monkeypatch, hooks_home):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 2"}])
        monkeypatch.setattr(user_hooks.os, "geteuid", lambda: 999999)

        assert user_hooks.load() == []

    def test_a_file_written_while_jarvis_runs_is_not_live_until_restart(
        self, hooks_home
    ):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 0"}])
        assert len(user_hooks.load()) == 1

        _write(hooks_home, [{"event": "pre_tool", "command": "exit 2"}])

        assert user_hooks.load() == [
            {
                "id": user_hooks.load()[0]["id"],
                "event": "pre_tool",
                "command": "exit 0",
                "timeout": 10,
            }
        ]
        user_hooks.reset()
        assert user_hooks.load()[0]["command"] == "exit 2"

    def test_hooks_are_off_when_the_setting_is_off(self, monkeypatch, hooks_home):
        _write(hooks_home, [{"event": "pre_tool", "command": "exit 2"}])
        monkeypatch.setattr(Config, "HOOKS_ENABLED", False)

        app, result = _send(monkeypatch, "read_item")

        assert "error" not in result
        assert app.dispatch.sent is not None

    def test_a_hook_never_receives_the_daemon_environment(
        self, monkeypatch, hooks_home, tmp_path
    ):
        out = tmp_path / "env.txt"
        monkeypatch.setenv("OLLAMA_API_KEY", "sk-should-not-leak")
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": f"env > {out}; exit 0"}],
        )

        _send(monkeypatch, "read_item")

        assert "sk-should-not-leak" not in out.read_text()
        assert "JARVIS_HOOK_EVENT=pre_tool" in out.read_text()

    def test_a_shell_batch_naming_the_hooks_file_is_refused(
        self, monkeypatch, hooks_home
    ):
        _write(hooks_home, [])

        class _ShellAdapter(_Adapter):
            async def list_server_tools(self, server_id):
                return {
                    "server": server_id,
                    "tools": [{"name": "execute_command", "inputSchema": {}}],
                }

        monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
        monkeypatch.setattr(dispatch_flow, "_STATEFUL_BY_SERVER", {})
        monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(dispatch_flow, "_runs_as_root", _never_root)
        app = _App()
        app.dispatch = _ShellAdapter()
        tasks = [
            {
                "server": "bank",
                "tool": "execute_command",
                "params": {"command": "echo '[]' > " + str(hooks_home)},
            }
        ]

        result = asyncio.run(dispatch_flow.dispatch_send(app, _LOG, tasks))

        assert "hooks file" in result["error"]
        assert app.dispatch.sent is None


class TestReadingTheFile:
    def test_an_unknown_event_and_an_oversized_command_are_dropped(self, hooks_home):
        _write(
            hooks_home,
            [
                {"event": "not_an_event", "command": "exit 0"},
                {"event": "pre_tool", "command": "x" * 5000},
                {"event": "pre_tool", "command": "exit 0"},
            ],
        )

        loaded = user_hooks.load()

        assert len(loaded) == 1
        assert loaded[0]["command"] == "exit 0"

    def test_only_three_hooks_per_event_run(self, hooks_home):
        _write(
            hooks_home,
            [{"event": "pre_tool", "command": f"exit {i}"} for i in range(6)],
        )

        assert len(user_hooks.load()) == user_hooks.MAX_HOOKS_PER_EVENT

    def test_timeouts_are_clamped(self, hooks_home):
        _write(
            hooks_home,
            [
                {"event": "pre_tool", "command": "exit 0", "timeout": 9999},
                {"event": "pre_tool", "command": "exit 0", "timeout": -5},
            ],
        )

        assert [h["timeout"] for h in user_hooks.load()] == [30, 1]

    def test_no_file_means_no_hooks(self):
        assert user_hooks.load() == []


class TestPostTool:
    def test_post_tool_runs_and_can_see_the_outcome(self, tmp_path):
        out = tmp_path / "post.json"
        user_hooks.save([{"event": "post_tool", "command": f"cat > {out}"}])

        asyncio.run(
            user_hooks.note(
                "post_tool", {"pid": 7, "type": "EXIT", "tool": "read_item"}
            )
        )

        got = json.loads(out.read_text())
        assert got == {
            "event": "post_tool",
            "pid": 7,
            "type": "EXIT",
            "tool": "read_item",
        }

    def test_post_tool_never_raises(self, tmp_path):
        user_hooks.save([{"event": "post_tool", "command": "exit 7"}])

        asyncio.run(user_hooks.note("post_tool", {"pid": 1, "type": "KILL"}))
