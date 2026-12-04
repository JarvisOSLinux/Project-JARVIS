"""What every ROOT turn is shown: the date, and a server's docs once.

The workflow test of 2026-12-01 (Claude in the model's seat, JARVIS's own
context builders) found three gaps, all independent of any one server:
"Now output a dispatch action using tools from <server>" stayed in
ACTIVE_SERVER_DOCS for every later turn, so a Steam question read an order to
use the root shell first; the turn that fetched a server's docs showed them
twice (Microsoft 365: 128 KB a copy); and no turn had today's date, so
"today and next week" could not become a calendar tool's ISO dates.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from jarvis.config import Config
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import root_actions, root_context, root_handlers, turns
from jarvis.runtime.root_context import build_root_context, now_line

_LOG = logging.getLogger("test")
_SERVER = "com.example.calendar"
_TOOLS = [{"name": "get-calendar-view", "description": "Events between two dates"}]
_ORDER = f"Now output a dispatch action using tools from {_SERVER}."


def _app():
    app = MagicMock()
    app.goals.get_context = MagicMock(return_value=[])
    app.sessions.load_summary = MagicMock(return_value=None)
    app.sessions.current = None
    app.sessions.current_id = None
    app.contextor = None
    app.mcp_dispatch_docs = {}
    app.confirmation = None
    app._act_on_root_response = AsyncMock()
    app.dispatch.list_server_tools = AsyncMock(
        return_value={"server": _SERVER, "tools": _TOOLS}
    )
    app.dispatch.check_updates = AsyncMock(return_value=[])
    return app


def _asked(monkeypatch, module):
    contexts = []

    async def ask(app, logger, context, **kwargs):
        contexts.append(context)
        return {"action": "respond", "output": "ok"}

    monkeypatch.setattr(module, "ask_llm", ask)
    return contexts


def _read_docs(app, monkeypatch):
    contexts = _asked(monkeypatch, root_actions)
    monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
    asyncio.run(
        root_actions._handle_get_server_docs(app, _LOG, {"server_id": _SERVER}, 0, 5)
    )
    return contexts


@pytest.mark.unit
class TestServerDocs:
    def test_the_turn_that_reads_them_shows_them_once(self, monkeypatch):
        (context,) = _read_docs(_app(), monkeypatch)
        assert context.count(f"SERVER_DOCS: {_SERVER}") == 1
        assert context.count("get-calendar-view") == 1

    def test_the_order_to_dispatch_is_for_that_turn_only(self, monkeypatch):
        app = _app()
        (context,) = _read_docs(app, monkeypatch)
        assert context.rstrip().endswith(_ORDER)
        assert _ORDER not in app.mcp_dispatch_docs[_SERVER]
        later = build_root_context(app, _LOG, new_input="anything on sale on Steam?")
        assert "get-calendar-view" in later, "the docs stay"
        assert "Now output a dispatch action" not in later

    def test_a_revoked_server_gets_no_order(self, monkeypatch):
        app = _app()
        app.dispatch.check_updates = AsyncMock(
            return_value=[{"id": _SERVER, "trust_status": "removed"}]
        )
        (context,) = _read_docs(app, monkeypatch)
        assert "REVOKED" in context
        assert "Now output a dispatch action" not in context

    def test_docs_not_kept_are_shown_in_the_turn(self, monkeypatch):
        app = _app()
        app.dispatch.list_server_tools = AsyncMock(
            return_value={"server": _SERVER, "tools": [], "error": "Server not found"}
        )
        app.dispatch.get_server_manifest = AsyncMock(return_value={})
        (context,) = _read_docs(app, monkeypatch)
        assert "not installed yet" in context
        assert app.mcp_dispatch_docs == {}
        assert "Now output a dispatch action" not in context

    def test_an_install_turn_orders_its_dispatch_once(self, monkeypatch):
        app = _app()
        app.dispatch.auto_index_server = AsyncMock()
        contexts = _asked(monkeypatch, root_actions)
        monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(root_actions, "get_embeddings", lambda app: None)
        asyncio.run(
            root_actions.finish_install(app, _LOG, _SERVER, {}, 0, run_setup=False)
        )
        (context,) = contexts
        assert context.count(_ORDER) == 1
        assert context.count("get-calendar-view") == 1


_PACIFIC = timezone(timedelta(hours=-8), "PST")


@pytest.mark.unit
class TestTheDate:
    def test_the_line_names_day_date_time_and_zone(self, monkeypatch):
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        line = now_line(datetime(2026, 12, 1, 6, 43, tzinfo=_PACIFIC))
        assert line == "NOW: Tuesday 2026-12-01 06:43 (America/Los_Angeles, UTC-08:00)"

    def test_the_zone_comes_from_localtime_without_tz(self, monkeypatch, tmp_path):
        zoneinfo = tmp_path / "zoneinfo" / "Europe"
        zoneinfo.mkdir(parents=True)
        (zoneinfo / "Istanbul").write_text("")
        localtime = tmp_path / "localtime"
        localtime.symlink_to(zoneinfo / "Istanbul")
        monkeypatch.setenv("TZ", str(localtime))
        assert root_context._zone_name() == "Europe/Istanbul"

    def test_an_unknown_zone_keeps_the_offset(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TZ", str(tmp_path / "nowhere"))
        line = now_line(datetime(2026, 12, 1, 6, 43, tzinfo=_PACIFIC))
        assert line == "NOW: Tuesday 2026-12-01 06:43 (PST, UTC-08:00)"

    def test_every_root_turn_starts_with_it(self):
        context = build_root_context(_app(), _LOG, new_input="what do I have today?")
        assert context.startswith("NOW: ")

    def test_a_requests_signal_turn_has_it_too(self, tmp_path, monkeypatch):
        goals = GoalManager(archive_dir=str(tmp_path))
        goal = goals.add_goal("what do I have next week?", chat_session="s1")
        goals.link_tasks(goal.id, [4])
        app = SimpleNamespace(
            goals=goals,
            llm=object(),
            sessions=SimpleNamespace(current_id="s1", load_summary=lambda: ""),
            output_manager=MagicMock(),
            confirmation=None,
            _act_on_root_response=AsyncMock(),
        )
        contexts = _asked(monkeypatch, root_handlers)
        monkeypatch.setattr(root_handlers, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(turns, "COALESCE_SECONDS", 0.01)
        signal = {"type": "EXIT", "pid": 4, "data": "200 []", "timestamp": "e4"}
        asyncio.run(root_handlers.on_dispatch_signal(app, _LOG, signal))
        (context,) = contexts
        assert context.startswith("NOW: ")
        assert f"INTENT: {goal.description}" in context


@pytest.mark.unit
@pytest.mark.parametrize("prompt", ["LLM_ROOT_PROMPT", "LLM_ROOT_PROMPT_NO_CONTEXTOR"])
def test_the_prompt_never_says_to_dispatch_again_to_check(prompt):
    text = getattr(Config, prompt)
    assert "dispatch again to re-check" not in text
    assert "Never dispatch a call again to check on it" in text
    assert "NOW (today's date, time and time zone)" in text
