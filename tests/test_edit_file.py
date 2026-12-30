"""Diff-preview editing: a change is shown on the card and written on approval."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from jarvis.core import edit_proposal, plan_mode
from jarvis.core.command_parser import TaskParser
from jarvis.core.confirmation_manager import ConfirmationManager, confirmation_line
from jarvis.runtime import root_actions

_LOG = logging.getLogger("test")


class TestProposal:
    def test_a_diff_is_rendered(self, tmp_path):
        diff = edit_proposal.preview(str(tmp_path / "a.txt"), "one\ntwo\n", "one\n2\n")
        assert "--- a/a.txt" in diff
        assert "+2" in diff
        assert "-two" in diff

    def test_the_preview_is_capped(self, tmp_path):
        big = "x\n" * 5000
        out = edit_proposal.preview(str(tmp_path / "a"), "", big)
        assert len(out) < edit_proposal.MAX_PREVIEW_CHARS + 200
        assert "more characters not shown" in out

    def test_an_unchanged_edit_says_so(self, tmp_path):
        assert edit_proposal.preview(str(tmp_path / "a"), "same\n", "same\n") == (
            "(no textual change)"
        )

    def test_a_relative_path_is_refused(self):
        with pytest.raises(edit_proposal.EditError, match="absolute"):
            edit_proposal.check("a.txt", "", "x")

    def test_a_missing_old_file_is_refused(self, tmp_path):
        with pytest.raises(edit_proposal.EditError, match="does not exist"):
            edit_proposal.check(str(tmp_path / "gone"), "old", "new")

    def test_allowed_roots_are_enforced(self, tmp_path):
        inside = tmp_path / "inside"
        inside.mkdir()
        with pytest.raises(edit_proposal.EditError, match="outside"):
            edit_proposal.check(
                str(tmp_path / "other.txt"), "", "x", allowed_roots=[str(inside)]
            )

    def test_apply_writes_atomically_and_keeps_the_mode(self, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("old\n")
        target.chmod(0o640)

        edit_proposal.apply(str(target), "old\n", "new\n")

        assert target.read_text() == "new\n"
        assert target.stat().st_mode & 0o777 == 0o640
        assert not list(tmp_path.glob(".edit_*"))

    def test_apply_refuses_when_the_file_changed(self, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("changed underneath\n")

        with pytest.raises(edit_proposal.EditError, match="changed since"):
            edit_proposal.apply(str(target), "old\n", "new\n")
        assert target.read_text() == "changed underneath\n"

    def test_a_standing_constraint_refuses_the_path(self, tmp_path, monkeypatch):
        from jarvis.core import constraint_store

        # Pin the store's own path: another test's Config patch or a stray
        # constraints.json must not decide this.
        monkeypatch.setattr(
            constraint_store, "_store_path", lambda: tmp_path / "constraints.json"
        )
        with open(tmp_path / "constraints.json", "w") as f:
            f.write(
                '[{"id":"c1","text":"no secrets","pattern":"%s","active":true}]'
                % (tmp_path / "secrets")
            )

        assert "no secrets" in edit_proposal.constraint_refusal(
            str(tmp_path / "secrets" / "k.txt")
        )
        assert edit_proposal.constraint_refusal(str(tmp_path / "public")) == ""


class TestCard:
    def test_the_diff_is_the_card_line(self):
        line = confirmation_line(
            {"tool_name": "edit_file(f)", "preview": "--- a/f\n+++ b/f\n-a\n+b"}
        )
        assert line.startswith("edit_file(f):\n--- a/f")
        assert "+b" in line


class TestParser:
    def test_parses_path_old_new(self):
        parsed = TaskParser().parse(
            {"action": "edit_file", "path": "/tmp/x", "old": "a", "new": "b"}
        )
        assert parsed == {
            "action": "edit_file",
            "path": "/tmp/x",
            "old": "a",
            "new": "b",
            "goal_updates": [],
        }

    def test_path_is_required(self):
        assert "error" in TaskParser().parse({"action": "edit_file", "new": "b"})

    def test_new_is_required(self):
        assert "error" in TaskParser().parse({"action": "edit_file", "path": "/x"})

    def test_old_may_be_absent_for_a_new_file(self):
        parsed = TaskParser().parse(
            {"action": "edit_file", "path": "/tmp/new", "new": "hello"}
        )
        assert parsed["old"] == ""


def _run(app, parsed):
    asyncio.run(
        root_actions.act_on_root_response(
            app, _LOG, parsed, depth=0, max_chain_depth=15
        )
    )


@pytest.fixture
def app(monkeypatch):
    fed = []

    async def _capture(a, log, label, summary, depth):
        fed.append((label, summary))

    monkeypatch.setattr(root_actions, "feed_root_summary", _capture)
    monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(root_actions, "apply_goal_updates", lambda a, u, **k: None)
    monkeypatch.setattr(root_actions, "build_root_context", lambda a, log: "CTX")
    monkeypatch.setattr(
        root_actions,
        "ask_llm",
        AsyncMock(return_value={"action": "respond", "output": "plan"}),
    )
    a = MagicMock()
    a.task_parser = TaskParser()
    a.plan_mode = False
    a.confirmation = ConfirmationManager()
    a.confirmation.request_confirmation = AsyncMock()
    a.sessions.current_id = "s1"
    a._act_on_root_response = AsyncMock()
    a.fed = fed
    return a


class TestHandler:
    def test_a_valid_edit_becomes_a_card_with_the_diff(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("one\n")

        _run(
            app,
            {
                "action": "edit_file",
                "path": str(target),
                "old": "one\n",
                "new": "two\n",
            },
        )

        kwargs = app.confirmation.request_confirmation.await_args.kwargs
        card = kwargs["tools_needing_confirmation"][0]
        assert "+two" in card["preview"]
        assert kwargs["dispatch_context"]["edit"]["target"] == str(target)
        assert app.fed == []  # nothing said to the model yet

    def test_a_stale_old_is_told_and_no_card(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("actual\n")

        _run(
            app,
            {
                "action": "edit_file",
                "path": str(target),
                "old": "stale\n",
                "new": "x\n",
            },
        )

        app.confirmation.request_confirmation.assert_not_awaited()
        assert app.fed[0][0] == "EDIT_ERROR"
        assert "changed since" in app.fed[0][1]

    def test_a_relative_path_is_told_and_no_card(self, app):
        _run(app, {"action": "edit_file", "path": "rel.txt", "old": "", "new": "x"})

        app.confirmation.request_confirmation.assert_not_awaited()
        assert "absolute" in app.fed[0][1]

    def test_plan_mode_refuses_the_edit(self, app, tmp_path):
        app.plan_mode = True
        target = tmp_path / "f.txt"
        target.write_text("one\n")

        _run(
            app,
            {
                "action": "edit_file",
                "path": str(target),
                "old": "one\n",
                "new": "two\n",
            },
        )

        app.confirmation.request_confirmation.assert_not_awaited()
        assert root_actions.ask_llm.await_args.args[2].find("PLAN_MODE") >= 0

    def test_the_action_is_read_only_in_plan_mode_set(self):
        assert "edit_file" not in plan_mode.READ_ONLY_ACTIONS


class TestResume:
    def _pending(self, target, old, new, denied=None):
        from jarvis.core.confirmation_manager import PendingConfirmation

        p = PendingConfirmation(
            request_id="edit-abc",
            tasks=[{"server": "jarvis", "tool": "edit_file"}],
            dispatch_context={"edit": {"target": target, "old": old, "new": new}},
            approved_tasks=[{"server": "jarvis", "tool": "edit_file"}],
            denied_tools=denied or [],
            confirm_details=[{"tool_name": "edit_file", "preview": "d"}],
        )
        return p

    def test_approval_writes_the_file(self, monkeypatch, tmp_path):
        from jarvis.runtime import root_handlers, turns

        target = tmp_path / "f.txt"
        target.write_text("one\n")
        app = MagicMock()
        app._act_on_root_response = AsyncMock()

        monkeypatch.setattr(root_handlers, "action_events", MagicMock())
        monkeypatch.setattr(root_handlers, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(root_handlers, "build_root_context", lambda a, log: "CTX")
        monkeypatch.setattr(
            root_handlers,
            "ask_llm",
            AsyncMock(return_value={"action": "respond", "output": "done"}),
        )

        class _Turn:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(turns, "turn", lambda *a, **k: _Turn())
        monkeypatch.setattr(turns, "take_ended_under_card", lambda *a: None)
        monkeypatch.setattr(root_handlers.stop, "claim_turn", lambda *a: None)

        asyncio.run(
            root_handlers._resume_edit(
                app,
                _LOG,
                self._pending(str(target), "one\n", "two\n"),
                {"target": str(target), "old": "one\n", "new": "two\n"},
            )
        )

        assert target.read_text() == "two\n"
        app._act_on_root_response.assert_awaited()

    def test_denial_writes_nothing(self, monkeypatch, tmp_path):
        from jarvis.runtime import root_handlers, turns

        target = tmp_path / "f.txt"
        target.write_text("one\n")
        app = MagicMock()
        app._act_on_root_response = AsyncMock()

        monkeypatch.setattr(root_handlers, "action_events", MagicMock())
        monkeypatch.setattr(root_handlers, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(root_handlers, "build_root_context", lambda a, log: "CTX")
        monkeypatch.setattr(root_handlers, "_denial_note", lambda pending: "\nDENIED")
        monkeypatch.setattr(
            root_handlers,
            "ask_llm",
            AsyncMock(return_value={"action": "respond", "output": "ok"}),
        )

        class _Turn:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(turns, "turn", lambda *a, **k: _Turn())
        monkeypatch.setattr(turns, "take_ended_under_card", lambda *a: None)
        monkeypatch.setattr(root_handlers.stop, "claim_turn", lambda *a: None)

        pending = self._pending(
            str(target), "one\n", "two\n", denied=["edit_file(f.txt)"]
        )
        pending.approved_tasks = []
        asyncio.run(
            root_handlers._resume_edit(
                app,
                _LOG,
                pending,
                {"target": str(target), "old": "one\n", "new": "two\n"},
            )
        )

        assert target.read_text() == "one\n"
