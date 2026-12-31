"""Stopping JARVIS's work in the current session (#270, decided 2026-10-24).

A stop (`/stop`, Esc on an empty input while JARVIS works, the phone's stop
button, the socket's `stop`) acts at once on the requests of the current
session: the model's turn in progress is cancelled and its answer dropped,
confirmations waiting are denied, reminders and timers are cancelled, and the
requests are closed. The tasks they started keep running, since a system
update killed mid-install can leave the machine unbootable; from then on
those tasks reach only the screen (their blocks, F4) and, when they end, one
line in the chat and the session. The model hears nothing from them,
reminders included.

`/stop all` (socket `stop_all`) also kills those tasks: what quitting does
already, without the exit and for this session only. When one of them runs a
package manager it asks once more first.

One task can be stopped too: `/stop <number>` (the number F4 shows), x in F4,
the phone's Stop on a task (socket `stop_task`). The task is killed, asking
once more first for a package manager, and the model hears nothing from it.
Its request is closed when nothing else of it is under way; otherwise its next
turn is told the user stopped the task, so the model does not run it again.

A task left running that stops at a question (its reminders show the same
output, ending in "[Y/n]" or the like) is told in one line, once until it
prints again: nobody else will ask the user (`waiting_line`).
"""

from __future__ import annotations

import asyncio
import re
import time
from logging import Logger
from typing import Any, Dict, List, Optional

from . import action_events
from . import turns as turns_
from .output_hooks import persist_assistant_turn

# Killing one of these mid-transaction can leave the system unbootable.
_PACKAGE_MANAGER = re.compile(
    r"(?:^|[\s;&|(/])(?:pacman|yay|paru|pamac|apt|apt-get|aptitude|dpkg|dnf|yum|"
    r"rpm|zypper|emerge|xbps-install|apk|flatpak|snap|nix-env|mkinitcpio|dkms)\b"
)
# How long a /stop all warning waits for the second /stop all.
STOP_ALL_CONFIRM_SECONDS = 15.0


def is_package_manager(text: str) -> bool:
    return bool(_PACKAGE_MANAGER.search(text or ""))


# --- which turn works for which request --------------------------------------


def claim_turn(app: Any, goal_id: Optional[str]) -> None:
    """Note that the running event task works for `goal_id`, so a stop can cancel it."""
    task = asyncio.current_task()
    if task is None or not goal_id:
        return
    turns = getattr(app, "_turn_goals", None)
    if turns is None:
        turns = app._turn_goals = {}
    if task not in turns:
        task.add_done_callback(lambda t: turns.pop(t, None))
    turns[task] = goal_id


# --- tasks of stopped requests -----------------------------------------------


def _detached(app: Any) -> Dict[Any, str]:
    """PID -> title of tasks left running by a stop."""
    detached = getattr(app, "_detached_tasks", None)
    if detached is None:
        detached = app._detached_tasks = {}
    return detached


def forget(app: Any, pids: Any) -> None:
    """A new task took these PIDs: dispatch counts from 1 again after a restart."""
    for pid in pids or ():
        _killed(app).discard(pid)
        _detached(app).pop(pid, None)
        _reminded(app).pop(pid, None)


def _reminded(app: Any) -> Dict[Any, tuple]:
    """PID -> (what a left-running task's last reminder showed, told of it)."""
    seen = getattr(app, "_detached_reminders", None)
    if seen is None:
        seen = app._detached_reminders = {}
    return seen


_RUNNING_FOR = re.compile(r"^Running for \d+s\s*")


def waiting_line(app: Any, pid: Any, title: str, signal: Dict[str, Any]) -> None:
    """Tell the user once that a task a stop left running waits at a question.

    Yakup, 2026-12-28: when pacman asks for a confirmation, the user is told;
    after a stop nothing else will, since the model hears nothing from such a
    task. A reminder that shows what the last one did means it has gone
    quiet. The stored line leaves the output out, which is the tool's (#165).
    """
    output = _RUNNING_FOR.sub("", action_events.signal_output(signal)[1])
    seen = _reminded(app)
    before = seen.get(pid)
    if before is None or before[0] != output:
        seen[pid] = (output, False)
        return
    if before[1]:
        return
    line = action_events.last_line(output)
    if not action_events.looks_like_a_question(line):
        return
    seen[pid] = (output, True)
    then = "Ask me to answer it, or /stop all to end it."
    app.output_manager.handle_response(
        {"output": f'{title} is waiting: "{line}". {then}'}
    )
    persist_assistant_turn(app, f"{title} is waiting for an answer. {then}")


def _killed(app: Any) -> set:
    """PIDs of killed tasks: an end that raced the kill must not reach the model.

    Kept until `forget`: a killed task can end twice, by its KILL (read from
    dispatch's window) and by an EXIT whose result was in flight at the kill.
    """
    killed = getattr(app, "_killed_tasks", None)
    if killed is None:
        killed = app._killed_tasks = set()
    return killed


def detached(app: Any, signal: Dict[str, Any], exit_data: Any = None) -> bool:
    """True when the signal belongs to a task a stop left running, or killed.

    Such a signal never reaches the model. The end of a task left running is
    told to the user in one line and saved to the session, so a later
    question can be answered; a killed task was told when it was stopped.
    """
    pid = signal.get("pid")
    if pid in _killed(app):
        return True
    tasks = _detached(app)
    if pid not in tasks:
        return False
    ended = exit_data if isinstance(exit_data, dict) else signal
    kind = str(ended.get("type") or "").upper()
    if kind == "REMIND":
        waiting_line(app, pid, tasks[pid], signal)
    elif kind in ("EXIT", "KILL", "TIMEOUT"):
        _reminded(app).pop(pid, None)
        title = tasks.pop(pid)
        status, _ = action_events.outcome(ended)
        word = {"ok": "finished", "stopped": "was stopped"}.get(status, "failed")
        text = f"{title} {word} (it kept running after the stop)."
        app.output_manager.handle_response({"output": text})
        persist_assistant_turn(app, text)
    return True


def _title(app: Any, pid: Any) -> str:
    """How a task reads to the user: its block's title and command."""
    record = next(
        (a for a in action_events.running(app) if a["id"] == f"tool:{pid}"), None
    )
    if record is None:
        server_tool = (getattr(app, "_pid_tools", None) or {}).get(pid)
        return f"{server_tool[1]} ({server_tool[0]})" if server_tool else f"task {pid}"
    detail = " ".join(record.get("detail", "").split())
    if len(detail) > 60:
        detail = detail[:59] + "…"
    return f"{record['title']}" + (f": {detail}" if detail else "")


# --- tasks a request leaves running when it ends -----------------------------

_LAST_LINE_CHARS = 160


def _last_line(output: str) -> str:
    lines = [" ".join(line.split()) for line in str(output or "").splitlines()]
    last = next((line for line in reversed(lines) if line), "")
    return last if len(last) <= _LAST_LINE_CHARS else last[: _LAST_LINE_CHARS - 1] + "…"


def left_running(app: Any, goal_ids: Any) -> tuple[str, str]:
    """What to tell the user of these requests' tasks that are still running.

    Returns (shown, stored): the stored text leaves out the tasks' output,
    which is the tool's text, not ours (#165). On 2026-12-05 JARVIS gave up
    on a removal while its pacman waited at "[Y/n]"; a task of an ended
    request is heard from again only when it ends, so that one held
    pacman's lock for five hours and nobody knew it was there.
    """
    goals = getattr(app, "goals", None)
    if goals is None:
        return "", ""
    pids: list = []
    for goal_id in goal_ids or ():
        goal = goals.get_goal(goal_id)
        for pid in getattr(goal, "task_pids", None) or ():
            if pid not in pids:
                pids.append(pid)
    gone = _killed(app) | set(_detached(app))
    open_ = {r["id"]: r for r in action_events.running(app)}
    shown, stored = [], []
    for pid in pids:
        record = open_.get(f"tool:{pid}")
        if record is None or pid in gone:
            continue
        line = f"{_title(app, pid)} is still running, though its request has ended."
        stored.append(line)
        last = _last_line(record.get("output", ""))
        shown.append(line + (f' Its last output: "{last}"' if last else ""))
    return "\n".join(shown), "\n".join(stored)


def tell_left_running(app: Any, goal_ids: Any) -> None:
    """Say which tasks of these requests, which have just ended, still run."""
    shown, stored = left_running(app, goal_ids)
    if shown:
        app.output_manager.handle_response({"output": shown})
        persist_assistant_turn(app, stored)


# --- the stop ----------------------------------------------------------------


def _session_goals(app: Any) -> list:
    sessions = getattr(app, "sessions", None)
    current = getattr(sessions, "current_id", None)
    goals = getattr(app, "goals", None)
    active = goals.get_active_goals() if goals is not None else []
    # A goal from before goals recorded their session counts as this one's.
    return [g for g in active if getattr(g, "chat_session", None) in (current, None)]


async def _running_pids(app: Any, goals: list) -> List[Any]:
    """PIDs of the goals' tasks that dispatch still runs."""
    pids = [pid for g in goals for pid in g.task_pids]
    finished = getattr(app, "_signal_ledger", (set(), {}))[0]
    dispatch = getattr(app, "dispatch", None)
    if getattr(dispatch, "is_connected", False):
        try:
            running = {
                t.get("pid")
                for t in await dispatch.get_task_status(tail=0)
                if t.get("state") == "running"
            }
            return [p for p in pids if p in running]
        except Exception:
            pass
    return [p for p in pids if p not in finished]


async def stop_session(app: Any, logger: Logger, *, kill: bool = False) -> str:
    """Stop the current session's requests; returns what to tell the user."""
    goals = _session_goals(app)
    goal_ids = {g.id for g in goals}
    pids = await _running_pids(app, goals)
    titles = {pid: _title(app, pid) for pid in pids}

    current = asyncio.current_task()
    turns = [
        t
        for t, goal_id in list((getattr(app, "_turn_goals", None) or {}).items())
        if goal_id in goal_ids and t is not current and not t.done()
    ]
    for turn in turns:
        turn.cancel()

    denied = turns_.close_cards(app, goal_ids, "denied", "Stopped.")
    # A stop also takes back what was allowed for this chat (#353).
    sessions = getattr(app, "sessions", None)
    forget = getattr(getattr(app, "confirmation", None), "forget_chat", None)
    if callable(forget) and sessions is not None:
        forget(getattr(sessions, "current_id", None))

    timers = [g.timer_pid for g in goals if g.timer_pid]
    dispatch = getattr(app, "dispatch", None)
    to_kill = timers + (pids if kill else [])
    if to_kill and getattr(dispatch, "is_connected", False):
        await dispatch.kill_tasks(to_kill)
    for pid in pids:
        if kill:
            _killed(app).add(pid)
        else:
            _detached(app)[pid] = titles[pid]
    if kill:
        action_events.stopped(app, pids, "Stopped by the user.")

    for goal in goals:
        app.goals.fail_goal(goal.id, "Stopped by the user")
    if goals:
        app.goals.dismiss_failed()

    logger.info(
        f"JARVIS: stopped {len(goals)} request(s): {len(turns)} turn(s) cancelled, "
        f"{denied} confirmation(s) denied, {len(pids)} task(s) "
        + ("killed" if kill else "left running")
    )
    if not goals and not turns:
        return "Nothing to stop."
    if not pids:
        return "Stopped."
    listing = "; ".join(titles[p] for p in pids)
    if kill:
        return f"Stopped, and ended: {listing}."
    return (
        f"Stopped. Still running in the background: {listing}. F4 shows "
        f"{'it' if len(pids) == 1 else 'them'}; /stop all ends "
        f"{'it' if len(pids) == 1 else 'them'}."
    )


async def handle_command(app: Any, logger: Logger, text: str) -> Optional[str]:
    """`/stop` or `/stop all`: the reply, or None when `text` is something else."""
    words = text.strip().lower().split()
    if not words or words[0] != "/stop":
        return None
    if len(words) == 2 and words[1].isdigit():
        return await stop_task(app, logger, int(words[1]))
    if words[1:] not in ([], ["all"]):
        return (
            "Usage: /stop, /stop all to end the running tasks too, or /stop "
            "<number> to end one task (F4 shows the numbers)."
        )
    if words[1:] == []:
        return await stop_session(app, logger)

    goals = _session_goals(app)
    pids = await _running_pids(app, goals)
    risky = [p for p in pids if is_package_manager(_title(app, p))]
    armed = getattr(app, "_stop_all_armed_at", None)
    now = time.monotonic()
    if risky and not (armed and now - armed < STOP_ALL_CONFIRM_SECONDS):
        app._stop_all_armed_at = now
        names = "; ".join(_title(app, p) for p in risky)
        return (
            f"{names} is installing or changing packages; ending it now can leave "
            f"the system broken. Send /stop all again within "
            f"{STOP_ALL_CONFIRM_SECONDS:.0f} s to end it anyway, or /stop to leave "
            "it running."
        )
    app._stop_all_armed_at = None
    return await stop_session(app, logger, kill=True)


# --- one task ----------------------------------------------------------------


def _in_flight(app: Any, goal: Any, running: List[Any], pending: List[Any]) -> bool:
    """True when the request has something under way besides its tasks."""
    from ..dispatch.goal_manager import GoalStatus
    from . import turns

    if any(p in running for p in goal.task_pids):
        return True
    if goal.timer_pid or turns.active(app, goal.id):
        return True
    under_way = (GoalStatus.PENDING, GoalStatus.ACTIVE, GoalStatus.DEFERRED)
    for cid in goal.child_goal_ids:
        child = app.goals.get_goal(cid)
        if child is not None and child.status in under_way:
            return True
    return any(item.get("session_id") == goal.id for item in pending)


def stopped_note(app: Any, goal_id: Optional[str]) -> str:
    """For a request's next turn: the tasks of it the user stopped since the last."""
    notes = getattr(app, "_stopped_notes", None) or {}
    titles = notes.pop(goal_id, None) if goal_id else None
    if not titles:
        return ""
    return (
        f"\nSTOPPED_BY_USER: the user stopped {'; '.join(titles)}. Do not run "
        f"{'it' if len(titles) == 1 else 'them'} again unless the user asks."
    )


async def stop_task(app: Any, logger: Logger, pid: int) -> str:
    """Kill one running task; returns what to tell the user."""
    dispatch = getattr(app, "dispatch", None)
    if not getattr(dispatch, "is_connected", False):
        return "Cannot reach the task runner (dispatch), so nothing was stopped."
    tasks = {
        t.get("pid"): t
        for t in await dispatch.get_task_status(tail=0)
        if t.get("state") == "running"
    }
    task = tasks.get(pid)
    if task is None:
        return f"No task {pid} is running (F4 shows what is)."
    if task.get("type") == "timer":
        return f"Task {pid} is a timer, not a task; /stop ends its request."
    title = _title(app, pid)

    armed = getattr(app, "_stop_task_armed", None)
    now = time.monotonic()
    if is_package_manager(title) and not (
        armed and armed[0] == pid and now - armed[1] < STOP_ALL_CONFIRM_SECONDS
    ):
        app._stop_task_armed = (pid, now)
        return (
            f"{title} is installing or changing packages; ending it now can leave "
            f"the system broken. Stop it again within "
            f"{STOP_ALL_CONFIRM_SECONDS:.0f} s to end it anyway."
        )
    app._stop_task_armed = None

    result = await dispatch.kill_tasks([pid])
    if isinstance(result, dict) and result.get("error"):
        return f"Could not stop {title}: {result['error']}"
    _killed(app).add(pid)
    _detached(app).pop(pid, None)
    action_events.stopped(app, [pid], "Stopped by the user.")

    goals = getattr(app, "goals", None)
    goal = goals.find_goal_by_task_pid(pid) if goals is not None else None
    closed = False
    if goal is not None:
        confirmation = getattr(app, "confirmation", None)
        pending = confirmation.list_pending() if confirmation is not None else []
        others = [p for p in tasks if p != pid]
        if _in_flight(app, goal, others, pending):
            notes = getattr(app, "_stopped_notes", None)
            if notes is None:
                notes = app._stopped_notes = {}
            notes.setdefault(goal.id, []).append(title)
        else:
            goals.fail_goal(goal.id, "Stopped by the user")
            goals.dismiss_failed()
            closed = True
    logger.info(
        f"JARVIS: stopped task {pid} ({title})"
        + (f"; closed goal [{goal.id}]" if closed else "")
    )
    text = f"Stopped {title}."
    persist_assistant_turn(app, text)
    return text
