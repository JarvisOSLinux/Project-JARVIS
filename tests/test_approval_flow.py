"""An approval card waits for the user, and nothing piles up behind it.

Yakup's test of #358 (session c1aff128, 2026-11-30), "Use yay to remove
pfetch": the first call went to "jarvis-shell-mcp", a short name the model
read in the chat's action list, and the user approved a call that could
only answer "Server not found". A run_job without its required `job` was
approved and then refused by the server. Each turn planned again while a
card waited, so one request showed nine cards; approving the stale ones
half an hour later started the finished request again, and the last one's
result, with no request left, sent the model off to list the Steam library.
Three times one command went out as execute_command and run_job together,
two password popups for one step, and every approved card's desktop
notification stayed on screen.
"""

import asyncio
import logging
import signal
import time

import pytest

import jarvis.core.confirmation_manager as cm
from jarvis.config import Config
from jarvis.core.confirmation_manager import ConfirmationManager
from jarvis.dispatch.goal_manager import GoalManager
from jarvis.platform.linux import LinuxPlatform
from jarvis.runtime import (
    action_events,
    dispatch_flow,
    goal_updates,
    root_handlers,
    turns,
)
from jarvis.runtime.root_context import actions_in_this_chat

_LOG = logging.getLogger("test")
_SHELL = "com.github.yakupatahanov.jarvis-shell-mcp"


# --- the server a call names ------------------------------------------------


class _Output:
    def __init__(self):
        self.said = []
        self.actions = []

    def handle_response(self, response):
        self.said.append(response["output"])

    def emit_action(self, event):
        self.actions.append(event)


class _Blocks:
    def __init__(self):
        self.kept = []

    def append(self, session_id, block):
        self.kept.append(block)

    def read(self, session_id, limit):
        return self.kept[-limit:]


class _Sessions:
    current_id = "s1"

    def __init__(self):
        self.blocks = _Blocks()

    def load_summary(self):
        return ""


@pytest.mark.unit
class TestFullServerIds:
    def test_a_tool_block_keeps_the_full_id_for_the_action_list(self):
        app = type("App", (), {})()
        app.output_manager, app.sessions = _Output(), _Sessions()
        task = {"server": _SHELL, "tool": "execute_command", "params": {}}
        action_events.tools_started(app, [3], [task])
        action_events.end(app, "tool:3", "failed", "error: target not found")
        (kept,) = app.sessions.blocks.kept
        assert kept["title"] == "execute_command (jarvis-shell-mcp)", "the screen"
        listed = actions_in_this_chat(app.sessions.blocks.kept)
        assert f"execute_command ({_SHELL})" in listed
        assert "(jarvis-shell-mcp)" not in listed

    def test_an_older_block_drops_the_short_name(self):
        listed = actions_in_this_chat(
            [
                {
                    "kind": "confirm",
                    "title": "Confirm execute_command (jarvis-shell-mcp), "
                    "run_job (jarvis-shell-mcp)",
                    "detail": "execute_command (jarvis-shell-mcp): yay -R pfetch\n"
                    "run_job (jarvis-shell-mcp): yay -R pfetch",
                    "status": "denied",
                    "at": 1,
                }
            ]
        )
        assert "jarvis-shell-mcp" not in listed
        assert "Confirm execute_command, run_job: execute_command: yay" in listed


# --- calls that cannot work are not shown to the user -----------------------

_RUN_JOB_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string"},
        "job": {"type": "string", "description": "A name for the job."},
    },
    "required": ["command", "job"],
}


class _Adapter:
    is_connected = True

    def __init__(self):
        self.sent = None

    async def list_server_tools(self, server_id):
        if server_id != _SHELL:
            return {"error": f"Error: Server not found: {server_id}", "tools": []}
        return {
            "tools": [
                {"name": "execute_command", "inputSchema": {}},
                {"name": "run_job", "inputSchema": _RUN_JOB_SCHEMA},
            ]
        }

    async def get_server_manifest(self, server_id):
        if server_id != _SHELL:
            return {}
        return {
            "id": _SHELL,
            "trustStatus": "community",
            "tools": [
                {"name": "execute_command", "threat_level": "dangerous"},
                {"name": "run_job", "threat_level": "dangerous"},
            ],
        }

    async def send_tasks(self, tasks, session_id=None):
        self.sent = tasks
        return {"output": "ok"}


class _Confirmation(ConfirmationManager):
    def __init__(self):
        super().__init__()
        self.asked = None

    async def request_confirmation(self, *args, **kwargs):
        self.asked = kwargs.get("tasks")
        self.details = kwargs.get("tools_needing_confirmation")


@pytest.fixture
def send(monkeypatch):
    for cache in ("_THREAT_DECL_BY_SERVER", "_STATEFUL_BY_SERVER", "_ROOT_BY_SERVER"):
        monkeypatch.setattr(dispatch_flow, cache, {})
    monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(cm.Config, "CONFIRMATION_MODE", "smart")

    async def installed(logger):
        return [{"id": _SHELL}, {"id": "com.github.jarvisoslinux.mcp.steam"}]

    monkeypatch.setattr(
        "jarvis.dispatch.dmcp_registry._local_installed_servers", installed
    )

    def run(*tasks):
        app = type("App", (), {})()
        app.dispatch, app.confirmation = _Adapter(), _Confirmation()
        result = asyncio.run(dispatch_flow.dispatch_send(app, _LOG, list(tasks)))
        return app, result

    return run


def _shell(tool, server=_SHELL, **params):
    return {"server": server, "tool": tool, "params": params}


@pytest.mark.unit
class TestRefusedBeforeAsking:
    def test_a_server_id_dmcp_does_not_know(self, send):
        app, result = send(
            _shell("execute_command", "jarvis-shell-mcp", command="yay", args=["-R"])
        )
        assert "no installed server has the id 'jarvis-shell-mcp'" in result["error"]
        assert f"with that name: {_SHELL}" in result["error"]
        assert app.confirmation.asked is None, "the user was asked about it"
        assert app.dispatch.sent is None

    def test_an_unknown_name_with_no_near_match_points_to_search(self, send):
        _, result = send(_shell("execute_command", "pacman-helper", command="ls"))
        assert "search_tools" in result["error"]

    def test_a_required_parameter_left_out(self, send):
        app, result = send(_shell("run_job", command="yay -R --noconfirm pfetch"))
        assert f"{_SHELL}.run_job needs job (A name for the job.)" in result["error"]
        assert app.confirmation.asked is None
        assert app.dispatch.sent is None

    def test_an_optional_parameter_sent_as_false(self, send):
        # #349: "Expected string, received boolean", after the user approved.
        app, result = send(_shell("run_job", command="yay -R pfetch", job=False))
        assert "job: False is not of type 'string'" in result["error"]
        assert 'rather than send false, "" or null' in result["error"]
        assert app.confirmation.asked is None
        assert app.dispatch.sent is None

    def test_what_the_schema_allows_is_not_refused(self):
        schema = {
            "type": "object",
            "properties": {"mode": {"enum": ["a", "b"]}},
            "additionalProperties": False,
        }
        task = {"server": "s", "tool": "t", "params": {"mode": "a"}}
        assert dispatch_flow._bad_params(task, {"inputSchema": schema}) == ""
        task["params"] = {"mode": "c", "extra": 1}
        refused = dispatch_flow._bad_params(task, {"inputSchema": schema})
        assert "'extra' was unexpected" in refused
        assert "mode: 'c' is not one of ['a', 'b']" in refused

    def test_a_schema_that_does_not_read_refuses_nothing(self):
        task = {"server": "s", "tool": "t", "params": {"x": 1}}
        broken = {"inputSchema": {"type": "nonsense"}}
        assert dispatch_flow._bad_params(task, broken) == ""

    def test_a_call_with_everything_still_reaches_the_card(self, send):
        app, result = send(_shell("run_job", command="yay -R pfetch", job="rm"))
        assert result.get("awaiting_confirmation") is True
        assert app.confirmation.asked is not None

    def test_one_command_as_two_shell_tools_runs_once(self, send):
        app, _ = send(
            _shell(
                "execute_command", command="yay", args=["-R", "--noconfirm", "pfetch"]
            ),
            _shell("run_job", command="yay -R --noconfirm pfetch", job="remove"),
        )
        assert [t["tool"] for t in app.confirmation.asked] == ["execute_command"]

    def test_different_commands_both_run(self, send):
        app, _ = send(
            _shell("execute_command", command="yay", args=["-Qs", "pfetch"]),
            _shell("run_job", command="yay -R --noconfirm pfetch", job="remove"),
        )
        assert len(app.confirmation.asked) == 2


# --- a call the chat already made (#350) ---------------------------------------


@pytest.mark.unit
class TestDoneBefore:
    """Session 43940ebc: two calendar events created at 06:37 were asked for
    again at 07:22, twice each; the user caught it."""

    def _app(self, done):
        from jarvis.sessions.block_log import BlockLog

        app = type("App", (), {})()
        app.dispatch, app.confirmation = _Adapter(), _Confirmation()
        app.sessions = type("S", (), {"current_id": "s1", "blocks": BlockLog()})()
        for task, status in done:
            app.sessions.blocks.append(
                "s1",
                {
                    "kind": "tool",
                    "title": action_events.tool_title(task),
                    "detail": action_events.tool_detail(task["params"]),
                    "servers": [task["server"]],
                    "status": status,
                    "at": 1_700_000_000,
                },
            )
        return app

    def _send(self, app, task):
        return asyncio.run(dispatch_flow.dispatch_send(app, _LOG, [dict(task)]))

    def test_the_model_is_told_first_then_the_card_says_so(self, send):
        task = _shell("run_job", command="yay -S pfetch", job="add")
        app = self._app([(task, "ok")])
        first = self._send(app, task)
        assert first["error"].startswith("ALREADY_DONE: in this chat")
        assert app.confirmation.asked is None, "the user was asked first"
        second = self._send(app, task)
        assert second.get("awaiting_confirmation") is True
        (detail,) = app.confirmation.details
        assert "already done at" in cm.confirmation_line(detail)
        assert "approving does it again" in cm.describe_tool_call(detail)

    def test_a_call_that_failed_before_is_not_flagged(self, send):
        task = _shell("run_job", command="yay -S pfetch", job="add")
        app = self._app([(task, "failed")])
        assert self._send(app, task).get("awaiting_confirmation") is True

    def test_other_parameters_are_not_flagged(self, send):
        done = _shell("run_job", command="yay -S pfetch", job="add")
        app = self._app([(done, "ok")])
        other = _shell("run_job", command="yay -S fastfetch", job="add")
        assert self._send(app, other).get("awaiting_confirmation") is True


# --- what a card says about the calls around it (Tests B and C, 2026-12-12) ---

_M365 = "com.github.jarvisoslinux.mcp.microsoft-365"


class _Calendar(_Adapter):
    async def list_server_tools(self, server_id):
        if server_id != _M365:
            return await super().list_server_tools(server_id)
        return {"tools": [{"name": "create-calendar-event", "inputSchema": {}}]}

    async def get_server_manifest(self, server_id):
        if server_id != _M365:
            return await super().get_server_manifest(server_id)
        return {
            "id": _M365,
            "trustStatus": "community",
            "tools": [{"name": "create-calendar-event", "threat_level": "elevated"}],
        }


@pytest.mark.unit
class TestWhatTheCardSays:
    """Test B: `pacman -S --noconfirm htop-git` failed (an AUR package), and the
    card that followed read only `pacman -S --noconfirm htop`, another package;
    the user approved it. Test C: "move that to 11" came while the card
    creating the 10:00 event still waited; the second card read only
    create-calendar-event, and the calendar got two events."""

    _FAILED = "Error: dmcp invocation failed:\nerror: target not found: htop-git\n(exit code 1)"

    @pytest.fixture
    def app(self, tmp_path, send):
        from jarvis.sessions.block_log import BlockLog

        app = type("App", (), {})()
        app.dispatch, app.confirmation = _Calendar(), _Confirmation()
        app.goals = GoalManager(archive_dir=str(tmp_path))
        app.sessions = type("S", (), {"current_id": "s1", "blocks": BlockLog()})()
        return app

    @staticmethod
    def _ran(app, goal, pid, task, status, output="", at=None):
        app.goals.link_tasks(goal.id, [pid])
        at = time.time() if at is None else at
        app.sessions.blocks.append(
            goal.chat_session,
            {
                "id": f"tool:{pid}",
                "kind": "tool",
                "title": action_events.tool_title(task),
                "detail": action_events.tool_detail(task["params"]),
                "servers": [task["server"]],
                "status": status,
                "output": output,
                "started_at": at,
                "at": at,
            },
        )

    @staticmethod
    def _card(app, goal, task):
        result = asyncio.run(
            dispatch_flow.dispatch_send(app, _LOG, [dict(task)], session_id=goal.id)
        )
        assert result.get("awaiting_confirmation") is True, result
        (detail,) = app.confirmation.details
        return cm.confirmation_line(detail)

    def _htop(self, app):
        goal = app.goals.add_goal("Install htop-git with pacman", chat_session="s1")
        failed = _shell(
            "execute_command", command="pacman", args=["-S", "--noconfirm", "htop-git"]
        )
        self._ran(app, goal, 1, failed, "failed", self._FAILED)
        return goal, failed

    def test_a_call_after_a_failed_one_says_what_failed(self, app):
        goal, _ = self._htop(app)
        search = _shell("execute_command", command="pacman", args=["-Ss", "htop"])
        self._ran(app, goal, 2, search, "ok", "extra/htop 3.5.3-1")
        line = self._card(
            app,
            goal,
            _shell(
                "execute_command", command="pacman", args=["-S", "--noconfirm", "htop"]
            ),
        )
        assert line.endswith(
            "pacman -S --noconfirm htop  ⚠ after pacman -S --noconfirm htop-git "
            "failed: error: target not found: htop-git"
        )

    def test_the_same_call_again_says_when_it_failed(self, app):
        goal, failed = self._htop(app)
        line = self._card(app, goal, failed)
        assert "⚠ this call failed at " in line
        assert line.endswith(": error: target not found: htop-git")

    def test_another_requests_failure_is_not_on_it(self, app):
        other = app.goals.add_goal("Install fastfetch", chat_session="s1")
        self._htop(app)
        line = self._card(
            app, other, _shell("execute_command", command="pacman", args=["-S", "x"])
        )
        assert "⚠" not in line

    def test_a_failure_from_before_the_request_is_not_on_it(self, app):
        """dispatch numbers its tasks from 1 again after a restart."""
        goal = app.goals.add_goal("Install htop", chat_session="s1")
        failed = _shell("execute_command", command="pacman", args=["-S", "htop-git"])
        self._ran(app, goal, 1, failed, "failed", self._FAILED, at=goal.created_at - 60)
        assert "⚠" not in self._card(app, goal, failed)

    @staticmethod
    def _event(hour):
        return {
            "server": _M365,
            "tool": "create-calendar-event",
            "params": {"subject": "Read the release", "start": f"2026-12-13T{hour}:00"},
        }

    def _first_card_waits(self, app, chat="s1"):
        first = app.goals.add_goal(
            "put an event on my calendar at 10", chat_session=chat
        )
        self._card(app, first, self._event(10))
        (detail,) = app.confirmation.details
        app.confirmation.list_pending = lambda: [
            {
                "id": "c1",
                "tool_names": [detail["tool_name"]],
                "tool_lines": [cm.confirmation_line(detail)],
                "chat_session": chat,
            }
        ]

    def test_a_card_for_the_same_tool_waiting_in_the_chat_is_named(self, app):
        self._first_card_waits(app)
        move = app.goals.add_goal("Actually, move that to 11.", chat_session="s1")
        line = self._card(app, move, self._event(11))
        assert line.endswith(
            "start=2026-12-13T11:00  ⚠ another card for create-calendar-event "
            "(microsoft-365) still waits: subject=Read the release, "
            "start=2026-12-13T10:00"
        )

    def test_a_card_in_another_chat_is_not_named(self, app):
        self._first_card_waits(app, chat="s2")
        move = app.goals.add_goal("move that to 11", chat_session="s1")
        assert "⚠" not in self._card(app, move, self._event(11))

    def test_a_card_for_another_tool_is_not_named(self, app):
        self._first_card_waits(app)
        other = app.goals.add_goal("remove pfetch", chat_session="s1")
        line = self._card(
            app, other, _shell("execute_command", command="yay", args=["-R", "pfetch"])
        )
        assert "⚠" not in line


# --- one waiting card per request ---------------------------------------------


class _App:
    def __init__(self, goals):
        self.goals = goals
        self.llm = object()
        self.sessions = _Sessions()
        self.output_manager = _Output()
        self.confirmation = ConfirmationManager()
        self.acted = []
        self.only_speak = []

    async def _act_on_root_response(self, response):
        self.acted.append(response)
        self.only_speak.append(turns.may_only_speak())


class _Model:
    def __init__(self):
        self.contexts = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.started = asyncio.Event()

    async def ask(self, app, logger, context, skip_if=None, **kwargs):
        if skip_if is not None and skip_if():
            return None
        self.contexts.append(context)
        self.started.set()
        await self.gate.wait()
        return {"action": "respond", "output": "ok"}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    goals = GoalManager(archive_dir=str(tmp_path))
    model = _Model()
    monkeypatch.setattr(root_handlers, "ask_llm", model.ask)
    monkeypatch.setattr(root_handlers, "emit_activity", lambda *a, **k: None)
    monkeypatch.setattr(root_handlers, "build_root_context", lambda *a, **k: "ROOT")
    saved = []
    monkeypatch.setattr(
        root_handlers, "persist_assistant_turn", lambda app, text: saved.append(text)
    )
    monkeypatch.setattr(turns, "COALESCE_SECONDS", 0.05)
    resumed = []

    async def resume(app, logger, pending):
        resumed.append(pending.request_id)

    monkeypatch.setattr(root_handlers, "_resume_after_confirmation", resume)
    app = _App(goals)
    app.saved, app.resumed = saved, resumed
    return app, goals, model


async def _card(app, goal_id, request_id="c1"):
    task = _shell("execute_command", command="yay", args=["-R", "pfetch"])
    await app.confirmation.request_confirmation(
        request_id=request_id,
        tasks=[task],
        tools_needing_confirmation=[
            {"tool_name": f"{_SHELL}.execute_command", "task": task, "params": {}}
        ],
        approved_tasks=[],
        denied_tools=[],
        notification_silent=True,
        timeout=0,
        session_id=goal_id,
    )
    action_events.start(
        app, "confirm", "Confirm execute_command", action_id=f"confirm:{request_id}"
    )


def _exit(pid, out="200 done"):
    return {"type": "EXIT", "pid": pid, "data": out, "timestamp": f"e{pid}"}


def _signal(app, sig):
    return root_handlers.on_dispatch_signal(app, _LOG, dict(sig))


@pytest.mark.unit
class TestOneCardAtATime:
    def test_a_result_under_the_card_gets_a_turn_that_may_only_speak(self, flow):
        """Yakup, 2026-12-01: signals keep coming, and nothing is sent under a card."""
        app, goals, model = flow
        goal = goals.add_goal("Use yay to remove pfetch", chat_session="s1")
        goals.link_tasks(goal.id, [3, 4])

        async def run():
            await _card(app, goal.id)
            await _signal(app, _exit(3, "500 error: target not found: pfetch"))
            await root_handlers.on_confirmation_response(
                app, _LOG, {"id": "c1", "approved": True}
            )

        asyncio.run(run())
        assert app.resumed == ["c1"]
        (context,) = model.contexts
        assert "target not found: pfetch" in context, "told at once"
        assert "AWAITING_APPROVAL" in context
        assert app.only_speak == [True], "and not again once decided"

    def test_a_result_already_queued_cannot_ask_again_once_a_card_appears(self, flow):
        """04:19:09: pid 4's turn showed a card, then pid 3's queued turn showed another."""
        app, goals, model = flow
        goal = goals.add_goal("Use yay to remove pfetch", chat_session="s1")
        goals.link_tasks(goal.id, [3, 4])

        async def run():
            model.gate.clear()
            first = asyncio.create_task(_signal(app, _exit(4, "500 Invalid job name")))
            await asyncio.wait_for(model.started.wait(), 5)
            second = asyncio.create_task(_signal(app, _exit(3, "500 not found")))
            await asyncio.sleep(0.1)
            await _card(app, goal.id)
            model.gate.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)

        asyncio.run(run())
        assert len(model.contexts) == 2
        assert "AWAITING_APPROVAL" in model.contexts[1]
        assert app.only_speak == [False, True]

    def test_a_plain_reminder_gets_a_turn_that_may_only_speak(self, flow, monkeypatch):
        """With progress messages on; off, it does not reach the model at all
        (`TestAReminderUnderItsCard` in test_one_turn_at_a_time.py)."""
        monkeypatch.setattr(Config, "PROGRESS_MESSAGES", True)
        app, goals, model = flow
        goal = goals.add_goal("update", chat_session="s1")
        goals.link_tasks(goal.id, [5])

        async def run():
            await _card(app, goal.id)
            await _signal(
                app, {"type": "REMIND", "pid": 5, "data": "Running", "timestamp": "r"}
            )

        asyncio.run(run())
        (context,) = model.contexts
        assert "AWAITING_APPROVAL" in context
        assert app.only_speak == [True]

    def test_a_request_that_ends_closes_its_card(self, flow):
        app, goals, _ = flow
        goal = goals.add_goal("Use yay to remove pfetch", chat_session="s1")

        async def run():
            await _card(app, goal.id)
            turns.ended_under_card(app, goal.id, ["yay -R pfetch"])
            goal_updates.apply_goal_updates(
                app, [{"id": goal.id, "status": "failed", "result": "not installed"}]
            )

        asyncio.run(run())
        assert app.confirmation.list_pending() == []
        assert turns.take_ended_under_card(app, goal.id) == []
        (ended,) = [a for a in app.output_manager.actions if a["phase"] == "end"]
        assert ended["id"] == "confirm:c1" and ended["status"] == "stopped"

    def test_a_dispatch_reply_does_not_end_its_own_request(self, flow):
        app, goals, _ = flow
        older = goals.add_goal("check the weather", chat_session="s1")
        sending = goals.add_goal("run uname", chat_session="s1")
        kept = goal_updates.open_while_sending(
            app,
            [
                {"id": sending.id, "status": "completed"},
                {"id": older.id, "status": "completed"},
                {"id": sending.id, "status": "active", "pids": [1]},
            ],
        )
        assert {"id": sending.id, "status": "completed"} not in kept
        assert {"id": older.id, "status": "completed"} in kept, "another may end"
        assert {"id": sending.id, "status": "active", "pids": [1]} in kept


# --- a result no request waits for --------------------------------------------


@pytest.mark.unit
class TestNoRequestLeft:
    def test_a_sent_task_with_no_request_gets_one_line(self, flow):
        app, _, model = flow
        app._pid_tools = {12: (_SHELL, "execute_command")}
        app.sessions.blocks.kept.append(
            {
                "id": "tool:12",
                "title": "execute_command (jarvis-shell-mcp)",
                "detail": "yay -R --noconfirm pfetch-rs",
            }
        )
        asyncio.run(_signal(app, _exit(12, "500 error: target not found")))
        assert model.contexts == [], "04:54: the model listed the Steam library"
        (said,) = app.output_manager.said
        assert said == (
            "execute_command (jarvis-shell-mcp): yay -R --noconfirm pfetch-rs "
            "failed after its request had ended."
        )
        assert app.saved == [said]
        assert 12 not in app._pid_tools

    def test_a_task_of_a_finished_request_gets_one_line(self, flow):
        app, goals, model = flow
        goal = goals.add_goal("Use yay to remove pfetch", chat_session="s1")
        goals.link_tasks(goal.id, [8])
        goals.fail_goal(goal.id, "pfetch not installed")
        app._pid_tools = {8: (_SHELL, "execute_command")}
        asyncio.run(_signal(app, _exit(8)))
        assert model.contexts == []
        assert app.output_manager.said[0].endswith(
            "finished after its request had ended."
        )

    def test_a_timer_with_no_request_still_gets_a_turn(self, flow):
        app, _, model = flow
        app._pid_tools = {}
        asyncio.run(_signal(app, _exit(30, "200 timer fired")))
        assert len(model.contexts) == 1


# --- the desktop notification -------------------------------------------------


@pytest.mark.unit
def test_deciding_elsewhere_closes_the_desktop_notification(monkeypatch):
    manager = ConfirmationManager()
    manager._has_desktop_notifications = lambda: True
    shown = asyncio.Event()

    async def notify(request_id, tool_lines, timeout):
        shown.set()
        await asyncio.sleep(60)

    manager._notify_desktop = notify

    async def run():
        task = _shell("execute_command", command="ls")
        await manager.request_confirmation(
            request_id="c1",
            tasks=[task],
            tools_needing_confirmation=[{"tool_name": "x", "task": task, "params": {}}],
            approved_tasks=[],
            denied_tools=[],
            timeout=0,
        )
        await asyncio.wait_for(shown.wait(), 5)
        toast = manager._desktop_tasks["c1"]
        manager.resolve({"id": "c1", "approved": True})
        await asyncio.sleep(0)
        return toast

    toast = asyncio.run(run())
    assert toast.cancelled()


@pytest.mark.unit
def test_a_cancelled_notify_send_is_interrupted_so_it_closes(monkeypatch):
    signals = []

    class _Proc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(60)

        def send_signal(self, sig):
            signals.append(sig)

        async def wait(self):
            return 0

        def kill(self):
            signals.append("kill")

    async def spawn(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def run():
        task = asyncio.create_task(
            LinuxPlatform.send_desktop_notification(None, "t", "b", 0)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert signals == [signal.SIGINT], "a kill would leave it on screen"
