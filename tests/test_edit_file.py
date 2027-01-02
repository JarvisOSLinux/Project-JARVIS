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
        assert "is not in" in app.fed[0][1]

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
    def _pending(self, target, before, after, denied=None):
        from jarvis.core.confirmation_manager import PendingConfirmation

        p = PendingConfirmation(
            request_id="edit-abc",
            tasks=[{"server": "jarvis", "tool": "edit_file"}],
            dispatch_context={
                "edit": {"target": target, "before": before, "after": after}
            },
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
                {"target": str(target), "before": "one\n", "after": "two\n"},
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
                {"target": str(target), "before": "one\n", "after": "two\n"},
            )
        )

        assert target.read_text() == "one\n"


# --- `old` is a snippet, and the card is filed under its request ------------


def _edit(app, target, old, new, **extra):
    _run(
        app,
        {"action": "edit_file", "path": str(target), "old": old, "new": new, **extra},
    )
    awaited = app.confirmation.request_confirmation.await_args
    return awaited.kwargs if awaited else None


class TestOldIsASnippet:
    """`old` was the whole file byte for byte (2026-12-30): a copy that lost a
    trailing newline was refused as "changed since it was read"."""

    def test_the_snippet_is_replaced_and_the_card_shows_the_whole_file(
        self, app, tmp_path
    ):
        target = tmp_path / "f.py"
        target.write_text("import os\nx = 1\nprint(x)\n")

        card = _edit(app, target, "x = 1", "x = 2")

        edit = card["dispatch_context"]["edit"]
        assert edit["before"] == "import os\nx = 1\nprint(x)\n"
        assert edit["after"] == "import os\nx = 2\nprint(x)\n"
        preview = card["tools_needing_confirmation"][0]["preview"]
        assert "-x = 1" in preview and "+x = 2" in preview
        assert " import os" in preview

    def test_a_snippet_found_twice_is_refused_with_the_count(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("a\nb\na\n")

        assert _edit(app, target, "a", "c") is None
        assert app.fed[0][0] == "EDIT_ERROR"
        assert "occurs 2 times" in app.fed[0][1]

    def test_a_snippet_not_in_the_file_is_refused_as_such(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("a\n")

        assert _edit(app, target, "zzz", "c") is None
        assert "is not in" in app.fed[0][1]
        assert "changed since" not in app.fed[0][1]

    def test_no_old_on_a_file_that_exists_is_refused(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("keep me\n")

        assert _edit(app, target, "", "overwrite\n") is None
        assert "already exists" in app.fed[0][1]
        assert target.read_text() == "keep me\n"

    def test_no_old_makes_a_new_file(self, app, tmp_path):
        target = tmp_path / "new.txt"

        card = _edit(app, target, "", "hello\n")

        edit = card["dispatch_context"]["edit"]
        assert edit["before"] is None and edit["after"] == "hello\n"
        edit_proposal.apply(edit["target"], edit["before"], edit["after"])
        assert target.read_text() == "hello\n"

    def test_an_edit_that_changes_nothing_is_refused(self, app, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("same\n")

        assert _edit(app, target, "same", "same") is None
        assert "changes nothing" in app.fed[0][1]

    def test_a_late_approval_does_not_apply_to_a_changed_file(self, tmp_path):
        target = tmp_path / "f.txt"
        target.write_text("x = 1\ny = 1\n")
        before, after = edit_proposal.propose(str(target), "x = 1", "x = 2")
        # The snippet is still there once, but the file is not the one shown.
        target.write_text("x = 1\ny = 9\n")

        with pytest.raises(edit_proposal.EditError, match="changed since"):
            edit_proposal.apply(str(target), before, after)
        assert target.read_text() == "x = 1\ny = 9\n"

    def test_a_new_file_made_meanwhile_is_not_overwritten(self, tmp_path):
        target = tmp_path / "new.txt"
        before, after = edit_proposal.propose(str(target), "", "mine\n")
        target.write_text("someone else's\n")

        with pytest.raises(edit_proposal.EditError, match="was created since"):
            edit_proposal.apply(str(target), before, after)
        assert target.read_text() == "someone else's\n"


class TestTheCardIsFiledUnderItsRequest:
    """It went out with session_id None: `app.goals.current_goal_id` does not exist."""

    def _goal(self, app):
        from types import SimpleNamespace

        goal = SimpleNamespace(id="g1", chat_session="s9")
        app.goals.get_active_goals = lambda: [goal]
        return goal

    def _card(self, app, tmp_path, **extra):
        target = tmp_path / "f.txt"
        target.write_text("one\n")
        return _edit(app, target, "one", "two", **extra)

    def test_the_card_names_the_turns_request_and_its_chat(self, app, tmp_path):
        self._goal(app)
        card = self._card(app, tmp_path)
        assert card["session_id"] == "g1"
        assert card["chat_session"] == "s9"

    def test_it_follows_the_users_pop_up_and_timeout_settings(
        self, app, tmp_path, monkeypatch
    ):
        # The Config root_actions reads: another test reloads jarvis.config.
        monkeypatch.setattr(root_actions.Config, "NOTIFICATION_SILENT", True)
        monkeypatch.setattr(root_actions.Config, "CONFIRMATION_TIMEOUT", 45)
        self._goal(app)
        card = self._card(app, tmp_path)
        assert card["notification_silent"] is True
        assert card["timeout"] == 45

    def test_a_reply_that_edits_does_not_end_its_request(
        self, app, tmp_path, monkeypatch
    ):
        self._goal(app)
        applied = []
        monkeypatch.setattr(
            root_actions, "apply_goal_updates", lambda a, u, **k: applied.append(u)
        )
        self._card(
            app,
            tmp_path,
            goal_updates=[{"id": "g1", "status": "completed", "output": "done"}],
        )
        assert applied == [[]]

    def _real_card(self, tmp_path, monkeypatch):
        """The card the handler files, in a real (silent) ConfirmationManager."""
        from types import SimpleNamespace

        monkeypatch.setattr(root_actions.Config, "NOTIFICATION_SILENT", True)
        goal = SimpleNamespace(id="g1", chat_session="s9")
        app = SimpleNamespace(
            task_parser=TaskParser(),
            plan_mode=False,
            confirmation=ConfirmationManager(),
            goals=SimpleNamespace(get_active_goals=lambda: [goal]),
            sessions=SimpleNamespace(current_id="s9"),
            output_manager=MagicMock(),
            _act_on_root_response=AsyncMock(),
        )
        target = tmp_path / "f.txt"
        target.write_text("one\n")
        _run(
            app,
            {"action": "edit_file", "path": str(target), "old": "one", "new": "two"},
        )
        return app

    def test_the_requests_end_closes_it(self, tmp_path, monkeypatch):
        from jarvis.runtime import turns

        app = self._real_card(tmp_path, monkeypatch)
        assert len(app.confirmation.list_pending()) == 1
        assert turns.close_cards(app, ["g1"], "stopped", "ended") == 1
        assert app.confirmation.list_pending() == []

    def test_goals_shows_its_request_waiting_on_it(self, tmp_path, monkeypatch):
        from jarvis.runtime import root_context

        app = self._real_card(tmp_path, monkeypatch)
        goals = root_context._with_cards(app, [{"id": "g1"}, {"id": "g2"}])
        assert any("edit_file" in line for line in goals[0]["awaiting_approval"])
        assert "awaiting_approval" not in goals[1]

    def test_the_card_has_a_block_its_decision_closes(self, tmp_path, monkeypatch):
        app = self._real_card(tmp_path, monkeypatch)
        (pending,) = app.confirmation.list_pending()
        assert f"confirm:{pending['id']}" in app._open_actions

    def test_the_turn_after_the_decision_is_kept_to_the_request(
        self, tmp_path, monkeypatch
    ):
        from jarvis.runtime import root_handlers, turns

        app = self._real_card(tmp_path, monkeypatch)
        (listed,) = app.confirmation.list_pending()
        pending = app.confirmation.resolve({"id": listed["id"], "approved": True})
        kept = []

        class _Turn:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        def turn(_app, goal_id, kept_flag=False, **k):
            kept.append((goal_id, k.get("kept", kept_flag)))
            return _Turn()

        monkeypatch.setattr(turns, "turn", turn)
        monkeypatch.setattr(root_handlers.stop, "claim_turn", lambda *a: None)
        monkeypatch.setattr(root_handlers, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(root_handlers, "build_root_context", lambda a, log: "CTX")
        monkeypatch.setattr(
            root_handlers,
            "ask_llm",
            AsyncMock(return_value={"action": "respond", "output": "done"}),
        )
        app.llm = object()
        asyncio.run(root_handlers._resume_after_confirmation(app, _LOG, pending))

        assert (tmp_path / "f.txt").read_text() == "two\n"
        assert kept == [("g1", True)]


_FMT = dict(
    system="Linux",
    release="7",
    version="7",
    machine="x86_64",
    shell="bash",
    data_consent_note="",
)


class TestTheModelIsOfferedIt:
    """Test D (2027-01-01): asked to save a summary to ~/jarvis-notes.txt, the
    model wrote `echo test > ~/jarvis-notes.txt` through a shell server that
    runs no shell; it printed the text, wrote nothing, and the reply said the
    file was saved. edit_file was in the parser and the handler but no ROOT
    prompt named it."""

    @pytest.mark.parametrize(
        "name", ["LLM_ROOT_PROMPT_UNIFIED", "LLM_ROOT_PROMPT_UNIFIED_NO_CONTEXTOR"]
    )
    def test_both_root_prompts_offer_it(self, name):
        from jarvis.config import Config

        prompt = getattr(Config, name).format(**_FMT)

        assert "edit_file — " in prompt
        assert '"action": "edit_file"' in prompt
        assert '"old": ""' in prompt
        assert "EDIT_DONE" in prompt

    def test_the_prompts_example_parses_as_the_action(self):
        import json
        import re

        from jarvis.config import Config

        prompt = Config.LLM_ROOT_PROMPT_UNIFIED.format(**_FMT)
        example = re.search(r'\{"action": "edit_file", [^\n]*\}', prompt).group(0)
        example = example.replace("<the file's text>", "three lines")

        parsed = TaskParser().parse(json.loads(example))

        assert parsed["action"] == "edit_file"
        assert parsed["path"] == "~/notes.txt" and parsed["old"] == ""


class TestAHomePath:
    def test_a_path_under_home_is_taken(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))

        target = edit_proposal.check("~/jarvis-notes.txt", "", "three\nlines\n")

        assert target == str(tmp_path / "jarvis-notes.txt")

    def test_it_becomes_a_card_for_the_file_in_home(self, app, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))

        _run(
            app,
            {
                "action": "edit_file",
                "path": "~/jarvis-notes.txt",
                "old": "",
                "new": "one\ntwo\nthree\n",
            },
        )

        kwargs = app.confirmation.request_confirmation.await_args.kwargs
        target = kwargs["dispatch_context"]["edit"]["target"]
        assert target == str(tmp_path / "jarvis-notes.txt")
        assert app.fed == []

    @pytest.mark.parametrize("path", ["~alice/notes.txt", "notes.txt", "~notes"])
    def test_another_users_home_or_a_relative_path_is_refused(self, path):
        with pytest.raises(edit_proposal.EditError, match="absolute or start with ~/"):
            edit_proposal.check(path, "", "x")
