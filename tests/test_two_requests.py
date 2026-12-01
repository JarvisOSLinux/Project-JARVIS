"""Two requests open in one chat, each with its own approval card.

Yakup's test of #359 (session acba7050, 2026-11-30): "run the system update"
started `pacman -Syu` as a job, and a minute later the user asked what was on sale
from their Steam wishlist. Every dispatch was filed under the newest request,
so the update's reminder turns put their cards under the wishlist question,
never saw a card of their own waiting, and planned again: three cards for
one "Y" to pacman's prompt. Then the model checked the job's status again
and again, every 10 to 30 s, saying nothing, until the chain limit.
"""

import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jarvis.config import Config
from jarvis.core.command_parser import TaskParser
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import (
    dispatch_flow,
    goal_updates,
    root_actions,
    root_handlers,
    turns,
)
from jarvis.runtime.root_context import build_root_context

_LOG = logging.getLogger("test")
_SHELL = "com.github.yakupatahanov.jarvis-shell-system-mcp"
_YES = {
    "server": _SHELL,
    "tool": "send_input",
    "params": {"job": "pacman-Syu-d903", "text": "Y\n"},
}


class _Output:
    def __init__(self):
        self.said = []

    def handle_response(self, response):
        self.said.append(response["output"])

    def emit_action(self, event):
        pass


class _Sessions:
    current_id = "s1"

    def load_summary(self):
        return ""


class _App:
    def __init__(self, goals):
        self.goals = goals
        self.llm = object()
        self.sessions = _Sessions()
        self.output_manager = _Output()
        self.confirmation = ConfirmationManager()
        self.dispatch = SimpleNamespace(is_connected=True)


@pytest.fixture
def two(tmp_path, monkeypatch):
    """The update (older) and the wishlist question (newer), in one chat."""
    goals = GoalManager(archive_dir=str(tmp_path))
    update = goals.add_goal("run the system update", chat_session="s1")
    wishlist = goals.add_goal("what's on sale from my wishlist", chat_session="s1")
    goals.link_tasks(update.id, [1])
    app = _App(goals)
    saved = []
    for module in (dispatch_flow, root_handlers):
        monkeypatch.setattr(module, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            module, "persist_assistant_turn", lambda app, text, **k: saved.append(text)
        )
    app.saved = saved
    return app, update, wishlist


async def _card(app, goal_id, task=_YES, request_id="c1"):
    await app.confirmation.request_confirmation(
        request_id=request_id,
        tasks=[task],
        tools_needing_confirmation=[
            {"tool_name": f"{task['server']}.{task['tool']}", "task": task}
        ],
        approved_tasks=[],
        denied_tools=[],
        notification_silent=True,
        timeout=0,
        session_id=goal_id,
        fingerprint=dispatch_flow._batch_fingerprint([task]),
    )


def _sent(monkeypatch):
    calls = []

    async def send(app, logger, tasks, session_id=None, fingerprint=None):
        calls.append(session_id)
        return {"awaiting_confirmation": True, "confirmation_id": "c9"}

    monkeypatch.setattr(dispatch_flow, "dispatch_send", send)
    return calls


@pytest.mark.unit
class TestEachRequestItsOwnCard:
    def test_a_turn_files_its_card_under_its_own_request(self, two, monkeypatch):
        app, update, wishlist = two
        calls = _sent(monkeypatch)

        async def run():
            async with turns.turn(app, update.id):
                await dispatch_flow.dispatch_execute_tasks(app, _LOG, [_YES], 0)

        asyncio.run(run())
        assert calls == [update.id], "06:44:51: filed under the wishlist question"

    def test_a_signal_turn_works_for_its_request(self, two):
        app, update, _ = two
        seen = []

        async def answer(batch):
            seen.append(turns.working_for(app).id)

        asyncio.run(turns.deliver(app, _LOG, update.id, ["REMIND"], answer))
        assert seen == [update.id]

    def test_outside_any_turn_the_newest_request(self, two, monkeypatch):
        app, _, wishlist = two
        calls = _sent(monkeypatch)
        asyncio.run(dispatch_flow.dispatch_execute_tasks(app, _LOG, [_YES], 0))
        assert calls == [wishlist.id]

    def test_a_dispatch_reply_keeps_its_own_turns_request_open(self, two):
        app, update, wishlist = two
        updates = [
            {"id": update.id, "status": "completed"},
            {"id": wishlist.id, "status": "completed"},
        ]

        async def run():
            async with turns.turn(app, update.id):
                return goal_updates.open_while_sending(app, updates)

        assert asyncio.run(run()) == [{"id": wishlist.id, "status": "completed"}]


class _Model:
    def __init__(self):
        self.contexts = []
        self.reply = {"action": "respond", "output": "ok"}

    async def ask(self, app, logger, context, skip_if=None, **kwargs):
        self.contexts.append(context)
        return self.reply


@pytest.fixture
def model(monkeypatch):
    m = _Model()
    monkeypatch.setattr(root_handlers, "ask_llm", m.ask)
    monkeypatch.setattr(root_handlers, "build_root_context", lambda *a, **k: "ROOT")
    monkeypatch.setattr(
        root_handlers, "_config_hint_for_signals", AsyncMock(return_value="")
    )
    monkeypatch.setattr(turns, "COALESCE_SECONDS", 0.05)
    return m


def _remind(pid=1, at="r1"):
    return {"type": "REMIND", "pid": pid, "data": "Running for 60s", "timestamp": at}


def _signal(app, sig):
    return root_handlers.on_dispatch_signal(app, _LOG, dict(sig))


def _exit(pid):
    return {"type": "EXIT", "pid": pid, "data": "200 done", "timestamp": f"e{pid}"}


def _real_acts(app):
    """Let the model's replies act, as they do in JARVIS."""
    app.task_parser = TaskParser()
    app.llm = SimpleNamespace(reset_history=lambda: None)

    async def act(response, depth=0):
        await root_actions.act_on_root_response(app, _LOG, response, depth, 15)

    async def send(tasks, depth):
        await dispatch_flow.dispatch_execute_tasks(app, _LOG, tasks, depth)

    app._act_on_root_response = act
    app._dispatch_execute_tasks = send


_OTHER_YES = {**_YES, "params": {"job": "1", "text": "Y"}}


@pytest.mark.unit
class TestRemindersWhileACardWaits:
    """Yakup, 2026-12-01: reminders of running commands keep coming."""

    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            root_actions, "persist_assistant_turn", lambda *a, **k: None
        )

    def test_another_requests_reminder_gets_its_usual_turn(
        self, two, model, monkeypatch
    ):
        """The update asks its "[Y/n]" while the wishlist's card waits."""
        app, update, wishlist = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        model.reply = {"action": "dispatch", "tasks": [_OTHER_YES]}

        async def run():
            await _card(app, wishlist.id)
            await _signal(app, _remind())

        asyncio.run(run())
        assert calls == [update.id], "its own card, under its own request"
        assert "AWAITING_APPROVAL" not in model.contexts[0]

    def test_the_cards_own_reminder_says_what_waits(self, two, model):
        app, update, _ = two
        _real_acts(app)
        app._running_jobs = {"pacman-Syu-d903": {"pid": 1, "server": _SHELL}}
        model.reply = {"action": "respond", "output": "It waits for your Y."}

        async def run():
            await _card(app, update.id)
            await _signal(app, _remind())

        asyncio.run(run())
        (context,) = model.contexts
        note = context.split("AWAITING_APPROVAL: ", 1)[1]
        assert "text=Y" in note
        assert "dispatch send_input" not in context, "no invitation to ask again"
        assert app.output_manager.said == ["It waits for your Y."]

    @pytest.mark.parametrize(
        "reply",
        [
            {"action": "dispatch", "tasks": [_OTHER_YES]},
            {"action": "status", "goal_id": "g1"},
            {"action": "search_tools", "capability": "shell"},
            {"action": "wait"},
        ],
        ids=lambda r: r["action"],
    )
    def test_the_cards_own_reminder_sends_nothing(self, two, model, monkeypatch, reply):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        model.reply = reply
        handled = AsyncMock()
        monkeypatch.setattr(root_actions, "_handle_status", handled)
        monkeypatch.setattr(root_actions, "_handle_search_tools", handled)

        async def run():
            await _card(app, update.id)
            await _signal(app, _remind())

        asyncio.run(run())
        assert len(model.contexts) == 1, "the reminder reached the model"
        handled.assert_not_awaited()
        assert calls == []
        assert len(app.confirmation.list_pending()) == 1
        assert app.output_manager.said == []

    def test_a_reply_under_the_card_does_not_end_the_request(self, two, model):
        app, update, _ = two
        _real_acts(app)
        model.reply = {
            "action": "respond",
            "output": "Waiting for you.",
            "goal_updates": [{"id": update.id, "status": "completed"}],
        }

        async def run():
            await _card(app, update.id)
            await _signal(app, _remind())

        asyncio.run(run())
        assert len(app.confirmation.list_pending()) == 1, "the card stays"
        assert update in app.goals.get_active_goals()

    def test_an_answer_written_before_the_user_decided_sends_nothing(
        self, two, model, monkeypatch
    ):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)

        async def ask(app_, logger, context, skip_if=None, **kwargs):
            app.confirmation.resolve({"id": "c1", "approved": True})
            return {"action": "dispatch", "tasks": [_OTHER_YES]}

        monkeypatch.setattr(root_handlers, "ask_llm", ask)

        async def run():
            await _card(app, update.id)
            await _signal(app, _remind())

        asyncio.run(run())
        assert app.confirmation.list_pending() == []
        assert calls == [], "a second Y for the one just approved"

    def test_after_the_decision_a_reminder_may_send_again(
        self, two, model, monkeypatch
    ):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        model.reply = {"action": "dispatch", "tasks": [_OTHER_YES]}

        async def run():
            await _card(app, update.id)
            await _signal(app, _remind(at="r1"))
            app.confirmation.resolve({"id": "c1", "approved": True})
            await _signal(app, _remind(at="r2"))

        asyncio.run(run())
        assert calls == [update.id]

    def test_a_result_in_the_same_batch_is_held(self, two, model):
        app, update, _ = two
        _real_acts(app)
        app.goals.link_tasks(update.id, [2])
        model.reply = {"action": "wait"}

        async def run():
            await _card(app, update.id)
            await asyncio.gather(_signal(app, _remind()), _signal(app, _exit(2)))

        asyncio.run(run())
        (context,) = model.contexts
        assert "200 done" not in context
        assert [i.signal["pid"] for i in turns.take_held(app, update.id)] == [2]

    def test_a_card_in_another_chat_changes_nothing(self, two, model):
        app, _, _ = two
        app._act_on_root_response = AsyncMock()
        elsewhere = app.goals.add_goal("rename my files", chat_session="s2")

        async def run():
            await _card(app, elsewhere.id)
            await _signal(app, _remind())

        asyncio.run(run())
        assert len(model.contexts) == 1

    def test_another_requests_result_is_still_answered(self, two, model):
        app, _, wishlist = two
        app._act_on_root_response = AsyncMock()

        async def run():
            await _card(app, wishlist.id)
            await _signal(app, _exit(1))

        asyncio.run(run())
        assert len(model.contexts) == 1


@pytest.mark.unit
class TestTheSameCallTwice:
    def test_a_call_on_a_waiting_card_is_not_asked_again(self, two, monkeypatch):
        app, update, wishlist = two
        calls = _sent(monkeypatch)

        async def run():
            await _card(app, wishlist.id)
            async with turns.turn(app, update.id):
                await dispatch_flow.dispatch_execute_tasks(app, _LOG, [dict(_YES)], 0)

        asyncio.run(run())
        assert calls == [], "06:45:32: a second card for the same Y"
        assert len(app.confirmation.list_pending()) == 1
        (said,) = app.output_manager.said
        assert said == (
            "Still waiting for your approval: send_input (jarvis-shell-system-mcp): "
            "Y⏎  (job pacman-Syu-d903)."
        )
        assert app.saved == [said]

    def test_another_call_goes_on(self, two, monkeypatch):
        app, _, wishlist = two
        calls = _sent(monkeypatch)
        other = {**_YES, "params": {"job": "pacman-Syu-d903", "text": "n\n"}}

        async def run():
            await _card(app, wishlist.id)
            await dispatch_flow.dispatch_execute_tasks(app, _LOG, [other], 0)

        asyncio.run(run())
        assert calls == [wishlist.id]

    def test_the_fingerprint_stays_off_the_pending_list(self, two):
        app, _, wishlist = two
        asyncio.run(_card(app, wishlist.id))
        fingerprint = dispatch_flow._batch_fingerprint([_YES])
        assert app.confirmation.waiting_for(fingerprint)["id"] == "c1"
        assert app.confirmation.waiting_for(None) is None
        assert "fingerprint" not in app.confirmation.list_pending()[0]


@pytest.mark.unit
class TestTheModelKnowsWhatWaits:
    def test_goals_name_the_waiting_card(self, two, tmp_path, monkeypatch):
        """A turn for the wishlist sees why the update waits."""
        app, update, wishlist = two
        monkeypatch.setattr(Config, "JARVIS_DATA_DIR", str(tmp_path))
        asyncio.run(_card(app, update.id))

        context = build_root_context(app, _LOG)
        goals = json.loads(context.split("GOALS: ", 1)[1].splitlines()[0])
        by_id = {g["id"]: g for g in goals}
        assert by_id[update.id]["awaiting_approval"] == (
            app.confirmation.list_pending()[0]["tool_lines"]
        )
        assert "send_input" in by_id[update.id]["awaiting_approval"][0]
        assert "awaiting_approval" not in by_id[wishlist.id]

    def test_nothing_waits_nothing_marked(self, two, tmp_path, monkeypatch):
        app, _, _ = two
        monkeypatch.setattr(Config, "JARVIS_DATA_DIR", str(tmp_path))
        assert "awaiting_approval" not in build_root_context(app, _LOG)


@pytest.mark.unit
class TestEndedWhileWaiting:
    def test_a_result_queued_behind_the_turn_that_ended_its_request(
        self, two, model, monkeypatch
    ):
        """06:55:46 the wishlist was answered; 06:56:10 it was answered again."""
        app, _, wishlist = two
        app.goals.link_tasks(wishlist.id, [4, 5])
        app._pid_tools = {4: ("brave", "brave_web_search"), 5: ("brave", "web")}
        app.dispatch.get_server_manifest = AsyncMock(return_value={})
        asked = []
        gate, started = asyncio.Event(), asyncio.Event()

        async def ask(app_, logger, context, skip_if=None, **kwargs):
            asked.append(context)
            started.set()
            await gate.wait()
            app.goals.complete_goal(wishlist.id, "answered")
            return {"action": "respond", "output": "Here is what's on sale."}

        monkeypatch.setattr(root_handlers, "ask_llm", ask)
        app._act_on_root_response = AsyncMock()

        async def run():
            first = asyncio.create_task(_signal(app, _exit(4)))
            await asyncio.wait_for(started.wait(), 5)
            second = asyncio.create_task(_signal(app, _exit(5)))
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)

        asyncio.run(run())
        assert len(asked) == 1, "a second answer for an answered request"
        assert app.output_manager.said == [
            "task 5 finished after its request had ended."
        ]


# --- checking a job again and again ---------------------------------------------


@pytest.fixture
def status_loop(tmp_path, monkeypatch):
    goals = GoalManager(archive_dir=str(tmp_path))
    update = goals.add_goal("run the system update", chat_session="s1")
    goals.link_tasks(update.id, [1])
    asked = []

    async def ask(app, logger, context, tag="", **kwargs):
        asked.append(tag)
        return {"action": "status", "goal_id": update.id}

    app = _App(goals)
    app.task_parser = TaskParser()
    app.dispatch = SimpleNamespace(
        is_connected=True,
        get_task_status=AsyncMock(return_value=[{"pid": 1, "state": "running"}]),
        get_task_output=AsyncMock(return_value=""),
    )

    async def act(response, depth=0):
        await root_actions.act_on_root_response(app, _LOG, response, depth, 15)

    app._act_on_root_response = act
    monkeypatch.setattr(root_actions, "ask_llm", ask)
    monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(root_actions, "build_root_context", lambda *a, **k: "ROOT")
    monkeypatch.setattr(root_actions, "popup_notes", lambda *a, **k: "")
    monkeypatch.setattr(root_actions, "persist_assistant_turn", lambda *a, **k: None)
    return app, update, asked


@pytest.mark.unit
class TestStatusTwiceInARow:
    def test_a_second_check_in_a_row_ends_the_turn(self, status_loop):
        app, update, asked = status_loop
        asyncio.run(
            app._act_on_root_response({"action": "status", "goal_id": update.id})
        )
        assert asked == ["root-status"], "06:47-06:52: about thirty checks"
        assert app.output_manager.said == [], "not 'I got stuck in a loop'"

    def test_a_check_of_another_request_goes_on(self, status_loop, monkeypatch):
        app, update, asked = status_loop
        other = app.goals.add_goal("rename my files", chat_session="s1")
        replies = iter(
            [
                {"action": "status", "goal_id": other.id},
                {"action": "respond", "output": "Both are running."},
            ]
        )

        async def ask(app_, logger, context, tag="", **kwargs):
            asked.append(tag)
            return next(replies)

        monkeypatch.setattr(root_actions, "ask_llm", ask)
        asyncio.run(
            app._act_on_root_response({"action": "status", "goal_id": update.id})
        )
        assert asked == ["root-status", "root-status"]
        assert app.output_manager.said == ["Both are running."]

    def test_a_check_after_another_step_goes_on(self):
        def steps():
            check = {"action": "status", "goal_id": "g1"}
            return [
                root_actions._checked_just_now(check, 0),
                root_actions._checked_just_now({"action": "recall"}, 1),
                root_actions._checked_just_now(check, 2),
                root_actions._checked_just_now(check, 3),
            ]

        assert contextvars.copy_context().run(steps) == [False, False, False, True]
