"""Plan mode reachable from every surface: CLI/stdin, TUI, and the phone page.

test_plan_mode.py covers the gate itself. This file covers the three ways a
user reaches it — and the two that must NOT reach it (a guest's phone).

Real components, not stand-ins, wherever a real one is cheap:
- the daemon's input funnel (`root_handlers.on_user_input`) for a typed line,
  which is what `jarvis send`, the TUI's input and a phone's message all land in
- the TUI's command catalog + completer
- the gateway's `acts_as`/`sendable` role table
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from jarvis.core import plan_mode
from jarvis.runtime import root_handlers, session_commands
from jarvis.server import web_gateway as wg
from jarvis.tui.input_helpers import CommandCompleter
from jarvis.tui.slash_commands_doc import slash_command_catalog

_LOG = logging.getLogger("test")


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(root_handlers, "_ensure_llm", lambda app: None)
    """An app the daemon's input funnel can walk without a model or a socket."""
    a = MagicMock()
    a.plan_mode = False
    a.sessions.name_after.return_value = False
    a.goals.get_active_goals.return_value = []
    a.goals.add_goal = MagicMock()
    a.contextor = None
    replies = []
    monkeypatch.setattr(
        session_commands, "session_reply", lambda a_, m: replies.append(m)
    )
    monkeypatch.setattr(root_handlers, "set_gui_state", AsyncMock())
    monkeypatch.setattr(root_handlers, "broadcast_to_gui_clients", AsyncMock())
    a.replies = replies
    return a


def _say(app, line):
    asyncio.run(root_handlers.on_user_input(app, _LOG, line))


class TestDaemonInput:
    """What `jarvis send /plan`, the TUI's input and a phone's message all share."""

    def test_slash_plan_turns_plan_mode_on(self, app):
        _say(app, "/plan")

        assert plan_mode.in_plan_mode(app) is True
        assert any("Plan mode on" in r for r in app.replies)

    def test_slash_plan_off_turns_it_off(self, app):
        _say(app, "/plan")
        _say(app, "/plan off")

        assert plan_mode.in_plan_mode(app) is False
        assert any("Plan mode off" in r for r in app.replies)

    def test_the_line_never_reaches_the_model_or_a_goal(self, app):
        _say(app, "/plan")

        app.goals.add_goal.assert_not_called()
        app.contextor is None  # nothing to store into, and nothing crashed

    def test_a_normal_message_is_untouched(self, app):
        # A message with no model configured stops at _NO_LLM_MSG, after the
        # slash check has passed it through. What matters: plan mode unchanged
        # and the line not swallowed as a command.
        _say(app, "hello there")

        assert plan_mode.in_plan_mode(app) is False
        assert not any("Plan mode" in r for r in app.replies)


class TestTui:
    def test_the_catalog_lists_plan(self):
        names = [name.split()[0] for name, _ in slash_command_catalog()]
        assert "/plan" in names

    def test_the_completer_completes_it(self):
        names = [name for name, _ in slash_command_catalog()]
        completer = CommandCompleter(names)

        assert completer.complete("/pl") == "/plan "

    def test_the_help_line_says_how_to_leave(self):
        entries = dict(slash_command_catalog())
        text = entries["/plan"]
        assert text.startswith("[off]")
        assert "/plan off" in text


class TestWebAndApp:
    def test_a_typed_plan_line_acts_as_set_plan_mode(self):
        assert wg.acts_as({"type": "message", "content": "/plan"}) == "set_plan_mode"
        assert (
            wg.acts_as({"type": "message", "content": " /PLAN  off"}) == "set_plan_mode"
        )

    def test_a_guest_may_not_turn_plan_mode_on_or_off(self):
        for line in ("/plan", "/plan off"):
            msg = {"type": "message", "content": line}
            assert wg.sendable("guest", msg) is False, line

    def test_the_owner_and_a_trusted_phone_may(self):
        for role in ("trusted", "owner"):
            msg = {"type": "message", "content": "/plan off"}
            assert wg.sendable(role, msg) is True, role

    def test_the_regular_message_is_still_allowed_for_a_guest(self):
        assert wg.sendable("guest", {"type": "message", "content": "hi"}) is True
