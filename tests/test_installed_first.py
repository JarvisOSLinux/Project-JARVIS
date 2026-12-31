"""An install beside an installed server that fits is sent back once (#351).

On 2026-11-20 a calendar question installed CalDAV, which the user had removed
that morning, while Microsoft 365 was installed and signed in. Yakup's rule
(2026-12-28): prefer the installed servers, unless the user prefers another.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from jarvis.core.command_parser import TaskParser
from jarvis.core.output_manager import OutputManager
from jarvis.runtime import root_actions

_LOG = logging.getLogger("test-installed-first")

_M365 = "com.github.jarvisoslinux.mcp.microsoft-365"
_CALDAV = "com.github.example.mcp.caldav"
_GOOGLE = "com.github.example.mcp.google-calendar"


def _entry(sid, name, installed, about):
    return {
        "server_id": sid,
        "server_name": name,
        "installed": installed,
        "server_description": about,
        "score": 0.6,
    }


M365 = _entry(_M365, "Microsoft 365", True, "Outlook mail and calendar.\nMore.")
CALDAV = _entry(_CALDAV, "Calendar (CalDAV)", False, "Any CalDAV calendar.")
GOOGLE = _entry(_GOOGLE, "Google Calendar", False, "Google's calendar.")


def _goal(gid="g1", text="What is on my calendar today?", chat="s1"):
    return SimpleNamespace(id=gid, description=text, chat_session=chat)


def _app(*goals):
    goals = list(goals) or [_goal()]
    return SimpleNamespace(
        task_parser=TaskParser(),
        output_manager=Mock(spec=OutputManager),
        goals=SimpleNamespace(
            get_active_goals=lambda: goals,
            dismiss_completed=Mock(return_value=[]),
        ),
        llm=Mock(),
        mcp_dispatch_docs={},
        active=goals,
    )


def _search(app, *entries):
    app.dispatch = SimpleNamespace(
        search_by_capability=AsyncMock(
            return_value={"results": list(entries), "mode": "embedding"}
        )
    )
    app._act_on_root_response = AsyncMock()
    with (
        patch.object(root_actions, "build_root_context", return_value=""),
        patch.object(root_actions, "emit_activity"),
        patch.object(root_actions, "get_embeddings"),
        patch.object(root_actions, "ask_llm", AsyncMock(return_value={})),
    ):
        asyncio.run(
            root_actions._handle_search_tools(
                app, _LOG, {"capability": "calendar events"}, 0, 5
            )
        )


def _install(app, server_id, **extra):
    """Act on an install_server reply: what ran, what the model was told, what was said."""
    ran, told = [], []

    async def install(_app, _logger, parsed, *_a):
        ran.append(parsed["server_id"])

    async def ask(_app, _logger, context, **_kw):
        told.append(context)
        return {"action": "respond", "output": "ok"}

    app._act_on_root_response = AsyncMock()
    with (
        patch.object(root_actions, "_handle_install_server", install),
        patch.object(root_actions, "build_root_context", return_value="CONTEXT"),
        patch.object(root_actions, "ask_llm", ask),
        patch.object(root_actions, "emit_activity"),
        patch.object(root_actions, "persist_assistant_turn"),
        patch.object(root_actions, "apply_goal_updates"),
    ):
        asyncio.run(
            root_actions.act_on_root_response(
                app,
                Mock(),
                {"action": "install_server", "server_id": server_id, **extra},
                0,
                5,
            )
        )
    return ran, told


@pytest.mark.unit
class TestAnInstallBesideAnInstalledServer:
    def test_is_sent_back_naming_the_installed_one(self):
        app = _app()
        _search(app, M365, CALDAV)
        ran, told = _install(app, _CALDAV)
        assert ran == []
        assert len(told) == 1
        note = told[0]
        assert "INSTALL_HELD" in note
        assert _M365 in note and "Microsoft 365" in note
        assert "Outlook mail and calendar." in note and "More." not in note
        assert "send the same install_server again" in note
        app._act_on_root_response.assert_awaited_once()

    def test_says_nothing_to_the_user_first(self):
        app = _app()
        _search(app, M365, CALDAV)
        _install(app, _CALDAV, comment="Installing CalDAV for your calendar.")
        app.output_manager.handle_response.assert_not_called()

    def test_sent_again_it_goes_on(self):
        app = _app()
        _search(app, M365, CALDAV)
        _install(app, _CALDAV)
        ran, told = _install(app, _CALDAV)
        assert ran == [_CALDAV]
        assert told == []

    def test_each_server_is_sent_back_once(self):
        app = _app()
        _search(app, M365, CALDAV, GOOGLE)
        assert _install(app, _CALDAV)[0] == []
        assert _install(app, _GOOGLE)[0] == []
        assert _install(app, _GOOGLE)[0] == [_GOOGLE]


@pytest.mark.unit
class TestWhereTheInstallGoesOn:
    def test_the_user_named_it(self):
        app = _app(_goal(text="Add the dentist to my CalDAV calendar"))
        _search(app, M365, CALDAV)
        assert _install(app, _CALDAV)[0] == [_CALDAV]

    def test_the_user_named_it_by_its_full_name(self):
        app = _app(_goal(text="Check my Google Calendar for tomorrow"))
        _search(app, M365, GOOGLE)
        assert _install(app, _GOOGLE)[0] == [_GOOGLE]

    def test_a_word_of_the_name_is_not_the_name(self):
        app = _app(_goal(text="Is there anything on my Google account calendar?"))
        _search(app, M365, GOOGLE)
        assert _install(app, _GOOGLE)[0] == []

    def test_the_user_named_it_in_another_open_request_of_the_chat(self):
        first = _goal("g0", "I use caldav for my calendar, by the way")
        app = _app(first, _goal())
        _search(app, M365, CALDAV)
        assert _install(app, _CALDAV)[0] == [_CALDAV]

    def test_another_chats_request_does_not_count(self):
        other = _goal("g0", "I use caldav", chat="s2")
        app = _app(other, _goal())
        _search(app, M365, CALDAV)
        assert _install(app, _CALDAV)[0] == []

    def test_nothing_installed_came_up(self):
        app = _app()
        _search(app, CALDAV, GOOGLE)
        assert _install(app, _CALDAV)[0] == [_CALDAV]

    def test_no_search_found_the_server(self):
        app = _app()
        _search(app, M365, CALDAV)
        assert _install(app, "org.example.other")[0] == ["org.example.other"]

    def test_another_requests_search(self):
        app = _app(_goal("g0", "What is on my calendar?"))
        _search(app, M365, CALDAV)
        app.active[:] = [_goal("g2", "Show my calendar for next week")]
        assert _install(app, _CALDAV)[0] == [_CALDAV]

    def test_the_server_is_installed_itself(self):
        app = _app()
        _search(app, M365, CALDAV)
        assert _install(app, _M365)[0] == [_M365]
