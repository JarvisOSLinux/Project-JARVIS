"""#235 — the last resolved confirmations, for the TUI's confirmations panel.

Resolved entries used to vanish from ``_pending``, so "what did I approve
earlier?" had no answer. ``ConfirmationManager`` now keeps the last
``HISTORY_LIMIT`` with their outcome and time, mirrored to a file beside the
pending store, and tells a listener (``on_change``) about every change.
"""

import asyncio
import json
import logging
import os
import stat
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import jarvis.core.confirmation_manager as cm
from jarvis.core.confirmation_manager import (
    HISTORY_FILENAME,
    HISTORY_LIMIT,
    ConfirmationManager,
)
from jarvis.runtime import dispatch_flow


def _detail(command):
    task = {"server": "sys", "tool": "execute_command", "params": {"command": command}}
    return {"tool_name": "sys.execute_command", "task": task, "params": task["params"]}


async def _request(mgr, request_id, commands=("ls",), chat_session=None):
    details = [_detail(c) for c in commands]
    with (
        patch.object(ConfirmationManager, "_has_tty", return_value=False),
        patch.object(
            ConfirmationManager, "_has_desktop_notifications", return_value=False
        ),
    ):
        await mgr.request_confirmation(
            request_id=request_id,
            tasks=[d["task"] for d in details],
            tools_needing_confirmation=details,
            approved_tasks=[],
            denied_tools=[],
            timeout=0,
            session_id="goal-1",
            chat_session=chat_session,
        )


def _manager(tmp_path=None):
    store = str(tmp_path / "confirmations.json") if tmp_path else None
    mgr = ConfirmationManager(store_path=store)
    mgr.set_event_injector(Mock())
    return mgr


@pytest.mark.unit
class TestOutcome:
    @pytest.mark.parametrize(
        "response, outcome",
        [
            ({"approved": True}, "approved"),
            ({"approved": False}, "denied"),
            ({"approved_indices": [0, 2]}, "partial"),
            ({"approved_indices": [0, 1, 2]}, "approved"),
            ({"approved_indices": []}, "denied"),
            ({"approved": False, "unanswered_after": 30}, "unanswered"),
        ],
    )
    def test_each_resolution_is_recorded_with_its_outcome(self, response, outcome):
        mgr = _manager()
        asyncio.run(_request(mgr, "r1", ("ls", "rm x", "df")))

        mgr.resolve({"id": "r1", **response})

        [entry] = mgr.history()
        assert entry["id"] == "r1"
        assert entry["outcome"] == outcome
        assert entry["tool_lines"] == [
            "sys.execute_command: ls",
            "sys.execute_command: rm x",
            "sys.execute_command: df",
        ]
        assert isinstance(entry["resolved_at"], float)

    def test_unknown_id_records_nothing(self):
        mgr = _manager()
        mgr.resolve({"id": "nope", "approved": True})
        assert mgr.history() == []

    def test_history_holds_only_what_the_pending_list_shows(self):
        mgr = _manager()
        asyncio.run(_request(mgr, "r1", chat_session="chat-9"))
        [summary] = mgr.list_pending()

        mgr.resolve({"id": "r1", "approved": True})

        [entry] = mgr.history()
        assert set(entry) == set(summary) | {"outcome", "resolved_at"}
        assert entry["chat_session"] == "chat-9"


@pytest.mark.unit
class TestRing:
    def test_capped_at_the_limit_newest_first(self):
        mgr = _manager()
        for n in range(HISTORY_LIMIT + 5):
            asyncio.run(_request(mgr, f"r{n}"))
            mgr.resolve({"id": f"r{n}", "approved": n % 2 == 0})

        ids = [e["id"] for e in mgr.history()]
        assert len(ids) == HISTORY_LIMIT
        assert ids[0] == f"r{HISTORY_LIMIT + 4}"
        assert ids[-1] == "r5"


@pytest.mark.unit
class TestPersistence:
    def test_written_beside_the_store_and_reloaded(self, tmp_path):
        mgr = _manager(tmp_path)
        asyncio.run(_request(mgr, "a"))
        asyncio.run(_request(mgr, "b", ("ls", "df")))
        mgr.resolve({"id": "a", "approved": False})
        mgr.resolve({"id": "b", "approved_indices": [1]})

        path = tmp_path / HISTORY_FILENAME
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert [(e["id"], e["outcome"]) for e in on_disk] == [
            ("a", "denied"),
            ("b", "partial"),
        ]

        again = _manager(tmp_path)
        assert [(e["id"], e["outcome"]) for e in again.history()] == [
            ("b", "partial"),
            ("a", "denied"),
        ]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_owner_only_like_the_store(self, tmp_path):
        mgr = _manager(tmp_path)
        asyncio.run(_request(mgr, "a"))
        mgr.resolve({"id": "a", "approved": True})

        mode = stat.S_IMODE(os.stat(tmp_path / HISTORY_FILENAME).st_mode)
        assert mode == stat.S_IMODE(os.stat(tmp_path / "confirmations.json").st_mode)
        assert mode == 0o600

    def test_reload_keeps_the_cap(self, tmp_path):
        records = [{"id": f"r{n}", "outcome": "approved"} for n in range(80)]
        (tmp_path / HISTORY_FILENAME).write_text(json.dumps(records))

        history = _manager(tmp_path).history()
        assert len(history) == HISTORY_LIMIT
        assert history[0]["id"] == "r79"

    def test_corrupt_file_starts_empty(self, tmp_path, caplog):
        (tmp_path / HISTORY_FILENAME).write_text("{not json")
        assert _manager(tmp_path).history() == []
        assert "confirmation history" in caplog.text

    def test_memory_only_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        mgr = _manager()
        asyncio.run(_request(mgr, "a"))
        mgr.resolve({"id": "a", "approved": True})
        assert mgr.history()[0]["outcome"] == "approved"
        assert list(tmp_path.iterdir()) == []


@pytest.mark.unit
def test_listener_hears_every_change():
    mgr = _manager()
    heard = []
    mgr.on_change = lambda: heard.append(
        ([p["id"] for p in mgr.list_pending()], [h["id"] for h in mgr.history()])
    )

    asyncio.run(_request(mgr, "a"))
    mgr.resolve({"id": "a", "approved": True})

    assert heard == [(["a"], []), ([], ["a"])]


class _Adapter:
    is_connected = True

    async def list_server_tools(self, server_id):
        return {"server": server_id, "tools": [{"name": "t", "inputSchema": {}}]}

    async def get_server_manifest(self, server_id):
        return {"id": server_id, "tools": [{"name": "t"}]}


@pytest.mark.unit
def test_a_request_remembers_the_chat_its_goal_was_asked_in(monkeypatch):
    """Goals are dismissed once answered; the chat must outlive them."""
    monkeypatch.setattr(dispatch_flow, "_THREAT_DECL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "_STATEFUL_BY_SERVER", {})
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "ask_all")
    goal = SimpleNamespace(id="goal-1", chat_session="chat-7")
    app = SimpleNamespace(
        dispatch=_Adapter(),
        confirmation=_manager(),
        goals=SimpleNamespace(get_goal=lambda gid: goal if gid == "goal-1" else None),
    )

    with (
        patch.object(ConfirmationManager, "_has_tty", return_value=False),
        patch.object(
            ConfirmationManager, "_has_desktop_notifications", return_value=False
        ),
    ):
        asyncio.run(
            dispatch_flow.dispatch_send(
                app,
                logging.getLogger("test"),
                [{"server": "s", "tool": "t", "params": {}}],
                session_id="goal-1",
            )
        )

    [pending] = app.confirmation.list_pending()
    assert pending["chat_session"] == "chat-7"
