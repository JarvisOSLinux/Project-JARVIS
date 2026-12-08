"""A request that ends while its task still runs says so (2026-12-05).

Yakup's first removal of the lib32 packages: pacman stopped at ":: Do you want
to remove these packages? [Y/n]", the model could not be reached, its two
send_input calls lacked a parameter, and the repeat guard ended the request at
18:04. A task of an ended request is heard from again only when it ends, so
pacman sat at its question for five hours holding its lock, and nobody was
told. The next removal failed with "unable to lock database", and the model
took eleven cards to find and stop the old pacman.
"""

import logging

import pytest

from jarvis.config import Config
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import action_events, dispatch_flow, goal_updates, stop
from jarvis.runtime.root_context import actions_in_this_chat, chat_actions

_LOG = logging.getLogger("test")
_SHELL = "com.github.yakupatahanov.jarvis-shell-system-mcp"
_QUESTION = ":: Do you want to remove these packages? [Y/n] "
_OUTPUT = (
    "dmcp: administrator password accepted, running as root\n"
    "checking dependencies...\n\nTotal Removed Size:  11.29 MiB\n\n" + _QUESTION
)


class _Output:
    def __init__(self):
        self.said = []

    def handle_response(self, response):
        self.said.append(response["output"])

    def emit_action(self, event):
        pass


class _Sessions:
    current_id = "s1"


class _App:
    def __init__(self, goals):
        self.goals = goals
        self.sessions = _Sessions()
        self.output_manager = _Output()
        self.dispatch = None
        self.mcp_dispatch_docs = {}


@pytest.fixture
def removal(tmp_path, monkeypatch):
    """The removal's request, its pacman job running and waiting at "[Y/n]"."""
    goals = GoalManager(archive_dir=str(tmp_path))
    goal = goals.add_goal("Remove these packages", chat_session="s1")
    goals.link_tasks(goal.id, [2])
    app = _App(goals)
    action_events.start(
        app,
        "tool",
        "run_job (jarvis-shell-system-mcp)",
        "pacman -Rns lib32-audit  (job pacman-Rns-d2f0)",
        action_id="tool:2",
        servers=[_SHELL],
    )
    action_events.update(app, "tool:2", _OUTPUT)
    stored = []
    for module in (stop, dispatch_flow):
        monkeypatch.setattr(
            module, "persist_assistant_turn", lambda app, text, **k: stored.append(text)
        )
    app.stored = stored
    return app, goal


@pytest.mark.unit
class TestTheUserIsTold:
    def test_giving_up_names_the_task_left_running(self, removal, monkeypatch):
        app, goal = removal
        monkeypatch.setattr(Config, "RESET_HISTORY_AFTER_RESPONSE", False)
        task = {"server": _SHELL, "tool": "send_input", "params": {"job": "x"}}
        dispatch_flow._short_circuit_repeat(
            app, _LOG, goal.id, [task], dispatch_flow._batch_fingerprint([task])
        )
        (shown,) = app.output_manager.said
        assert "I stopped retrying" in shown
        assert "pacman -Rns lib32-audit" in shown and "still running" in shown
        assert '"' + _QUESTION.strip() + '"' in shown, "what it waits on"

    def test_the_stored_line_holds_none_of_the_tools_words(self, removal, monkeypatch):
        app, goal = removal
        monkeypatch.setattr(Config, "RESET_HISTORY_AFTER_RESPONSE", False)
        task = {"server": _SHELL, "tool": "send_input", "params": {"job": "x"}}
        dispatch_flow._short_circuit_repeat(
            app, _LOG, goal.id, [task], dispatch_flow._batch_fingerprint([task])
        )
        (stored,) = app.stored
        assert "still running" in stored and "Do you want" not in stored

    def test_a_request_the_model_ends_names_it_too(self, removal):
        app, goal = removal
        goal_updates.apply_goal_updates(app, [{"id": goal.id, "status": "failed"}])
        (shown,) = app.output_manager.said
        assert "pacman -Rns lib32-audit" in shown and "still running" in shown

    def test_after_the_reply_when_the_caller_says(self, removal):
        app, goal = removal
        ended = goal_updates.apply_goal_updates(
            app, [{"id": goal.id, "status": "completed"}], tell=False
        )
        assert ended == [goal.id] and app.output_manager.said == []
        stop.tell_left_running(app, ended)
        assert len(app.output_manager.said) == 1

    def test_a_task_that_ended_is_not_named(self, removal):
        app, goal = removal
        action_events.end(app, "tool:2", "ok", "done")
        goal_updates.apply_goal_updates(app, [{"id": goal.id, "status": "completed"}])
        assert app.output_manager.said == []

    def test_a_task_the_user_stopped_is_not_named_again(self, removal):
        app, goal = removal
        stop._killed(app).add(2)
        goal_updates.apply_goal_updates(app, [{"id": goal.id, "status": "completed"}])
        assert app.output_manager.said == []

    def test_a_request_still_open_says_nothing(self, removal):
        app, goal = removal
        goal_updates.apply_goal_updates(
            app, [{"id": goal.id, "status": "active", "pids": [2]}]
        )
        assert app.output_manager.said == []


@pytest.mark.unit
class TestTheModelSeesIt:
    """Asked again, the model started the same pacman, which found the lock
    held; with the job in view it can answer or stop it instead."""

    def _blocks(self, app):
        class _Log:
            def read(self, session_id, limit):
                return []

        app.sessions.blocks = _Log()
        return chat_actions(app, "s1")

    def test_a_running_task_is_listed_as_still_running(self, removal):
        app, _ = removal
        text = self._blocks(app)
        assert "pacman -Rns lib32-audit" in text
        assert "→ still running" in text
        assert "output so far:" in text and "Do you want to remove" in text
        assert _SHELL in text, "the full server id, to call it by"

    def test_another_chats_task_is_not(self, removal):
        app, _ = removal
        app.sessions.current_id = "s2"
        app.sessions.blocks = None
        action_events.start(app, "tool", "run_job (other)", "sleep 9", "tool:5")
        app.sessions.current_id = "s1"
        assert "sleep 9" not in self._blocks(app)

    def test_it_is_kept_when_the_list_is_cut(self):
        finished = [
            {"kind": "tool", "title": f"t{i}", "status": "ok", "output": "x" * 400}
            for i in range(12)
        ]
        running = [{"kind": "tool", "title": "the job", "output": _QUESTION}]
        text = actions_in_this_chat(finished, running)
        assert "the job → still running" in text
        assert len(text) < 4500
