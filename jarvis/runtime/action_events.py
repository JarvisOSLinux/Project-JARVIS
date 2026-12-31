"""What JARVIS does, as events a front end can draw as blocks (#271).

Each action starts and ends; a long tool run may report output in between.
Events are plain dicts, meant for the TUI and for socket clients alike (#267):

    {"type": "action", "phase": "start", "id": "tool:4211", "kind": "tool",
     "title": "execute_command (shell)", "detail": "pacman -Syu", "at": …}
    {"type": "action", "phase": "update", "id": "tool:4211", "output": "…", "at": …}
    {"type": "action", "phase": "end", "id": "tool:4211", "status": "ok",
     "output": "…", "at": …}

Statuses at the end: ok, failed, stopped, waiting (a setup the user has to
fill in), approved, denied. Only an action that started can update or end, so
a timer's signal, or a confirmation restored after a restart, shows nothing.

A finished action is kept with the session it started in (sessions/block_log.py),
so a chat opened again shows its blocks where they were.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Dict, List, Optional

# A block shows the end of a long output: a package upgrade's last lines say
# whether it worked.
MAX_OUTPUT_CHARS = 20_000
MAX_DETAIL_CHARS = 2_000
# A session's history carries up to 200 blocks in one message.
KEPT_OUTPUT_CHARS = 8_000

_STATUS_OF_SIGNAL = {"KILL": "stopped", "TIMEOUT": "failed"}
_CODE = re.compile(r"^\s*(\d{3})\b\s*")
_HASH = re.compile(r"\[hash=([0-9a-fA-F]+)\]\s*")


def _open(app: Any) -> Dict[str, Dict[str, Any]]:
    actions = getattr(app, "_open_actions", None)
    if actions is None:
        actions = app._open_actions = {}
    return actions


def _emit(app: Any, event: Dict[str, Any]) -> None:
    manager = getattr(app, "output_manager", None)
    emit = getattr(manager, "emit_action", None)
    if emit is not None:
        emit(event)


def clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """The end of `text`, saying how much was left out."""
    if len(text) <= limit:
        return text
    return f"… ({len(text) - limit:,} earlier characters not shown)\n" + text[-limit:]


def start(
    app: Any,
    kind: str,
    title: str,
    detail: str = "",
    action_id: Optional[str] = None,
    servers: Optional[List[str]] = None,
) -> str:
    """Announce an action; returns its id for `update` and `end`.

    `servers` are the full ids of the servers a tool run or a confirmation
    names. The title shows them short, and the model copied the short one
    as a server id ("Server not found: jarvis-shell-mcp", 2026-11-30), so
    the kept block carries the full ones for ACTIONS_IN_THIS_CHAT.
    """
    action_id = action_id or f"{kind}:{uuid.uuid4().hex[:8]}"
    record = {
        "id": action_id,
        "kind": kind,
        "title": title,
        "detail": clip(detail, MAX_DETAIL_CHARS),
        "at": time.time(),
    }
    _open(app)[action_id] = {
        **record,
        "session_id": _session_id(app),
        "output": "",
        "servers": [s for s in servers or () if isinstance(s, str) and s],
    }
    _emit(app, {"type": "action", "phase": "start", **record})
    return action_id


def _session_id(app: Any) -> Optional[str]:
    return getattr(getattr(app, "sessions", None), "current_id", None)


def update(app: Any, action_id: str, output: str) -> None:
    """Output so far from an action that is still running."""
    record = _open(app).get(action_id)
    if record is None or not output:
        return
    record["output"] = clip(output)
    _emit(
        app,
        {
            "type": "action",
            "phase": "update",
            "id": action_id,
            "output": record["output"],
            "at": time.time(),
        },
    )


def end(app: Any, action_id: str, status: str = "ok", output: str = "") -> None:
    """Close an action with its outcome."""
    record = _open(app).pop(action_id, None)
    if record is None:
        return
    ended = time.time()
    _emit(
        app,
        {
            "type": "action",
            "phase": "end",
            "id": action_id,
            "kind": record["kind"],
            "status": status,
            "output": clip(output),
            "at": ended,
            "started_at": record["at"],
        },
    )
    _keep(app, record, status, output, ended)


def _keep(app: Any, record: Dict[str, Any], status: str, output: str, ended: float):
    sessions = getattr(app, "sessions", None)
    blocks = getattr(sessions, "blocks", None)
    if blocks is None or not record.get("session_id"):
        return
    kept = {
        "id": record["id"],
        "kind": record["kind"],
        "title": record["title"],
        "detail": record["detail"],
        "status": status,
        "output": clip(output, KEPT_OUTPUT_CHARS),
        "started_at": record["at"],
        "at": ended,
    }
    if record.get("servers"):
        kept["servers"] = record["servers"]
    blocks.append(record["session_id"], kept)


def history(app: Any, session_id: str, limit: int) -> List[Dict[str, Any]]:
    """A session's blocks for its history, oldest first: kept, then still running.

    A running one has status "running" and its output so far; its next update
    or end, sent live, finds it by id.
    """
    sessions = getattr(app, "sessions", None)
    blocks = getattr(sessions, "blocks", None)
    kept = blocks.read(session_id, limit) if blocks is not None else []
    for record in running(app):
        if record.get("session_id") == session_id:
            kept.append(
                {
                    "id": record["id"],
                    "kind": record["kind"],
                    "title": record["title"],
                    "detail": record["detail"],
                    "status": "running",
                    "output": clip(record.get("output") or "", KEPT_OUTPUT_CHARS),
                    "started_at": record["at"],
                }
            )
    return kept[-limit:]


def stopped(app: Any, pids: Any, why: str = "Stopped.") -> None:
    """Close the blocks of tasks just killed.

    dispatch records a KILL in its signal window but never pushes one, so
    the block of a killed task stayed open: "1 task still running" under the
    chat while F4 showed nothing.
    """
    for pid in pids or ():
        end(app, f"tool:{pid}", "stopped", why)


def running(app: Any) -> List[Dict[str, Any]]:
    """Actions that have started and not ended, oldest first."""
    return sorted(_open(app).values(), key=lambda r: r["at"])


def short_server(server_id: Any) -> str:
    """The readable end of a server id: com.github.x.jarvis-shell-mcp -> jarvis-shell-mcp."""
    return str(server_id or "?").rsplit(".", 1)[-1]


def tool_title(task: Any) -> str:
    """`execute_command (jarvis-shell-mcp)` for a task dict."""
    if not isinstance(task, dict):
        return "?"
    return f"{task.get('tool', '?')} ({short_server(task.get('server'))})"


def _shell_result(text: str) -> tuple:
    """(prefix, payload) of a shell server's JSON answer in `text`, else None."""
    stripped = text.strip()
    # A failed call arrives as "Error: dmcp invocation failed: {…}".
    start = stripped.find("{")
    if start == -1:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(stripped[start:])
    except ValueError:
        return None
    if not isinstance(data, dict) or not {"stdout", "stderr", "transcript"} & (
        data.keys()
    ):
        return None
    return stripped[:start].strip(), data


def silent_exit(text: str) -> Optional[int]:
    """The exit code of a command that ran, printed nothing and exited
    non-zero, else None. Its code is its answer: `pacman -Qu` and `grep` exit
    1 when they find nothing, `checkupdates` 2 when nothing needs updating
    (2026-11-12: "pacman -Qu" read as a failure, the model retried it)."""
    found = _shell_result(text)
    if found is None:
        return None
    data = found[1]
    code = data.get("exit_code")
    if not isinstance(code, int) or isinstance(code, bool) or code <= 0:
        return None
    printed = any(
        str(data.get(k) or "").strip() for k in ("stdout", "stderr", "transcript")
    )
    return None if printed or data.get("needs_input") else code


def command_note(signal: Dict[str, Any]) -> str:
    """A line for the model when a finished command exited non-zero silently."""
    if str(signal.get("type") or "").upper() != "EXIT":
        return ""
    code = silent_exit(signal_output(signal)[1])
    if code is None:
        return ""
    return (
        f"COMMAND_RESULT: the command ran, printed nothing and exited {code}. "
        "That exit code is the command's own answer, not a broken tool: "
        "pacman -Qu and grep exit 1 when they find nothing, checkupdates exits 2 "
        "when there are no updates. Tell the user what it means; do not run the "
        "same command again."
    )


def readable(text: str) -> tuple:
    """(text, failed) for a tool's output: a shell result as what it printed.

    Shell servers answer with JSON ({"stdout", "stderr", "exit_code"}, or a
    job's "transcript"), so a package upgrade read as one line of escaped
    newlines. A non-zero exit or `success: false` is a failure even though
    the call itself succeeded.
    """
    found = _shell_result(text)
    if found is None:
        return text, False
    prefix, data = found
    code = data.get("exit_code")
    parts = [
        prefix,
        str(data.get("stdout") or "").rstrip(),
        str(data.get("stderr") or "").rstrip(),
        str(data.get("transcript") or "").rstrip(),
        f"(exit code {code})" if code not in (None, 0) else "",
    ]
    failed = data.get("success") is False or code not in (None, 0)
    return "\n".join(p for p in parts if p), failed


def tool_detail(params: Any) -> str:
    """A tool's parameters as one readable line: a shell command or script as typed."""
    if not isinstance(params, dict) or not params:
        return ""
    options = []
    if params.get("job"):
        options.append(f"job {params['job']}")
    if params.get("cwd"):
        options.append(f"in {params['cwd']}")
    if params.get("timeout"):
        options.append(f"timeout {params['timeout']}s")
    suffix = f"  ({', '.join(options)})" if options else ""
    command = params.get("command")
    if isinstance(command, str) and set(params) <= {
        "command",
        "args",
        "cwd",
        "timeout",
        "job",
    }:
        args = params.get("args") or []
        if isinstance(args, list):
            return " ".join([command, *(str(a) for a in args)]) + suffix
    script = params.get("script")
    if isinstance(script, str) and set(params) <= {"script", "cwd", "timeout"}:
        return script.strip() + suffix
    # send_input: what was typed into a job, Enter shown as ⏎.
    text = params.get("text")
    if isinstance(text, str) and params.get("job") and set(params) <= {"job", "text"}:
        return text.replace("\r\n", "⏎").replace("\n", "⏎") + suffix
    try:
        return json.dumps(params, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(params)


def tools_started(app: Any, pids: list, tasks: list) -> None:
    """One tool block per dispatched task.

    Paired like dispatch_flow.note_dispatched_tools: this batch's INITs are
    the newest, so the trailing len(tasks) PIDs belong to these tasks in order.
    """
    if not pids or not tasks or len(pids) < len(tasks):
        return
    for pid, task in zip(pids[-len(tasks) :], tasks):
        if not isinstance(task, dict):
            continue
        start(
            app,
            "tool",
            tool_title(task),
            tool_detail(task.get("params")),
            action_id=f"tool:{pid}",
            servers=[task.get("server")],
        )


# A terminal's escape sequences: CSI (colours, cursor moves), OSC (titles,
# links) and the two-byte ones.
_ESCAPES = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
# A choice in brackets at the end of a line: [Y/n], [y/N], [Yes/No], (yes/no).
_CHOICES = re.compile(r"(\[[A-Za-z]+(?:/[A-Za-z]+)+\]|\((?:yes/no|y/n)\))$", re.I)


def last_line(output: Any, limit: int = 200) -> str:
    """The last line a task printed, as its terminal shows it.

    Escape sequences go, a line a progress bar redrew with a carriage return
    keeps its last state (``splitlines`` splits there), and spaces collapse.
    """
    for raw in reversed(str(output or "").splitlines()):
        line = " ".join(_ESCAPES.sub("", raw).split())
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def looks_like_a_question(line: Any) -> bool:
    """Whether a task's last line reads as a prompt that waits for an answer.

    A choice in brackets ("[Y/n]"), a question mark, or a colon at the end
    (a password, a number to pick). Read only when the task has gone quiet,
    so a line of a log that happens to end in a colon costs one sentence.
    """
    line = str(line or "").rstrip()
    return bool(line) and (bool(_CHOICES.search(line)) or line.endswith(("?", ":")))


def signal_output(signal: Dict[str, Any]) -> tuple:
    """(status code or None, readable text) from a dispatch signal's body.

    dispatch writes "[hash=H] 200 <H>output</H>" on EXIT and "Running for 30s
    [hash=H] <H>tail</H>" on REMIND; the wrapper is for the model, not for the
    reader. Output whose wrapper failed verification keeps its warning mark.
    """
    body = signal.get("data")
    if not isinstance(body, str):
        body = signal.get("message")
    if not isinstance(body, str):
        return None, ""
    if signal.get("_boundary_verified") is False:
        return None, body.strip()
    found = _HASH.search(body)
    code = None
    if found:
        nonce = found.group(1)
        rest = body[found.end() :]
        coded = _CODE.match(rest)
        if coded:
            code, rest = coded.group(1), rest[coded.end() :]
        opened, closed = rest.find(f"<{nonce}>"), rest.rfind(f"</{nonce}>")
        if opened != -1 and closed > opened:
            return code, rest[opened + len(nonce) + 2 : closed].strip()
        return code, rest.strip()
    coded = _CODE.match(body)
    if coded:
        return coded.group(1), body[coded.end() :].strip()
    return None, body.strip()


def on_signal(app: Any, signal: Dict[str, Any], exit_data: Any = None) -> None:
    """Close or update the tool block a dispatch signal belongs to."""
    if isinstance(exit_data, dict):
        signal = exit_data
    kind = str(signal.get("type") or "").upper()
    action_id = f"tool:{signal.get('pid')}"
    if kind == "REMIND":
        update(app, action_id, signal_output(signal)[1])
        return
    if kind not in ("EXIT", "KILL", "TIMEOUT"):
        return
    end(app, action_id, *outcome(signal))


def outcome(signal: Dict[str, Any]) -> tuple:
    """(status, readable output) of a task's EXIT, KILL or TIMEOUT."""
    kind = str(signal.get("type") or "").upper()
    code, text = signal_output(signal)
    silent = silent_exit(text) if kind == "EXIT" else None
    if silent is not None:
        return "exited", f"Printed nothing; exit code {silent}."
    text, failed = readable(text)
    status = _STATUS_OF_SIGNAL.get(kind) or (
        "ok" if code == "200" and not failed else "failed"
    )
    return status, text
