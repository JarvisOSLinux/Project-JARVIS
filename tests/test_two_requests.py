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

    def test_with_no_request_open_the_dispatch_gets_one(self, tmp_path, monkeypatch):
        # #356: the send went out with session_id None, so its pids linked to
        # nothing and its blocks never closed.
        goals = GoalManager(archive_dir=str(tmp_path))
        app = _App(goals)
        monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
        calls = _sent(monkeypatch)
        asyncio.run(dispatch_flow.dispatch_execute_tasks(app, _LOG, [_YES], 0))
        (goal,) = goals.get_active_goals()
        assert calls == [goal.id]
        assert goal.chat_session == "s1"
        assert "send_input" in goal.description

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
    """Yakup, 2026-12-01: reminders of running commands keep coming.

    With progress messages off, a reminder of the card's own request does not
    reach the model at all (`TestAReminderUnderItsCard` in
    test_one_turn_at_a_time.py); these check the turn it gets with them on.
    """

    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", True)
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

    def test_a_result_under_the_card_is_told_and_sends_nothing(
        self, two, model, monkeypatch
    ):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        app.goals.link_tasks(update.id, [2])
        model.reply = {"action": "dispatch", "tasks": [_OTHER_YES]}

        async def run():
            await _card(app, update.id)
            await asyncio.gather(_signal(app, _remind()), _signal(app, _exit(2)))

        asyncio.run(run())
        assert "200 done" in "".join(model.contexts)
        assert all("AWAITING_APPROVAL" in c for c in model.contexts)
        assert calls == []
        assert len(app.confirmation.list_pending()) == 1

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


# --- a task that ends while its card waits ----------------------------------------


def _decided(app, monkeypatch, approved, pid=2):
    """The user answers the card; an approved call is sent as task `pid`."""
    monkeypatch.setattr(dispatch_flow, "refuse_approved", AsyncMock(return_value=""))
    monkeypatch.setattr(root_handlers, "broadcast_to_gui_clients", AsyncMock())
    app.dispatch.send_tasks = AsyncMock(
        return_value={"signals": [{"type": "INIT", "pid": pid}]}
    )
    app.dispatch.get_server_manifest = AsyncMock(return_value={})
    return root_handlers.on_confirmation_response(
        app, _LOG, {"id": "c1", "approved": approved}
    )


def _ended_job(pid=1):
    return {
        "type": "EXIT",
        "pid": pid,
        "data": "500 pacman: signal: killed",
        "timestamp": f"e{pid}",
    }


def _no_job(pid=2):
    return {
        "type": "EXIT",
        "pid": pid,
        "data": "500 No running job named pacman-Syu-d903",
        "timestamp": f"e{pid}",
    }


@pytest.mark.unit
class TestATaskEndsWhileItsCardWaits:
    """Yakup, 2026-12-01: "Let them fail … and notify Jarvis, even if the
    command was approved", and end by asking the user, not with a card."""

    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            root_actions, "persist_assistant_turn", lambda *a, **k: None
        )

    def test_the_model_hears_of_it_at_once(self, two, model):
        app, update, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "pacman stopped first."}

        async def run():
            await _card(app, update.id)
            await _signal(app, _ended_job())

        asyncio.run(run())
        (context,) = model.contexts
        assert "signal: killed" in context and "AWAITING_APPROVAL" in context
        assert app.output_manager.said == ["pacman stopped first."]
        assert len(app.confirmation.list_pending()) == 1, "the card stays"

    def test_the_approved_call_fails_and_the_model_is_told_why(
        self, two, model, monkeypatch
    ):
        app, update, _ = two
        _real_acts(app)
        app._pid_tools = {1: (_SHELL, "run_job")}
        model.reply = {"action": "wait"}

        async def run():
            await _card(app, update.id)
            await _signal(app, _ended_job())
            await _decided(app, monkeypatch, approved=True)
            await _signal(app, _no_job())

        asyncio.run(run())
        app.dispatch.send_tasks.assert_awaited_once()
        last = model.contexts[-1]
        note = last.split("LATE_APPROVAL: ", 1)[1]
        assert note.startswith(f"send_input ({_SHELL}) ran when the user approved")
        assert f"run_job ({_SHELL}) had ended" in note
        assert "complete the request with that question" in note
        assert "FAILED_CALL" not in last

    def test_a_failure_with_nothing_ended_gets_the_usual_note(
        self, two, model, monkeypatch
    ):
        app, update, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}

        async def run():
            await _card(app, update.id)
            await _decided(app, monkeypatch, approved=True)
            await _signal(app, _no_job())

        asyncio.run(run())
        assert "FAILED_CALL" in model.contexts[-1]
        assert "LATE_APPROVAL" not in model.contexts[-1]

    def test_a_call_that_works_needs_no_note(self, two, model, monkeypatch):
        app, update, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}

        async def run():
            await _card(app, update.id)
            await _signal(app, _ended_job())
            await _decided(app, monkeypatch, approved=True)
            await _signal(app, _exit(2))

        asyncio.run(run())
        assert len(model.contexts) == 2, "under the card, then the call's result"
        assert "200 done" in model.contexts[-1]
        assert "LATE_APPROVAL" not in model.contexts[-1]
        assert turns.take_approved_after(app, 2) == [], "a later task 2 is not late"

    def test_a_refusal_forgets_what_ended(self, two, model, monkeypatch):
        app, update, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}

        async def run():
            await _card(app, update.id)
            await _signal(app, _ended_job())
            await _decided(app, monkeypatch, approved=False)

        asyncio.run(run())
        app.dispatch.send_tasks.assert_not_awaited()
        assert "USER_DENIAL" in model.contexts[-1]
        assert turns.take_ended_under_card(app, update.id) == []


# --- reminders that show nothing new ------------------------------------------------


def _tail(text, at="r1", seconds=60, pid=1):
    nonce = "ab12"
    return {
        "type": "REMIND",
        "pid": pid,
        "data": f"Running for {seconds}s [hash={nonce}] <{nonce}>{text}</{nonce}>",
        "timestamp": at,
    }


_SYNCING = ":: Synchronizing package databases..."
_ASKS = ":: Proceed with installation? [Y/n]"


@pytest.mark.unit
class TestQuietReminders:
    """Yakup's system update (2026-12-01): a reminder hits, nothing yet,
    JARVIS stays quiet; one shows the "[Y/n]", and it asks with a card.

    Test A (2026-12-06): pacman's progress bars made every reminder news, and
    each was told, six messages after the "y". With progress messages off, a
    job still printing is not told; one that has gone quiet is told once, if
    no card or password popup asks the user already."""

    @pytest.fixture(autouse=True)
    def _quiet(self, monkeypatch):
        monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            root_actions, "persist_assistant_turn", lambda *a, **k: None
        )
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", False)
        # What a quiet turn says, once it comes; when it comes is
        # TestQuietRemindersWait's.
        monkeypatch.setattr(root_handlers, "QUIET_CHECK_FIRST_SECONDS", 0)

    def _run(self, app, *signals):
        async def run():
            for sig in signals:
                await _signal(app, sig)

        asyncio.run(run())

    def test_a_job_gone_quiet_is_told_once(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "Still updating."}
        self._run(
            app,
            _tail(_SYNCING),
            _tail(_SYNCING, "r2", 90),
            _tail(_SYNCING, "r3", 120),
        )
        assert len(model.contexts) == 3, "it still looks"
        assert "PROGRESS" in model.contexts[0]
        assert "GONE_QUIET" in model.contexts[1]
        assert "NOTHING_NEW" in model.contexts[2]
        assert app.output_manager.said == ["Still updating."]

    def test_a_job_still_printing_is_not_told(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "It is downloading."}
        self._run(app, _tail(_SYNCING), _tail(_SYNCING + "\nDownloading…", "r2"))
        assert all("PROGRESS" in c for c in model.contexts)
        assert app.output_manager.said == []

    def test_printing_again_lets_it_be_told_again(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "It waits."}
        self._run(
            app,
            _tail(_SYNCING),
            _tail(_SYNCING, "r2"),
            _tail(_SYNCING + "\nbuilding", "r3"),
            _tail(_SYNCING + "\nbuilding", "r4"),
        )
        assert app.output_manager.said == ["It waits."] * 2

    def test_the_setting_lets_it_speak_every_time(self, two, model, monkeypatch):
        app, _, _ = two
        _real_acts(app)
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", True)
        model.reply = {"action": "respond", "output": "Still updating."}
        self._run(app, _tail(_SYNCING), _tail(_SYNCING, "r2"))
        assert "NOTHING_NEW" not in model.contexts[1]
        assert app.output_manager.said == ["Still updating."] * 2

    def test_it_may_still_act(self, two, model, monkeypatch):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        self._run(app, _tail(_ASKS))
        model.reply = {"action": "dispatch", "tasks": [_YES]}
        self._run(app, _tail(_ASKS, "r2"))
        assert "GONE_QUIET" in model.contexts[1]
        assert calls == [update.id]

    def test_a_job_still_printing_may_still_act(self, two, model, monkeypatch):
        app, update, _ = two
        _real_acts(app)
        calls = _sent(monkeypatch)
        model.reply = {"action": "dispatch", "tasks": [_YES]}
        self._run(app, _tail(_ASKS))
        assert "PROGRESS" in model.contexts[0]
        assert calls == [update.id]

    def test_a_comment_says_nothing_either(self, two, model, monkeypatch):
        app, update, _ = two
        _real_acts(app)
        handled = AsyncMock()
        # Not a status check: in a reminder turn that ends the turn (2026-12-07).
        monkeypatch.setattr(root_actions, "_handle_search_tools", handled)
        model.reply = {
            "action": "search_tools",
            "capability": "package manager",
            "comment": "Let me check on it.",
        }
        self._run(app, _tail(_SYNCING), _tail(_SYNCING, "r2"))
        assert handled.await_count == 2
        assert app.output_manager.said == ["Let me check on it."]

    def test_reminders_under_the_card_stay_away_from_the_model(self, two, model):
        app, update, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "It waits for your Y."}

        async def run():
            await _signal(app, _tail(_ASKS))
            await _card(app, update.id)
            await _signal(app, _tail(_ASKS, "r2"))
            await _signal(app, _tail(_ASKS, "r3"))

        asyncio.run(run())
        # Under the card the reminders do not reach the model (Test A,
        # 2026-12-07, third run); the card says what waits.
        assert ["NOTHING_NEW" in c for c in model.contexts] == [False]
        assert app.output_manager.said == [], "the card says it"

    def test_a_password_popup_is_news(self, two, model, monkeypatch):
        app, _, _ = two
        _real_acts(app)
        waiting = []
        monkeypatch.setattr(
            root_handlers.password_wait,
            "popup_notes",
            lambda app, pids: "\nWAITING_FOR_PASSWORD: the popup" if waiting else "",
        )
        model.reply = {"action": "respond", "output": "Type your password."}
        self._run(app, _tail(_SYNCING))
        waiting.append(1)
        self._run(app, _tail(_SYNCING, "r2"))
        assert "NOTHING_NEW" not in model.contexts[1]
        self._run(app, _tail(_SYNCING, "r3"))
        assert "GONE_QUIET" not in model.contexts[2]
        assert app.output_manager.said == [], "the popup says it"

    def test_a_result_is_always_news(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "respond", "output": "It timed out."}
        timeout = {"type": "TIMEOUT", "pid": 1, "data": "done", "timestamp": "t1"}
        self._run(app, _tail("done"), _tail("done", "r2"), timeout)
        assert "NOTHING_NEW" not in model.contexts[2]
        assert app.output_manager.said == ["It timed out."] * 2

    def test_another_task_has_its_own_news(self, two, model):
        app, update, _ = two
        _real_acts(app)
        app.goals.link_tasks(update.id, [2])
        model.reply = {"action": "respond", "output": "Still going."}
        self._run(
            app,
            _tail(_SYNCING),
            _tail("building", "r2", pid=2),
            _tail(_SYNCING, "r3"),
        )
        assert ["PROGRESS" in c for c in model.contexts] == [True, True, False]
        assert "GONE_QUIET" in model.contexts[2]


@pytest.mark.unit
class TestQuietRemindersWait:
    """Yakup's password wait (2026-12-05): 742 reminders with nothing new in
    twelve hours, each a model call, until NVIDIA answered 429 and the
    removal's own result got "I can't reach my language model". A reminder
    with nothing new now reaches the model 1, 2, 4, 8… minutes apart, up to
    30, starting over whenever something changes."""

    @pytest.fixture(autouse=True)
    def _clock(self, monkeypatch):
        monkeypatch.setattr(root_actions, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            root_actions, "persist_assistant_turn", lambda *a, **k: None
        )
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", False)
        self.now = 0.0
        monkeypatch.setattr(
            root_handlers, "time", SimpleNamespace(monotonic=lambda: self.now)
        )

    def _at(self, app, seconds, text=_SYNCING):
        """A reminder `seconds` after the first, as dispatch sends one every 30 s."""
        self.now = float(seconds)
        asyncio.run(_signal(app, _tail(text, f"r{seconds}", seconds)))

    def _asked_at(self, app, model, seconds, text=_SYNCING):
        before = len(model.contexts)
        self._at(app, seconds, text)
        return len(model.contexts) > before

    def test_a_quiet_reminder_waits_for_its_check(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}
        assert self._asked_at(app, model, 0)
        assert not self._asked_at(app, model, 30), "nothing new, a minute not up"
        assert self._asked_at(app, model, 60)
        assert "GONE_QUIET" in model.contexts[-1]
        assert self._asked_at(app, model, 180)
        assert "NOTHING_NEW" in model.contexts[-1]

    def test_the_gaps_double_up_to_half_an_hour(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}
        asked = [s for s in range(0, 3 * 3600, 30) if self._asked_at(app, model, s)]
        assert asked[:6] == [0, 60, 180, 420, 900, 1860]
        assert {b - a for a, b in zip(asked[5:], asked[6:])} == {1800}
        assert len(asked) == 10, "of 360 reminders in three hours"

    def test_news_starts_the_gaps_over(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}
        for s in (0, 60, 180, 420):
            assert self._asked_at(app, model, s)
        assert self._asked_at(app, model, 450, _ASKS), "the [Y/n] is news"
        assert not self._asked_at(app, model, 480, _ASKS)
        assert self._asked_at(app, model, 510, _ASKS), "a minute after the news"

    def test_the_setting_asks_every_time(self, two, model, monkeypatch):
        app, _, _ = two
        _real_acts(app)
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", True)
        model.reply = {"action": "wait"}
        assert all(self._asked_at(app, model, s) for s in (0, 30, 60, 90))

    def test_news_the_model_could_not_read_stays_news(self, two, model):
        """17:58: pacman's "[Y/n]" came while no provider answered; every
        later reminder showed the same, and read as old news."""
        app, _, _ = two
        _real_acts(app)
        cannot = "I can't reach my language model right now."
        model.reply = {"action": "respond", "output": cannot, "unreachable": True}
        assert self._asked_at(app, model, 0, _ASKS)
        assert self._asked_at(app, model, 30, _ASKS), "asked again at once"
        model.reply = {"action": "respond", "output": "pacman asks to confirm."}
        assert self._asked_at(app, model, 60, _ASKS)
        assert not any("NOTHING_NEW" in c for c in model.contexts)
        assert "PROGRESS" in model.contexts[-1], "read now, as news"
        assert not self._asked_at(app, model, 90, _ASKS), "read now"
        assert self._asked_at(app, model, 120, _ASKS)
        assert app.output_manager.said == [cannot, "pacman asks to confirm."]

    def test_a_quiet_check_that_cannot_reach_the_model_stays_quiet(self, two, model):
        app, _, _ = two
        _real_acts(app)
        model.reply = {"action": "wait"}
        self._at(app, 0)
        model.reply = {"action": "respond", "output": "x", "unreachable": True}
        assert self._asked_at(app, model, 60)
        assert app.output_manager.said == []
        assert not self._asked_at(app, model, 90), "it had read this one"
