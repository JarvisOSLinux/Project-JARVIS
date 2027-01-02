"""ROOT-level event handlers (user input, dispatch signals, confirmations)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from logging import Logger
from typing import Any, AsyncIterator, Callable, Sequence

from ..config import Config
from ..core import user_hooks
from ..core.secret_scrubber import redact_secrets, redaction_notice
from ..core.voice_state import VoiceState
from . import action_events, askpass, attachments, password_wait, stop, turns
from .io import (
    broadcast_to_gui_clients,
    enrich_pending_with_goals,
    session_list,
    set_gui_state,
)
from .llm_bridge import ask_llm
from .output_hooks import emit_activity, persist_assistant_turn
from .root_context import (
    build_root_context,
    chat_actions,
    compact_payload_for_llm,
    configure_call_hint,
    format_server_docs,
    now_line,
    required_config_keys,
    this_turn_line,
    use_docs_now,
)
from .session_commands import handle_slash_command, session_reply

_NO_LLM_MSG = (
    "No LLM provider configured. Add one with `/providers add` or in Settings "
    "(F2); JARVIS uses it from your next message."
)


def _ensure_llm(app: Any) -> Any:
    """The model, built now if a provider was added after JARVIS started (#315)."""
    if app.llm is None:
        from ..core.component_factory import ComponentFactory

        app.llm = ComponentFactory.create_llm()
    return app.llm


async def name_session(app: Any, text: str) -> None:
    """Name a new chat after its first message, on every screen's list."""
    if app.sessions.name_after(text):
        await broadcast_to_gui_clients(app, session_list(app))


async def on_user_input(
    app: Any, logger: Logger, text: str, attached: Sequence[Any] = ()
) -> None:
    """One thing the user said, with the files (runtime/attachments) sent with it."""
    # Scrubbed before anything below can keep it: the goal tree is archived to
    # disk, contextor's memory is searched on every later prompt, and the model
    # may be hosted. Slash commands get the raw text -- they never reach memory
    # or the model, and are where a secret could legitimately be entered (#242).
    clean, redacted = redact_secrets(text)
    logger.info(f"JARVIS: User input: '{clean}'")

    # Single funnel for every input source (voice, GUI/CLI socket, stdin) --
    # the GUI "message" handler already broadcasts this for its own path,
    # but voice-injected input had no PROCESSING signal at all before this.
    # When goals are already in flight, meta tells clients this input adds
    # a concurrent goal rather than starting from idle (#142).
    goals = getattr(app, "goals", None)
    already_active = goals.get_active_goals() if goals is not None else []
    if already_active:
        await set_gui_state(
            app,
            VoiceState.PROCESSING,
            {"concurrent_goals": len(already_active) + 1},
        )
    else:
        await set_gui_state(app, VoiceState.PROCESSING)

    if text.startswith("/"):
        reply = await stop.handle_command(app, logger, text)
        if reply is not None:
            attachments.discard(attached)
            session_reply(app, reply)
            return
        handled = handle_slash_command(app, text)
        if handled:
            attachments.discard(attached)
            return

    if _ensure_llm(app) is None:
        attachments.discard(attached)
        app.output_manager.handle_response({"output": _NO_LLM_MSG})
        return

    if redacted:
        app.output_manager.handle_response({"output": redaction_notice(redacted)})
    # What the session keeps: a restored chat shows "Attached: …". The model
    # gets the names only inside describe(), quoted: whoever named a file
    # chose its words, and NEW INPUT reads as the user's own.
    text = "\n".join(p for p in (clean, attachments.display_line(attached)) if p)
    said = clean or "(the user sent only the attached files)"

    app.sessions.ensure_session()
    attached = attachments.adopt(attached, app.sessions.current_id)
    await name_session(app, text)
    goal = app.goals.add_goal(text, chat_session=app.sessions.current_id)
    stop.claim_turn(app, goal.id)

    if app.contextor:
        app.contextor.auto_store_prompt(
            text,
            session_id=app.sessions.current_id,
        )

    async with turns.turn(app, goal.id):
        # Off the event loop: reading a PDF's text can take a while.
        about = (
            await asyncio.to_thread(attachments.describe, attached) if attached else ""
        )
        context = build_root_context(
            app, logger, new_input=said, attached=about, attached_files=attached
        )
        emit_activity(app, "Thinking about your request…", kind="llm")
        response = await ask_llm(app, logger, context, tag="root", mode="root")
        await app._act_on_root_response(response)


# Machine-readable failure codes: unambiguous enough to trust on their own.
_AUTH_ERROR_CODES = (
    "subscription_token_invalid",
    "invalid_api_key",
    "invalid_token",
    "token_invalid",
)

# Error-shaped phrasings. Bare "authentication" / "unauthorized" deliberately are
# NOT patterns: this runs over the serialized signal, tool output included, so a
# successful web search about OAuth would otherwise be read as an auth failure
# and its perfectly healthy server told to reconfigure itself.
_AUTH_ERROR_PHRASES = re.compile(
    r"(?:authentication|authorization|auth)[\s_-]+(?:failed|failure|error|required|denied)"
    r"|(?:401|403)\s*(?:unauthorized|forbidden)"
    r"|(?:unauthorized|forbidden)\s*[(\[]\s*(?:401|403)"
    r"|http[\s/]*(?:error[\s:]*)?(?:401|403)\b"
    r"|\"?status(?:[_ ]code)?\"?\s*[:=]\s*\"?(?:401|403)\b"
    r"|\b(?:invalid|expired|missing|bad)\s+(?:api[\s_-]?key|token|credential)",
    re.IGNORECASE,
)

# Only these can report a tool failure. REMIND says "still running" and KILL says
# "we terminated it" — neither is evidence a server needs reconfiguring, and both
# carry free text that can mention auth in passing.
_FAILURE_SIGNAL_TYPES = ("EXIT", "TIMEOUT")


def _contains_auth_error(text: str) -> bool:
    """True when the text looks like an authentication *failure*, not a mention."""
    lowered = text.lower()
    if any(code in lowered for code in _AUTH_ERROR_CODES):
        return True
    return _AUTH_ERROR_PHRASES.search(text) is not None


def _servers_by_signal(
    signals: list[dict[str, Any]], owning_goal: Any
) -> dict[int, str]:
    """Index into ``signals`` -> the server behind that signal's PID, where known.

    The goal's pid -> server map attributes each PID to its own task, so one
    failing task names one server. The pid -> batch-fingerprint map (#205) is
    only a fallback, and only for a single-task fingerprint: it covers a whole
    batch, so decoding a multi-task one would name servers that never failed —
    including, on the confirmation-resume path, ones the user denied. When the
    PID is unmapped and the fingerprint is batch-wide, name nothing; a missing
    hint beats a hint pointing at the wrong server.
    """
    from .dispatch_flow import _FP_FIELD_SEP, _FP_TASK_SEP

    found: dict[int, str] = {}
    pid_servers = getattr(owning_goal, "dispatch_pid_server", {}) or {}
    pid_fps = getattr(owning_goal, "dispatch_pid_fps", {}) or {}
    for index, sig in enumerate(signals):
        pid = sig.get("pid")
        server = pid_servers.get(pid)
        if not server:
            fingerprint = pid_fps.get(pid)
            if fingerprint and _FP_TASK_SEP not in fingerprint:
                server = fingerprint.split(_FP_FIELD_SEP)[0]
        if server:
            found[index] = server
    return found


# A setting's name as a server spells it in an error ("put it in this server's
# STEAM_API_KEY setting"). Only names with an underscore count: a bare word
# like URL or TOKEN is too likely to be ordinary text.
_SETTING_NAME = re.compile(
    r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])"
)


def _settings_named(text: str, props: Any) -> list[str]:
    """Declared settings whose names appear in a failure's text, in manifest order."""
    named = set(_SETTING_NAME.findall(text))
    return [
        p["key"] for p in props or [] if isinstance(p, dict) and p.get("key") in named
    ]


def failed_call_note(calls: list[str]) -> str:
    """FAILED_CALL: find out why a call failed before retrying it or giving up (#357).

    Replaying Yakup's `yay -R pfetch` ("target not found"; yay had installed
    pfetch-rs) on his model: without it, 4 of 8 runs told him pfetch was not
    installed; with it, none gave up. "status" stays out of the examples: the
    model took it for its own `status` action. The last sentence halves (8 to 4
    of 8) deleting a near match unasked (q3-report-final.pdf for "the q3
    report"); the approval card for the call is what really stops it.
    """
    if not calls:
        return ""
    return (
        f"\nFAILED_CALL: {'; '.join(calls)} failed. Before you run it again, or tell "
        "the user it cannot be done, find out why: make a call that only reads (a "
        "list, a search, a lookup) and compare what it reports with what you sent. "
        "If what the user asked about turns out to go by another name, tell the "
        "user what you found and ask before you change or remove it."
    )


def _failed_calls(app: Any, outcomes: list[dict[str, Any]]) -> list[str]:
    known = getattr(app, "_pid_tools", None) or {}
    calls = []
    for outcome in outcomes:
        # A REMIND carries no status code, which outcome() reads as failed.
        if outcome.get("type") not in _FAILURE_SIGNAL_TYPES:
            continue
        if action_events.outcome(outcome)[0] != "failed":
            continue
        pid = outcome.get("pid")
        server_tool = known.get(pid)
        if server_tool:
            server, tool = server_tool
            calls.append(f"{tool} ({server})")
        else:
            calls.append(f"Task {pid}")
    return calls


async def _config_hint_for_signals(
    app: Any,
    logger: Logger,
    signals: list[dict[str, Any]],
    owning_goal: Any,
    signal_text: str,
) -> str:
    """CONFIG_HINT block naming the exact config keys a failing server needs:
    its required keys after an auth failure, and any setting its failed call names.

    Re-homed into the EXIT-signal path: the dispatch result no longer flows back
    through dispatch_flow (#195 made the confirmed/dispatched path go silent and
    let EXIT signals drive the next ROOT turn), so without this a bad API key
    returns the same error every cycle, the repeat window never resets, and the
    #205 guard kills the goal instead of letting the LLM self-heal by calling
    configure_server with the right key names.
    """
    failures = [s for s in signals if s.get("type") in _FAILURE_SIGNAL_TYPES]
    if not failures:
        return ""
    auth = _contains_auth_error(signal_text)
    servers = _servers_by_signal(failures, owning_goal)
    # What each server's failed calls said, to find the settings it names. An
    # optional setting (a key that unlocks more tools) is never in the
    # required list, so a failure saying "put it in this server's STEAM_API_KEY
    # setting" got no hint, and the model told the user the task was blocked.
    said: dict[str, str] = {}
    for index, server in servers.items():
        status, text = action_events.outcome(failures[index])
        if status == "failed":
            said[server] = said.get(server, "") + "\n" + text
    if not auth and not any(_SETTING_NAME.search(text) for text in said.values()):
        return ""

    hint = ""
    for sid in sorted(set(servers.values()) if auth else said):
        try:
            manifest = await app.dispatch.get_server_manifest(sid)
        except Exception as e:  # a hint is best-effort; never break the turn
            logger.debug(f"Could not fetch manifest for {sid}: {e}")
            continue
        props = (manifest or {}).get("configurableProperties")
        required_keys = required_config_keys(props) if auth else []
        named = [
            k
            for k in _settings_named(said.get(sid, ""), props)
            if k not in required_keys
        ]
        if not required_keys and not named:
            continue
        current = (manifest or {}).get("config") or {}
        lines = [f"CONFIG_HINT: {sid} requires configuration."]
        if required_keys:
            lines.append(f"  Required key(s): {', '.join(required_keys)}")
        if named:
            states = ", ".join(
                f"{k} ({'set' if str(current.get(k) or '').strip() else 'not set'})"
                for k in named
            )
            lines.append(f"  Its error names the setting(s): {states}")
            lines.append(
                "  Ask for them with configure_server rather than ending the request: "
                "JARVIS opens a form for the user, and their answer resumes this request."
            )
        lines.extend(configure_call_hint(sid, props, required_keys + named))
        hint += "\n" + "\n".join(lines)
    return hint


# dispatch repeats a REMIND for as long as a task runs, and each one becomes its
# own ROOT turn queued behind app.llm_lock. When reminders arrive faster than
# the model answers, they pile up, and by the time one gets its turn the task
# may have finished, or a newer reminder may carry the same news. Answering
# those told a user to finish a sign-in that had already succeeded. So
# freshness is judged when the turn comes, not when the signal arrives.


def _signal_ledger(app: Any) -> tuple[set, dict]:
    """(PIDs whose task has ended, PID -> token of its newest REMIND)."""
    ledger = getattr(app, "_signal_ledger", None)
    if ledger is None:
        ledger = app._signal_ledger = (set(), {})
    return ledger


def _note_signal(
    app: Any, signal: dict[str, Any], exit_data: Any = None
) -> Callable[[], bool]:
    """Record a signal; return a check that says whether it has since gone stale.

    Only a plain REMIND can go stale. A REMIND that arrives merged with its
    EXIT (exit_data) is the outcome, and is treated as one.
    """
    finished, newest = _signal_ledger(app)
    pid = signal.get("pid")
    kind = str(signal.get("type") or "").upper()
    if kind in ("EXIT", "KILL") or exit_data is not None:
        finished.add(pid)
        # A user's post_tool hook sees each task end. Fire-and-forget: a hook
        # must never delay or fail the turn, and its output is the user's.
        if kind in ("EXIT", "KILL", "TIMEOUT"):
            # _note_signal is sync and is called without a loop in tests and in
            # the one-shot paths; a missing hook must never break the signal.
            try:
                asyncio.create_task(
                    user_hooks.note(
                        "post_tool",
                        {
                            "pid": pid,
                            "type": kind,
                            "server": signal.get("server"),
                            "tool": signal.get("tool"),
                        },
                    )
                )
            except RuntimeError:
                pass
        askpass.task_ended(pid)
        newest.pop(pid, None)
        _reminders_shown(app).pop(pid, None)
        _quiet_checks(app).pop(pid, None)
        _unread(app).discard(pid)
        _spoke_when_quiet(app).discard(pid)
        return lambda: False
    if kind != "REMIND" or pid is None:
        return lambda: False
    token = object()
    newest[pid] = token
    return lambda: pid in finished or newest.get(pid) is not token


# dispatch marks a finished MCP task "[hash=h] 200 <h>…" or "… 500 …". Only an
# explicit success counts: a sign-in that failed, or an EXIT in any other
# shape, shows the model nothing new.
_EXIT_OK = re.compile(r"(?:^|\]\s*)200\b")


async def _tools_after_login(app: Any, logger: Logger, signal: dict[str, Any]) -> str:
    """Fresh docs for a server whose `login` tool just succeeded, else "".

    A server signed in by a wrapper can only list its own login/status/logout
    before the sign-in: a hosted server (Notion) refuses to list its tools
    without a token. The model learned that short list at install time and,
    after a successful sign-in, told the user the server "only provides
    authentication tools". The manifest names the sign-in tool (`login`), so a
    successful EXIT of it is the moment to show the model the real list.
    """
    if str(signal.get("type") or "").upper() != "EXIT":
        return ""
    server_tool = (getattr(app, "_pid_tools", None) or {}).pop(signal.get("pid"), None)
    if not server_tool or not _EXIT_OK.search(str(signal.get("data") or "")):
        return ""
    server, tool = server_tool
    manifest = await app.dispatch.get_server_manifest(server)
    login = manifest.get("login") if isinstance(manifest, dict) else None
    if not isinstance(login, dict) or login.get("tool") != tool:
        return ""
    listed = await app.dispatch.list_server_tools(server)
    tools = listed.get("tools", []) if isinstance(listed, dict) else []
    logger.info(f"JARVIS: {server} signed in; refreshed its tools ({len(tools)})")
    docs = format_server_docs(
        server,
        tools,
        error=listed.get("error") if isinstance(listed, dict) else None,
        configurable_props=manifest.get("configurableProperties") or None,
    )
    return (
        f"\nTOOLS_AFTER_SIGN_IN: {server} is signed in now, so it offers more than "
        "the sign-in tools it listed before. Its current tools:\n"
        + docs
        + (use_docs_now(server) if tools else "")
    )


@dataclass
class _Arrived:
    """A signal waiting for its request's turn."""

    signal: dict[str, Any]
    exit_data: Any = None
    is_stale: Callable[[], bool] = lambda: False

    @property
    def outcome(self) -> dict[str, Any]:
        """The EXIT a merged REMIND carries, else the signal itself."""
        return self.exit_data if isinstance(self.exit_data, dict) else self.signal


def _result_read(app: Any, item: _Arrived) -> bool:
    """True for a task's end whose result the model already read in a turn."""
    kind = str(item.outcome.get("type") or "").upper()
    return kind in ("EXIT", "KILL", "TIMEOUT") and turns.result_seen(
        app, item.signal.get("pid")
    )


def _others_running(app: Any, goal: Any, items: list[_Arrived]) -> bool:
    """True when the request has tasks besides these that have not ended."""
    finished = _signal_ledger(app)[0]
    here = {i.signal.get("pid") for i in items}
    pids = getattr(goal, "task_pids", None)
    return isinstance(pids, list) and any(
        p not in finished and p not in here for p in pids
    )


_ENDS = ("EXIT", "KILL", "TIMEOUT")
_ENDED_AS = {"ok": "finished", "stopped": "was stopped", "exited": "ended"}


def _ended(goal: Any) -> bool:
    from ..dispatch.goal_manager import GoalStatus

    return getattr(goal, "status", None) in (GoalStatus.COMPLETED, GoalStatus.FAILED)


def _task_title(app: Any, pid: Any) -> str:
    """How an ended task reads to the user: its kept block's title and command."""
    sessions = getattr(app, "sessions", None)
    blocks = getattr(sessions, "blocks", None)
    session_id = getattr(sessions, "current_id", None)
    kept = (
        blocks.read(session_id, 40)
        if blocks is not None and isinstance(session_id, str) and session_id
        else []
    )
    for block in reversed(kept if isinstance(kept, list) else []):
        if isinstance(block, dict) and block.get("id") == f"tool:{pid}":
            detail = " ".join(str(block.get("detail") or "").split())
            if len(detail) > 60:
                detail = detail[:59] + "…"
            return str(block.get("title") or "") + (f": {detail}" if detail else "")
    return stop._title(app, pid)


def _results_nobody_waits_for(
    app: Any, logger: Logger, items: list[_Arrived]
) -> list[_Arrived]:
    """Tell the user in one line of each task JARVIS sent whose request has ended.

    An approval card for `yay -R pfetch-rs` was approved after its request
    had ended; its result started a turn with no request to answer, and the
    model went and listed the user's Steam library (2026-11-30). Such a
    result now only reaches the screen, like a task a stop left running.
    A reminder from one goes nowhere, and so does a result the model read
    in a check of the request before it ended it. Returns the signals of
    tasks JARVIS did not send (a deferred request's timer), which still get
    a turn.
    """
    sent = getattr(app, "_pid_tools", None) or {}
    rest = []
    for item in items:
        pid = item.signal.get("pid")
        if pid not in sent:
            rest.append(item)
            continue
        if str(item.outcome.get("type") or "").upper() not in _ENDS:
            continue
        sent.pop(pid, None)
        if _result_read(app, item):
            # Test A (2026-12-07): "list-calendars (microsoft-365) finished
            # after its request had ended", under the answer that had read it.
            logger.info(f"JARVIS: pid {pid} ended; its request read it and ended")
            continue
        word = _ENDED_AS.get(action_events.outcome(item.outcome)[0], "failed")
        text = f"{_task_title(app, pid)} {word} after its request had ended."
        logger.info(f"JARVIS: pid {pid} ended with no request waiting: {text}")
        app.output_manager.handle_response({"output": text})
        persist_assistant_turn(app, text)
    return rest


async def _to_turn(
    app: Any, logger: Logger, owning_goal: Any, items: list[_Arrived]
) -> None:
    """Answer signals in their request's lane (#284), or now when no request owns them.

    While the request's approval card waits, the turn may only wait or speak
    (`_answer_signals`), so it cannot plan again and show another card. A
    request that ends while its signals wait for their turn gets one line per
    task, like one that had ended when they came.
    """
    if not owning_goal or _ended(owning_goal):
        rest = _results_nobody_waits_for(app, logger, items)
        if rest and not owning_goal:
            await _answer_signals(app, logger, None, rest)
        return
    pids = [i.signal.get("pid") for i in items]
    if all(map(_plain_reminder, items)) and turns.busy(app, owning_goal.id):
        logger.info(
            f"JARVIS: Dropped a REMIND for pid(s) {pids}: a turn for goal "
            f"[{owning_goal.id}] is running, and the next reminder carries anything new"
        )
        return

    async def answer(batch: list[_Arrived]) -> None:
        if _ended(owning_goal):
            # Ended by the turn before this one, while these waited for theirs.
            _results_nobody_waits_for(app, logger, batch)
            return
        await _answer_signals(app, logger, owning_goal, batch)

    await turns.deliver(
        app,
        logger,
        owning_goal.id,
        items,
        answer,
        wait=_others_running(app, owning_goal, items),
    )


def _plain_reminder(item: _Arrived) -> bool:
    """A REMIND that does not also carry its task's EXIT."""
    kind = str(item.signal.get("type") or "").upper()
    return kind == "REMIND" and item.exit_data is None


_RUNNING_FOR = re.compile(r"^Running for \d+s\s*")


def _shows_nothing_new(app: Any, live: list[_Arrived], asked: list[str]) -> bool:
    """True when each reminder here shows what its task's last reminder turn did.

    Yakup's system update (2026-12-01): a reminder comes, nothing has
    changed, JARVIS stays quiet; when one shows pacman's "[Y/n]", it asks the
    user with a card. What a reminder shows is its task's output, the
    request's waiting card and the password popup's note; the seconds it has
    run do not count. A turn with a result in it is news.
    """
    if not live or not all(_plain_reminder(i) for i in live):
        return False
    shown = _reminders_shown(app)
    same = True
    for item in live:
        pid = item.signal.get("pid")
        news = (
            _RUNNING_FOR.sub("", action_events.signal_output(item.signal)[1]),
            tuple(asked),
            password_wait.popup_notes(app, [pid]),
        )
        same = same and shown.get(pid) == news
        shown[pid] = news
    return same


def _reminders_shown(app: Any) -> dict:
    """PID -> what its last reminder turn showed."""
    shown = getattr(app, "_reminders_shown", None)
    if shown is None:
        shown = app._reminders_shown = {}
    return shown


# A reminder with nothing new reaches the model again only after these gaps,
# doubling from the first to the last and starting over at news. Yakup's
# 2026-12-05 password wait: 742 such reminders in 12 hours, each a model call,
# until NVIDIA answered 429; this makes it about 30.
QUIET_CHECK_FIRST_SECONDS = 60
QUIET_CHECK_MAX_SECONDS = 1800


def _quiet_checks(app: Any) -> dict:
    """PID -> (when its next quiet reminder reaches the model, the gap before it)."""
    checks = getattr(app, "_quiet_checks", None)
    if checks is None:
        checks = app._quiet_checks = {}
    return checks


def _unread(app: Any) -> set:
    """PIDs whose news the model has not read: it could not be reached."""
    unread = getattr(app, "_unread_reminders", None)
    if unread is None:
        unread = app._unread_reminders = set()
    return unread


def _quiet_check_due(app: Any, pids: list) -> bool:
    """True when a reminder with nothing new should still reach the model.

    The model may still act on what it passed over (a "[Y/n]" it did not
    answer) or see a job stuck, so it is asked now and then, less often the
    longer nothing changes.
    """
    now = time.monotonic()
    checks = _quiet_checks(app)
    if not any(checks.get(pid, (now, 0))[0] <= now for pid in pids):
        return False
    for pid in pids:
        gap = checks.get(pid, (now, QUIET_CHECK_FIRST_SECONDS // 2))[1]
        gap = min(gap * 2, QUIET_CHECK_MAX_SECONDS)
        checks[pid] = (now + gap, gap)
    return True


def _news_now(app: Any, pids: list) -> None:
    """News reached the model: the next quiet one waits the first gap."""
    now = time.monotonic()
    for pid in pids:
        _quiet_checks(app)[pid] = (
            now + QUIET_CHECK_FIRST_SECONDS,
            QUIET_CHECK_FIRST_SECONDS,
        )
        _spoke_when_quiet(app).discard(pid)


def _spoke_when_quiet(app: Any) -> set:
    """PIDs whose job went quiet and was told of since its last news."""
    spoke = getattr(app, "_spoke_when_quiet", None)
    if spoke is None:
        spoke = app._spoke_when_quiet = set()
    return spoke


def _may_speak(app: Any, pids: list, nothing_new: bool, asked: list[str]) -> bool:
    """Whether a reminder turn's reply is shown with PROGRESS_MESSAGES off.

    In Yakup's Test A (2026-12-06) pacman's progress bars changed at every
    reminder, so each one was news, and the update said "87 of 202", then
    "finished upgrading … running post-transaction hooks", then more, six
    messages after the "y" where one was wanted. A job still printing is
    working: its reply is not shown. One that has gone quiet may be waiting
    on something, so it is told once, until it prints again; not when a card
    or the password popup already asks the user, which say it themselves.
    The model is asked either way and may act.
    """
    if not nothing_new or asked or password_wait.popup_notes(app, pids):
        return False
    spoke = _spoke_when_quiet(app)
    if all(pid in spoke for pid in pids):
        return False
    spoke.update(pids)
    return True


def _card_note(asked: list[str]) -> str:
    """What a signal's turn is told while its request's card waits."""
    return (
        "\nAWAITING_APPROVAL: this request already waits for the user to approve "
        f"{json.dumps(asked)}. Nothing of it is sent until they decide, so do not "
        'ask again or start anything else. Say nothing ({"action": "wait"}), or '
        "tell them in a sentence what waits for them or what a result here says "
        "(respond)."
    )


def late_approval_note(calls: list[str], ended: list[str]) -> str:
    """LATE_APPROVAL: a call approved after what it was for had ended, and failed.

    Yakup, 2026-12-01: a card is not taken back when its task ends first;
    the approved call fails, JARVIS is told, and it ends by asking the user
    what they want, in words rather than with another card.
    """
    if not calls:
        return ""
    return (
        f"\nLATE_APPROVAL: {'; '.join(calls)} ran when the user approved it, after "
        f"{'; '.join(ended)} had ended while the approval waited; that is likely "
        "why it failed. Do not start anything again on your own: tell the user "
        "what happened, ask what they want now (for example, start it again or "
        "leave it), and complete the request with that question as your reply."
    )


async def _answer_signals(
    app: Any, logger: Logger, owning_goal: Any, items: list[_Arrived]
) -> None:
    """One ROOT turn for signals of one request (or of none).

    Context is built when the turn comes, not when the signals arrived, so it
    reflects every result in by then.
    """
    live = [i for i in items if not i.is_stale()]
    if not live:
        logger.info(
            f"JARVIS: Dropped stale REMIND(s) for pid(s) "
            f"{[i.signal.get('pid') for i in items]}: the task has finished or a "
            "newer reminder replaced it"
        )
        return
    read = [i for i in live if _result_read(app, i)]
    if read:
        logger.info(
            f"JARVIS: Dropped the result(s) of pid(s) "
            f"{[i.signal.get('pid') for i in read]}: the model read them in an "
            "earlier turn (a status check)"
        )
        live = [i for i in live if i not in read]
        if not live:
            return
    goal_id = getattr(owning_goal, "id", None)
    # Read before the model answers: the user may decide meanwhile, and an
    # answer written under the card must not send the same call again.
    asked = turns.card_lines(app, goal_id)
    pids = [i.signal.get("pid") for i in live]
    if asked and not Config.PROGRESS_MESSAGES and all(_plain_reminder(i) for i in live):
        # Under its request's card the turn may only wait or speak, and with
        # progress messages off a reminder turn's words are not shown there:
        # in Test A (2026-12-07, third run) two such turns took 17 and 42 s,
        # and the Steam answer waited behind the second.
        logger.info(
            f"JARVIS: REMIND for pid(s) {pids} not put to the model: its "
            "request's approval card waits, and nothing it could say would be "
            "shown"
        )
        return
    unread = _unread(app) & set(pids)
    nothing_new = _shows_nothing_new(app, live, asked) and not unread
    quiet = nothing_new and not Config.PROGRESS_MESSAGES
    if quiet and not _quiet_check_due(app, pids):
        logger.info(
            f"JARVIS: REMIND for pid(s) {pids} shows nothing new; the model is "
            "not asked until the next quiet check"
        )
        return
    if not nothing_new:
        _news_now(app, [i.signal.get("pid") for i in live if _plain_reminder(i)])
    hide = (
        all(_plain_reminder(i) for i in live)
        and not Config.PROGRESS_MESSAGES
        and not _may_speak(app, pids, nothing_new, asked)
    )
    draft = turns.take_draft(app, goal_id)
    one = live[0] if len(live) == 1 else None
    outcomes = [i.outcome for i in live]

    if owning_goal:
        goal_ctx = app.goals.get_goal_context(owning_goal.id)
        parts = [now_line()]
        if goal_ctx:
            parts.append(f"INTENT: {owning_goal.description}")
            parts.append(f"GOAL_STATE: {compact_payload_for_llm(goal_ctx)}")
        kept = this_turn_line(app)
        if kept:
            parts.append(kept)
        actions = chat_actions(
            app,
            getattr(owning_goal, "chat_session", None)
            or getattr(app.sessions, "current_id", None),
        )
        if actions:
            parts.append(actions)
        if one:
            parts.append(f"SIGNAL: {json.dumps(one.signal)}")
        else:
            parts.append(f"SIGNALS: {json.dumps(outcomes)}")
        summary = app.sessions.load_summary()
        if summary:
            parts.append(f"CONVERSATION_SUMMARY: {summary}")
        context = "\n".join(parts)
        logger.debug(
            f"JARVIS: Signal context scoped to goal [{owning_goal.id}] "
            f"({owning_goal.description[:60]})"
        )
    elif one:
        context = build_root_context(app, logger, signal=one.signal)
    else:
        context = build_root_context(app, logger)
        context += f"\nSIGNALS: {json.dumps(outcomes)}"

    note = action_events.command_note(one.exit_data or one.signal) if one else ""
    if note:
        context += "\n" + note
    if one and one.exit_data:
        context += (
            f"\nREMIND_COMPLETED: Reminder fired for pid={one.signal.get('pid')}, "
            f"but the task finished before the LLM was reached.\n"
            f"EXIT_DATA: {compact_payload_for_llm(one.exit_data)}"
        )

    signal_text = "".join(
        json.dumps(i.signal)
        + (compact_payload_for_llm(i.exit_data) if i.exit_data is not None else "")
        for i in live
    )
    # A merged REMIND+EXIT arrives typed REMIND but carries the real EXIT
    # (event_merger.py). Hint off the outcome, not off the wrapper.
    context += await _config_hint_for_signals(
        app, logger, outcomes, owning_goal, signal_text
    )
    if asked:
        turns.ended_under_card(
            app,
            goal_id,
            [
                _task_title(app, i.signal.get("pid"))
                for i in live
                if str(i.outcome.get("type") or "").upper() in _ENDS
            ],
        )
    # Before _tools_after_login, which takes each finished pid's tool off the map.
    failed, late, ended_before = [], [], []
    for outcome in outcomes:
        ended = (
            turns.take_approved_after(app, outcome.get("pid"))
            if str(outcome.get("type") or "").upper() in _ENDS
            else []
        )
        call = _failed_calls(app, [outcome])
        if call and ended:
            late += call
            ended_before += [t for t in ended if t not in ended_before]
        else:
            failed += call
    if not asked:
        context += failed_call_note(failed)
    context += late_approval_note(late, ended_before)
    for outcome in outcomes:
        context += await _tools_after_login(app, logger, outcome)
    context += stop.stopped_note(app, goal_id)
    from .dispatch_flow import job_note, not_sent_note

    if not asked:
        # A turn under the request's card may only wait or speak, so what the
        # batch held back waits for one that can send it.
        context += not_sent_note(app, goal_id)

    if asked:
        context += _card_note(asked)
    else:
        context += job_note(app, [i.signal for i in live])
    context += password_wait.popup_notes(
        app,
        [
            i.signal.get("pid")
            for i in live
            if str(i.signal.get("type") or "").upper() == "REMIND"
        ],
    )
    if quiet and hide:
        context += (
            "\nNOTHING_NEW: these reminders show what the last ones did. Say "
            'nothing ({"action": "wait"}) unless something needs doing; a message '
            "would not be shown."
        )
    elif quiet:
        context += (
            "\nGONE_QUIET: the job has printed nothing since the last reminder. If "
            "it waits on something, tell the user in a sentence what it waits on; "
            'otherwise say nothing ({"action": "wait"}).'
        )
    elif hide:
        context += (
            "\nPROGRESS: the job is still working. A message would not be shown, "
            "since progress messages are off: act only if something needs doing "
            '(a question in the output is answered with a card), else {"action": '
            '"wait"}.'
        )
    if draft is not None and draft.step is not None:
        context += (
            f"\nDRAFT_NOT_SENT: your step {draft.output} was not taken: what is "
            "above came in while you wrote it. Take it again only if it still "
            "needs doing now; otherwise carry on from what is above."
        )
    elif draft is not None:
        context += (
            f"\nDRAFT_NOT_SENT: your reply {json.dumps(draft.output)} was not "
            "shown: what is above came in while you wrote it. Say what is true "
            "now (respond), keeping what still holds, or carry on with the "
            "request if it is not done."
        )

    response = await ask_llm(
        app,
        logger,
        context,
        tag="root",
        mode="root",
        skip_if=lambda: all(i.is_stale() for i in live),
    )
    if response is None:
        logger.info(
            f"JARVIS: Dropped a stale REMIND for pid(s) "
            f"{[i.signal.get('pid') for i in live]}: the task has finished or a "
            "newer reminder replaced it"
        )
        return
    if isinstance(response, dict) and response.get("unreachable"):
        if not nothing_new:
            # At 17:58 on 2026-12-05 pacman's "[Y/n]" came while no provider
            # answered, and every later reminder showed the same, so it read
            # as old news. It stays news until the model has read it; the
            # user is told once that the model cannot be reached.
            _unread(app).update(pids)
            if unread:
                logger.info(
                    f"JARVIS: the model is still unreachable for pid(s) {pids}; "
                    "the user was told the first time"
                )
                return
            hide = False
        else:
            # A quiet check stays quiet, and the next one may still speak.
            hide = True
            _spoke_when_quiet(app).difference_update(pids)
    else:
        _unread(app).difference_update(pids)
    with (
        turns.words_only(bool(asked)),
        turns.nothing_new(hide),
        turns.carrying(draft is not None),
        turns.answering_reminders(all(_plain_reminder(i) for i in live)),
    ):
        await app._act_on_root_response(response)


async def on_dispatch_signal(app: Any, logger: Logger, signal: dict[str, Any]) -> None:
    # Extract EventMerger enrichment keys before passing the signal downstream.
    remind_completed = signal.pop("_remind_completed", False)
    exit_data = signal.pop("_exit", None)

    sig_type = signal.get("type")
    sig_pid = signal.get("pid")
    logger.info(
        f"JARVIS: Dispatch signal: type={sig_type}, pid={sig_pid}"
        + (" (task already completed — REMIND+EXIT merged)" if remind_completed else "")
    )
    if str(sig_type or "").upper() == "KILL":
        # dispatch records a KILL only for a kill JARVIS asked for, and whoever
        # asked has acted on its result. The model would only hear of its own
        # kill again, and a task the user stopped is never the model's to hear of.
        _note_signal(app, signal)
        action_events.on_signal(app, signal)
        stop.detached(app, signal)
        return
    if sig_type:
        emit_activity(
            app, f"Dispatch signal: {sig_type} (pid {sig_pid})", kind="dispatch"
        )

    if app.llm is None:
        logger.warning("Dispatch signal received but no LLM configured — ignoring")
        return

    app.goals.update_from_signal(signal)
    is_stale = _note_signal(app, signal, exit_data)
    action_events.on_signal(app, signal, exit_data)
    # A task a /stop left running reaches the screen only, never the model.
    if stop.detached(app, signal, exit_data):
        return

    # The turn is scoped to the goal that owns this PID. If none does (e.g. a
    # timer from defer), it gets the full root context instead.
    owning_goal = app.goals.find_goal_by_task_pid(sig_pid) if sig_pid else None
    await _to_turn(app, logger, owning_goal, [_Arrived(signal, exit_data, is_stale)])


async def on_dispatch_signals(
    app: Any, logger: Logger, signals: list[dict[str, Any]]
) -> None:
    """Handle a merged fire_wake=false batch as ONE ROOT turn (#189).

    dispatch delivers these together because they belong to one settled session,
    so ROOT sees every outcome at once and answers once — no per-signal turns
    guessing about siblings they weren't handed.
    """
    if not signals:
        return

    pids = [s.get("pid") for s in signals]
    logger.info(
        f"JARVIS: Dispatch batch: {len(signals)} signal(s), pids={pids}, "
        f"types={[s.get('type') for s in signals]}"
    )
    emit_activity(app, f"Dispatch batch: {len(signals)} result(s)", kind="dispatch")

    if app.llm is None:
        logger.warning("Dispatch batch received but no LLM configured — ignoring")
        return

    items = []
    for sig in signals:
        app.goals.update_from_signal(sig)
        is_stale = _note_signal(app, sig)
        action_events.on_signal(app, sig)
        if not stop.detached(app, sig):
            items.append(_Arrived(sig, None, is_stale))
    if not items:
        return

    # A fire_wake=false batch is one session, so all PIDs share a goal; scope the
    # turn to it. Fall back to full root context if none owns the PIDs.
    owning_goal = None
    for item in items:
        pid = item.signal.get("pid")
        if pid is not None:
            owning_goal = app.goals.find_goal_by_task_pid(pid)
            if owning_goal:
                break
    await _to_turn(app, logger, owning_goal, items)


async def on_confirmation_response(
    app: Any, logger: Logger, data: dict[str, Any]
) -> None:
    pending = app.confirmation.resolve(data)
    if pending is None:
        return
    await _resume_after_confirmation(app, logger, pending)


def _confirm_outcome(pending: Any) -> tuple[str, str]:
    """The confirmation block's status and detail.

    ``approved_tasks`` also holds the batch's tools that needed no approval,
    so it says nothing about what was asked: a request denied beside one of
    those read "approved". A request CONFIRMATION_TIMEOUT denied is
    "unanswered", since nobody refused it.
    """
    denied = ", ".join(pending.denied_tools)
    asked_approved = any(
        detail.get("task") in pending.approved_tasks
        for detail in pending.confirm_details
    )
    if pending.unanswered_after is not None:
        waited = f"{pending.unanswered_after:g}"
        return "unanswered", f"No answer within {waited} s: {denied}"
    if pending.denied_tools and not asked_approved:
        return "denied", ""
    allowed = getattr(pending, "allowed_for_chat", None)
    if allowed:
        return "approved", f"Allowed for the rest of this chat: {', '.join(allowed)}"
    return "approved", f"Denied: {denied}" if pending.denied_tools else ""


def _denial_note(pending: Any) -> str:
    """What the model is told about the tools that did not run."""
    denied = ", ".join(pending.denied_tools)
    if pending.unanswered_after is not None:
        return (
            f"\nNO_ANSWER: nobody answered the request to run {denied} within "
            f"{pending.unanswered_after:g} s (CONFIRMATION_TIMEOUT), so it did "
            "not run. The user did not refuse it: tell them the request timed "
            "out and ask whether to try again."
        )
    return f"\nUSER_DENIAL: Action {denied} was denied by the user"


@asynccontextmanager
async def _card_turn(app: Any, pending: Any) -> AsyncIterator[None]:
    """A turn kept to the card's request, which /stop can cancel."""
    stop.claim_turn(app, pending.session_id)
    async with turns.turn(app, pending.session_id, kept=True):
        yield


async def _resume_edit(app: Any, logger: Logger, pending: Any, edit: dict) -> None:
    """Write an approved edit, or tell the model what the user refused."""
    from ..core import edit_proposal

    approved = not pending.denied_tools or bool(pending.approved_tasks)
    if not approved:
        async with _card_turn(app, pending):
            context = build_root_context(app, logger) + _denial_note(pending)
            response = await ask_llm(
                app, logger, context, tag="root-edit-denied", mode="root"
            )
            await app._act_on_root_response(response)
        return

    target = edit["target"]
    try:
        edit_proposal.apply(target, edit["before"], edit["after"])
    except edit_proposal.EditError as e:
        async with _card_turn(app, pending):
            context = build_root_context(app, logger) + f"\nEDIT_FAILED: {e}"
            response = await ask_llm(
                app, logger, context, tag="root-edit-failed", mode="root"
            )
            await app._act_on_root_response(response)
        return

    emit_activity(app, f"Edited {target}", kind="dispatch")
    async with _card_turn(app, pending):
        context = (
            build_root_context(app, logger)
            + f"\nEDIT_DONE: {target} was written. Tell the user in one line what changed."
        )
        response = await ask_llm(
            app, logger, context, tag="root-edit-done", mode="root"
        )
        await app._act_on_root_response(response)


async def _resume_after_confirmation(app: Any, logger: Logger, pending: Any) -> None:
    """Close the card, send what was approved, and give the model a turn if needed.

    What was approved goes out at once, outside any turn: turns run one at a
    time, whichever request they are for, and in Test C (2026-12-12) an
    approval given while two other requests' turns ran went out 96 s later,
    its card open on every other screen until then. Only what the model is
    told (a refusal, a send that failed) waits for a turn, kept to the
    card's request.
    """
    action_events.end(app, f"confirm:{pending.request_id}", *_confirm_outcome(pending))
    ended_meanwhile = turns.take_ended_under_card(app, pending.session_id)

    logger.info(
        f"JARVIS: Confirmation resolved: id={pending.request_id}, "
        f"approved={len(pending.approved_tasks)}, "
        f"denied={len(pending.denied_tools)}"
    )

    # This is the one true point where _pending actually changes, regardless
    # of which channel resolved it (CLI, GUI, TUI, desktop notification, or
    # an opted-back-in timeout) -- so it's the right place to keep every
    # connected GUI client's pending-confirmations view in sync.
    if getattr(app, "_gui_clients", None):
        asyncio.create_task(
            broadcast_to_gui_clients(
                app,
                {
                    "type": "confirmation_list",
                    "confirmations": enrich_pending_with_goals(app),
                },
            )
        )

    # After the broadcast: an edit card decided on one screen stayed open on
    # the others.
    edit = (getattr(pending, "dispatch_context", None) or {}).get("edit")
    if isinstance(edit, dict):
        await _resume_edit(app, logger, pending, edit)
        return

    if app.llm is None:
        logger.warning("Confirmation resolved but no LLM configured — ignoring")
        return

    if pending.denied_tools and not pending.approved_tasks:
        from .dispatch_flow import not_sent_note

        async with _card_turn(app, pending):
            context = (
                build_root_context(app, logger)
                + _denial_note(pending)
                + not_sent_note(app, pending.session_id)
            )
            response = await ask_llm(
                app, logger, context, tag="root-confirmation-denied", mode="root"
            )
            await app._act_on_root_response(response)
        return

    if pending.approved_tasks:
        # Scope the dispatch to the owning goal and link the returned PIDs back
        # to it, exactly as the direct path does (dispatch_flow.py:361-368).
        # Without this, tasks that went through a confirmation are detached from
        # their goal and every signal they produce logs "No goal found for PID"
        # and falls back to full root context (#190).
        from .dispatch_flow import (
            _extract_pids_from_result,
            note_dispatched_tools,
            refuse_approved,
        )

        refused = await refuse_approved(app, logger, pending.approved_tasks)
        result = (
            {"error": refused}
            if refused
            else await app.dispatch.send_tasks(
                pending.approved_tasks, session_id=pending.session_id
            )
        )
        # A sign-in tool is gated (elevated), so its PID is recorded here, not
        # only on the direct path: its EXIT is when the model is shown the
        # server's full tool list (_tools_after_login).

        note_dispatched_tools(
            app, _extract_pids_from_result(result), pending.approved_tasks
        )
        turns.approved_after(app, _extract_pids_from_result(result), ended_meanwhile)

        if pending.session_id:
            pids = _extract_pids_from_result(result)
            if pids:
                if app.goals.get_goal(pending.session_id) is None:
                    # A confirmation persisted across a restart outlives its
                    # goal — goals are archived at shutdown (#146). The tasks
                    # are already dispatched; every link_* below is a no-op for
                    # a missing goal, so say so once and carry on (#224).
                    logger.info(
                        "Confirmation %s resumed without goal %s "
                        "(dismissed, or archived across a restart); "
                        "dispatched unlinked",
                        pending.request_id,
                        pending.session_id,
                    )
                app.goals.link_tasks(pending.session_id, pids)
                # Per-PID server attribution over the APPROVED subset — the only
                # tasks that actually ran. Keeping this separate from the
                # fingerprint is what makes a denied server structurally unable
                # to show up in a later CONFIG_HINT.
                app.goals.link_dispatch_servers(
                    pending.session_id, pids, pending.approved_tasks
                )
                # Re-establish the pid -> fingerprint mapping the direct path sets
                # at dispatch time (dispatch_flow.py). Without it the repeat guard
                # can never see a confirmation-gated tool's EXIT as progress, so a
                # genuinely advancing gated tool trips the guard (#205). Reuse the
                # exact fingerprint record_dispatch counted (the full original
                # batch), not one recomputed from the approved subset.
                if pending.fingerprint:
                    app.goals.link_dispatch_fingerprint(
                        pending.session_id, pending.fingerprint, pids
                    )

        send_error = isinstance(result, dict) and "error" in result
        # On the clean happy path (tasks accepted, nothing denied) go silent —
        # the tasks' EXIT signals drive the next ROOT turn once real results
        # exist. Only drive a turn here for what the signals won't carry: a
        # synchronous send error, or denied tools the user should hear about (#195).
        if not send_error and not pending.denied_tools:
            emit_activity(
                app, "Running approved tools; awaiting results…", kind="dispatch"
            )
            return

        async with _card_turn(app, pending):
            context = build_root_context(app, logger)
            if send_error:
                context += f"\nDISPATCH_ERROR: {compact_payload_for_llm(result)}"
            else:
                context += f"\nDISPATCH_RESULT: {compact_payload_for_llm(result)}"

            if pending.denied_tools:
                context += _denial_note(pending)

            response = await ask_llm(
                app, logger, context, tag="root-confirmation-result", mode="root"
            )
            await app._act_on_root_response(response)
