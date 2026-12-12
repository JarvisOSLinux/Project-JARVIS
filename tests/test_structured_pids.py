"""A task's pid, as dispatch sends it since dispatch#47.

dispatch put its `pids` (and a timer's `pid`) beside the tool result, where
the MCP SDK drops them, so JARVIS read the pids from the signal window's INIT
lines. dispatch#47 moved them into `structuredContent`; `_extract_content`
then hands on that dict without the window, and `_extract_pids_from_result`
found nothing in it: every task JARVIS sent was linked to no request, and the
sudo popup's check, which pairs each pid with the call it expects, matched
none. Found 2026-12-11, reading Toufic's #375 with dispatch built from its
main.
"""

import asyncio
import logging

import pytest
from mcp import types

from jarvis.dispatch.adapter import DispatchAdapter
from jarvis.runtime import askpass
from jarvis.runtime.dispatch_flow import _extract_pids_from_result

LOG = logging.getLogger("t")

_WINDOW = {
    "type": "text",
    "text": (
        "Signal window (last 2):\n"
        '[16:38:23] PID 7 INIT srv/run_job {"command":"pacman -Syu"}\n'
        '[16:38:23] PID 8 INIT srv/list-calendars {"top":10}\n'
    ),
}
_TASKS = [
    {"server": "srv", "tool": "run_job", "params": {"command": "pacman -Syu"}},
    {"server": "srv", "tool": "list-calendars", "params": {"top": 10}},
]


class _Session:
    def __init__(self, wire):
        self.result = types.CallToolResult.model_validate(wire)

    async def call_tool(self, name, params):
        assert name == "dispatch"
        return self.result


def _adapter(wire):
    adapter = DispatchAdapter()
    adapter._connected = True
    adapter.session = _Session(wire)
    return adapter


def _pids(wire):
    adapter = _adapter(wire)
    return _extract_pids_from_result(adapter._extract_content(adapter.session.result))


@pytest.mark.unit
class TestThePidsOfASend:
    def test_dispatch_47_sends_them_as_structured_content(self):
        wire = {"content": [_WINDOW], "structuredContent": {"pids": [7, 8]}}
        assert _pids(wire) == [7, 8]

    def test_an_older_dispatch_still_has_them_in_its_window(self):
        assert _pids({"content": [_WINDOW]}) == [7, 8]

    @pytest.mark.parametrize("pids", [["7"], [True], [7, None], []])
    def test_anything_but_whole_numbers_is_not_taken(self, pids):
        wire = {"content": [_WINDOW], "structuredContent": {"pids": pids}}
        assert _pids(wire) == []

    def test_the_send_pairs_each_pid_with_its_call(self, monkeypatch):
        """The sudo popup asks only for a call JARVIS sent, by its pid."""
        started = []
        monkeypatch.setattr(askpass, "expect_tasks", lambda tasks: ["e7", "e8"])
        monkeypatch.setattr(
            askpass, "tasks_started", lambda pids, expected: started.append(pids)
        )
        adapter = _adapter(
            {"content": [_WINDOW], "structuredContent": {"pids": [7, 8]}}
        )
        result = asyncio.run(adapter.send_tasks(_TASKS, session_id="g1"))
        assert started == [[7, 8]]
        assert _extract_pids_from_result(result) == [7, 8]


@pytest.mark.unit
def test_a_sent_task_belongs_to_its_request(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from jarvis.core.confirmation_manager import ConfirmationManager
    from jarvis.dispatch.goal_manager import GoalManager
    from jarvis.runtime import dispatch_flow

    goals = GoalManager(archive_dir=str(tmp_path))
    goal = goals.add_goal("run the system update", chat_session="s1")
    adapter = _adapter({"content": [_WINDOW], "structuredContent": {"pids": [7, 8]}})

    async def send(app, logger, tasks, session_id=None, fingerprint=None):
        return await adapter.send_tasks(tasks, session_id=session_id)

    monkeypatch.setattr(dispatch_flow, "dispatch_send", send)
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(askpass, "tasks_started", lambda pids, expected: None)
    app = SimpleNamespace(
        goals=goals,
        confirmation=ConfirmationManager(),
        dispatch=SimpleNamespace(is_connected=True),
    )
    asyncio.run(dispatch_flow.dispatch_execute_tasks(app, LOG, _TASKS, 0))
    assert goals.find_goal_by_task_pid(7) is goal
    assert goals.find_goal_by_task_pid(8) is goal
