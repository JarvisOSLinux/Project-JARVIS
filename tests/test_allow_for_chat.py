"""Allow for this chat (#353): an elevated card's third choice.

The calendar session of 2026-11-20 showed 31 cards in two hours. Yakup's
ruling (2026-12-28): a card whose calls are all ELEVATED may be approved for
the rest of the chat, so later calls of the same server and tool there run
without a card. DANGEROUS calls (shell commands, typing into a job, deletes)
ask every time, ask_all asks about every call, and nothing survives a restart.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from jarvis.core import confirmation_manager as cm
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.core.threat_level import ThreatLevel
from jarvis.runtime import dispatch_flow, io, stop
from jarvis.sessions.manager import SessionManager

LOG = logging.getLogger("test-allow-for-chat")

CAL = "com.github.example.mcp.microsoft-365"
SHELL = "com.github.example.jarvis-shell-mcp"


class _Adapter:
    """dmcp's view of two servers: calendar tools elevated, the shell dangerous."""

    is_connected = True

    def __init__(self):
        self.sent = []

    async def list_server_tools(self, server_id):
        names = ["get-calendar-view", "list-calendars"]
        if server_id == SHELL:
            names = ["run_job"]
        return {
            "server": server_id,
            "tools": [{"name": n, "inputSchema": {}} for n in names],
        }

    async def get_server_manifest(self, server_id):
        if server_id == SHELL:
            return {
                "id": server_id,
                "tools": [{"name": "run_job", "threat_level": "dangerous"}],
            }
        return {
            "id": server_id,
            "tools": [
                {"name": "get-calendar-view", "threat_level": "elevated"},
                {"name": "list-calendars", "threat_level": "elevated"},
            ],
        }

    async def send_tasks(self, tasks, session_id=None):
        self.sent.append([t["tool"] for t in tasks])
        return {"pids": list(range(1, len(tasks) + 1))}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "_STATEFUL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "smart")
    goals = {
        "g1": SimpleNamespace(id="g1", chat_session="chat-1"),
        "g2": SimpleNamespace(id="g2", chat_session="chat-2"),
    }
    manager = ConfirmationManager()
    sent_out = []
    manager.set_output_callback(sent_out.append, has_clients=lambda: True)
    app = SimpleNamespace(
        dispatch=_Adapter(),
        confirmation=manager,
        goals=SimpleNamespace(get_goal=goals.get),
        sent_out=sent_out,
    )
    with (
        patch.object(ConfirmationManager, "_has_tty", return_value=False),
        patch.object(
            ConfirmationManager, "_has_desktop_notifications", return_value=False
        ),
    ):
        yield app


def _send(app, server, tool, params=None, goal="g1"):
    return asyncio.run(
        dispatch_flow.dispatch_send(
            app,
            LOG,
            [{"server": server, "tool": tool, "params": params or {}}],
            session_id=goal,
        )
    )


def _card(app):
    [pending] = app.confirmation.list_pending()
    return pending


def _allow(app, card_id):
    return app.confirmation.resolve({"id": card_id, "approved": True, "for_chat": True})


@pytest.mark.unit
class TestAnElevatedCard:
    def test_offers_it(self, app):
        _send(app, CAL, "get-calendar-view")
        assert _card(app)["allow_for_chat"] is True
        [request] = [m for m in app.sent_out if m["type"] == "confirmation_request"]
        assert request["allow_for_chat"] is True

    def test_allowed_the_same_tool_runs_in_that_chat_without_a_card(self, app):
        _send(app, CAL, "get-calendar-view")
        pending = _allow(app, _card(app)["id"])
        assert pending.approved_tasks and not pending.denied_tools
        assert pending.allowed_for_chat == ["get-calendar-view (microsoft-365)"]

        _send(app, CAL, "get-calendar-view", {"start": "2026-12-30"})
        assert app.confirmation.list_pending() == []
        assert app.dispatch.sent == [["get-calendar-view"]]

    def test_another_tool_server_or_chat_still_asks(self, app):
        _send(app, CAL, "get-calendar-view")
        _allow(app, _card(app)["id"])

        _send(app, CAL, "list-calendars")
        assert len(app.confirmation.list_pending()) == 1
        _send(app, CAL, "get-calendar-view", goal="g2")
        assert len(app.confirmation.list_pending()) == 2
        assert app.dispatch.sent == []

    def test_a_plain_approval_allows_nothing_later(self, app):
        _send(app, CAL, "get-calendar-view")
        app.confirmation.resolve({"id": _card(app)["id"], "approved": True})
        _send(app, CAL, "get-calendar-view")
        assert len(app.confirmation.list_pending()) == 1

    def test_a_destructive_argument_still_asks(self, app):
        _send(app, CAL, "get-calendar-view")
        _allow(app, _card(app)["id"])
        _send(app, CAL, "get-calendar-view", {"query": "x; rm -rf /"})
        assert len(app.confirmation.list_pending()) == 1
        assert app.dispatch.sent == []


@pytest.mark.unit
class TestWhereItIsNotOffered:
    def test_a_dangerous_card(self, app):
        _send(app, SHELL, "run_job", {"command": "pacman -Syu", "job": "u"})
        card = _card(app)
        assert card["allow_for_chat"] is False

    def test_for_chat_on_a_dangerous_card_approves_that_call_alone(self, app):
        _send(app, SHELL, "run_job", {"command": "pacman -Syu", "job": "u"})
        pending = _allow(app, _card(app)["id"])
        assert pending.approved_tasks
        assert pending.allowed_for_chat == []
        _send(app, SHELL, "run_job", {"command": "pacman -Syu", "job": "v"})
        assert len(app.confirmation.list_pending()) == 1

    def test_ask_all_neither_offers_it_nor_skips_the_card(self, app, monkeypatch):
        _send(app, CAL, "get-calendar-view")
        _allow(app, _card(app)["id"])
        monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "ask_all")
        _send(app, CAL, "get-calendar-view")
        card = _card(app)
        assert card["allow_for_chat"] is False
        assert app.dispatch.sent == []

    def test_a_request_with_no_chat(self, app):
        asyncio.run(
            dispatch_flow.dispatch_send(
                app,
                LOG,
                [{"server": CAL, "tool": "get-calendar-view", "params": {}}],
                session_id=None,
            )
        )
        assert _card(app)["allow_for_chat"] is False


@pytest.mark.unit
class TestHowLongItLasts:
    def test_a_restart_forgets_it(self, tmp_path):
        store = tmp_path / "confirmations.json"
        first = ConfirmationManager(store_path=store)
        first._chat_allowed["chat-1"] = {(CAL, "get-calendar-view")}
        again = ConfirmationManager(store_path=store)
        assert not again.allowed_for_chat(
            "chat-1", CAL, "get-calendar-view", ThreatLevel.ELEVATED
        )

    def test_leaving_the_chat_ends_it(self):
        manager = ConfirmationManager()
        manager._chat_allowed = {"chat-1": {(CAL, "a")}, "chat-2": {(CAL, "b")}}
        manager.keep_only_chat("chat-2")
        assert manager.chat_allowances("chat-1") == []
        assert manager.chat_allowances("chat-2") == [(CAL, "b")]

    def test_sessions_tell_of_a_switch_and_a_delete(self):
        contextor = Mock()
        contextor.delete_session.return_value = {}
        sessions = SessionManager(contextor)
        sessions._current = SimpleNamespace(id="chat-1")
        switched, deleted = [], []
        sessions.switch_listeners.append(switched.append)
        sessions.delete_listeners.append(deleted.append)
        with patch("jarvis.sessions.manager.attachments.delete_session"):
            sessions.delete("chat-2")
            sessions.delete("chat-1")
        assert deleted == ["chat-2", "chat-1"]
        assert switched == [None]

    def test_a_stop_takes_it_back(self, tmp_path):
        from jarvis.dispatch.goal_manager import GoalManager

        manager = ConfirmationManager()
        manager._chat_allowed = {"s1": {(CAL, "get-calendar-view")}}
        app = SimpleNamespace(
            goals=GoalManager(archive_dir=str(tmp_path)),
            sessions=SimpleNamespace(current_id="s1", load_summary=lambda: ""),
            confirmation=manager,
            dispatch=SimpleNamespace(
                is_connected=True,
                get_task_status=AsyncMock(return_value=[]),
                kill_tasks=AsyncMock(return_value={}),
            ),
            output_manager=Mock(),
            contextor=None,
            llm=object(),
            _gui_clients={},
            _event_tasks=set(),
        )
        asyncio.run(stop.stop_session(app, LOG))
        assert manager.chat_allowances("s1") == []


@pytest.mark.unit
class TestTheWaysToChooseIt:
    def test_the_socket_message(self):
        injected = []
        app = SimpleNamespace(
            events=SimpleNamespace(inject_confirmation_response=injected.append)
        )
        ack = io.apply_confirmation_decision(
            app, {"type": "approve_confirmation", "id": "c1", "for_chat": True}
        )
        assert injected == [
            {
                "type": "confirmation_response",
                "id": "c1",
                "approved": True,
                "for_chat": True,
            }
        ]
        assert "allowed it for this chat" in ack

    def test_only_a_true_for_chat_counts(self):
        injected = []
        app = SimpleNamespace(
            events=SimpleNamespace(inject_confirmation_response=injected.append)
        )
        io.apply_confirmation_decision(
            app, {"type": "approve_confirmation", "id": "c1", "for_chat": "yes"}
        )
        assert "for_chat" not in injected[0]

    def test_the_tui_modal(self):
        manager = ConfirmationManager()
        injected = []
        manager.set_event_injector(injected.append)

        async def chose(_request_id, _details):
            return "chat"

        manager.set_tui_callback(chose)
        asyncio.run(manager._notify_tui("c1", [{"tool_name": "x"}]))
        assert injected == [
            {
                "type": "confirmation_response",
                "id": "c1",
                "approved": True,
                "for_chat": True,
            }
        ]

    def test_the_modal_offers_the_key_only_when_the_card_does(self):
        pytest.importorskip("textual")
        from jarvis.tui.confirm_modal import ConfirmModal

        offered = ConfirmModal("c1", [{"tool_name": "x", "allow_for_chat": True}])
        plain = ConfirmModal("c2", [{"tool_name": "x", "allow_for_chat": False}])
        assert offered.check_action("allow_chat", ()) is True
        assert plain.check_action("allow_chat", ()) is None

    def test_a_trusted_phone_may_send_it_and_a_guest_may_not(self):
        from jarvis.server import web_gateway

        msg = {"type": "approve_confirmation", "id": "c1", "for_chat": True}
        assert web_gateway.sendable("trusted", msg)
        assert not web_gateway.sendable("guest", msg)
