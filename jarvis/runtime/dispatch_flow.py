"""Dispatch-mode orchestration helpers."""

from __future__ import annotations

import json
import os
import re
import shlex
import time
import uuid
from logging import Logger
from typing import Any, Iterator, Optional

import jsonschema

from ..config import Config
from ..core import user_hooks
from ..core.command_parser import VALID_ACTIONS
from ..core.threat_level import ThreatLevel, classify
from . import action_events, turns
from .goal_updates import ENDED_CARD
from .llm_bridge import ask_llm
from .output_hooks import emit_activity, persist_assistant_turn
from .root_context import (
    build_root_context,
    compact_payload_for_llm,
    format_server_docs,
    installed_manifests,
)

# Signal window text line: "[14:11:04] PID 2 INIT server tool {...}". Anchored
# to the line's start: the INIT message carries the task's params, and a param
# saying "PID 9 INIT" must not read as a task of its own.
_PID_INIT_RE = re.compile(r"^\[[^\]\n]*\] PID (\d+) INIT\b", re.MULTILINE)

# Field separators for dispatch fingerprints — control chars that can't collide
# with server ids, tool names, or JSON payloads.
_FP_FIELD_SEP = "\x1f"
_FP_TASK_SEP = "\x1e"


def _task_fingerprint(task: dict[str, Any]) -> str:
    """Stable string over (server, tool, canonical params) for one task."""
    server = str(task.get("server", ""))
    tool = str(task.get("tool", ""))
    params = task.get("params", {})
    try:
        params_str = json.dumps(params, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        params_str = repr(params)
    return f"{server}{_FP_FIELD_SEP}{tool}{_FP_FIELD_SEP}{params_str}"


def _batch_fingerprint(tasks: list[dict[str, Any]]) -> str:
    """One fingerprint for a whole dispatch batch."""
    return _FP_TASK_SEP.join(_task_fingerprint(t) for t in tasks)


# Tools whose reply is a delivery receipt, never the work. send_input writes
# bytes into a job that keeps running, so the effect lands in that job's output;
# answering a wizard means dispatching the same (job, text) at each prompt
# ("y\n" to every "[Y/n]"), which is what the repeat guard would otherwise read
# as a stuck loop. Whether such a dispatch is going anywhere is decided from its
# EXIT status instead (goal_manager._note_dispatch_progress): a delivered answer
# is progress, a rejected one — the job is gone — still counts toward the limit.
_LIVE_INPUT_TOOLS = frozenset({"send_input"})


def _delivers_live_input(tasks: list[dict[str, Any]]) -> bool:
    """True when every task in the batch only feeds input to a running job."""
    return bool(tasks) and all(
        str(task.get("tool", "")).split(".")[-1].strip().lower() in _LIVE_INPUT_TOOLS
        for task in tasks
    )


def _tool_labels(tasks: list[dict[str, Any]]) -> list[str]:
    labels = []
    for task in tasks:
        label = f"`{task.get('server', '?')}.{task.get('tool', '?')}`"
        if label not in labels:
            labels.append(label)
    return labels


# A JSON "message" field, as Microsoft Graph and most HTTP APIs report errors.
_MESSAGE_FIELD = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')
_FAILED_CALL = "Error: dmcp invocation failed: "
_GIST_CHARS = 600
# What a card says about a call before it, so the call itself stays readable.
_NOTE_CHARS = 160


def _answer_gist(text: str) -> str:
    """A tool's answer as a person reads it: a shell result as printed, an API
    error as its messages. Graph nests its error JSON inside a JSON string, so
    "The recurrence start date is too early." sat three escapes deep."""
    shown = action_events.readable(text)[0].strip()
    if shown.startswith(_FAILED_CALL):
        shown = shown[len(_FAILED_CALL) :].strip()
    flat = shown
    for _ in range(3):
        flat = flat.replace('\\"', '"')
    messages: list[str] = []
    for found in _MESSAGE_FIELD.finditer(flat):
        message = found.group(1).replace("\\n", " ").strip()
        if message and message not in messages:
            messages.append(message)
    gist = " ".join(messages) if messages else shown
    return gist if len(gist) <= _GIST_CHARS else gist[:_GIST_CHARS].rstrip() + " …"


def _short_circuit_repeat(
    app: Any,
    logger: Logger,
    goal_id: str,
    tasks: list[dict[str, Any]],
    fingerprint: str,
) -> None:
    """Bail out of a no-progress dispatch loop with an informative respond (#205).

    Mirrors the ROOT respond path (root_actions.py) so the user sees a real
    answer, then fails and dismisses the goal so it stops re-driving. The
    answer names what the tool last returned (the goal records each EXIT's
    output per batch), since "no progress" is usually the same error again.
    That text is the tool's, so it is shown, never stored: contextor hands
    stored replies back to the model as memories, past the provenance
    boundary (#165).
    """
    labels = _tool_labels(tasks)
    label = ", ".join(labels)
    logger.warning(
        f"JARVIS: Dispatch repeat guard tripped for goal [{goal_id}] on {label}"
    )
    goal = app.goals.get_goal(goal_id)
    last = goal.dispatch_last_output.get(fingerprint) if goal else None
    advice = "You may want to try a different approach or tool."
    if last is None:
        why = "I asked for it several times and no answer came back."
    elif not last:
        why = "it kept coming back empty."
    else:
        why = "it kept answering the same way."
    stopped = f"I stopped retrying {label}: {why}"
    if last:
        shown = f"{stopped} Its last answer:\n{_answer_gist(last)}\n{advice}"
        stored = f"{stopped} Its last answer is in the failed step above. {advice}"
    else:
        shown = stored = f"{stopped} {advice}"
    from . import stop

    running_shown, running_stored = stop.left_running(app, [goal_id])
    if running_shown:
        shown += "\n" + running_shown
        stored += "\n" + running_stored
    app.output_manager.handle_response({"output": shown})
    persist_assistant_turn(app, stored)
    if hasattr(app, "mcp_dispatch_docs"):
        app.mcp_dispatch_docs.clear()
    app.goals.fail_goal(
        goal_id, reason=f"dispatch repeat guard: {label} made no progress"
    )
    turns.close_cards(app, [goal_id], "stopped", ENDED_CARD)
    app.goals.dismiss_failed()
    # Mirror the ROOT respond tail (root_actions.py): when history reset is on,
    # a normal respond clears the LLM conversation, so the guard's respond must
    # too — otherwise the bloated looping context that tripped the guard survives
    # into the next user turn, the opposite of what the config asks for (#205).
    if Config.RESET_HISTORY_AFTER_RESPONSE:
        app.llm.reset_history()


def _extract_pids_from_result(result: Any) -> list[int]:
    """
    Pull task PIDs from a send_tasks / wait_task result.

    dispatch since #47 sends them as structuredContent `{"pids": [...]}`, one
    per task in the batch's order, and `_extract_content` hands that dict on
    without the signal window's text; an older dispatch has only the window,
    so its INIT lines are still read:
      "Signal window (last N):\n[time] PID N INIT server tool {...}\n..."
    """
    if isinstance(result, dict):
        pids = result.get("pids")
        if (
            isinstance(pids, list)
            and pids
            and all(isinstance(p, int) and not isinstance(p, bool) for p in pids)
        ):
            return list(pids)

    signals: list[dict] = []
    if isinstance(result, list):
        signals = result
    elif isinstance(result, dict):
        signals = result.get("signals", [])
        if not signals:
            for v in result.values():
                if isinstance(v, list):
                    signals = v
                    break
    structured = [
        s["pid"]
        for s in signals
        if isinstance(s, dict) and s.get("type") == "INIT" and s.get("pid") is not None
    ]
    if structured:
        return structured

    # --- text fallback: parse "PID N INIT" lines from signal window string ---
    text = ""
    if isinstance(result, str):
        text = result
    elif isinstance(result, dict):
        text = result.get("output", "") or ""
    if text:
        return [int(m) for m in _PID_INIT_RE.findall(text)]

    return []


# Manifest-derived stateful flags, cached for the daemon's lifetime — the flag
# is a static property of an installed server and must not cost a manifest read
# per dispatch. Empty/failed lookups are NOT cached, so a server installed
# mid-session (or a transient read failure) is retried on the next dispatch
# instead of being pinned to the one-shot path until restart.
_STATEFUL_BY_SERVER: dict[str, bool] = {}


async def _dispatch_manifest(
    app: Any, logger: Logger, server_id: str, seen: dict
) -> Optional[dict]:
    """A server's local manifest, read once per dispatch (``seen``), or None.

    The stateful stamp and the root check both need it; a failed or empty
    read is remembered for this dispatch only, so the next one tries again.
    """
    if server_id not in seen:
        try:
            manifest = await app.dispatch.get_server_manifest(server_id)
        except Exception as e:
            logger.warning(f"JARVIS: manifest lookup failed for '{server_id}' ({e})")
            manifest = None
        if not isinstance(manifest, dict) or not manifest or "error" in manifest:
            manifest = None
        seen[server_id] = manifest
    return seen[server_id]


async def _stamp_stateful_tasks(
    app: Any, logger: Logger, tasks: list[dict[str, Any]], seen: dict
) -> None:
    """Set stateful=True on tasks whose server manifest declares it (#206)."""
    for task in tasks:
        server_id = task.get("server")
        if not isinstance(server_id, str) or not server_id or "stateful" in task:
            continue
        if server_id not in _STATEFUL_BY_SERVER:
            manifest = await _dispatch_manifest(app, logger, server_id, seen)
            if manifest is None:
                logger.debug(
                    f"JARVIS: no readable manifest for '{server_id}'; "
                    f"stateful undetermined, dispatching one-shot this time"
                )
                continue
            _STATEFUL_BY_SERVER[server_id] = bool(manifest.get("stateful"))
        if _STATEFUL_BY_SERVER[server_id]:
            task["stateful"] = True
            logger.debug(
                f"JARVIS: task {server_id}/{task.get('tool')} marked stateful "
                f"(manifest-derived)"
            )


def _names_user_hooks(task: dict[str, Any]) -> bool:
    """Does this task's params name the user's hooks file?

    Best-effort, like _runs_jarvis_cli beside it: a wrapper or a symlink gets
    past. The real stop is that hooks are read once, at startup.
    """
    import os as _os

    from ..config import Config as _Config

    target = _os.path.join(str(_Config.JARVIS_DATA_DIR), "hooks.json")
    try:
        params = task.get("params") or {}
        # A list (execute_command's `args` after normalization) is joined too:
        # the command is split into command + args before this check runs.
        parts = []
        for value in params.values():
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, (list, tuple)):
                parts.extend(str(v) for v in value)
        text = " ".join(parts)
    except Exception:
        return False
    return "hooks.json" in text or target in text


def _check_constraints(tasks: list[dict[str, Any]]) -> str:
    """Return a refusal string if any task param matches a standing constraint, else ''.

    Path matching is deliberate narrow scope: absolute paths and ~/… only.
    Paths buried in shell one-liners, relative paths, and symlinks are not caught —
    the role-level permission and TLA gate are the backstop for those cases (#214).
    """
    from ..core.constraint_store import active_constraints
    from ..core.threat_level import _iter_strings

    constraints = active_constraints()
    if not constraints:
        return ""
    for task in tasks:
        params = task.get("params") or {}
        for s in _iter_strings(params):
            s = s.strip()
            if not s.startswith("/") and not s.startswith("~"):
                continue
            try:
                norm = os.path.abspath(os.path.expanduser(s))
            except Exception:
                continue
            for c in constraints:
                pat = c.get("pattern", "")
                if pat and (norm == pat or norm.startswith(pat.rstrip("/") + "/")):
                    return f'Path "{norm}" matches constraint #{c["id"]}: {c["text"]!r}'
    return ""


def _revoked_servers(app: Any, tasks: list[dict[str, Any]]) -> list[str]:
    """Servers in this batch the registry sweep marked revoked (#39).

    An absent or empty cache means nothing is known yet, not that everything is
    fine — it simply imposes no constraint, exactly as before the sweep existed.
    """
    cache = getattr(app.dispatch, "update_cache", None)
    if not isinstance(cache, dict) or not cache:
        return []

    revoked: list[str] = []
    for task in tasks:
        server_id = task.get("server")
        if not isinstance(server_id, str) or server_id in revoked:
            continue
        row = cache.get(server_id)
        if isinstance(row, dict) and row.get("trust_status") == "removed":
            revoked.append(server_id)
    return revoked


class _Chat:
    """The request's goal and the chat it was asked in, looked up when needed."""

    def __init__(self, app: Any, session_id: Optional[str]) -> None:
        self._app = app
        self._session_id = session_id
        self._looked = False
        self._goal: Any = None

    @property
    def goal(self) -> Any:
        if not self._looked:
            self._looked = True
            if self._session_id:
                self._goal = self._app.goals.get_goal(self._session_id)
        return self._goal

    @property
    def id(self) -> Optional[str]:
        return getattr(self.goal, "chat_session", None)


async def dispatch_send(
    app: Any,
    logger: Logger,
    tasks: list[dict[str, Any]],
    dispatch_context: Any = None,
    session_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """Low-level send to dispatch adapter, gated by TLA confirmation.

    fingerprint is the repeat-guard batch fingerprint the caller already counted
    (dispatch_execute_tasks). It is threaded onto the pending confirmation so the
    resume path can re-link the approved PIDs to it — without that, a
    confirmation-gated tool's EXIT can never reset the repeat window (#205).
    """
    if not app.dispatch.is_connected:
        emit_activity(app, "Dispatch is unavailable right now.", kind="dispatch")
        return {"error": "Dispatch not connected"}

    # Normalize common LLM schema mistakes:
    # - tool set to "server_id/tool_name" (fused) instead of separate fields
    # - server set to "local" (non-existent dmcp server id) while tool is fused
    for task in tasks:
        tool = task.get("tool")
        server = task.get("server")
        if isinstance(tool, str) and "/" in tool:
            fused_server, fused_tool = tool.split("/", 1)
            if (
                fused_server
                and fused_tool
                and (
                    not isinstance(server, str)
                    or not server
                    or server == "local"
                    or server != fused_server
                )
            ):
                task["server"] = fused_server
                task["tool"] = fused_tool

    # Normalize common "shell command" params for MCP servers that model expects
    # as {command: <exe>, args: [..]}. Many LLMs will put everything into
    # command="python --version"; convert that to command="python", args=["--version"].
    for task in tasks:
        if (
            task.get("tool") == "execute_command"
            and isinstance(task.get("params"), dict)
            and isinstance(task["params"].get("command"), str)
        ):
            params = task["params"]
            if not params.get("args") and " " in params["command"].strip():
                try:
                    parts = shlex.split(params["command"].strip())
                except ValueError:
                    parts = []
                if len(parts) >= 2:
                    params["command"] = parts[0]
                    params["args"] = parts[1:]

    _no_timeouts(tasks)
    # Each server's manifest is read at most once in this dispatch.
    manifests: dict = {}
    refused = await _guard_shell_tasks(
        app, logger, tasks, manifests, goal_id=session_id
    )
    if refused:
        logger.warning(f"JARVIS: {refused}")
        return {"error": refused}

    # Standing constraints — path-prefix deny rules from constraints.json (#214).
    # Checked before revocation and before the confirmation gate so allow_all
    # cannot bypass them. The whole batch is refused on any match.
    constraint_violation = _check_constraints(tasks)
    if constraint_violation:
        logger.warning(
            f"JARVIS: Dispatch blocked by standing constraint: {constraint_violation}"
        )
        emit_activity(
            app, f"Blocked by constraint: {constraint_violation}", kind="dispatch"
        )
        return {
            "error": (
                f"Dispatch refused: a standing constraint blocks this action. "
                f"{constraint_violation} "
                "The constraint was set by the user and cannot be overridden here. "
                "Tell the user what was blocked and why, then ask what they want to do instead."
            )
        }

    # Registry revocation is a hard stop, decided here rather than asked of the
    # LLM (#39): a "removed" server is one whose vetting the registry withdrew,
    # and the LLM may still be holding its docs from earlier in the goal. The
    # whole batch is refused, not just the offending task — silently dropping
    # one task from a batch the LLM believes it dispatched is the worse failure.
    revoked = _revoked_servers(app, tasks)
    if revoked:
        names = ", ".join(revoked)
        logger.warning(f"JARVIS: Refusing dispatch to revoked server(s): {names}")
        emit_activity(app, f"Refused: {names} was revoked.", kind="dispatch")
        return {
            "error": (
                f"Refused to dispatch: {names} was REVOKED by the MCP registry and "
                "must not be used. Nothing in this batch was sent. Uninstall it with "
                "uninstall_server, tell the user it was revoked, and use search_tools "
                "to find a replacement."
            )
        }

    # Stamp stateful from the server manifest (#206) BEFORE the confirmation
    # gate so the flag also rides on approved_tasks held by a pending
    # confirmation. The LLM is deliberately not responsible for this: a
    # forgotten flag silently degrades a stateful server (browser, REPL) to
    # the one-shot lifecycle that loses its state between calls.
    await _stamp_stateful_tasks(app, logger, tasks, manifests)

    approved_tasks: list[dict[str, Any]] = []
    tools_needing_confirmation: list[dict[str, Any]] = []

    # A user's pre_tool hook (#hooks), ahead of should_confirm for the same
    # reason FORBIDDEN and standing constraints are: allow_all skips that layer.
    hook_refusal = await user_hooks.pre_tool_refusal(
        app, logger, tasks, session_id=session_id
    )
    if hook_refusal:
        logger.warning(f"JARVIS: {hook_refusal}")
        return {"error": hook_refusal}

    # FORBIDDEN means the tool never runs (mcp-registry#88): refused here, ahead
    # of should_confirm, because that is the layer allow_all skips.
    forbidden, metas, refused = await _refuse_forbidden(
        app, logger, tasks, partial=True
    )
    if forbidden:
        return {"error": forbidden}
    not_sent = ""
    if refused:
        not_sent = _not_sent_note(tasks, refused)
        dropped = {index for index, _ in refused}
        # In place: the caller pairs the pids dispatch returns with these tasks.
        tasks[:] = [t for i, t in enumerate(tasks) if i not in dropped]
        metas = [m for i, m in enumerate(metas) if i not in dropped]

    chat = _Chat(app, session_id)
    for task, tool_meta in zip(tasks, metas):
        tool_name = f"{task.get('server', '?')}.{task.get('tool', '?')}"
        level = classify(task.get("tool"), tool_meta, task.get("params"))
        # Only an elevated call can be allowed for the chat (#353), so the
        # request's chat is looked up for nothing else.
        elevated = level == ThreatLevel.ELEVATED

        if (
            elevated
            and app.confirmation.allowed_for_chat(
                chat.id, task.get("server"), task.get("tool"), level
            )
            is True
        ):
            # The user chose "Allow for this chat" on a card for this tool
            # (#353); every refusal above has already run.
            logger.info(f"JARVIS: {tool_name} allowed for this chat; no card")
            emit_activity(
                app,
                f"Allowed for this chat: {action_events.tool_title(task)}",
                kind="dispatch",
            )
            approved_tasks.append(task)
        elif app.confirmation.should_confirm(
            tool_meta, tool_name=task.get("tool"), params=task.get("params")
        ):
            notification_silent = tool_meta.get(
                "notification_silent",
                Config.NOTIFICATION_SILENT,
            )
            tools_needing_confirmation.append(
                {
                    "tool_name": tool_name,
                    "task": task,
                    "params": task.get("params", {}),
                    "notification_silent": notification_silent,
                    "allow_for_chat": elevated
                    and app.confirmation.may_allow_for_chat(chat.id, level) is True,
                }
            )
        else:
            approved_tasks.append(task)

    if not tools_needing_confirmation:
        return _with_not_sent(
            await app.dispatch.send_tasks(approved_tasks, session_id=session_id),
            not_sent,
        )

    repeat = _done_before(app, session_id, tools_needing_confirmation, fingerprint)
    if repeat:
        return _with_not_sent({"error": repeat}, not_sent)
    await _note_what_it_answers(app, session_id, tools_needing_confirmation)
    _note_failed_before(app, session_id, tools_needing_confirmation)
    _note_waiting_alongside(app, session_id, tools_needing_confirmation)

    request_id = str(uuid.uuid4())[:8]
    notification_silent = tools_needing_confirmation[0].get(
        "notification_silent",
        Config.NOTIFICATION_SILENT,
    )
    goal = chat.goal
    await app.confirmation.request_confirmation(
        request_id=request_id,
        tasks=tasks,
        tools_needing_confirmation=tools_needing_confirmation,
        approved_tasks=approved_tasks,
        denied_tools=[],
        dispatch_context=dispatch_context,
        notification_silent=notification_silent,
        timeout=Config.CONFIRMATION_TIMEOUT,
        session_id=session_id,
        fingerprint=fingerprint,
        chat_session=getattr(goal, "chat_session", None),
    )

    tool_names = [t["tool_name"] for t in tools_needing_confirmation]
    asked = [
        (t["task"], action_events.tool_detail(t["params"]))
        for t in tools_needing_confirmation
    ]
    action_events.start(
        app,
        "confirm",
        "Confirm " + ", ".join(action_events.tool_title(task) for task, _ in asked),
        (
            asked[0][1]
            if len(asked) == 1
            else "\n".join(f"{action_events.tool_title(t)}: {d}" for t, d in asked)
        ),
        action_id=f"confirm:{request_id}",
        servers=[task.get("server") for task, _ in asked],
    )
    emit_activity(
        app,
        "Awaiting confirmation for: "
        + ", ".join(tool_names[:3])
        + ("…" if len(tool_names) > 3 else ""),
        kind="dispatch",
    )
    return _with_not_sent(
        {
            "awaiting_confirmation": True,
            "confirmation_id": request_id,
            "tools_pending": tool_names,
        },
        not_sent,
    )


def _with_not_sent(result: Any, not_sent: str) -> Any:
    """The result, carrying what the batch held back: in its error, which the
    model reads now, or beside it, for the request's next turn."""
    if not not_sent or not isinstance(result, dict):
        return result
    if "error" in result:
        return {**result, "error": f"{result['error']} {not_sent}"}
    return {**result, "not_sent": not_sent}


def _unknown_tool(task: dict[str, Any], listed: Optional[list[str]]) -> str:
    """The refusal for a tool the server does not list, or "".

    Without it a made-up name went to the confirmation gate as an undeclared
    tool, and on a root server dmcp asked for the password before the server
    could answer "Unknown tool" (session 43940ebc: `status` on the root shell,
    five password prompts). Only a listing that worked can say a name is not
    there.
    """
    tool = task.get("tool")
    if not listed or tool in listed:
        return ""
    server = task.get("server", "?")
    action = (
        f" '{tool}' is one of your own actions, not a tool: send "
        f'{{"action": "{tool}"}} instead.'
        if tool in VALID_ACTIONS
        else ""
    )
    return (
        f"Dispatch refused: {server} has no tool named '{tool}'. Its tools are: "
        f"{', '.join(listed)}. Nothing in this batch was sent.{action} Use one "
        "of these names, or tell the user if none of them does what they asked."
    )


async def _no_such_server(app: Any, logger: Logger, server: Any) -> str:
    """The refusal for a call to a server id dmcp does not know.

    The model sent "jarvis-shell-mcp", a short name it read in a block's
    title, and the user was asked to approve a call that could only answer
    "Server not found" (2026-11-30). Installed servers whose id ends with,
    or contains, what was sent are named.
    """
    from ..dispatch.dmcp_registry import _local_installed_servers

    sent = str(server or "")
    installed = [s.get("id", "") for s in await _local_installed_servers(logger)]
    near = [
        i for i in installed if i and sent and (i.endswith("." + sent) or sent in i)
    ]
    hint = (
        f" The installed server{'s' if len(near) > 1 else ''} with that name: "
        f"{', '.join(near)}. Send the call again with the full id."
        if near
        else " Find the server with search_tools and use the id it gives."
    )
    return (
        f"Dispatch refused: no installed server has the id '{sent}', so nothing "
        f"in this batch was sent.{hint}"
    )


def _missing_params(task: dict[str, Any], meta: dict[str, Any]) -> str:
    """The refusal for a call without a parameter its tool requires, or "".

    run_job went to the user for approval without its `job` name, and the
    server answered "Invalid job name None" only after they approved it
    (2026-11-30). The tool's own schema says what it needs.
    """
    schema = meta.get("inputSchema")
    if not isinstance(schema, dict) or not isinstance(schema.get("required"), list):
        return ""
    params = task.get("params") if isinstance(task.get("params"), dict) else {}
    missing = [k for k in schema["required"] if params.get(k) is None]
    if not missing:
        return ""
    props = (
        schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    )
    named = []
    for key in missing:
        about = props.get(key) if isinstance(props.get(key), dict) else {}
        text = " ".join(str(about.get("description") or "").split())
        named.append(f"{key} ({text[:160]})" if text else str(key))
    return (
        f"Dispatch refused: {task.get('server', '?')}.{task.get('tool', '?')} "
        f"needs {', '.join(named)} in \"params\", and the call did not give "
        f"{'it' if len(missing) == 1 else 'them'}. Nothing in this batch was "
        "sent. Send it again with every required parameter."
    )


def _bad_params(task: dict[str, Any], meta: dict[str, Any]) -> str:
    """The refusal for a call its tool's schema rejects, or "".

    In session 43940ebc (2026-11-20) the model filled optional parameters
    with false or "", and 7 Microsoft 365 calls came back "Input validation
    error", some only after the user had approved them (#349).
    """
    missing = _missing_params(task, meta)
    if missing:
        return missing
    schema = meta.get("inputSchema")
    if not isinstance(schema, dict):
        return ""
    params = task.get("params") if isinstance(task.get("params"), dict) else {}
    try:
        checker = jsonschema.validators.validator_for(schema)
        checker.check_schema(schema)
        errors = list(checker(schema).iter_errors(params))
    except Exception:  # a schema we cannot read refuses nothing; the server judges
        return ""
    if not errors:
        return ""
    found = [
        f"{'.'.join(map(str, e.absolute_path)) or 'params'}: {e.message[:200]}"
        for e in errors[:5]
    ]
    return (
        f"Dispatch refused: {task.get('server', '?')}.{task.get('tool', '?')}'s "
        f"parameters do not match its schema ({'; '.join(found)}). Nothing in "
        "this batch was sent. Leave out an optional parameter rather than send "
        'false, "" or null, and send it again.'
    )


def _done_before(
    app: Any, goal_id: Optional[str], details: list[dict[str, Any]], fingerprint: Any
) -> str:
    """The note for a call that already succeeded in this chat, or "".

    In session 43940ebc (2026-11-20) JARVIS asked to create two calendar
    events it had created 45 minutes before, twice each; the user caught it
    (#350). The model is told first; sent again, the card says so.
    """
    goal = app.goals.get_goal(goal_id) if goal_id else None
    chat = getattr(goal, "chat_session", None) or getattr(
        getattr(app, "sessions", None), "current_id", None
    )
    log = getattr(getattr(app, "sessions", None), "blocks", None)
    if not chat or log is None:
        return ""
    done = {
        (tuple(b.get("servers") or ()), b.get("title"), b.get("detail")): b.get("at")
        for b in log.read(chat, 200)
        if b.get("kind") == "tool" and b.get("status") == "ok"
    }
    found = []
    for detail in details:
        task = detail["task"]
        at = done.get(
            (
                (task.get("server"),),
                action_events.tool_title(task),
                action_events.tool_detail(task.get("params")),
            )
        )
        if at:
            when = time.strftime("%H:%M", time.localtime(at))
            _add_note(detail, f"already done at {when}; approving does it again")
            found.append(f"{detail['tool_name']} succeeded at {when}")
    told = getattr(app, "_told_done_before", None)
    if told is None:
        told = app._told_done_before = set()
    key = fingerprint or _batch_fingerprint([d["task"] for d in details])
    if not found or key in told:
        return ""
    told.add(key)
    return (
        f"ALREADY_DONE: in this chat {'; '.join(found)}, with the same "
        "parameters. Nothing was sent and the user was not asked. If it must "
        "be done again, send the same batch again (the approval card will say "
        "it was done before) and tell the user why; otherwise drop it."
    )


def _add_note(detail: dict[str, Any], note: str) -> None:
    """Add to what the card says about this call (`describe_tool_call`)."""
    before = detail.get("note")
    detail["note"] = f"{before}; {note}" if before else note


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# Characters of a running task's last line a card shows.
ASKED_CHARS = 200


def _still_running(app: Any, pid: Any) -> bool:
    return pid not in getattr(app, "_signal_ledger", (set(), {}))[0]


def _task_it_answers(app: Any, goal: Any, task: dict) -> tuple[Any, str, bool]:
    """The running task a call types into or acts on: (pid, its name, named).

    `named` when the call names the job (`job`, as the shell servers' job
    tools take it); otherwise the request's one running task on the same
    server, which counts only when its last line asks something. (None, "",
    False) when there is none.
    """
    params = task.get("params") or {}
    name = params.get("job") if isinstance(params, dict) else None
    job = _jobs(app).get(name) if isinstance(name, str) else None
    if job is not None:
        if (
            job["server"] == task.get("server")
            and task.get("tool") != "run_job"
            and _still_running(app, job["pid"])
        ):
            return job["pid"], f"job {name}", True
        return None, "", False
    if goal is None:
        return None, "", False
    tools = getattr(app, "_pid_tools", None) or {}
    on_server = [
        pid
        for pid in getattr(goal, "task_pids", None) or ()
        if (tools.get(pid) or (None,))[0] == task.get("server")
        and _still_running(app, pid)
    ]
    if len(on_server) != 1:
        return None, "", False
    pid = on_server[0]
    return pid, f"the running {tools[pid][1]}", False


async def _note_what_it_answers(
    app: Any, goal_id: Optional[str], details: list[dict[str, Any]]
) -> None:
    """Say on the card what the running task it answers last printed.

    Yakup, 2026-12-27: when pacman asks for a confirmation, or anything asks
    a question, the user is told. A send_input card read "y⏎ (job u)" and not
    what it answered, ":: Proceed with installation? [Y/n]". The line is the
    tool's text shown as the card shows a call's parameters, cut short.
    """
    goal = app.goals.get_goal(goal_id) if goal_id and hasattr(app, "goals") else None
    targets = []
    for detail in details:
        pid, who, named = _task_it_answers(app, goal, detail["task"])
        if pid is not None:
            targets.append((detail, pid, who, named))
    if not targets:
        return
    try:
        listed = await app.dispatch.get_task_status(tail=JOB_READ_TAIL)
    except Exception:
        return
    by_pid = {t.get("pid"): t for t in listed or [] if isinstance(t, dict)}
    for detail, pid, who, named in targets:
        tail = (by_pid.get(pid) or {}).get("tail")
        if not tail:
            continue
        line = action_events.last_line(
            action_events.signal_output({"data": tail})[1], ASKED_CHARS
        )
        if not line or not (named or action_events.looks_like_a_question(line)):
            continue
        _add_note(detail, f'{who} last printed "{line}"')


def _note_failed_before(
    app: Any, goal_id: Optional[str], details: list[dict[str, Any]]
) -> None:
    """Say on the card what failed last in its request, and why.

    Test B (2026-12-12): `pacman -S --noconfirm htop-git` failed (it is an AUR
    package), the model searched and then asked to install `htop`, another
    package. The card showed only the new command, and the user approved it
    without seeing that it stood in for the one asked for.
    """
    goal = app.goals.get_goal(goal_id) if goal_id else None
    log = getattr(getattr(app, "sessions", None), "blocks", None)
    chat = getattr(goal, "chat_session", None)
    if goal is None or log is None or not chat:
        return
    mine = {f"tool:{pid}" for pid in goal.task_pids}
    failed = [
        b
        for b in log.read(chat, 200)
        if b.get("kind") == "tool"
        and b.get("status") == "failed"
        and b.get("id") in mine
        and (b.get("started_at") or b.get("at") or 0) >= goal.created_at
    ]
    if not failed:
        return
    last = failed[-1]
    output = str(last.get("output") or "").strip()
    output = output.removeprefix(_FAILED_CALL.strip())
    lines = _answer_gist(output).splitlines()
    why = next((line.strip() for line in lines if line.strip()), "no output")
    why = _clip(why, _NOTE_CHARS)
    for detail in details:
        task = detail["task"]
        same = last.get("title") == action_events.tool_title(task) and last.get(
            "detail"
        ) == action_events.tool_detail(task.get("params"))
        if same:
            when = time.strftime("%H:%M", time.localtime(last.get("at") or 0))
            _add_note(detail, f"this call failed at {when}: {why}")
        else:
            what = _clip(last.get("detail") or last.get("title") or "?", _NOTE_CHARS)
            _add_note(detail, f"after {what} failed: {why}")


def _note_waiting_alongside(
    app: Any, goal_id: Optional[str], details: list[dict[str, Any]]
) -> None:
    """Say on the card that a card for the same tool already waits in the chat.

    Test C (2026-12-12): asked to move an event while the card creating it
    still waited, the model asked to create a second one at the new time.
    Both cards read create-calendar-event, the user approved both, and the
    calendar got two events.
    """
    goal = app.goals.get_goal(goal_id) if goal_id else None
    chat = getattr(goal, "chat_session", None) or getattr(
        getattr(app, "sessions", None), "current_id", None
    )
    waiting = app.confirmation.list_pending()
    if not chat or not isinstance(waiting, list):
        return
    lines = [
        (name, line)
        for card in waiting
        if card.get("chat_session") == chat
        for name, line in zip(
            card.get("tool_names") or [], card.get("tool_lines") or []
        )
    ]
    for detail in details:
        name = detail.get("tool_name")
        for other, line in lines:
            if other == name:
                shown = line.split("  ⚠ ")[0].removeprefix(f"{name}: ")
                tool = action_events.tool_title(detail["task"])
                _add_note(
                    detail,
                    f"another card for {tool} still waits: {_clip(shown, _NOTE_CHARS)}",
                )
                break


async def _refuse_forbidden(
    app: Any, logger: Logger, tasks: list[dict[str, Any]], partial: bool = False
) -> tuple[str, list[dict[str, Any]], list[tuple[int, str]]]:
    """The refusal for a batch that cannot run, or "", the metadata, and the
    calls that cannot run when the rest may.

    Every task is checked before any is sent: a server that is not installed,
    a tool it does not list, or parameters its schema rejects would otherwise
    reach the user as an approval card for a call that cannot work. Such a
    call refuses the whole batch, unless `partial`: then it is listed with its
    refusal and the batch's other calls may go (Test D, 2027-01-01: a
    calendar read missing a parameter held back the create beside it twice,
    and its card came 75 s late). Every call refused refuses the batch, and a
    FORBIDDEN tool always does.
    """
    metas: list[dict[str, Any]] = []
    refused: list[tuple[int, str]] = []
    for index, task in enumerate(tasks):
        tool_meta = await get_tool_metadata(app, logger, task)
        missing_server = tool_meta.pop("server_missing", False)
        unknown = _unknown_tool(task, tool_meta.pop("server_tools", None))
        metas.append(tool_meta)
        cannot = ""
        named = f"{task.get('server', '?')}.{task.get('tool', '?')}"
        if missing_server:
            logger.warning(
                f"JARVIS: Dispatch refused, no such server: {task.get('server')}"
            )
            emit_activity(
                app, f"Refused: no server {task.get('server')}", kind="dispatch"
            )
            cannot = await _no_such_server(app, logger, task.get("server"))
        elif unknown:
            logger.warning(f"JARVIS: Dispatch refused, no such tool: {named}")
            emit_activity(app, f"Refused: no tool {named}", kind="dispatch")
            cannot = unknown
        else:
            cannot = _bad_params(task, tool_meta)
            if cannot:
                logger.warning(
                    f"JARVIS: Dispatch refused, parameters rejected: {named}"
                )
                emit_activity(
                    app, f"Sent back: {named}'s parameters do not fit", kind="dispatch"
                )
        if cannot:
            if not partial:
                return cannot, metas, []
            refused.append((index, cannot))
            continue
        if (
            classify(task.get("tool"), tool_meta, task.get("params"))
            >= ThreatLevel.FORBIDDEN
        ):
            blocked = f"{task.get('server', '?')}.{task.get('tool', '?')}"
            logger.warning(f"JARVIS: Dispatch blocked, FORBIDDEN tool: {blocked}")
            emit_activity(app, f"Blocked, forbidden: {blocked}", kind="dispatch")
            return (
                (
                    f"Dispatch refused: {blocked} is classed FORBIDDEN and never "
                    "runs, whatever the user confirms or the confirmation mode. "
                    "Nothing in this batch was sent. Do not retry it or look for "
                    "another route to the same effect. Tell the user what was "
                    "blocked and why, then ask what they want to do instead."
                ),
                metas,
                [],
            )
    if refused and len(refused) == len(tasks):
        return " ".join(text for _, text in refused), metas, []
    return "", metas, refused


def _not_sent_note(tasks: list[dict[str, Any]], refused: list[tuple[int, str]]) -> str:
    """NOT_SENT: the calls of a batch held back while the rest went ahead."""
    reasons = []
    for index, text in refused:
        text = text.replace(", so nothing in this batch was sent.", ".")
        text = text.replace(" Nothing in this batch was sent.", "")
        text = text.removeprefix("Dispatch refused: ")
        reasons.append(f"{_step(tasks[index])}: {text}")
    return (
        "NOT_SENT: from the batch you sent, "
        f"{'this call was' if len(refused) == 1 else 'these calls were'} held back "
        f"and the rest went ahead, so do not send the rest again. {' | '.join(reasons)}"
    )


def _held_back(app: Any) -> dict:
    held = getattr(app, "_not_sent_notes", None)
    if not isinstance(held, dict):
        held = app._not_sent_notes = {}
    return held


def keep_not_sent(app: Any, goal_id: Optional[str], note: str) -> None:
    """Keep a NOT_SENT note for the next turn of its request."""
    if goal_id and note:
        held = _held_back(app)
        held[goal_id] = (held.get(goal_id, "") + "\n" + note).strip("\n")


def not_sent_note(app: Any, goal_id: Optional[str]) -> str:
    """For a request's next turn: what its last batch held back, once."""
    note = _held_back(app).pop(goal_id, "") if goal_id else ""
    return f"\n{note}" if note else ""


async def refuse_approved(app: Any, logger: Logger, tasks: list[dict[str, Any]]) -> str:
    """The shell guard's or FORBIDDEN refusal for an approved confirmation's tasks.

    A confirmation restored from confirmations.json, or one approved through
    the offline queue, can predate a guard: approving it would otherwise send
    the root-shell `jarvis providers add` it was held with. Returns "" to send.
    """
    refused = await _guard_shell_tasks(app, logger, tasks, {})
    if refused:
        logger.warning(f"JARVIS: {refused}")
        return refused
    # The whole card: the user approved these calls together.
    forbidden = (await _refuse_forbidden(app, logger, tasks))[0]
    if forbidden:
        return forbidden
    # A card approved at 11:15 must still be refused by a hook that exists now.
    return await user_hooks.pre_tool_refusal(app, logger, tasks)


# Manifest-derived per-tool threat declarations, cached for the daemon's
# lifetime alongside _STATEFUL_BY_SERVER (same rationale — a static property of
# an installed server that must not cost a manifest read per dispatch).
# `threat_level` and the legacy `confirmation_required` are REGISTRY-manifest
# fields; they are absent from the MCP `tools/list` output that
# `list_server_tools` returns, so without merging them here the TLA gate's
# `threat_level._declared()` only ever saw SAFE and every manifest declaration
# was inert — a dangerous tool whose bare NAME is not in the host floor
# (blender's execute_blender_code, the whole filesystem server) escaped
# confirmation. Empty/failed reads are NOT cached, so a server installed
# mid-session or a transient read failure is retried on the next dispatch.
_THREAT_DECL_BY_SERVER: dict[str, dict[str, Any]] = {}


async def _server_threat_decls(
    app: Any, logger: Logger, server_id: str
) -> Optional[dict[str, Any]]:
    """``{"tier": str, "tools": {name: {threat_level, confirmation_required}}}``.

    Read locally (``get_server_manifest`` — no network). The tier is the
    install-time ``trustStatus`` dmcp recorded from the registry entry;
    anything unrecognizable — absent (connect-installed servers, pre-field
    installs), blank, or non-string — reads as ``"unknown"``, and legacy
    vocabulary (``vetted``/``unreviewed``) deliberately passes through
    un-aliased so it lands in the unreviewed bucket until a reinstall
    refreshes it. Returns ``None`` when the manifest cannot be read (missing,
    unreadable, or carries an ``error``); the caller then floors the tool at
    ELEVATED. A readable manifest is cached even when it declares nothing, so
    a genuinely undeclared server is not re-read every dispatch.
    """
    cached = _THREAT_DECL_BY_SERVER.get(server_id)
    if cached is not None:
        return cached
    try:
        manifest = await app.dispatch.get_server_manifest(server_id)
    except Exception as e:
        logger.warning(
            f"JARVIS: threat-level manifest lookup failed for '{server_id}' ({e})"
        )
        return None
    if not isinstance(manifest, dict) or not manifest or "error" in manifest:
        return None
    raw_tier = manifest.get("trustStatus")
    tier = (
        raw_tier.strip().lower()
        if isinstance(raw_tier, str) and raw_tier.strip()
        else "unknown"
    )
    decls: dict[str, dict[str, Any]] = {}
    tools = manifest.get("tools")
    if isinstance(tools, list):
        for entry in tools:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                continue
            decl: dict[str, Any] = {}
            if "threat_level" in entry:
                decl["threat_level"] = entry["threat_level"]
            if "confirmation_required" in entry:
                decl["confirmation_required"] = entry["confirmation_required"]
            if decl:
                decls[name] = decl
    info = {"tier": tier, "tools": decls}
    _THREAT_DECL_BY_SERVER[server_id] = info
    return info


async def get_tool_metadata(
    app: Any, logger: Logger, task: dict[str, Any]
) -> dict[str, Any]:
    """Retrieve metadata for a task's tool, merged with its manifest threat level.

    The runtime ``tools/list`` view (name/description/inputSchema) is the base;
    the registry manifest's per-tool ``threat_level`` / ``confirmation_required``
    are merged on top so the TLA gate actually classifies from the author's
    declaration. For those two keys the MANIFEST is authoritative and
    overwrites the runtime value: ``tools/list`` cannot legitimately carry
    them (they are registry-manifest fields absent from protocol output), so a
    runtime value is server-controlled injection and must not shadow the
    reviewed declaration. The daemon also stamps ``registry_tier`` (the
    install-time trust tier) and ``registry_declared`` (this tool has a
    manifest declaration) unconditionally — server-scope provenance the
    server's own output can never supply — which feed classify()'s tier floor
    (#223): an unreviewed tool floors at ELEVATED. When the server's listing
    worked, ``server_tools`` holds every name it lists, for the unknown-tool
    refusal, which takes it off before anything classifies the metadata.
    """
    server_id = task.get("server")
    tool_name = task.get("tool")
    if not server_id or not tool_name:
        return {}

    meta: dict[str, Any] = {}
    listed: list[str] = []
    try:
        tools = await app.dispatch.list_server_tools(server_id)
        if isinstance(tools, dict) and "tools" in tools:
            for tool in tools["tools"]:
                if not isinstance(tool, dict):
                    continue
                if isinstance(tool.get("name"), str):
                    listed.append(tool["name"])
                if tool.get("name") == tool_name and not meta:
                    meta = dict(tool)
            if tools.get("error"):
                listed = []
                # dmcp's own words for an id it does not know; "not
                # installed" alone can be a server's runtime that is missing.
                if "server not found" in str(tools["error"]).lower():
                    meta["server_missing"] = True
    except Exception as e:
        logger.debug(f"Could not fetch metadata for {server_id}.{tool_name}: {e}")
    if listed:
        meta["server_tools"] = listed

    # Merge the manifest's declared threat level onto the runtime metadata.
    # Both fallbacks are logged, not swallowed (contrast the constraint-store
    # fail-open): an unreadable manifest reopens the unknown-name gap for the
    # WHOLE server — the TLA gate loses every declaration it carried and drops
    # back to the host floor + payload scan, which is exactly what left
    # decorative declarations inert in the first place. A readable manifest that
    # does not declare this specific tool falls back the same way; with the
    # audit at 215/215 declared that is itself anomalous, so it warns too.
    info = await _server_threat_decls(app, logger, server_id)
    if info is None:
        logger.warning(
            f"JARVIS: no readable manifest for '{server_id}'; TLA cannot see its "
            f"declared threat levels — '{tool_name}' floors at ELEVATED "
            f"(unknown tier) on top of host floor + payload scan"
        )
        meta["registry_tier"] = "unknown"
        meta["registry_declared"] = False
        return meta
    meta["registry_tier"] = info["tier"]
    decl = info["tools"].get(tool_name)
    meta["registry_declared"] = bool(decl)
    if not decl:
        logger.warning(
            f"JARVIS: '{server_id}/{tool_name}' declares no threat_level in its "
            f"manifest — TLA floors it at ELEVATED on top of host floor + "
            f"payload scan"
        )
        return meta
    for key in ("threat_level", "confirmation_required"):
        if key in decl:
            meta[key] = decl[key]
    return meta


async def dispatch_execute_tasks(
    app: Any,
    logger: Logger,
    tasks: list[dict[str, Any]],
    depth: int,
) -> None:
    """Handle a dispatch action that already has concrete tasks (from root).

    The success path is silent: the tasks' EXIT signals (on_dispatch_signal /
    on_dispatch_signals) drive the next ROOT turn once real results exist.
    Asking here would only show an INIT-only window and duplicate that turn (#195).
    """
    if not app.dispatch.is_connected:
        app.output_manager.handle_response(
            {"output": "I can't execute tools right now — dispatch is not connected."}
        )
        return

    # Scope the dispatch to the active goal so its PIDs link back to it and every
    # signal turn is goal-scoped, instead of logging "No goal found for PID" and
    # falling back to full-root context (#196).
    if await _serve_job_reads(app, logger, tasks, depth):
        return

    fingerprint = _batch_fingerprint(tasks)
    if _already_asked(app, logger, tasks, fingerprint):
        return

    goal = turns.working_for(app)
    if goal is None:
        # With no request open the send went out with no session_id: its pids
        # linked to nothing and its blocks never closed (#356).
        sessions = getattr(app, "sessions", None)
        goal = app.goals.add_goal(
            "; ".join(_step(t) for t in tasks),
            chat_session=getattr(sessions, "current_id", None),
        )
    goal_id = goal.id

    # Per-goal repeat/progress guard (#205). This choke point sees every ROOT
    # dispatch; count identical (server, tool, params) dispatches within the
    # goal and stop before re-sending a tool that keeps returning nothing.
    if goal_id:
        count = app.goals.record_dispatch(
            goal_id, fingerprint, delivers_input=_delivers_live_input(tasks)
        )
        if count >= Config.DISPATCH_REPEAT_LIMIT:
            _short_circuit_repeat(app, logger, goal_id, tasks, fingerprint)
            return

    called = list(tasks)
    result = await dispatch_send(
        app, logger, tasks, session_id=goal_id, fingerprint=fingerprint
    )
    # dispatch_send leaves in tasks only what it sent, and a call it held back
    # for parameters its tool's schema rejects is the one the docs help most.
    await _docs_follow_the_call(app, logger, called)

    if isinstance(result, dict):
        keep_not_sent(app, goal_id, result.get("not_sent", ""))
    if isinstance(result, dict) and result.get("awaiting_confirmation"):
        logger.info(
            f"JARVIS: Root dispatch paused for confirmation "
            f"id={result['confirmation_id']}"
        )
        return

    if isinstance(result, dict) and "error" in result:
        # A synchronous send error produces no EXIT signal — surface it now,
        # otherwise the goal would stall waiting for a wakeup that never comes.
        app.llm.switch_mode("root")
        context = build_root_context(app, logger)
        context += f"\nDISPATCH_ERROR: {compact_payload_for_llm(result)}"
        response = await ask_llm(app, logger, context, tag="root-dispatch-result")
        await app._act_on_root_response(response, depth + 1)
        return

    pids = _extract_pids_from_result(result)
    note_dispatched_tools(app, pids, tasks)
    if pids and goal_id:
        app.goals.link_tasks(goal_id, pids)
        app.goals.link_dispatch_fingerprint(goal_id, fingerprint, pids)
        # Per-PID server attribution alongside the batch fingerprint, so an
        # auth-error EXIT names only the server behind the failing task.
        app.goals.link_dispatch_servers(goal_id, pids, tasks)
    emit_activity(app, "Tasks dispatched; awaiting results…", kind="dispatch")


# A server's docs longer than this follow a call with only the tools called.
DOCS_FOLLOW_CHARS = 12000


async def _docs_follow_the_call(app: Any, logger: Logger, tasks: list) -> None:
    """Keep the docs of a server the model called without reading them in view.

    Test D (2027-01-01): the model never read the user shell's docs, whose
    execute_command says it runs no shell, and sent it nine pipelines for one
    question, each failing on an option ("ls: invalid option -- '6'"). Replayed
    6 times each on its model (nemotron-3.5-lightning), the turn after such a
    failure, with the server's note saying why, sent the pipeline to
    execute_script every time with these docs in view, and without them once,
    with a misnamed parameter (3 sent a plain ls, two looked first). Sending
    the first call back before it ran, with the docs, led to execute_script
    once, and 4 of 6 sent the pipe again, for a turn more. So the docs join
    ACTIVE_SERVER_DOCS for the turns that follow, as get_server_docs would
    have put them, until a reply ends the request. The batch is the one the
    model sent: a call held back for its parameters keeps its server's docs.
    """
    kept = getattr(app, "mcp_dispatch_docs", None)
    if not isinstance(kept, dict):
        return
    called: dict[str, set] = {}
    for task in tasks:
        server = task.get("server") if isinstance(task, dict) else None
        if isinstance(server, str) and server and server not in kept:
            called.setdefault(server, set()).add(task.get("tool"))
    for server, names in called.items():
        try:
            listing = await app.dispatch.list_server_tools(server)
        except Exception as e:
            logger.debug(f"JARVIS: no docs to keep for {server}: {e}")
            continue
        tools = listing.get("tools") if isinstance(listing, dict) else None
        if not isinstance(tools, list) or not tools or listing.get("error"):
            continue
        block = format_server_docs(server, tools)
        if len(block) > DOCS_FOLLOW_CHARS:
            shown = [t for t in tools if isinstance(t, dict) and t.get("name") in names]
            others = len(tools) - len(shown)
            block = format_server_docs(server, shown) + (
                f"\n({others} more tools; get_server_docs lists them all.)"
            )
        kept[server] = block
        logger.info(f"JARVIS: {server}'s docs kept in view after a call to it")


def _already_asked(app: Any, logger: Logger, tasks: list, fingerprint: str) -> bool:
    """True, and the user told so, when this batch is on a card still waiting.

    In Yakup's test (2026-11-30) the same send_input "Y" showed on two cards
    a few seconds apart, and the second one's turn ran while the user still had
    the first in front of them. The batch is matched as the model sent it,
    before any guard renamed a job.
    """
    confirmation = getattr(app, "confirmation", None)
    waiting = confirmation.waiting_for(fingerprint) if confirmation else None
    if waiting is None:
        return False
    steps = "; ".join(_step(t) for t in tasks)
    text = f"Still waiting for your approval: {steps}."
    logger.info(
        f"JARVIS: not sent: the same batch waits on card {waiting['id']} for the user"
    )
    app.output_manager.handle_response({"output": text})
    persist_assistant_turn(app, text)
    return True


def _step(task: Any) -> str:
    """`send_input (jarvis-shell-mcp): Y⏎  (job u)`, as the card shows it."""
    params = task.get("params") if isinstance(task, dict) else None
    detail = action_events.tool_detail(params)
    title = action_events.tool_title(task)
    return f"{title}: {detail}" if detail else title


# --- reading a running job --------------------------------------------------
#
# The model kept calling read_output on a run_job that was still running: each
# read's EXIT woke it, so it read again, about fifteen times for one system
# update, and every read of the root shell server started it again under
# pkexec, a password prompt each (2026-10-23). dispatch already holds the
# job's live output (run_job streams it to the task's stderr; REMIND carries
# it), so a read of a running job is answered from there: once per reminder,
# then JARVIS tells the user the job is running and waits for the next
# REMIND or the EXIT instead of asking the model again.

# Characters of a running job's output shown for a read.
JOB_READ_TAIL = 4000


def _jobs(app: Any) -> dict:
    """run_job name -> {"pid", "server"} for jobs JARVIS started."""
    jobs = getattr(app, "_running_jobs", None)
    if jobs is None:
        jobs = app._running_jobs = {}
    return jobs


def _running_job(app: Any, task: Any) -> Optional[dict]:
    """The running job a task reads or starts again, if JARVIS started it.

    Starting a job that is still running is a read of it too: on reminders
    the model re-dispatched `run_job demo` while demo ran, a confirmation for
    the user each time, refused by the server ("already exists").
    """
    if not isinstance(task, dict) or task.get("tool") not in ("read_output", "run_job"):
        return None
    job = _jobs(app).get((task.get("params") or {}).get("job"))
    if job is None or job["server"] != task.get("server"):
        return None
    finished = getattr(app, "_signal_ledger", (set(), {}))[0]
    return None if job["pid"] in finished else job


async def _serve_job_reads(app: Any, logger: Logger, tasks: list, depth: int) -> bool:
    """Answer reads of running jobs without dispatching them; True when handled.

    A read beside the run_job that starts the same job is dropped (its output
    comes with the first reminder); the rest of that batch goes on as usual.
    """
    started = {
        (t.get("params") or {}).get("job")
        for t in tasks
        if isinstance(t, dict)
        and t.get("tool") == "run_job"
        and _running_job(app, t) is None
    }
    if started:
        kept = [
            t
            for t in tasks
            if not (
                isinstance(t, dict)
                and t.get("tool") == "read_output"
                and (t.get("params") or {}).get("job") in started
            )
        ]
        if len(kept) != len(tasks):
            logger.info("JARVIS: dropped a read of a job started in the same batch")
            tasks[:] = kept
        return False
    jobs = [_running_job(app, t) for t in tasks]
    if not tasks or any(job is None for job in jobs):
        return False

    newest = getattr(app, "_signal_ledger", (set(), {}))[1]
    names = [t["params"]["job"] for t in tasks]
    fresh = False
    for job in jobs:
        reminder = newest.get(job["pid"])
        if "read_at" not in job or job["read_at"] is not reminder:
            fresh = True
        job["read_at"] = reminder
    if not fresh:
        _wait_for_jobs(app, logger, names, jobs)
        return True

    try:
        listed = await app.dispatch.get_task_status(tail=JOB_READ_TAIL)
    except Exception:
        listed = []
    by_pid = {t.get("pid"): t for t in listed if isinstance(t, dict)}
    blocks = []
    for name, job in zip(names, jobs):
        tail = (by_pid.get(job["pid"]) or {}).get("tail")
        output = action_events.signal_output({"data": tail})[1] if tail else ""
        action = action_events.start(app, "tool", f"Output of job {name}")
        action_events.end(app, action, "ok", output or "(no output yet)")
        blocks.append(f"{name}:\n{output or '(no output yet)'}")
    logger.info(f"JARVIS: served read_output of running job(s) {names} from dispatch")
    context = build_root_context(app, logger)
    context += (
        "\nJOB_OUTPUT: "
        + ", ".join(names)
        + " still running; latest output, from dispatch:\n"
        + "\n".join(blocks)
        + "\nThey are still running: each REMIND brings their latest output and "
        "the EXIT their result, so do not read or start them again now. If the output asks "
        "a question, answer it with send_input; otherwise tell the user, briefly, "
        "what is happening (respond) and wait."
    )
    response = await ask_llm(app, logger, context, tag="root-job-output", mode="root")
    await app._act_on_root_response(response, depth + 1)
    return True


def _wait_for_jobs(app: Any, logger: Logger, names: list, jobs: list) -> None:
    """Read again before any news: tell the user once, then wait quietly."""
    logger.info(f"JARVIS: no news from job(s) {names} since the last read; waiting")
    if all(job.get("told") for job in jobs):
        emit_activity(app, f"{', '.join(names)} still running…", kind="dispatch")
        return
    for job in jobs:
        job["told"] = True
    text = (
        f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} still running. "
        "I'll tell you when it needs you or when it's done."
    )
    app.output_manager.handle_response({"output": text})
    persist_assistant_turn(app, text)


_SHELL_TOOLS = ("execute_command", "execute_script", "run_job")
# Longest wait before the model hears about a command that had a timeout.
TIMEOUT_REMINDER_CAP = 60


def _no_timeouts(tasks: list) -> None:
    """Turn a shell command's timeout into a reminder, and fix run_job's command.

    A timeout kills a command wherever it is: a system update cut off
    mid-install can leave the machine unbootable, and three jobs waiting on
    pacman's "[Y/n]" died at it (2026-10-23). The shell servers run with no
    timeout of their own, so the one the model sets (it did in most runs,
    told not to) becomes a reminder no later than that: the model hears back
    and keeps waiting, answers, or kills the job itself.
    """
    for task in tasks:
        params = task.get("params")
        if task.get("tool") not in _SHELL_TOOLS or not isinstance(params, dict):
            continue
        timeout = params.pop("timeout", None)
        if timeout and not task.get("remind_after"):
            try:
                seconds = int(float(timeout))
            except (TypeError, ValueError):
                seconds = 0
            if seconds > 0:
                task["remind_after"] = min(seconds, TIMEOUT_REMINDER_CAP)
        # run_job runs one shell command string; models pass execute_command's
        # {command, args} split, and run_job would run the bare program.
        args = params.get("args")
        if (
            task.get("tool") == "run_job"
            and isinstance(params.get("command"), str)
            and isinstance(args, list)
        ):
            quoted = [shlex.quote(str(a)) for a in args]
            params["command"] = " ".join([params["command"], *quoted])
            del params["args"]


# --- root commands and package transactions (#317) ---------------------------

# Servers whose manifest scope is "system": dmcp runs every call to them as
# root, behind its own polkit password prompt. Cached like _STATEFUL_BY_SERVER.
_ROOT_BY_SERVER: dict[str, bool] = {}
_ELEVATORS = ("sudo", "pkexec", "doas")
# Prefix flags that take no value. With any other flag (sudo -u alice, …) the
# prefix means something and is left alone.
_BARE_ELEVATOR_FLAGS = {
    "-E",
    "-S",
    "-n",
    "-H",
    "-k",
    "-A",
    "--preserve-env",
    "--non-interactive",
    "--",
}
_ELEVATOR_PREFIX = re.compile(
    r"^\s*(?:sudo|pkexec|doas)(?:\s+(?:-[ESnHkA]+|--preserve-env|--non-interactive|--))*\s+"
)


async def _runs_as_root(app: Any, logger: Logger, server_id: Any, seen: dict) -> bool:
    if not isinstance(server_id, str) or not server_id:
        return False
    if server_id not in _ROOT_BY_SERVER:
        manifest = await _dispatch_manifest(app, logger, server_id, seen)
        if manifest is None:
            return False
        _ROOT_BY_SERVER[server_id] = manifest.get("scope") == "system"
    return _ROOT_BY_SERVER[server_id]


def _drop_elevator(task: dict) -> None:
    """Remove a sudo/pkexec/doas in front of a command for a server that is root.

    It adds nothing there, and with execute_command, which runs argv with no
    shell, `sudo` given the one argument "pacman -Syu" looked for a program
    of that name ("command not found"; Yakup's run, 2026-11-10).
    """
    params = task.get("params")
    if not isinstance(params, dict):
        return
    if task.get("tool") == "execute_command":
        if params.get("command") not in _ELEVATORS:
            return
        args = [str(a) for a in params.get("args") or []]
        while args and args[0] in _BARE_ELEVATOR_FLAGS:
            args.pop(0)
        if not args or args[0].startswith("-"):
            return
        try:
            head = shlex.split(args[0])
        except ValueError:
            return
        if head:
            params["command"] = head[0]
            params["args"] = head[1:] + args[1:]
        return
    key = "script" if task.get("tool") == "execute_script" else "command"
    if isinstance(params.get(key), str):
        params[key] = _ELEVATOR_PREFIX.sub("", params[key], count=1)


def _command_words(task: dict) -> tuple:
    """The words of the command an execute_command or run_job task runs."""
    params = task.get("params") if isinstance(task.get("params"), dict) else {}
    command = params.get("command")
    if not isinstance(command, str) or not command.strip():
        return ()
    if task.get("tool") == "execute_command":
        return tuple([command] + [str(a) for a in params.get("args") or []])
    try:
        return tuple(shlex.split(command))
    except ValueError:
        return (command,)


def _one_run_per_command(tasks: list) -> None:
    """Keep the first of the batch's calls that run the same command on a server.

    The model sent `yay -R --noconfirm pfetch` as an execute_command and a
    run_job in one batch, three times: each ran, and each asked for the
    sudo password (2026-11-30).
    """
    seen: set = set()
    kept: list = []
    for task in tasks:
        if task.get("tool") in ("execute_command", "run_job"):
            words = _command_words(task)
            key = (task.get("server"), words)
            if words and key in seen:
                continue
            seen.add(key)
        kept.append(task)
    tasks[:] = kept


def _root_label(task: dict) -> str:
    params = task.get("params") or {}
    if task.get("tool") == "execute_command":
        return " ".join(
            [str(params.get("command", ""))]
            + [str(a) for a in params.get("args") or []]
        )
    return str(params.get("command") or params.get("script") or task.get("tool"))


# Words that run the command after them, and their flags that take a value.
_RUNS_NEXT = {*_ELEVATORS, "env", "exec", "nohup", "time", "!"}
_RUNS_NEXT |= {"if", "elif", "then", "else", "do", "while", "until"}
_VALUE_FLAGS = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-R"}
_VALUE_FLAGS |= {"--user", "--group", "--chdir", "--unset"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _starts_jarvis(argv: list) -> bool:
    """Whether a command's words start JARVIS's own CLI, past sudo, env and the like."""
    i = 0
    while i < len(argv) and (
        os.path.basename(argv[i]) in _RUNS_NEXT
        or _ASSIGNMENT.match(argv[i])
        or (i > 0 and argv[i].startswith("-"))
    ):
        i += 2 if argv[i] in _VALUE_FLAGS else 1
    if i >= len(argv):
        return False
    name, rest = os.path.basename(argv[i]), argv[i + 1 :]
    if name == "jarvis":
        return True
    if re.fullmatch(r"python[0-9.]*", name):
        for j, word in enumerate(rest):
            if not word.startswith("-"):
                return False
            if word.startswith("-m"):
                module = word[2:] or (rest[j + 1] if j + 1 < len(rest) else "")
                return module == "jarvis" or module.startswith("jarvis.")
    if name in _SHELLS:
        for j, word in enumerate(rest):
            if not word.startswith("-"):
                return False
            if not word.startswith("--") and word.endswith("c"):
                return _line_starts_jarvis(" ".join(rest[j + 1 :]))
    return False


def _line_starts_jarvis(line: str) -> bool:
    """Whether any command in a shell command line or script is JARVIS's own CLI."""
    for part in re.split(r"\$\(|[\n;&|(){}`]", line):
        try:
            words = shlex.split(part, comments=True)
        except ValueError:
            words = part.split()
        if words and _starts_jarvis(words):
            return True
    return False


def _runs_jarvis_cli(task: dict) -> bool:
    params = task.get("params")
    if task.get("tool") not in _SHELL_TOOLS or not isinstance(params, dict):
        return False
    if task.get("tool") == "execute_command":
        args = params.get("args") or []
        args = [args] if isinstance(args, str) else list(args)
        # Joined and re-split: `sudo` given the one argument "jarvis providers"
        # still runs jarvis.
        line = " ".join(str(w) for w in [params.get("command") or "", *args])
    else:
        line = params.get(
            "script" if task.get("tool") == "execute_script" else "command"
        )
    return isinstance(line, str) and _line_starts_jarvis(line)


async def _guard_shell_tasks(
    app: Any, logger: Logger, tasks: list, seen: dict, goal_id: Optional[str] = None
) -> str:
    """Make a batch's shell calls runnable; refuse JARVIS's own CLI, two root calls.

    First, a batch that runs the jarvis CLI on any shell server is refused
    whole: the model ran `jarvis providers add` through the root shell, as told
    by VISION_ERROR, and the CLI as root rewrote the user's providers.json as
    root:root 0600, which the daemon could no longer read (2026-11-15). This
    reads the usual spellings only (a wrapper such as `timeout`, or text sent
    with send_input, gets past it); what holds as root is the CLI's own check
    in `cli.main`.

    Then, in order: a sudo in front of a root server's command goes, identical root
    calls merge (`pacman -Syu` and `sudo pacman -Syu` were sent together), one
    command sent as two shell tools runs once, package transactions become jobs (after the merge, since a job gets a
    fresh name), and then more than one root call is refused. Each call to a
    root server raises its own polkit password prompt, and polkit refuses a
    second while one is open ("Not authorized … This incident has been
    reported" within 0.4 s). Before that, a root call on the user's own files
    is sent back once (`_home_files_as_root`). Returns the refusal, or "".
    """
    hook_names = [t for t in tasks if _names_user_hooks(t)]
    if hook_names:
        emit_activity(
            app, "Refused: a shell call naming the hooks file", kind="dispatch"
        )
        listing = "; ".join(f"{t.get('tool')}: {_root_label(t)}" for t in hook_names)
        return (
            f"Dispatch refused: this batch touches JARVIS's hooks file through a "
            f"shell server ({listing}). Only the user edits hooks, in their own "
            "terminal. Nothing in this batch was sent. Do not retry it or look "
            "for another route to the same effect; tell the user what you wanted "
            "to run and why."
        )
    own = [t for t in tasks if _runs_jarvis_cli(t)]
    if own:
        emit_activity(app, "Refused: JARVIS's own CLI through a shell", kind="dispatch")
        listing = "; ".join(f"{t.get('tool')}: {_root_label(t)}" for t in own)
        return (
            f"Dispatch refused: this batch runs JARVIS's own jarvis command through "
            f"a shell server ({listing}). JARVIS's own settings and providers are "
            "changed by the user, in Settings (F2 in the TUI, or jarvis-app) or "
            "with the jarvis command in their own terminal, never through a shell: "
            "run there, as root, it rewrote the user's config files as root and "
            "JARVIS could no longer read them. Nothing in this batch was sent. Do "
            "not retry it or look for another way to run jarvis. Tell the user "
            "what to change and where, then carry on without it."
        )
    root = [t for t in tasks if await _runs_as_root(app, logger, t.get("server"), seen)]
    for task in root:
        if task.get("tool") in _SHELL_TOOLS:
            _drop_elevator(task)
    seen: set = set()
    kept: list = []
    for task in tasks:
        if any(task is r for r in root):
            key = json.dumps(
                [task.get("server"), task.get("tool"), task.get("params")],
                sort_keys=True,
                default=str,
            )
            if key in seen:
                continue
            seen.add(key)
        kept.append(task)
    tasks[:] = kept
    _one_run_per_command(tasks)
    _package_jobs(tasks)
    root = [t for t in tasks if any(t is r for r in root)]
    sent_back = _home_files_as_root(app, root, goal_id)
    if sent_back:
        return sent_back
    if len(root) < 2:
        return ""
    emit_activity(app, "Sent back: two root commands at once", kind="dispatch")
    listing = "; ".join(f"{t.get('tool')}: {_root_label(t)}" for t in root)
    return (
        f"Dispatch refused: this batch held {len(root)} calls to servers that run "
        "as root. Each one asks for the administrator password on the user's "
        "computer, and polkit refuses a second request while one is open, so "
        "they cannot run together. Nothing in this batch was sent. Send one, and "
        f"the next after its result comes back: {listing}."
    )


# A path in a parameter: `~` or `~name`, $HOME, or an absolute path. Not a
# slash inside a word, a URL or a relative path.
_PATH_IN_TEXT = re.compile(
    r"(?<![\w.:/~$-])(~[\w.-]*|\$HOME\b|\$\{HOME\}|/)([^\s'\";|&<>()`]*)"
)
_NOT_FILES = {"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _only_home_files(params: Any) -> bool:
    """Whether the parameters name paths, all of them in the user's home."""
    home = os.path.expanduser("~")
    user = os.path.basename(home)
    inside = False
    for text in _strings(params):
        for head, rest in _PATH_IN_TEXT.findall(text):
            if head == "/":
                path = os.path.normpath("/" + rest)
                if path in _NOT_FILES:
                    continue
                if path != home and not path.startswith(home + os.sep):
                    return False
            elif head.startswith("~") and head[1:] not in ("", user):
                return False
            inside = True
    return inside


def _as_the_user(tool: Any) -> list[str]:
    """Installed servers that do not run as root and have a tool of this name."""
    found = []
    for sid, manifest in installed_manifests().items():
        if manifest.get("scope") == "system":
            continue
        names = {
            t.get("name") for t in manifest.get("tools") or [] if isinstance(t, dict)
        }
        if tool in names:
            found.append(sid)
    return found


def _home_files_as_root(app: Any, root: list, goal_id: Optional[str]) -> str:
    """Send back, once, a call to a root server that works on the user's files only.

    Test B (2026-12-12): asked to delete ~/jarvis-test.txt, the model used the
    root shell, which the chat had used for pacman. As root `~` is /root, so
    the first rm failed; the second deleted the file as root. Both, and a
    `pacman -Ss` search before them, asked for the password, for nothing a
    user cannot do, and a file root writes in the home belongs to root after.
    Sent again, the call goes on to the card: a root-owned file in the home
    may need it.
    """
    mine = [t for t in root if _only_home_files(t.get("params"))]
    if not mine:
        return ""
    told = getattr(app, "_told_home_as_root", None)
    if told is None:
        told = app._told_home_as_root = set()
    key = (goal_id, _batch_fingerprint(mine))
    if key in told:
        return ""
    told.add(key)
    emit_activity(app, "Sent back: a root command on your own files", kind="dispatch")
    listing = "; ".join(
        f"{action_events.tool_title(t)}: "
        f"{action_events.tool_detail(t.get('params')) or _root_label(t)}"
        for t in mine
    )
    others = sorted({s for t in mine for s in _as_the_user(t.get("tool"))})
    where = (
        f" ({', '.join(others)} has the same tool)"
        if others
        else ", if one is installed"
    )
    return (
        f"Dispatch refused: {listing} goes to a server that runs every call as "
        "root, and it works only on files in the user's home. As root, ~ and "
        "$HOME are /root; the user's own files need no root, and no password; "
        "and a file root writes in the home belongs to root afterwards. Nothing "
        "was sent and the user was not asked. Send it to a server that runs as "
        f"the user{where}. Only if it does need root (a file root owns, say), "
        "send the same call again: it will go to the user's approval as usual."
    )


# Package managers that ask before a transaction, the subcommands that make
# one, and the flags that answer the question in advance.
_ASKS_BEFORE = {
    "pacman": {"--noconfirm"},
    "yay": {"--noconfirm"},
    "paru": {"--noconfirm"},
    "pamac": {"--no-confirm"},
    "apt": {"-y", "--yes", "--assume-yes"},
    "apt-get": {"-y", "--yes", "--assume-yes"},
    "dnf": {"-y", "--assumeyes"},
    "yum": {"-y", "--assumeyes"},
    "zypper": {"-y", "-n", "--non-interactive", "--no-confirm"},
}
_TRANSACTIONS = {
    "pamac": {"install", "upgrade", "update", "remove", "build"},
    "apt": {
        "install",
        "upgrade",
        "full-upgrade",
        "dist-upgrade",
        "remove",
        "purge",
        "autoremove",
        "reinstall",
    },
    "dnf": {
        "install",
        "upgrade",
        "update",
        "remove",
        "erase",
        "reinstall",
        "downgrade",
        "autoremove",
        "distro-sync",
    },
    "zypper": {
        "in",
        "install",
        "up",
        "update",
        "dup",
        "dist-upgrade",
        "rm",
        "remove",
        "patch",
    },
}
_TRANSACTIONS["apt-get"] = _TRANSACTIONS["apt"]
_TRANSACTIONS["yum"] = _TRANSACTIONS["dnf"]


def _asks_to_confirm(command: str, args: list) -> bool:
    """Whether this package-manager command will stop at a "[Y/n]"."""
    name = os.path.basename(command)
    answered = _ASKS_BEFORE.get(name)
    if answered is None or any(a in answered for a in args):
        return False
    if name in ("apt", "apt-get", "dnf", "yum", "zypper") and any(
        re.fullmatch(r"-[a-zA-Z]*y[a-zA-Z]*", a) for a in args
    ):
        return False
    if name in ("pacman", "yay", "paru"):
        op = next((a for a in args if a.startswith("-") and not a.startswith("--")), "")
        if not op:
            return name != "pacman" and not args
        if op.startswith("-S"):
            return not any(c in op[2:] for c in "silgp")
        return op.startswith(("-U", "-R"))
    sub = next((a for a in args if not a.startswith("-")), "")
    return sub in _TRANSACTIONS[name]


def _package_jobs(tasks: list) -> None:
    """Run a package transaction as a job, so its "[Y/n]" can be answered.

    execute_command gives a command no stdin: pacman synced, listed 141
    packages and died at "Proceed with installation? [Y/n]" (2026-11-10).
    As a run_job its question reaches the model in a reminder and the user
    through send_input's confirmation, the path designed on 2026-10-23.
    """
    for task in tasks:
        params = task.get("params")
        if task.get("tool") != "execute_command" or not isinstance(params, dict):
            continue
        command = params.get("command")
        args = [str(a) for a in params.get("args") or []]
        if not isinstance(command, str) or not _asks_to_confirm(command, args):
            continue
        op = next((a.lstrip("-") for a in args if not a.startswith("--")), "")
        stem = re.sub(
            r"[^A-Za-z0-9._-]", "", f"{os.path.basename(command)}-{op}".strip("-")
        )
        task["tool"] = "run_job"
        task["params"] = {
            "job": f"{stem[:50] or 'package'}-{uuid.uuid4().hex[:4]}",
            "command": shlex.join([command, *args]),
        }


def job_note(app: Any, signals: list) -> str:
    """Name the job behind each reminder, so a question in it can be answered.

    The model names a run_job itself, except one _package_jobs made from an
    execute_command, whose name it never saw.
    """
    by_pid = {info["pid"]: (name, info["server"]) for name, info in _jobs(app).items()}
    notes = []
    for signal in signals:
        if str(signal.get("type") or "").upper() != "REMIND":
            continue
        found = by_pid.get(signal.get("pid"))
        if found:
            name, server = found
            notes.append(
                f'\nJOB: pid {signal.get("pid")} is job "{name}" on {server}. To '
                f'answer a question in its output, dispatch send_input with "job": '
                f'"{name}" to that server.'
            )
    return "".join(notes)


def note_dispatched_tools(app: Any, pids: list, tasks: list) -> None:
    """Remember, and show, which server and tool each dispatched PID runs.

    Paired like GoalManager.link_dispatch_servers: this batch's INITs are the
    newest, so the trailing len(tasks) PIDs belong to these tasks in order,
    and an ambiguous pairing records nothing. Kept on the app rather than a
    goal, since a sign-in can finish after its goal is closed.
    """
    if not pids or not tasks or len(pids) < len(tasks):
        return
    action_events.tools_started(app, pids, tasks)
    from . import stop, turns

    stop.forget(app, pids)
    turns.forget(app, pids)
    known = getattr(app, "_pid_tools", None)
    if known is None:
        known = app._pid_tools = {}
    for pid, task in zip(pids[-len(tasks) :], tasks):
        if isinstance(task, dict) and task.get("server") and task.get("tool"):
            known[pid] = (task["server"], task["tool"])
            job = (task.get("params") or {}).get("job")
            if task["tool"] == "run_job" and isinstance(job, str) and job:
                _jobs(app)[job] = {"pid": pid, "server": task["server"]}


async def do_kill(app: Any, logger: Logger, pids: Any) -> None:
    if not app.dispatch.is_connected:
        return
    result = await app.dispatch.kill_tasks(pids)
    if "error" in result:
        logger.error(f"JARVIS: Kill error: {result['error']}")
    else:
        logger.info(f"JARVIS: Killed PID(s): {pids}")
        action_events.stopped(app, pids if isinstance(pids, list) else [pids])


async def do_defer(
    app: Any,
    logger: Logger,
    goal_id: str,
    duration: int,
    reason: str = "",
) -> None:
    if not app.dispatch.is_connected:
        logger.warning("JARVIS: Dispatch not connected, cannot defer goal")
        emit_activity(
            app, "Cannot set reminder: dispatch not connected.", kind="dispatch"
        )
        app.output_manager.handle_response(
            {"output": "I can't defer goals right now — dispatch is not connected."}
        )
        return

    label = f"goal_reminder:{goal_id}"
    metadata: dict[str, Any] = {"goal_id": goal_id, "type": "goal_defer"}
    if reason:
        metadata["reason"] = reason

    result = await app.dispatch.set_timer(label, duration, metadata)

    if "error" in result:
        logger.error(f"JARVIS: Timer error: {result['error']}")
        emit_activity(app, "Failed to set reminder timer.", kind="dispatch")
    else:
        timer_pid = result.get("pid", 0)
        app.goals.defer_goal(goal_id, timer_pid)
        logger.info(
            f"JARVIS: Deferred goal [{goal_id}] for {duration}s (timer PID {timer_pid})"
        )
        emit_activity(
            app,
            f"Reminder set for {duration}s (goal {goal_id}, timer pid {timer_pid}).",
            kind="dispatch",
        )
