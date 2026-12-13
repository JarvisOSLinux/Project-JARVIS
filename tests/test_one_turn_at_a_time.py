"""One turn at a time, replies that news overtook, and what a reply may show.

Yakup's Test A (2026-12-06): "run the system update", a Steam question while
pacman waited at "[Y/n]", the date, and "Do I have anything on my outlook for
today?". The update finished; the chat did not read well:

- the update's turn for its send_input result came in between the Outlook
  question's first and second step, read the Outlook search in the history
  every request shares, and searched for Outlook itself; the calendar calls
  went under the update, the Outlook request never ended, and its answer came
  six minutes later inside an update message;
- four of eleven replies were written before news that came in while the
  model wrote them: "the y is queued" after it had gone through, "I need that
  sign-in result" after it had come, "no completion EXIT received" after it
  had;
- replies named requests by their ids: "System update (goal 451ba96b)";
- each model call was followed by a summary call, 29 on top of 33, while the
  provider answered 429.

Test A again (2026-12-07), with all of that in: smooth, but the update's
reminder turn came right after the Outlook question's turn had sent its
calendar call, checked the Outlook request, and answered and closed it, by way
of eleven replies with no action; Outlook's own result then found its request
gone and said "list-calendars (microsoft-365) finished after its request had
ended". And each reminder turn during the install checked the "y"'s result
twice.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jarvis.config import Config
from jarvis.core.command_parser import TaskParser
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.llm import context_manager
from jarvis.llm.context_manager import ContextManager
from jarvis.runtime import (
    dispatch_flow,
    goal_updates,
    root_actions,
    root_handlers,
    turns,
)

_LOG = logging.getLogger("test")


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
        self.sessions = _Sessions()
        self.output_manager = _Output()
        self.confirmation = ConfirmationManager()
        self.dispatch = SimpleNamespace(is_connected=True)
        self.task_parser = TaskParser()
        self.llm = SimpleNamespace(reset_history=lambda: None)

    async def _act_on_root_response(self, response, depth=0):
        await root_actions.act_on_root_response(self, _LOG, response, depth, 15)


class _Model:
    """Answers in order; `gate`, when set up, holds a call until it is set."""

    def __init__(self):
        self.contexts = []
        self.replies = []
        self.gate = None
        self.started = None

    async def ask(self, app, logger, context, skip_if=None, **kwargs):
        if skip_if is not None and skip_if():
            return None
        # What ask_llm does once it has the model (absent before 2026-12-06).
        getattr(turns, "model_called", lambda app: None)(app)
        self.contexts.append(context)
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        return self.replies.pop(0) if self.replies else {"action": "wait"}


@pytest.fixture
def test_a(tmp_path, monkeypatch):
    """The update (pacman, task 1) and the Outlook question (sign-in, task 4)."""
    goals = GoalManager(archive_dir=str(tmp_path))
    update = goals.add_goal("run the system update", chat_session="s1")
    outlook = goals.add_goal(
        "Do I have anything on my outlook for today?", chat_session="s1"
    )
    goals.link_tasks(update.id, [1])
    goals.link_tasks(outlook.id, [4])
    app = _App(goals)
    model = _Model()
    saved = []
    monkeypatch.setattr(root_handlers, "ask_llm", model.ask)
    monkeypatch.setattr(root_handlers, "build_root_context", lambda *a, **k: "ROOT")
    monkeypatch.setattr(
        root_handlers, "_config_hint_for_signals", AsyncMock(return_value="")
    )
    monkeypatch.setattr(turns, "COALESCE_SECONDS", 0.05)
    monkeypatch.setattr(Config, "RESET_HISTORY_AFTER_RESPONSE", False)
    for module in (dispatch_flow, root_handlers, root_actions):
        monkeypatch.setattr(module, "emit_activity", lambda *a, **k: None)
        monkeypatch.setattr(
            module, "persist_assistant_turn", lambda app, text, **k: saved.append(text)
        )
    app.saved = saved
    return app, update, outlook, model


def _exit(pid, out="200 done"):
    return {"type": "EXIT", "pid": pid, "data": out, "timestamp": f"e{pid}"}


def _remind(pid, at="r1"):
    return {"type": "REMIND", "pid": pid, "data": "Running for 30s", "timestamp": at}


def _signal(app, sig):
    return asyncio.create_task(root_handlers.on_dispatch_signal(app, _LOG, dict(sig)))


def _answered(app, sig):
    """One signal, answered to the end."""

    async def run():
        await asyncio.wait_for(_signal(app, sig), 5)

    asyncio.run(run())


async def _users_turn(app, model, goal, context="NEW INPUT"):
    """What on_user_input does once its request is made."""
    async with turns.turn(app, goal.id):
        response = await model.ask(app, _LOG, context)
        await app._act_on_root_response(response)


def _done(goal_id, result="answered"):
    return [{"id": goal_id, "status": "completed", "result": result}]


@pytest.mark.unit
class TestOneTurnAtATime:
    def test_another_requests_turn_waits_for_every_step(self, test_a):
        app, update, outlook, model = test_a

        async def run():
            async with turns.turn(app, outlook.id):
                await model.ask(app, _LOG, "outlook: search")
                result = _signal(app, _exit(1, '200 {"delivered_bytes": 2}'))
                await asyncio.sleep(0.1)
                await model.ask(app, _LOG, "outlook: read the tools")
            await asyncio.wait_for(result, 5)

        asyncio.run(run())
        assert model.contexts[:2] == ["outlook: search", "outlook: read the tools"]
        assert len(model.contexts) == 3 and "delivered_bytes" in model.contexts[2]

    def test_a_message_waits_for_a_signals_turn(self, test_a):
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            result = _signal(app, _exit(1))
            await asyncio.wait_for(model.started.wait(), 5)
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.sleep(0.1)
            assert len(model.contexts) == 1
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(result, message), 5)

        asyncio.run(run())
        assert model.contexts[1] == "NEW INPUT"

    def test_the_turns_dispatch_is_its_own(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        filed = []

        async def send(app, logger, tasks, session_id=None, fingerprint=None):
            filed.append(session_id)
            return {"output": "PID 5 INIT"}

        monkeypatch.setattr(dispatch_flow, "dispatch_send", send)
        app._dispatch_execute_tasks = lambda tasks, depth: (
            dispatch_flow.dispatch_execute_tasks(app, _LOG, tasks, depth)
        )
        calendar = {"server": "m365", "tool": "list-calendars", "params": {}}

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [
                {"action": "wait"},
                {"action": "dispatch", "tasks": [calendar]},
            ]
            result = _signal(app, _exit(1))
            await asyncio.wait_for(model.started.wait(), 5)
            message = asyncio.create_task(_users_turn(app, model, outlook))
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(result, message), 5)

        asyncio.run(run())
        assert filed == [outlook.id]


@pytest.mark.unit
class TestARepliesNewsCameMeanwhile:
    def test_the_reply_is_held_for_the_turn_that_answers_the_news(self, test_a):
        app, update, outlook, model = test_a
        stale = (
            "I ran a sign-in check; I need that result before I can read your calendar."
        )

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [
                {
                    "action": "respond",
                    "output": stale,
                    "goal_updates": _done(outlook.id),
                },
                {"action": "respond", "output": "Nothing on your calendar today."},
            ]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(4, '200 {"message":"Login successful"}'))
            await asyncio.sleep(0.05)
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(message, result), 5)

        asyncio.run(run())
        assert "Login successful" in model.contexts[1]
        assert "DRAFT_NOT_SENT" in model.contexts[1] and stale in model.contexts[1]
        assert app.output_manager.said == ["Nothing on your calendar today."]
        assert stale not in app.saved
        assert outlook.status.value == "active", "the held reply's update went too"

    def test_the_turn_with_the_draft_does_not_hold_it_again(self, test_a):
        app, update, outlook, model = test_a
        app.goals.link_tasks(outlook.id, [4, 5])

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [
                {"action": "respond", "output": "first"},
                {"action": "respond", "output": "second"},
                {"action": "respond", "output": "third"},
            ]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            first = _signal(app, _exit(4))
            await asyncio.sleep(0.1)
            model.started.clear()
            model.gate.set()
            await message
            model.gate.clear()
            await asyncio.wait_for(model.started.wait(), 5)
            second = _signal(app, _exit(5))
            await asyncio.sleep(0.05)
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)

        asyncio.run(run())
        assert app.output_manager.said == ["second", "third"]

    def test_it_is_shown_when_the_news_needs_no_turn(self, test_a):
        """The turn read the result itself (a status check), so its EXIT is
        dropped unanswered; nothing stands against the reply."""
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [
                {
                    "action": "respond",
                    "output": "Nothing today.",
                    "goal_updates": _done(outlook.id),
                }
            ]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(4))
            await asyncio.sleep(0.05)
            turns.saw_results(app, [4])
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(message, result), 5)

        asyncio.run(run())
        assert len(model.contexts) == 1
        assert app.output_manager.said == ["Nothing today."]
        assert app.saved == ["Nothing today."]
        assert app.goals.get_goal(outlook.id) is None, "completed and dismissed"

    def test_a_reminder_dropped_during_the_turn_holds_nothing(self, test_a):
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [{"action": "respond", "output": "Still updating."}]
            turn = _signal(app, _exit(1, "200 x"))
            app.goals.link_tasks(update.id, [1, 2])
            await asyncio.wait_for(model.started.wait(), 5)
            await _signal(app, _remind(2))
            model.gate.set()
            await asyncio.wait_for(turn, 5)

        asyncio.run(run())
        assert app.output_manager.said == ["Still updating."]

    def test_another_requests_news_holds_nothing(self, test_a):
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [{"action": "respond", "output": "No events today."}]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(1))
            await asyncio.sleep(0.05)
            model.gate.set()
            await message
            assert app.output_manager.said == ["No events today."]
            await asyncio.wait_for(result, 5)

        asyncio.run(run())


@pytest.mark.unit
class TestRequestIds:
    @pytest.fixture
    def app(self, tmp_path):
        goals = GoalManager(archive_dir=str(tmp_path))
        update = goals.add_goal("run the system update")
        update.id = "451ba96b"
        return SimpleNamespace(goals=goals)

    @pytest.mark.parametrize(
        "said, shown",
        [
            (
                "System update (goal 451ba96b): all 202 packages have been upgraded.",
                "System update: all 202 packages have been upgraded.",
            ),
            (
                "Goal 451ba96b (system update) is still active.",
                "The request (system update) is still active.",
            ),
            (
                "System update (goal 451ba96b) completed successfully.",
                "System update completed successfully.",
            ),
            (
                "Done with [451ba96b] run the system update.",
                "Done with run the system update.",
            ),
            ("I closed request deadbeef.", "I closed the request."),
            (
                'The goal "Delete ~/jarvis-test.txt" (ID: 451ba96b) remains'
                " pending.",
                'The goal "Delete ~/jarvis-test.txt" remains pending.',
            ),
            ("Goal ID: 451ba96b remains open.", "The request remains open."),
            ("Closed request: deadbeef.", "Closed the request."),
        ],
    )
    def test_the_ids_are_taken_out(self, app, said, shown):
        assert goal_updates.without_ids(app, said) == shown

    @pytest.mark.parametrize(
        "said",
        [
            "Steam is pinned to 6c6d2501 now.",
            "pacman-Syu-7afd is waiting at [Y/n].",
            "All 202 packages (2205.04 MiB) were upgraded.",
            "The build (ID: 6c6d2501) passed.",
        ],
    )
    def test_other_text_is_left_alone(self, app, said):
        assert goal_updates.without_ids(app, said) == said

    def test_a_reply_is_shown_and_kept_without_them(self, test_a):
        app, update, outlook, model = test_a
        reply = f"System update (goal {update.id}) completed successfully."
        asyncio.run(app._act_on_root_response({"action": "respond", "output": reply}))
        assert app.output_manager.said == ["System update completed successfully."]
        assert app.saved == ["System update completed successfully."]


@pytest.mark.unit
class TestSummaries:
    _PAIR = [
        {"role": "user", "content": "SIGNAL: pacman 87 of 202"},
        {"role": "assistant", "content": '{"action": "wait"}'},
    ]

    def _manager(self):
        provider = Mock()
        provider.chat.return_value = "The update ran; the user asked about Steam."
        return ContextManager(provider=provider, system_prompt="s"), provider

    def test_one_summary_call_for_a_batch(self):
        manager, provider = self._manager()
        for _ in range(context_manager.SUMMARY_BATCH_MESSAGES // 2 - 1):
            manager.compress_evicted(self._PAIR)
        provider.chat.assert_not_called()
        manager.compress_evicted(self._PAIR)
        provider.chat.assert_called_once()
        assert manager.rolling_summary == "The update ran; the user asked about Steam."

    def test_what_waits_for_the_batch_is_still_shown(self):
        manager, _ = self._manager()
        manager.compress_evicted(self._PAIR)
        system = manager.build_messages([])[0]["content"]
        assert "not yet summarized" in system and "pacman 87 of 202" in system

    def test_the_batch_is_summarized_whole_then_shown_no_more(self):
        manager, provider = self._manager()
        for _ in range(context_manager.SUMMARY_BATCH_MESSAGES // 2):
            manager.compress_evicted(self._PAIR)
        prompt = provider.chat.call_args[0][0][1]["content"]
        assert (
            prompt.count("pacman 87 of 202")
            == context_manager.SUMMARY_BATCH_MESSAGES // 2
        )
        assert "not yet summarized" not in manager.build_messages([])[0]["content"]

    def test_twelve_questions_make_two_summary_calls(self):
        from jarvis.llm import LLM

        provider = Mock()
        provider.model = "test"

        def chat(messages, *args, **kwargs):
            if "summarizer" in (messages[0].get("content") or "").lower():
                return "Earlier: questions."
            return '{"action": "respond", "output": "ok", "goal_updates": []}'

        provider.chat.side_effect = chat
        llm = LLM(provider=provider, prompts={"root": "test"})
        for i in range(12):
            llm.ask(f"question {i}")
        summaries = [
            c
            for c in provider.chat.call_args_list
            if "summarizer" in c[0][0][0]["content"].lower()
        ]
        assert (
            len(summaries) == 2
        ), "nine exchanges left the window: one call each before"


@pytest.mark.unit
class TestATurnKeptToItsRequest:
    @pytest.fixture
    def handled(self, monkeypatch):
        handled = AsyncMock()
        monkeypatch.setattr(root_actions, "_handle_status", handled)
        return handled

    def _result_turn(self, app, model, reply, pid=1):
        model.replies = [reply]
        _answered(app, _exit(pid))

    def test_another_request_is_not_checked(self, test_a, handled):
        app, update, outlook, model = test_a
        self._result_turn(app, model, {"action": "status", "goal_id": outlook.id})
        handled.assert_not_awaited()
        assert app.output_manager.said == []

    def test_its_own_request_is(self, test_a, handled):
        app, update, outlook, model = test_a
        self._result_turn(app, model, {"action": "status", "goal_id": update.id})
        handled.assert_awaited_once()

    def test_another_request_is_not_ended(self, test_a):
        app, update, outlook, model = test_a
        both = [
            {"id": outlook.id, "status": "completed", "result": "no events"},
            {"id": update.id, "status": "completed", "result": "updated"},
        ]
        self._result_turn(
            app, model, {"action": "respond", "output": "Done.", "goal_updates": both}
        )
        assert app.goals.get_goal(outlook.id).status.value == "active"
        assert app.goals.get_goal(update.id) is None, "its own ends"
        assert app.output_manager.said == ["Done."]

    def test_it_is_told_which_request_it_is_for(self, test_a):
        app, update, outlook, model = test_a
        self._result_turn(app, model, {"action": "wait"})
        assert f"THIS_TURN: for request {update.id}" in model.contexts[0]
        assert '"run the system update"' in model.contexts[0]

    def test_every_context_of_the_turn_says_it(self, test_a):
        from jarvis.runtime import root_context

        app, update, outlook, model = test_a

        async def run():
            async with turns.turn(app, update.id, kept=True):
                return root_context.this_turn_line(app)

        assert asyncio.run(run()).startswith(f"THIS_TURN: for request {update.id}")

    def test_alone_it_needs_no_telling(self, test_a):
        from jarvis.runtime import root_context

        app, update, outlook, model = test_a
        app.goals.complete_goal(outlook.id, "no events")
        app.goals.dismiss_completed()

        async def run():
            async with turns.turn(app, update.id, kept=True):
                return root_context.this_turn_line(app)

        assert asyncio.run(run()) == ""

    def test_the_users_turn_is_not_kept(self, test_a, handled):
        """The user may ask after anything: "is the update done?"."""
        app, update, outlook, model = test_a
        model.replies = [{"action": "status", "goal_id": update.id}]
        asyncio.run(_users_turn(app, model, outlook))
        handled.assert_awaited_once()

    def test_a_card_and_a_setup_turn_are_kept(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        kept = []

        async def note(*args, **kwargs):
            kept.append(turns.only_for())

        def context(*args, **kwargs):
            kept.append(turns.only_for())
            return "ROOT"

        monkeypatch.setattr(root_handlers, "build_root_context", context)
        monkeypatch.setattr(root_actions, "_resume_after_setup", note)
        app.confirmation.resolve = lambda data: SimpleNamespace(
            session_id=update.id,
            request_id="c1",
            approved_tasks=[],
            denied_tools=["shell.send_input"],
            confirm_details=[],
            unanswered_after=None,
        )
        app.setups = SimpleNamespace(pop=lambda ref: SimpleNamespace(goal_id=update.id))
        asyncio.run(root_handlers.on_confirmation_response(app, _LOG, {"id": "c1"}))
        asyncio.run(root_actions.on_setup_result(app, _LOG, {"id": "s1"}))
        assert kept == [update.id, update.id]


@pytest.mark.unit
class TestAReminderTurnsStatusCheck:
    def test_it_ends_the_turn(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        handled = AsyncMock()
        monkeypatch.setattr(root_actions, "_handle_status", handled)
        model.replies = [{"action": "status", "goal_id": update.id}]
        _answered(app, _remind(1))
        assert len(model.contexts) == 1
        handled.assert_not_awaited()


@pytest.mark.unit
class TestAResultReadBeforeItsRequestEnded:
    def test_it_is_not_announced(self, test_a):
        app, update, outlook, model = test_a
        app._pid_tools = {4: ("microsoft-365", "list-calendars")}
        turns.saw_results(app, [4])
        app.goals.complete_goal(outlook.id, "no events")
        _answered(app, _exit(4))
        assert app.output_manager.said == []
        assert model.contexts == []

    def test_one_not_read_still_is(self, test_a):
        app, update, outlook, model = test_a
        app._pid_tools = {4: ("microsoft-365", "list-calendars")}
        app.goals.complete_goal(outlook.id, "no events")
        _answered(app, _exit(4))
        (line,) = app.output_manager.said
        assert line.endswith("finished after its request had ended.")


@pytest.mark.unit
def test_an_unusable_reply_is_logged(test_a, monkeypatch, caplog):
    app, update, outlook, model = test_a
    monkeypatch.setattr(root_actions, "build_root_context", lambda *a, **k: "ROOT")
    monkeypatch.setattr(
        root_actions, "ask_llm", AsyncMock(return_value={"action": "wait"})
    )
    caplog.set_level(logging.WARNING)
    asyncio.run(app._act_on_root_response({"tool": "list-calendars", "params": {}}))
    (warning,) = [
        r.getMessage() for r in caplog.records if "parse error" in r.getMessage()
    ]
    assert "reply began" in warning and "list-calendars" in warning


# Test A, third run (2026-12-07): the second "y" pacman never needed, exactly as
# the model wrote it, with no "action" around it.
_SHELL = "com.github.yakupatahanov.jarvis-shell-system-mcp"
_SECOND_Y = {
    "server": _SHELL,
    "tool": "send_input",
    "params": {"job": "pacman-Syu-7df0", "text": "y"},
}


@pytest.mark.unit
class TestABareToolCall:
    """All four unusable replies of the third run were a bare tool call."""

    def test_it_is_a_dispatch(self):
        parsed = TaskParser.parse(dict(_SECOND_Y))
        assert parsed["action"] == "dispatch"
        assert parsed["tasks"] == [{**_SECOND_Y, "remind_after": None}]

    def test_so_is_a_task_list_without_its_action(self):
        updates = [{"id": "g1", "status": "active"}]
        parsed = TaskParser.parse({"tasks": [dict(_SECOND_Y)], "goal_updates": updates})
        assert parsed["action"] == "dispatch"
        assert [t["tool"] for t in parsed["tasks"]] == ["send_input"]
        assert parsed["goal_updates"] == updates

    @pytest.mark.parametrize(
        "reply",
        [{"tool": "list-calendars", "params": {}}, {"output": "hi"}, {"tasks": []}],
    )
    def test_anything_less_is_still_unusable(self, reply):
        assert "error" in TaskParser.parse(reply)

    def test_it_is_sent_without_a_retry(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        app._dispatch_execute_tasks = AsyncMock()
        retry = AsyncMock(return_value={"action": "wait"})
        monkeypatch.setattr(root_actions, "ask_llm", retry)
        asyncio.run(app._act_on_root_response(dict(_SECOND_Y)))
        (call,) = app._dispatch_execute_tasks.await_args_list
        assert call.args[0][0]["tool"] == "send_input"
        retry.assert_not_awaited()


@pytest.mark.unit
class TestAStepNewsCameMeanwhile:
    """pacman's end came in while the model wrote a second "y" for it."""

    @pytest.fixture(autouse=True)
    def _sends(self, test_a):
        app = test_a[0]
        app._dispatch_execute_tasks = AsyncMock()

    def test_it_waits_for_the_turn_that_answers_the_news(self, test_a):
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [
                {"action": "dispatch", "tasks": [dict(_SECOND_Y)]},
                {"action": "respond", "output": "The update finished."},
            ]
            reminder = _signal(app, _remind(1))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(1, "200 pacman exited 0"))
            await asyncio.sleep(0.05)
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(reminder, result), 5)

        asyncio.run(run())
        app._dispatch_execute_tasks.assert_not_awaited()
        _, news = model.contexts
        assert "pacman exited 0" in news
        draft = news.split("DRAFT_NOT_SENT: ", 1)[1]
        assert "send_input" in draft and "pacman-Syu-7df0" in draft
        assert app.output_manager.said == ["The update finished."]

    def test_a_look_is_not_held(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        looked = AsyncMock()
        monkeypatch.setattr(root_actions, "_handle_search_tools", looked)

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [{"action": "search_tools", "capability": "calendar"}]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(4))
            await asyncio.sleep(0.05)
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(message, result), 5)

        asyncio.run(run())
        looked.assert_awaited_once()
        assert "DRAFT_NOT_SENT" not in model.contexts[1]

    def test_it_is_taken_when_the_news_needs_no_turn(self, test_a):
        """The turn read the result itself, so its EXIT is dropped unanswered:
        nothing stands against the step, and nothing else would move the
        request on."""
        app, update, outlook, model = test_a
        calendar = {"server": "m365", "tool": "get-calendar-view", "params": {}}

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [{"action": "dispatch", "tasks": [calendar]}]
            message = asyncio.create_task(_users_turn(app, model, outlook))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(4))
            await asyncio.sleep(0.05)
            turns.saw_results(app, [4])
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(message, result), 5)

        asyncio.run(run())
        assert len(model.contexts) == 1
        (call,) = app._dispatch_execute_tasks.await_args_list
        assert call.args[0][0]["tool"] == "get-calendar-view"

    def test_so_it_is_in_a_signals_turn(self, test_a):
        """The drain that held it runs it: it is not held a second time, and
        so not lost when the lane goes idle."""
        app, update, outlook, model = test_a

        async def run():
            model.gate, model.started = asyncio.Event(), asyncio.Event()
            model.replies = [{"action": "dispatch", "tasks": [dict(_SECOND_Y)]}]
            reminder = _signal(app, _remind(1))
            await asyncio.wait_for(model.started.wait(), 5)
            result = _signal(app, _exit(1))
            await asyncio.sleep(0.05)
            turns.saw_results(app, [1])
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(reminder, result), 5)

        asyncio.run(run())
        assert len(model.contexts) == 1
        app._dispatch_execute_tasks.assert_awaited_once()

    def test_without_news_it_is_taken_at_once(self, test_a):
        app, update, outlook, model = test_a
        model.replies = [{"action": "dispatch", "tasks": [dict(_SECOND_Y)]}]
        _answered(app, _remind(1))
        app._dispatch_execute_tasks.assert_awaited_once()


async def _card_for(app, goal_id):
    await app.confirmation.request_confirmation(
        request_id="c1",
        tasks=[_SECOND_Y],
        tools_needing_confirmation=[
            {"tool_name": f"{_SHELL}.send_input", "task": _SECOND_Y}
        ],
        approved_tasks=[],
        denied_tools=[],
        notification_silent=True,
        timeout=0,
        session_id=goal_id,
        fingerprint=dispatch_flow._batch_fingerprint([_SECOND_Y]),
    )


@pytest.mark.unit
class TestAReminderUnderItsCard:
    """Two reminder turns under the "y"'s card took 17 and 42 s, could say
    nothing that would be shown, and the Steam answer waited for the second."""

    def _run(self, app, card_for, *signals):
        async def run():
            await _card_for(app, card_for)
            for sig in signals:
                await asyncio.wait_for(_signal(app, sig), 5)

        asyncio.run(run())

    def test_it_does_not_reach_the_model(self, test_a):
        app, update, outlook, model = test_a
        self._run(app, update.id, _remind(1), _remind(1, "r2"))
        assert model.contexts == []
        assert app.output_manager.said == []

    def test_with_progress_messages_on_it_does(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", True)
        self._run(app, update.id, _remind(1))
        assert len(model.contexts) == 1

    def test_a_result_under_it_still_does(self, test_a):
        app, update, outlook, model = test_a
        self._run(app, update.id, _exit(1))
        (context,) = model.contexts
        assert "AWAITING_APPROVAL" in context

    def test_another_requests_card_keeps_nothing_away(self, test_a):
        app, update, outlook, model = test_a
        self._run(app, outlook.id, _remind(1))
        assert len(model.contexts) == 1


@pytest.mark.unit
class TestAnApprovalGoesOutAtOnce:
    """Test C (2026-12-12): the user approved the 10:00 event's card at
    11:15:15 while the turns of two other requests in the chat ran; it went
    out at 11:16:51, and its card stayed open on other screens until then."""

    @staticmethod
    async def _card(app, goal_id, approved=True):
        task = {"server": "m365", "tool": "create-calendar-event", "params": {}}
        await app.confirmation.request_confirmation(
            request_id="c1",
            tasks=[task],
            tools_needing_confirmation=[
                {"tool_name": "m365.create-calendar-event", "task": task, "params": {}}
            ],
            approved_tasks=[],
            denied_tools=[],
            notification_silent=True,
            timeout=0,
            session_id=goal_id,
        )
        return {"id": "c1", "approved": approved}

    def _while_another_turn_runs(self, app, goal, approved):
        sent = []

        async def send_tasks(tasks, session_id=None):
            sent.append((session_id, [t["tool"] for t in tasks]))
            return {"pids": [9]}

        app.dispatch.send_tasks = send_tasks
        before = []

        async def run():
            release, holding = asyncio.Event(), asyncio.Event()

            async def other():
                async with turns.turn(app, "other"):
                    holding.set()
                    await release.wait()

            running = asyncio.create_task(other())
            await holding.wait()
            decision = await self._card(app, goal.id, approved)
            answer = asyncio.create_task(
                root_handlers.on_confirmation_response(app, _LOG, decision)
            )
            await asyncio.sleep(0.05)
            before.extend(sent)
            release.set()
            await asyncio.gather(running, answer)

        asyncio.run(run())
        return before, sent

    def test_while_another_requests_turn_runs(self, test_a, monkeypatch):
        app, update, outlook, model = test_a
        monkeypatch.setattr(
            dispatch_flow, "refuse_approved", AsyncMock(return_value="")
        )
        before, _ = self._while_another_turn_runs(app, outlook, approved=True)
        assert before == [(outlook.id, ["create-calendar-event"])]
        assert app.goals.get_goal(outlook.id).task_pids[-1] == 9
        assert model.contexts == [], "nothing for the model to say"

    def test_a_refusal_still_waits_for_its_turn(self, test_a):
        app, update, outlook, model = test_a
        before, sent = self._while_another_turn_runs(app, outlook, approved=False)
        assert before == sent == []
        (context,) = model.contexts
        assert "USER_DENIAL" in context
