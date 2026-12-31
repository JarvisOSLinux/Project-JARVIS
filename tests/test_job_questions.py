"""A job's question reaches the user (Yakup, 2026-12-27/28).

"When pacman asks for a confirmation or any other form to fill, the user
should get notified." The send_input card read "y⏎ (job u)" and not what it
answered; and after a plain /stop, a task left running that stopped at
"[Y/n]" told nobody, since such a task reaches the model no more.
"""

import asyncio
import logging
from unittest.mock import Mock

import pytest

import jarvis.core.confirmation_manager as cm
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import action_events, dispatch_flow, stop

_LOG = logging.getLogger("test-job-questions")
_SHELL = "com.github.yakupatahanov.jarvis-shell-system-mcp"
_OTHER = "com.github.yakupatahanov.jarvis-shell-mcp"
_ASKED = ":: Proceed with installation? [Y/n]"


def _tail(text):
    return f"Running for 30s [hash=ab12] <ab12>{text}</ab12>"


_PACMAN = _tail(
    "resolving dependencies...\r\n\x1b[1;34m::\x1b[0;1m Proceed with installation? "
    "[Y/n] \x1b[0m"
)


class _Adapter:
    is_connected = True

    def __init__(self, tails):
        self.tails = tails
        self.status_calls = 0

    async def list_server_tools(self, server_id):
        return {
            "tools": [
                {"name": name, "inputSchema": {}}
                for name in ("run_job", "send_input", "kill_job", "execute_command")
            ]
        }

    async def get_server_manifest(self, server_id):
        return {
            "id": server_id,
            "trustStatus": "community",
            "tools": [
                {"name": "run_job", "threat_level": "dangerous"},
                {"name": "send_input", "threat_level": "dangerous"},
                {"name": "kill_job", "threat_level": "elevated"},
                {"name": "execute_command", "threat_level": "dangerous"},
            ],
        }

    async def get_task_status(self, tail=None):
        self.status_calls += 1
        if isinstance(self.tails, Exception):
            raise self.tails
        return [{"pid": pid, "tail": text} for pid, text in self.tails.items()]

    async def send_tasks(self, tasks, session_id=None):
        return {"output": "ok"}


class _Confirmation(ConfirmationManager):
    async def request_confirmation(self, *args, **kwargs):
        self.details = kwargs.get("tools_needing_confirmation")


@pytest.fixture
def card(monkeypatch, tmp_path):
    for cache in ("_THREAT_DECL_BY_SERVER", "_STATEFUL_BY_SERVER", "_ROOT_BY_SERVER"):
        monkeypatch.setattr(dispatch_flow, cache, {})
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "smart")

    async def installed(logger):
        return [{"id": _SHELL}, {"id": _OTHER}]

    monkeypatch.setattr(
        "jarvis.dispatch.dmcp_registry._local_installed_servers", installed
    )

    def make(task, tails=None, jobs=None, pid_tools=None, ended=(), goal_pids=()):
        app = type("App", (), {})()
        app.dispatch = _Adapter({7: _PACMAN} if tails is None else tails)
        app.confirmation = _Confirmation()
        app.goals = GoalManager(archive_dir=str(tmp_path))
        goal = app.goals.add_goal("Run the system update", chat_session="s1")
        app.goals.link_tasks(goal.id, list(goal_pids))
        app._running_jobs = (
            {"u": {"pid": 7, "server": _SHELL}} if jobs is None else jobs
        )
        app._pid_tools = pid_tools or {7: (_SHELL, "run_job")}
        app._signal_ledger = (set(ended), {})
        result = asyncio.run(
            dispatch_flow.dispatch_send(app, _LOG, [dict(task)], session_id=goal.id)
        )
        assert result.get("awaiting_confirmation") is True, result
        (detail,) = app.confirmation.details
        return cm.confirmation_line(detail), app

    return make


def _call(tool, server=_SHELL, **params):
    return {"server": server, "tool": tool, "params": params}


@pytest.mark.unit
class TestTheCardSaysWhatTheJobAsked:
    def test_a_send_input_card_shows_the_question(self, card):
        line, _ = card(_call("send_input", job="u", text="y"))
        assert f'job u last printed "{_ASKED}"' in line
        assert "\x1b" not in line and "resolving dependencies" not in line

    def test_any_call_into_the_job_shows_it(self, card):
        line, _ = card(_call("kill_job", job="u"))
        assert f'job u last printed "{_ASKED}"' in line

    def test_a_named_job_shows_its_line_even_when_it_asks_nothing(self, card):
        line, _ = card(
            _call("send_input", job="u", text="q"), tails={7: _tail("Downloading 3/12")}
        )
        assert 'job u last printed "Downloading 3/12"' in line

    def test_a_long_line_is_cut(self, card):
        line, _ = card(
            _call("send_input", job="u", text="y"), tails={7: _tail("x" * 500 + "?")}
        )
        assert "x" * 198 + "…" in line and "x" * 200 not in line

    def test_the_requests_one_running_task_when_it_asks(self, card):
        line, _ = card(
            _call("execute_command", command="answer"), jobs={}, goal_pids=[7]
        )
        assert f'the running run_job last printed "{_ASKED}"' in line

    def test_not_the_requests_task_when_it_asks_nothing(self, card):
        line, _ = card(
            _call("execute_command", command="ls"),
            jobs={},
            goal_pids=[7],
            tails={7: _tail("Downloading 3/12")},
        )
        assert "last printed" not in line

    def test_not_when_the_request_runs_two_tasks_there(self, card):
        line, _ = card(
            _call("execute_command", command="answer"),
            jobs={},
            goal_pids=[7, 8],
            pid_tools={7: (_SHELL, "run_job"), 8: (_SHELL, "run_job")},
            tails={7: _PACMAN, 8: _PACMAN},
        )
        assert "last printed" not in line

    def test_not_a_job_that_ended(self, card):
        line, app = card(_call("send_input", job="u", text="y"), ended=[7])
        assert "last printed" not in line
        assert app.dispatch.status_calls == 0

    def test_not_a_job_of_that_name_on_another_server(self, card):
        line, _ = card(_call("send_input", server=_OTHER, job="u", text="y"))
        assert "last printed" not in line

    def test_not_a_call_that_starts_the_job(self, card):
        line, _ = card(_call("run_job", job="u", command="pacman -Syu"))
        assert "last printed" not in line

    def test_a_status_that_fails_leaves_the_card_as_it_was(self, card):
        line, _ = card(
            _call("send_input", job="u", text="y"), tails=ConnectionError("gone")
        )
        assert "last printed" not in line


@pytest.fixture
def left_running(monkeypatch):
    stored = []
    monkeypatch.setattr(stop, "persist_assistant_turn", lambda app, t: stored.append(t))
    app = type("App", (), {})()
    app.output_manager = Mock()
    app._detached_tasks = {7: "pacman -Syu  (job u)"}

    def remind(text):
        return stop.detached(app, {"type": "REMIND", "pid": 7, "data": _tail(text)})

    def shown():
        return [
            c.args[0]["output"]
            for c in app.output_manager.handle_response.call_args_list
        ]

    return app, remind, shown, stored


_QUESTION = "resolving dependencies...\n:: Proceed with installation? [Y/n] "


@pytest.mark.unit
class TestATaskLeftRunningThatWaits:
    def test_it_is_told_once_it_has_gone_quiet_at_a_question(self, left_running):
        app, remind, shown, stored = left_running
        assert remind(_QUESTION) is True
        assert shown() == []
        remind(_QUESTION)
        assert shown() == [
            f'pacman -Syu  (job u) is waiting: "{_ASKED}". Ask me to answer it, '
            "or /stop all to end it."
        ]

    def test_the_stored_line_leaves_the_output_out(self, left_running):
        _, remind, _, stored = left_running
        remind(_QUESTION)
        remind(_QUESTION)
        assert stored == [
            "pacman -Syu  (job u) is waiting for an answer. Ask me to answer it, "
            "or /stop all to end it."
        ]

    def test_once_until_it_prints_again(self, left_running):
        _, remind, shown, _ = left_running
        for _ in range(4):
            remind(_QUESTION)
        assert len(shown()) == 1
        remind(_QUESTION + "y\nresolving...\n:: Replace foo with bar? [Y/n]")
        remind(_QUESTION + "y\nresolving...\n:: Replace foo with bar? [Y/n]")
        assert len(shown()) == 2
        assert ":: Replace foo with bar? [Y/n]" in shown()[1]

    def test_not_while_it_prints(self, left_running):
        _, remind, shown, _ = left_running
        for n in range(4):
            remind(
                f"downloading {n}/4\n:: Proceed? [Y/n]"
                if n == 3
                else f"downloading {n}/4"
            )
        assert shown() == []

    def test_not_when_it_went_quiet_at_no_question(self, left_running):
        _, remind, shown, _ = left_running
        remind("(3/12) installing linux-firmware")
        remind("(3/12) installing linux-firmware")
        assert shown() == []

    def test_its_end_is_still_told(self, left_running):
        app, remind, shown, _ = left_running
        remind(_QUESTION)
        remind(_QUESTION)
        stop.detached(
            app, {"type": "EXIT", "pid": 7, "data": "[hash=ab12] 200 <ab12>done</ab12>"}
        )
        assert (
            shown()[-1]
            == "pacman -Syu  (job u) finished (it kept running after the stop)."
        )
        assert 7 not in app._detached_reminders

    def test_a_task_nobody_stopped_is_not_touched(self, left_running):
        app, _, shown, _ = left_running
        assert (
            stop.detached(app, {"type": "REMIND", "pid": 9, "data": _tail(_QUESTION)})
            is False
        )
        assert (
            stop.detached(app, {"type": "REMIND", "pid": 9, "data": _tail(_QUESTION)})
            is False
        )
        assert shown() == []


@pytest.mark.unit
class TestLastLine:
    def test_escapes_and_redraws_are_gone(self):
        text = "50%\r\x1b[2K100%\n\x1b]0;title\x07\x1b[1mDone:\x1b[0m  ok\n\n"
        assert action_events.last_line(text) == "Done: ok"

    @pytest.mark.parametrize(
        "line, asks",
        [
            (":: Proceed with installation? [Y/n]", True),
            ("Remove 3 packages? [y/N]", True),
            ("Overwrite it (yes/no)", True),
            ("[sudo] password for yakup:", True),
            ("Enter a number (default=all):", True),
            ("Is this ok", False),
            ("(3/12) installing linux-firmware", False),
            ("", False),
        ],
    )
    def test_what_reads_as_a_question(self, line, asks):
        assert action_events.looks_like_a_question(line) is asks
