"""Subagents: a brief handed to a child chain that answers back to ROOT."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from jarvis.core import plan_mode
from jarvis.core.command_parser import TaskParser
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import root_actions, subtask

_LOG = logging.getLogger("test")


class TestShape:
    def test_parses_a_brief(self):
        parsed = TaskParser().parse({"action": "subtask", "brief": "check the weather"})
        assert parsed["brief"] == "check the weather"

    def test_a_missing_brief_is_an_error(self):
        assert "error" in TaskParser().parse({"action": "subtask"})

    def test_an_overlong_brief_is_refused(self):
        parsed = TaskParser().parse({"action": "subtask", "brief": "x" * 5000})
        assert "error" in parsed

    def test_not_active_by_default(self):
        assert subtask.active() is False

    def test_running_marks_it_active_and_restores(self):
        with subtask.running("g1"):
            assert subtask.active() is True
            assert subtask.child_goal_id() == "g1"
        assert subtask.active() is False
        assert subtask.child_goal_id() is None

    def test_a_child_cannot_nest(self):
        assert "cannot start another" in subtask.refusal("subtask")

    def test_a_child_cannot_install(self):
        assert "must not change" in subtask.refusal("install_server")

    def test_the_note_names_its_step_and_budget(self):
        text = subtask.note(2, 8)
        assert "Step 2 of 8" in text
        assert "YOU ARE A SUBTASK" in text

    def test_a_subtask_is_not_read_only_in_plan_mode(self):
        # A child does work, so plan mode refuses it like any other acting action.
        assert "subtask" not in plan_mode.READ_ONLY_ACTIONS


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
    a = MagicMock()
    a.task_parser = TaskParser()
    a.plan_mode = False
    a.goals = GoalManager()
    a.sessions.current_id = "s1"
    a._act_on_root_response = AsyncMock()
    a.fed = fed
    return a


class TestTheChildLoop:
    def test_the_childs_answer_reaches_the_parent(self, app, monkeypatch):
        replies = iter(
            [
                {"action": "respond", "output": "It is sunny."},
            ]
        )

        async def _ask(a, log, ctx, tag=None, mode=None):
            return next(replies)

        monkeypatch.setattr(root_actions, "ask_llm", _ask)

        _run(app, {"action": "subtask", "brief": "weather?"})

        label, summary = app.fed[0]
        assert label == "SUBTASK_RESULT"
        assert "It is sunny." in summary

    def test_the_child_gets_its_own_goal_and_leaves_none_behind(self, app, monkeypatch):
        seen = {}

        async def _ask(a, log, ctx, tag=None, mode=None):
            seen["goals"] = [g.id for g in a.goals.get_active_goals()]
            seen["owning"] = subtask.child_goal_id()
            return {"action": "respond", "output": "done"}

        monkeypatch.setattr(root_actions, "ask_llm", _ask)

        _run(app, {"action": "subtask", "brief": "b"})

        # the child's own goal existed while it ran, and is completed after
        assert seen["owning"] in seen["goals"]
        assert seen["owning"] != "s1"
        assert [g for g in app.goals.get_active_goals()] == []

    def test_a_child_that_runs_out_of_steps_returns_what_it_found(
        self, app, monkeypatch
    ):
        async def _ask(a, log, ctx, tag=None, mode=None):
            return {"action": "status"}

        monkeypatch.setattr(root_actions, "ask_llm", _ask)
        monkeypatch.setattr(
            root_actions, "_child_act", AsyncMock(return_value="WORK: ok")
        )

        _run(app, {"action": "subtask", "brief": "b"})

        label, summary = app.fed[0]
        assert label == "SUBTASK_RESULT"
        assert "WORK: ok" in summary

    def test_a_child_cannot_start_a_subtask(self, app, monkeypatch):
        replies = iter(
            [
                {"action": "subtask", "brief": "nested"},
                {"action": "respond", "output": "could not nest"},
            ]
        )

        async def _ask(a, log, ctx, tag=None, mode=None):
            return next(replies)

        monkeypatch.setattr(root_actions, "ask_llm", _ask)

        _run(app, {"action": "subtask", "brief": "b"})

        # The child was told no, then answered; the refusal is in what it found.
        assert app.fed[0][0] == "SUBTASK_RESULT"
        assert "could not nest" in app.fed[0][1]

    def test_a_child_may_not_open_a_card(self, app, monkeypatch):
        async def _ask(a, log, ctx, tag=None, mode=None):
            return {
                "action": "dispatch",
                "tasks": [{"server": "s", "tool": "t", "params": {}}],
            }

        monkeypatch.setattr(root_actions, "ask_llm", _ask)
        monkeypatch.setattr(
            root_actions,
            "_child_dispatch",
            AsyncMock(return_value="SUBTASK_NEEDS_APPROVAL: needs the user's approval"),
        )

        _run(app, {"action": "subtask", "brief": "b"})

        assert "NEEDS_APPROVAL" in app.fed[0][1]

    def test_plan_mode_refuses_a_subtask(self, app, monkeypatch):
        app.plan_mode = True
        asked = []

        async def _ask(a, log, ctx, tag=None, mode=None):
            asked.append(ctx)
            return {"action": "respond", "output": "plan"}

        monkeypatch.setattr(root_actions, "ask_llm", _ask)

        _run(app, {"action": "subtask", "brief": "b"})

        assert app.fed == []  # no subtask ran
        assert any("PLAN_MODE" in c for c in asked)


class TestInlineDispatch:
    def test_the_wait_is_marked_seen(self, app, monkeypatch):
        from jarvis.runtime import dispatch_flow

        app.dispatch = MagicMock()
        app.dispatch.wait_task = AsyncMock(
            return_value=[{"pid": 7, "type": "EXIT", "output": "42"}]
        )
        app.events = MagicMock()

        monkeypatch.setattr(
            dispatch_flow,
            "dispatch_send",
            AsyncMock(return_value={"pids": [7]}),
        )
        monkeypatch.setattr(
            dispatch_flow, "note_dispatched_tools", lambda *a, **k: None
        )

        with subtask.running("g1"):
            text = asyncio.run(
                root_actions._child_dispatch(
                    app, _LOG, [{"server": "s", "tool": "t", "params": {}}], 0
                )
            )

        assert "42" in text
        app.dispatch.wait_task.assert_awaited_once_with([7])
        app.events.mark_signals_seen.assert_called_once()
        app.goals.link_tasks  # touched, not asserted: goal linkage is GoalManager's
