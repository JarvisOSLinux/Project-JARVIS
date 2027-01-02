"""A call that cannot run holds back only itself (Test D, 2027-01-01).

Asked to add an umbrella reminder, the model sent the event's create with a
calendar read beside it; the read lacked a required parameter, so the whole
batch was refused, twice, and the create's card came 75 s late. The calls
that can run now go ahead, and the one held back is named on the request's
next turn.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

import jarvis.core.confirmation_manager as cm
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import action_events, dispatch_flow, root_handlers, turns

_LOG = logging.getLogger("test")

_M365 = "com.github.jarvisoslinux.mcp.microsoft-365"


def _tool(name, required=(), props=None):
    schema = {"type": "object", "properties": props or {}}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": name, "inputSchema": schema}


_LISTING = {
    "tools": [
        _tool(
            "create-specific-calendar-event",
            required=("calendarId",),
            props={"calendarId": {"type": "string"}},
        ),
        _tool(
            "list-calendar-event-instances",
            required=("calendarId", "eventId"),
            props={
                "calendarId": {"type": "string"},
                "eventId": {"type": "string", "description": "The event's id"},
            },
        ),
        _tool("list-supported-time-zones", props={"top": {"type": "integer"}}),
        _tool("list-calendars", props={"top": {"type": "integer"}}),
        _tool("delete-everything"),
    ]
}
_MANIFEST = {
    "id": _M365,
    "trustStatus": "community",
    "tools": [
        {"name": "create-specific-calendar-event", "threat_level": "elevated"},
        {"name": "list-calendar-event-instances", "threat_level": "safe"},
        {"name": "list-supported-time-zones", "threat_level": "safe"},
        {"name": "list-calendars", "threat_level": "safe"},
        {"name": "delete-everything", "threat_level": "forbidden"},
    ],
}


class _Adapter:
    is_connected = True

    def __init__(self):
        self.sent = None

    async def list_server_tools(self, server_id):
        return _LISTING

    async def get_server_manifest(self, server_id):
        return _MANIFEST

    async def send_tasks(self, tasks, session_id=None):
        self.sent = list(tasks)
        return {"pids": list(range(1, len(tasks) + 1))}


class _Confirmation(ConfirmationManager):
    def __init__(self):
        super().__init__()
        self.asked = None

    async def request_confirmation(self, *args, **kwargs):
        self.asked = kwargs


def _call(tool, **params):
    return {"server": _M365, "tool": tool, "params": params}


_CREATE = ("create-specific-calendar-event", {"calendarId": "cal"})
_INSTANCES = ("list-calendar-event-instances", {"calendarId": "cal"})
_ZONES = ("list-supported-time-zones", {"top": 50})
_CALENDARS_BAD = ("list-calendars", {"top": "ten"})


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "_STATEFUL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "_ROOT_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "smart")

    def run(*calls):
        app = SimpleNamespace(dispatch=_Adapter(), confirmation=_Confirmation())
        tasks = [_call(tool, **params) for tool, params in calls]
        result = asyncio.run(dispatch_flow.dispatch_send(app, _LOG, tasks))
        return app, tasks, result

    return run


class TestTheRestGoesAhead:
    def test_the_create_gets_its_card_without_the_broken_read(self, send):
        app, tasks, result = send(_CREATE, _INSTANCES)

        assert result["awaiting_confirmation"] is True
        assert [t["tool"] for t in app.confirmation.asked["tasks"]] == [
            "create-specific-calendar-event"
        ]
        note = result["not_sent"]
        assert note.startswith("NOT_SENT:")
        assert "list-calendar-event-instances" in note and "eventId" in note
        assert "do not send the rest again" in note
        assert "Nothing in this batch was sent" not in note

    def test_a_read_goes_out_without_the_broken_one(self, send):
        app, tasks, result = send(_ZONES, _CALENDARS_BAD)

        assert [t["tool"] for t in app.dispatch.sent] == ["list-supported-time-zones"]
        assert result["pids"] == [1]
        assert "list-calendars" in result["not_sent"]

    def test_the_callers_list_is_what_was_sent(self, send):
        # dispatch_execute_tasks pairs the pids dispatch returns with it.
        app, tasks, _ = send(_CALENDARS_BAD, _ZONES)

        assert tasks == app.dispatch.sent

    def test_every_call_broken_refuses_the_batch(self, send):
        app, _, result = send(_INSTANCES, _CALENDARS_BAD)

        assert "list-calendar-event-instances" in result["error"]
        assert "list-calendars" in result["error"]
        assert "Nothing in this batch was sent" in result["error"]
        assert app.dispatch.sent is None and app.confirmation.asked is None

    def test_a_forbidden_call_still_refuses_the_batch(self, send):
        app, _, result = send(_CALENDARS_BAD, ("delete-everything", {}), _ZONES)

        assert "FORBIDDEN" in result["error"]
        assert app.dispatch.sent is None and app.confirmation.asked is None

    def test_an_approved_card_is_still_refused_whole(self, monkeypatch):
        # The user approved the card's calls together.
        monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
        monkeypatch.setattr(dispatch_flow, "_ROOT_BY_SERVER", {})
        monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
        app = SimpleNamespace(dispatch=_Adapter(), confirmation=_Confirmation())
        tasks = [_call(t, **p) for t, p in (_CREATE, _INSTANCES)]

        refusal = asyncio.run(dispatch_flow.refuse_approved(app, _LOG, tasks))

        assert "list-calendar-event-instances" in refusal


class TestTheNoteReachesTheNextTurn:
    def test_it_is_kept_for_the_request_and_told_once(self):
        app = SimpleNamespace()
        dispatch_flow.keep_not_sent(app, "g1", "NOT_SENT: a")
        dispatch_flow.keep_not_sent(app, "g1", "NOT_SENT: b")

        assert dispatch_flow.not_sent_note(app, "g2") == ""
        assert dispatch_flow.not_sent_note(app, "g1") == "\nNOT_SENT: a\nNOT_SENT: b"
        assert dispatch_flow.not_sent_note(app, "g1") == ""

    def test_a_card_keeps_it_for_the_request(self, tmp_path, monkeypatch):
        goals = GoalManager(archive_dir=str(tmp_path))
        goal = goals.add_goal("umbrella", chat_session="s1")
        app = SimpleNamespace(
            goals=goals,
            confirmation=_Confirmation(),
            dispatch=SimpleNamespace(is_connected=True),
        )
        monkeypatch.setattr(turns, "working_for", lambda a: goal)
        monkeypatch.setattr(
            dispatch_flow,
            "dispatch_send",
            AsyncMock(
                return_value={
                    "awaiting_confirmation": True,
                    "confirmation_id": "c1",
                    "not_sent": "NOT_SENT: the read",
                }
            ),
        )

        asyncio.run(
            dispatch_flow.dispatch_execute_tasks(
                app, _LOG, [_call(*_CREATE[:1], **_CREATE[1])], depth=0
            )
        )

        assert dispatch_flow.not_sent_note(app, goal.id) == "\nNOT_SENT: the read"

    def test_a_turn_under_the_card_leaves_it_for_one_that_can_send(
        self, tmp_path, monkeypatch
    ):
        app, goal, contexts = self._signal_turn(tmp_path, monkeypatch, card=True)

        assert "NOT_SENT" not in contexts[0]
        assert dispatch_flow.not_sent_note(app, goal.id) != ""

    def test_the_results_turn_carries_it(self, tmp_path, monkeypatch):
        app, goal, contexts = self._signal_turn(tmp_path, monkeypatch, card=False)

        assert "NOT_SENT: list-calendars" in contexts[0]
        assert dispatch_flow.not_sent_note(app, goal.id) == ""

    def _signal_turn(self, tmp_path, monkeypatch, card):
        goals = GoalManager(archive_dir=str(tmp_path))
        goal = goals.add_goal("umbrella", chat_session="s1")
        goals.link_tasks(goal.id, [1])
        app = SimpleNamespace(
            goals=goals,
            sessions=SimpleNamespace(current_id="s1", load_summary=lambda: ""),
            confirmation=ConfirmationManager(),
            dispatch=SimpleNamespace(
                is_connected=True, get_task_status=AsyncMock(return_value=[])
            ),
            output_manager=Mock(),
            contextor=None,
            llm=object(),
            _gui_clients={},
            _event_tasks=set(),
            _act_on_root_response=AsyncMock(),
        )
        action_events.tools_started(app, [1], [_call(*_ZONES[:1], **_ZONES[1])])
        dispatch_flow.keep_not_sent(app, goal.id, "NOT_SENT: list-calendars")
        contexts = []

        async def ask(app_, logger, context, **kwargs):
            contexts.append(context)
            return {"action": "respond", "output": "ok"}

        if card:
            monkeypatch.setattr(
                turns,
                "card_lines",
                lambda a, gid: ["create-specific-calendar-event (microsoft-365)"],
            )
        signal = {"type": "EXIT", "pid": 1, "timestamp": "t", "data": "200 zones"}
        with (
            patch.object(root_handlers, "ask_llm", ask),
            patch.object(root_handlers, "emit_activity", lambda *a, **k: None),
        ):
            asyncio.run(root_handlers.on_dispatch_signal(app, _LOG, dict(signal)))
        return app, goal, contexts
