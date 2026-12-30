"""Plan mode: read-only until the user says go ahead.

The gate lives in ``act_on_root_response`` — an action that changes the world is
refused there, the model is told why, and it gets the turn back to answer with
its plan. ``/plan`` is the switch; ``/plan off`` leaves.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from jarvis.core import plan_mode
from jarvis.core.command_parser import TaskParser
from jarvis.runtime import root_actions

_LOG = logging.getLogger("test")


class TestInPlanMode:
    def test_default_is_off(self):
        assert plan_mode.in_plan_mode(MagicMock()) is False

    def test_set_and_read(self):
        app = MagicMock()
        plan_mode.set_plan_mode(app, True)
        assert plan_mode.in_plan_mode(app) is True
        plan_mode.set_plan_mode(app, False)
        assert plan_mode.in_plan_mode(app) is False

    def test_a_mock_attribute_does_not_read_as_on(self):
        # An app built from MagicMock returns a mock for any attribute; that
        # must not pass for "plan mode is on" (it did, and broke a skill test).
        app = MagicMock()
        del app.plan_mode
        assert plan_mode.in_plan_mode(app) is False


class TestReadOnlySet:
    @pytest.mark.parametrize(
        "action",
        ["respond", "wait", "status", "search_tools", "get_server_docs", "plan"],
    )
    def test_looks_only(self, action):
        assert action in plan_mode.READ_ONLY_ACTIONS

    @pytest.mark.parametrize(
        "action",
        [
            "dispatch",
            "install_server",
            "uninstall_server",
            "update_server",
            "configure_server",
            "store",
            "skill_write",
        ],
    )
    def test_changes_things(self, action):
        assert action not in plan_mode.READ_ONLY_ACTIONS


def _run(app, parsed):
    asyncio.run(
        root_actions.act_on_root_response(
            app, _LOG, parsed, depth=0, max_chain_depth=15
        )
    )


@pytest.fixture
def app(monkeypatch):
    a = MagicMock()
    a.task_parser = TaskParser()
    a.plan_mode = True
    a._act_on_root_response = AsyncMock()
    a._dispatch_execute_tasks = AsyncMock()
    monkeypatch.setattr(
        root_actions,
        "ask_llm",
        AsyncMock(return_value={"action": "respond", "output": "plan"}),
    )
    monkeypatch.setattr(root_actions, "build_root_context", lambda app, log: "CTX")
    monkeypatch.setattr(root_actions, "apply_goal_updates", lambda app, upd, **kw: None)
    monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
    return a


class TestTheGate:
    def test_dispatch_is_refused_and_never_sent(self, app):
        _run(
            app,
            {
                "action": "dispatch",
                "tasks": [{"server": "s", "tool": "t", "params": {}}],
            },
        )

        app.dispatch.send_tasks.assert_not_called()
        # the model was handed a refusal and a fresh turn to answer with
        refusal = root_actions.ask_llm.await_args.args[2]
        assert "PLAN_MODE" in refusal
        assert "dispatch" in refusal
        app._act_on_root_response.assert_awaited_once()

    def test_install_is_refused(self, app):
        _run(app, {"action": "install_server", "server_id": "x"})

        assert "PLAN_MODE" in root_actions.ask_llm.await_args.args[2]

    def test_store_is_refused(self, app):
        _run(app, {"action": "store", "theme": "t", "content": "c"})

        assert "PLAN_MODE" in root_actions.ask_llm.await_args.args[2]

    def test_a_read_is_not_refused(self, app, monkeypatch):
        handled = AsyncMock()
        monkeypatch.setattr(root_actions, "_handle_status", handled)

        _run(app, {"action": "status"})

        root_actions.ask_llm.assert_not_awaited()
        handled.assert_awaited_once()

    def test_respond_passes_through(self, app):
        _run(app, {"action": "respond", "output": "here is the plan"})

        root_actions.ask_llm.assert_not_awaited()
        app._act_on_root_response.assert_not_awaited()

    def test_plan_mode_off_lets_a_dispatch_through(self, app):
        app.plan_mode = False

        _run(
            app,
            {
                "action": "dispatch",
                "tasks": [{"server": "s", "tool": "t", "params": {}}],
            },
        )

        assert not any(
            "PLAN_MODE" in str(c) for c in root_actions.ask_llm.await_args_list
        )


class TestTheNote:
    def test_context_carries_the_note_in_plan_mode(self, monkeypatch):
        from jarvis.runtime import root_context

        app = MagicMock()
        app.plan_mode = True
        app.goals.get_context.return_value = []
        monkeypatch.setattr(root_context, "installed_servers", lambda: "")
        monkeypatch.setattr(root_context, "now_line", lambda: "NOW: x")
        monkeypatch.setattr(
            root_context, "active_constraints", lambda: [], raising=False
        )

        text = root_context.build_root_context(app, _LOG)

        assert "PLAN MODE is on" in text


class TestSlashCommand:
    def test_plan_on_and_off(self, monkeypatch):
        from jarvis.runtime import session_commands

        app = MagicMock()
        app.plan_mode = False
        replies = []
        monkeypatch.setattr(
            session_commands, "session_reply", lambda a, msg: replies.append(msg)
        )

        assert session_commands.handle_slash_command(app, "/plan") is True
        assert plan_mode.in_plan_mode(app) is True
        assert "Plan mode on" in replies[-1]

        session_commands.handle_slash_command(app, "/plan off")
        assert plan_mode.in_plan_mode(app) is False
        assert "Plan mode off" in replies[-1]
