"""ContextorAdapter recall/search/retrieve_context, and the ROOT memory actions.

The adapter was exercised only through a Mock in the rest of the suite, so the
RELEVANT MEMORIES formatting, the ``available: false`` contract and the
search_memory / list_memory / recall handlers had no direct test.

Nothing here spawns the Rust binary: ``_send`` and ``_embed`` are stubbed, which
is exactly the boundary the adapter owns (embedding + JSON-line protocol).
"""

import asyncio
import json
import logging
from unittest.mock import MagicMock

import pytest

from jarvis.contextor.adapter import ContextorAdapter
from jarvis.runtime import root_actions

_LOG = logging.getLogger("test")

VEC = [0.1, 0.2, 0.3]


def _connected(monkeypatch, replies=None, embed=VEC):
    """An adapter whose transport and embedding are stubbed."""
    adapter = ContextorAdapter(embeddings=MagicMock())
    adapter._connected = True
    adapter._sent = []

    def fake_send(cmd):
        adapter._sent.append(cmd)
        if replies is None:
            return {"ok": True}
        return replies(cmd)

    monkeypatch.setattr(adapter, "_send", fake_send)
    monkeypatch.setattr(adapter, "_embed", lambda text: embed)
    return adapter


class TestRecall:
    def test_returns_entries_and_found(self, monkeypatch):
        adapter = _connected(
            monkeypatch,
            replies=lambda cmd: {"ok": True, "entries": [{"content": "a"}]},
        )

        result = adapter.recall("prefs", session_id="s1")

        assert result["found"] is True
        assert result["entries"] == [{"content": "a"}]
        assert adapter._sent[0] == {
            "cmd": "recall",
            "theme": "prefs",
            "limit": 20,
            "session_id": "s1",
        }

    def test_empty_is_not_found(self, monkeypatch):
        adapter = _connected(
            monkeypatch, replies=lambda cmd: {"ok": True, "entries": []}
        )

        assert adapter.recall("prefs")["found"] is False

    def test_disconnected_returns_nothing_without_a_request(self, monkeypatch):
        adapter = ContextorAdapter()
        adapter._sent = []
        monkeypatch.setattr(
            adapter, "_send", lambda cmd: adapter._sent.append(cmd) or {}
        )

        result = adapter.recall("prefs")

        assert result == {"theme": "prefs", "entries": [], "found": False}
        assert adapter._sent == []


class TestSemanticSearch:
    def test_sends_vector_and_scope(self, monkeypatch):
        adapter = _connected(
            monkeypatch,
            replies=lambda cmd: {"ok": True, "results": [{"score": 0.9}]},
        )

        result = adapter.semantic_search("cats", top_k=3, session_id="s1")

        assert result == {"results": [{"score": 0.9}], "available": True}
        cmd = adapter._sent[0]
        assert cmd["cmd"] == "search"
        assert cmd["vector"] == VEC
        assert cmd["top_k"] == 3
        assert cmd["session_id"] == "s1"
        assert cmd["include_global"] is True

    def test_include_global_can_be_turned_off(self, monkeypatch):
        adapter = _connected(
            monkeypatch, replies=lambda cmd: {"ok": True, "results": []}
        )

        adapter.semantic_search("cats", session_id="s1", include_global=False)

        assert adapter._sent[0]["include_global"] is False

    def test_disconnected_is_unavailable_with_a_reason(self, monkeypatch):
        adapter = ContextorAdapter()

        result = adapter.semantic_search("cats")

        assert result["available"] is False
        assert "not running" in result["reason"]

    def test_no_embeddings_is_unavailable_with_a_reason(self, monkeypatch):
        adapter = ContextorAdapter(embeddings=None)
        adapter._connected = True

        result = adapter.semantic_search("cats")

        assert result["available"] is False
        assert "Embedding model" in result["reason"]

    def test_a_failed_embedding_sends_nothing(self, monkeypatch):
        adapter = _connected(monkeypatch, embed=None)

        result = adapter.semantic_search("cats")

        assert result["available"] is False
        assert "Embedding failed" in result["reason"]
        assert adapter._sent == []

    def test_binary_error_keeps_its_reason(self, monkeypatch):
        adapter = _connected(
            monkeypatch,
            replies=lambda cmd: {"ok": False, "error": "dimension mismatch"},
        )

        result = adapter.semantic_search("cats")

        assert result["available"] is False
        assert result["reason"] == "dimension mismatch"


class TestRetrieveContext:
    def test_formats_theme_relevance_and_content(self, monkeypatch):
        adapter = _connected(
            monkeypatch,
            replies=lambda cmd: {
                "ok": True,
                "results": [
                    {"theme": "prefs", "content": "likes tea", "score": 0.81},
                    {"theme": "work", "content": "at acme", "score": 0.52},
                ],
            },
        )

        text = adapter.retrieve_context("what do I like")

        lines = text.splitlines()
        assert lines[0] == "RELEVANT MEMORIES:"
        assert lines[1] == "  [prefs] (relevance: 81%) likes tea"
        assert lines[2] == "  [work] (relevance: 52%) at acme"

    def test_unknown_theme_and_zero_score_are_tolerated(self, monkeypatch):
        adapter = _connected(
            monkeypatch,
            replies=lambda cmd: {"ok": True, "results": [{"content": "x"}]},
        )

        assert "  [unknown] (relevance: 0%) x" in adapter.retrieve_context("q")

    def test_empty_string_when_unavailable(self, monkeypatch):
        adapter = ContextorAdapter()

        assert adapter.retrieve_context("q") == ""

    def test_empty_string_when_nothing_matched(self, monkeypatch):
        adapter = _connected(
            monkeypatch, replies=lambda cmd: {"ok": True, "results": []}
        )

        assert adapter.retrieve_context("q") == ""

    def test_scope_passes_through_to_the_search(self, monkeypatch):
        adapter = _connected(
            monkeypatch, replies=lambda cmd: {"ok": True, "results": []}
        )

        adapter.retrieve_context("q", top_k=2, offset=5, session_id="s1")

        cmd = adapter._sent[0]
        assert cmd["top_k"] == 2
        assert cmd["offset"] == 5
        assert cmd["session_id"] == "s1"


class TestListThemes:
    def test_returns_themes(self, monkeypatch):
        adapter = _connected(
            monkeypatch, replies=lambda cmd: {"ok": True, "themes": [{"theme": "a"}]}
        )

        assert adapter.list_themes(session_id="s1") == {"themes": [{"theme": "a"}]}
        assert adapter._sent[0] == {"cmd": "list", "session_id": "s1"}

    def test_disconnected_is_empty(self):
        assert ContextorAdapter().list_themes() == {"themes": []}


# ----------------------------------------------------------------------
# ROOT action handlers
# ----------------------------------------------------------------------


def _run_action(app, parsed):
    asyncio.run(
        root_actions.act_on_root_response(
            app, _LOG, parsed, depth=0, max_chain_depth=15
        )
    )


@pytest.fixture
def fed(monkeypatch):
    calls = []

    async def _capture(app, logger, label, summary, depth):
        calls.append((label, summary))

    monkeypatch.setattr(root_actions, "feed_root_summary", _capture)
    monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(root_actions, "apply_goal_updates", lambda app, upd: None)
    return calls


@pytest.fixture
def app():
    from jarvis.core.command_parser import TaskParser

    a = MagicMock()
    a.task_parser = TaskParser()
    a.contextor = MagicMock()
    a.sessions.current_id = "s1"
    return a


class TestMemoryActions:
    def test_recall_scopes_to_the_current_session(self, fed, app):
        app.contextor.recall.return_value = {
            "theme": "prefs",
            "entries": [{"content": "tea"}],
            "found": True,
        }

        _run_action(app, {"action": "recall", "theme": "prefs"})

        app.contextor.recall.assert_called_once_with("prefs", session_id="s1")
        label, summary = fed[0]
        assert label == "RECALL_RESULT"
        assert "tea" in summary

    def test_recall_without_memory_says_disabled(self, fed, app):
        app.contextor = None

        _run_action(app, {"action": "recall", "theme": "prefs"})

        label, summary = fed[0]
        assert label == "RECALL_RESULT"
        assert "disabled" in summary

    def test_search_memory_passes_the_query_and_defaults(self, fed, app):
        app.contextor.semantic_search.return_value = {
            "results": [{"content": "cats"}],
            "available": True,
        }

        _run_action(app, {"action": "search_memory", "query": "my cats"})

        app.contextor.semantic_search.assert_called_once_with(
            query="my cats",
            top_k=5,
            offset=0,
            min_score=0.3,
            session_id="s1",
            include_global=True,
        )
        label, summary = fed[0]
        assert label == "SEARCH_MEMORY_RESULT"
        assert "cats" in summary

    def test_search_memory_honours_explicit_arguments(self, fed, app):
        app.contextor.semantic_search.return_value = {"results": [], "available": True}

        _run_action(
            app,
            {
                "action": "search_memory",
                "query": "q",
                "top_k": 2,
                "offset": 4,
                "min_score": 0.9,
            },
        )

        kwargs = app.contextor.semantic_search.call_args.kwargs
        assert (kwargs["top_k"], kwargs["offset"], kwargs["min_score"]) == (2, 4, 0.9)

    def test_search_memory_without_memory_is_unavailable(self, fed, app):
        app.contextor = None

        _run_action(app, {"action": "search_memory", "query": "q"})

        label, summary = fed[0]
        assert label == "SEARCH_MEMORY_RESULT"
        assert json.loads(summary)["available"] is False

    def test_list_memory_lists_themes_for_the_session(self, fed, app):
        app.contextor.list_themes.return_value = {"themes": [{"theme": "prefs"}]}

        _run_action(app, {"action": "list_memory"})

        app.contextor.list_themes.assert_called_once_with(session_id="s1")
        label, summary = fed[0]
        assert label == "LIST_MEMORY_RESULT"
        assert "prefs" in summary

    def test_list_memory_without_memory_is_empty(self, fed, app):
        app.contextor = None

        _run_action(app, {"action": "list_memory"})

        label, summary = fed[0]
        assert label == "LIST_MEMORY_RESULT"
        assert json.loads(summary) == {"themes": []}
