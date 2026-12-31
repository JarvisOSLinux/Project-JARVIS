"""Lifecycle helpers for startup, runtime service wiring, and shutdown."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import Callable
from logging import Logger
from typing import Any, Dict, Optional

from ..config import Config
from ..core.voice_state import VoiceState
from ..llm import runner as llm_runner
from ..platform import current as platform
from . import action_events, attachments
from .io import (
    apply_confirmation_decision,
    broadcast_to_gui_clients,
    enrich_pending_with_goals,
    on_gui_action,
    on_gui_activity,
    set_gui_state,
)
from .stop import is_package_manager
from .voice_activation_thread import run_voice_activation


def install_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_callback: Callable[[], None],
    interrupt_callback: Optional[Callable[[], None]] = None,
) -> None:
    """Register SIGTERM (graceful stop) and SIGINT (interrupt_callback, else stop)."""
    platform.install_signal_handlers(loop, stop_callback, interrupt_callback)


async def start_askpass_relay(app: Any, logger: Logger) -> Optional[Any]:
    """The sudo password popup's relay (#310), on Linux with a GUI socket.

    Started before dispatch, whose environment carries the relay's helper and
    socket to dmcp. It runs whatever the setting says: dmcp asks it before
    each elevation, so turning SUDO_PASSWORD_POPUP on or off needs no restart.
    """
    if not Config.JARVIS_GUI_SOCKET or not sys.platform.startswith("linux"):
        return None
    from .askpass import AskpassRelay
    from .io import _broadcast_soon

    relay = AskpassRelay(lambda message: _broadcast_soon(app, message))
    try:
        await relay.start()
    except OSError as e:
        logger.warning(f"JARVIS: the sudo password popup is unavailable: {e}")
        return None
    return relay


async def connect_dispatch_nonfatal(dispatch: Any, logger: Logger) -> None:
    """Connect to dispatch, but continue in conversation-only mode on failure."""
    try:
        await dispatch.connect()
    except Exception as e:
        logger.warning(f"JARVIS: Could not connect to dispatch: {e}")
        logger.info("JARVIS: Running in conversation-only mode")


async def bootstrap_tool_index_nonfatal(
    dispatch: Any, embeddings: Any, logger: Logger
) -> None:
    """Ensure the embedding model and sync the tool index, when dispatch is up.

    `Jarvis.run` runs this beside the sockets, not before them: it fetches every
    registry source, and on 2026-12-30 it held every client off for 76 s after
    a restart. Searches meanwhile use the index the last sync left. It no
    longer counts servers first: `dmcp count` fetched every source again, and
    the manifest of each entry naming no transport (all 44 of them), 42 s, to
    decide whether a sync with nothing to sync was worth running.
    """
    if not (dispatch.is_connected and embeddings):
        return

    try:
        await dispatch.ensure_embedding_model(embeddings)
        await dispatch.sync_index()
        logger.info("JARVIS: Tool vector index synced")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"JARVIS: Tool index sync failed (non-fatal): {e}")


# Delay before the first registry sweep. Startup already spends its budget on
# connecting dispatch and syncing the tool index; drift is hours-old news by
# definition, so it waits until the daemon is answering the user.
UPDATE_SWEEP_FIRST_DELAY = 60.0


async def update_sweep_once(app: Any, logger: Logger, reported: set[str]) -> set[str]:
    """Refresh the adapter's drift/revocation cache once, returning what it named.

    ``reported`` is the previous pass's notable set: warnings fire on change, not
    on every sweep, so a revoked server that nobody has uninstalled yet does not
    turn the log into a wall of the same line every six hours.
    """
    try:
        rows = await app.dispatch.check_updates()
    except Exception as e:
        logger.debug(f"JARVIS: registry update sweep failed (non-fatal): {e}")
        return reported

    cache = {row["id"]: row for row in rows if isinstance(row, dict) and row.get("id")}
    app.dispatch.update_cache = cache

    notable = set()
    for sid, row in cache.items():
        if row.get("trust_status") == "removed":
            notable.add(f"{sid} REVOKED")
        elif row.get("update_available"):
            notable.add(f"{sid} update available")

    if notable and notable != reported:
        logger.warning("JARVIS: MCP registry sweep — " + ", ".join(sorted(notable)))
    return notable


async def run_update_sweep(app: Any, logger: Logger) -> None:
    """Poll dmcp for registry drift and revocation on a slow loop (#39).

    Without it a revoked server is only ever discovered by the call that fails
    on it — too late for dispatch to refuse the call in the first place.
    """
    interval = Config.UPDATE_CHECK_INTERVAL_MIN * 60
    if interval <= 0:
        return

    reported: set[str] = set()
    delay = UPDATE_SWEEP_FIRST_DELAY
    while True:
        await asyncio.sleep(delay)
        delay = interval
        reported = await update_sweep_once(app, logger, reported)


def _broadcast_confirmation_notice(app: Any, message: dict[str, Any]) -> None:
    """Forward a confirmation notification to whichever socket(s) have
    clients connected, plus a refreshed pending list for GUI clients so an
    already-open Permission Requests view updates the moment a new one
    arrives, not just when one gets resolved.

    The list goes through enrich_pending_with_goals so this emitter carries the
    same goal_description (#192) as the other two confirmation_list emitters
    (io.py's list_confirmations query, root_handlers' resolution broadcast).
    This is the create-time broadcast — the primary way an open view is
    populated — so without it the field would appear only after some unrelated
    re-query.
    """
    if Config.JARVIS_OUTPUT_SOCKET and app._output_clients:
        app._on_output_for_broadcast(message)
    if app._gui_clients:
        asyncio.create_task(broadcast_to_gui_clients(app, message))
        asyncio.create_task(
            broadcast_to_gui_clients(
                app,
                {
                    "type": "confirmation_list",
                    "confirmations": enrich_pending_with_goals(app),
                },
            )
        )


def _notify_voice_output_state(app: Any, state: VoiceState) -> None:
    """Bridge OutputManager's synchronous SPEAKING/IDLE callback onto the
    event loop. handle_response() already runs on the loop thread (called
    from async ROOT handlers), so this only needs to schedule a task -- no
    cross-thread handoff, unlike the voice thread's own state broadcasts."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(set_gui_state(app, state))
    except RuntimeError:
        pass


def stdin_is_tty() -> bool:
    """True if stdin is a TTY (interactive chat mode)."""
    return hasattr(sys.stdin, "isatty") and sys.stdin.isatty()


def resolve_user_source(app: Any) -> Optional[Callable[[], Any]]:
    """Resolve stdin user source unless TUI owns the terminal input."""
    if app.tui_mode:
        return None
    return app._await_user_input if stdin_is_tty() else None


def apply_queued_confirmation_decisions(app: Any, logger: Logger) -> int:
    """Replay decisions taken through `jarvis confirm` while the daemon was off.

    Each queued message goes through `apply_confirmation_decision`, the same
    translation a live socket client's message gets, so per-task indices,
    approve-all expansion, the GUI broadcast and the #146 goal-gone resume
    logging all behave identically. Ids that are unknown or already resolved
    fall out in `resolve()` as a warn-and-skip, which is the wanted outcome.

    Trust: the queue file is protected by the same same-user filesystem
    boundary the local socket model relies on, and is trusted exactly that far
    — no further. On Windows the file's inherited ACL is the analogue.

    The file is dropped only after every decision has been injected. Re-running
    a consumed decision is a harmless warn-and-skip, so a crash mid-apply costs
    at most a repeated no-op.
    """
    from ..core.confirmation_manager import (
        clear_decision_queue,
        decision_queue_path,
        load_decision_queue,
    )

    path = decision_queue_path()
    decisions = load_decision_queue(path, quarantine=True)
    if not decisions:
        clear_decision_queue(path)
        return 0

    applied = 0
    for decision in decisions:
        if apply_confirmation_decision(app, decision) is None:
            logger.warning(
                "JARVIS: Ignoring unrecognised queued decision %r", decision.get("type")
            )
            continue
        applied += 1

    clear_decision_queue(path)
    logger.info(
        "JARVIS: applied %d queued confirmation decision(s) from offline review",
        applied,
    )
    return applied


def apply_queued_setup_completions(app: Any, logger: Logger) -> int:
    """Drop setups that `jarvis setups` completed or cancelled while the daemon was off.

    The CLI already wrote the values and ran the setup script itself, so all
    that is left is the queue entry. The goal that asked for the server was
    archived at that shutdown, so there is nothing to resume.
    """
    from ..core.confirmation_manager import clear_decision_queue, load_decision_queue
    from ..core.setup_queue import completion_queue_path

    path = completion_queue_path()
    done = 0
    for entry in load_decision_queue(path, quarantine=True):
        setup = app.setups.pop(str(entry.get("id") or ""))
        if setup is not None:
            done += 1
            logger.info(
                f"JARVIS: setup of {setup.server_id} was {entry.get('type')} offline"
            )
    clear_decision_queue(path)
    return done


async def start_runtime_services(app: Any, logger: Logger) -> dict[str, Any]:
    """Start event sources and optional socket/voice runtime services."""
    user_source = resolve_user_source(app)
    app.events.start(
        signal_window_source=app.dispatch.get_signal_window,
        user_source=user_source,
    )
    # Route signals PUSHED by dispatch (notifications/message) into the same
    # merged event queue as polled signals, so ROOT is woken on task completion
    # without waiting for a poll (#26). A single signal becomes one turn; a
    # merged fire_wake=false batch becomes one turn for the group (#189).
    # Deduplicated against the poll fallback.
    app.dispatch.set_signal_sink(app.events.enqueue_pushed)

    app.output_manager.set_state_callback(
        lambda state: _notify_voice_output_state(app, state)
    )

    voice_thread: Optional[threading.Thread] = None
    if app.voice_manager:
        voice_thread = threading.Thread(
            target=run_voice_activation,
            args=(app, logger),
            daemon=True,
            name="jarvis-voice",
        )
        voice_thread.start()
        logger.info("JARVIS: Voice activation started (dual input)")

    input_socket_task: Optional[asyncio.Task] = None
    if Config.JARVIS_INPUT_SOCKET:
        from ..core.socket_security import harden_socket_path, warn_if_allow_all

        harden_socket_path(Config.JARVIS_INPUT_SOCKET)
        warn_if_allow_all(Config.CONFIRMATION_MODE)
        input_socket_task = asyncio.create_task(app._run_socket_listener())
        logger.info(f"JARVIS: Socket listener at {Config.JARVIS_INPUT_SOCKET}")

    # Wire confirmation manager's event injector so responses flow
    # through the event loop instead of blocking.
    app.confirmation.set_event_injector(app.events.inject_confirmation_response)

    # Offline review catches up here: the merged queue is running and the
    # injector is wired, so a decision queued with the daemon down resolves on
    # the first turns of this run — whether or not any socket is enabled.
    apply_queued_confirmation_decisions(app, logger)
    apply_queued_setup_completions(app, logger)
    # Files attached in an earlier run and never sent with a message.
    attachments.sweep_pending()

    output_socket_task: Optional[asyncio.Task] = None
    if Config.JARVIS_OUTPUT_SOCKET:
        app.output_manager.add_output_callback(app._on_output_for_broadcast)
        output_socket_task = asyncio.create_task(app._run_output_socket_listener())
        logger.info(f"JARVIS: Output socket at {Config.JARVIS_OUTPUT_SOCKET}")

    gui_socket_task: Optional[asyncio.Task] = None
    if Config.JARVIS_GUI_SOCKET:
        from ..core.socket_security import harden_socket_path

        harden_socket_path(Config.JARVIS_GUI_SOCKET)
        app.output_manager.add_output_callback(app._on_gui_output)
        app.output_manager.add_activity_callback(
            lambda event: on_gui_activity(app, event)
        )
        app.output_manager.add_action_callback(lambda event: on_gui_action(app, event))
        gui_socket_task = asyncio.create_task(app._run_gui_socket_listener())
        logger.info(f"JARVIS: GUI socket at {Config.JARVIS_GUI_SOCKET}")

    # Confirmation notifications need to reach whichever socket(s) are
    # actually enabled -- previously this only ever wired to the legacy
    # output socket, so a GUI-only setup (no JARVIS_OUTPUT_SOCKET) never
    # got a confirmation_request at all.
    if Config.JARVIS_OUTPUT_SOCKET or Config.JARVIS_GUI_SOCKET:
        app.confirmation.set_output_callback(
            lambda message: _broadcast_confirmation_notice(app, message),
            has_clients=lambda: bool(app._output_clients) or bool(app._gui_clients),
        )

    update_sweep_task: Optional[asyncio.Task] = None
    if Config.UPDATE_CHECK_INTERVAL_MIN > 0:
        update_sweep_task = asyncio.create_task(run_update_sweep(app, logger))
        logger.info(
            "JARVIS: Registry update sweep every "
            f"{Config.UPDATE_CHECK_INTERVAL_MIN}min"
        )

    # Opt-in, off by default -- see jarvis/server/openai_compat.py's
    # module docstring for why this is the one deliberate exception to
    # JARVIS having no TCP listener.
    openai_server = None
    if Config.OPENAI_SERVER_ENABLED:
        from ..server.openai_compat import OpenAICompatServer

        openai_server = OpenAICompatServer(app.llm.provider)
        openai_server.start()

    # Opt-in, off by default -- see jarvis/server/ollama_compat.py.
    ollama_server = None
    if Config.OLLAMA_SERVER_ENABLED:
        from ..server.ollama_compat import OllamaCompatServer

        ollama_server = OllamaCompatServer(app.llm.provider)
        ollama_server.start()

    return {
        "input_socket": input_socket_task,
        "output_socket": output_socket_task,
        "gui_socket": gui_socket_task,
        "update_sweep": update_sweep_task,
        "voice_thread": voice_thread,
        "openai_server": openai_server,
        "ollama_server": ollama_server,
    }


def cancel_task_if_running(task: Optional[asyncio.Task]) -> None:
    """Cancel task if it exists and has not completed."""
    if task and not task.done():
        task.cancel()


def join_voice_thread_if_running(
    thread: Optional[threading.Thread], timeout: float = 2.0
) -> None:
    """Best-effort join of the voice-activation thread on shutdown (#146).

    request_stop() already flips app._running, which run_voice_activation's
    loop notices within one poll interval and exits via -- this just waits
    for that to actually happen instead of trusting the daemon thread to be
    killed silently whenever the process happens to exit.
    """
    if thread and thread.is_alive():
        thread.join(timeout=timeout)


def stop_http_server_if_running(server: Optional[Any]) -> None:
    """Stop an opt-in HTTP compat server (OpenAI or Ollama) if it was started."""
    if server is not None and server.is_running:
        server.stop()


# A second Ctrl+C within this window confirms quitting with work still running.
QUIT_CONFIRM_WINDOW_SECONDS = 10.0


async def pending_work(app: Any) -> list[str]:
    """What quitting now would cut short, one line per item, for the user to confirm.

    Running tool calls and timers come from dispatch; requests still waiting
    on the model are the in-flight goal turns. Empty means quitting loses
    nothing and needs no confirmation.
    """
    lines: list[str] = []
    goal_of: dict[Any, str] = {}
    for goal in app.goals.get_active_goals():
        for pid in goal.task_pids:
            goal_of[pid] = goal.description
    if app.dispatch.is_connected:
        for task in await app.dispatch.get_task_status(tail=0):
            if task.get("state") != "running":
                continue
            if task.get("type") == "timer":
                line = (
                    f"timer \"{task.get('label')}\" (fires in {task.get('fires_in')} s)"
                )
            else:
                line = f"{task.get('server')} · {task.get('tool')}"
                record = next(
                    (
                        a
                        for a in action_events.running(app)
                        if a["id"] == f"tool:{task.get('pid')}"
                    ),
                    None,
                )
                if record and is_package_manager(record.get("detail", "")):
                    line += (
                        f" — {record['detail'][:60]}: changing packages; quitting "
                        "now stops it mid-way and can leave the system broken"
                    )
            goal = goal_of.get(task.get("pid"))
            if goal:
                line += f": {goal[:80]}"
            lines.append(line)
    waiting = sum(1 for t in getattr(app, "_event_tasks", ()) if not t.done())
    if waiting:
        lines.append(f"{waiting} request(s) still waiting on the model")
    return lines


async def force_stop(app: Any, logger: Logger) -> None:
    """Quit without waiting: kill running tasks, cancel in-flight turns, stop."""
    if app.dispatch.is_connected:
        running = [
            t.get("pid")
            for t in await app.dispatch.get_task_status(tail=0)
            if t.get("state") == "running" and t.get("pid") is not None
        ]
        if running:
            logger.info(f"JARVIS: Quitting now; killing running tasks {running}")
            await app.dispatch.kill_tasks(running)
    current = asyncio.current_task()
    for task in list(getattr(app, "_event_tasks", ())):
        if task is not current and not task.done():
            task.cancel()
    request_stop(app)


def make_interrupt_handler(app: Any, logger: Logger) -> Callable[[], None]:
    """Ctrl+C: quit at once when nothing is running, else list it and ask again.

    Like a desktop asking before it shuts down with apps open: the first
    Ctrl+C lists what is still running and changes nothing; a second one
    within QUIT_CONFIRM_WINDOW_SECONDS stops it all and quits. SIGTERM keeps
    the graceful path, since nobody is there to confirm.
    """
    loop = asyncio.get_running_loop()
    state: dict[str, Any] = {"armed_at": None, "tasks": set()}

    async def handle() -> None:
        now = loop.time()
        armed_at = state["armed_at"]
        if armed_at is not None and now - armed_at <= QUIT_CONFIRM_WINDOW_SECONDS:
            logger.warning("JARVIS: Quitting now and stopping what was running.")
            await force_stop(app, logger)
            return
        state["armed_at"] = now
        lines = await pending_work(app)
        if not lines:
            request_stop(app)
            return
        listing = "\n".join(f"  - {line}" for line in lines)
        logger.warning(
            f"JARVIS: Still running:\n{listing}\n"
            f"Press Ctrl+C again within {QUIT_CONFIRM_WINDOW_SECONDS:.0f} s to "
            "quit now and stop them."
        )

    def start() -> None:
        task = loop.create_task(handle())
        state["tasks"].add(task)
        task.add_done_callback(state["tasks"].discard)

    def on_interrupt() -> None:
        loop.call_soon_threadsafe(start)

    return on_interrupt


def request_stop(app: Any) -> None:
    """Request graceful shutdown (e.g. from signal handler or a GUI client's
    shutdown_request -- both funnel through here, so SIGTERM/SIGINT and the
    socket protocol trigger the exact same sequence, per #146)."""
    app._running = False
    if app.voice_manager and hasattr(app.voice_manager, "activation"):
        try:
            app.voice_manager.activation.stop_listening()
        except Exception:
            pass
    app.events.request_shutdown()


def build_shutdown_snapshot(app: Any) -> Dict[str, Any]:
    """Final-state snapshot broadcast on shutdown_request (#146): current GUI
    state, still-unresolved goals, the active session id, and a timestamp."""
    return {
        "state": app._gui_state,
        "goals": [g.to_context() for g in app.goals.get_active_goals()],
        "session_id": app.sessions.current_id if app.sessions else None,
        "timestamp": time.time(),
    }


async def broadcast_shutdown_notice(app: Any, logger: Logger) -> None:
    """Broadcast DAEMON_SHUTDOWN + the final-state snapshot to every
    connected GUI client. Must run before the GUI socket listener task is
    cancelled -- cancelling it clears app._gui_clients in its own cleanup,
    so broadcasting after that point would silently reach nobody.
    """
    if not app._gui_clients:
        return
    logger.info(
        f"JARVIS: Broadcasting shutdown notice to {len(app._gui_clients)} client(s)"
    )
    snapshot = build_shutdown_snapshot(app)
    await broadcast_to_gui_clients(app, {"type": "DAEMON_SHUTDOWN", **snapshot})


async def shutdown(app: Any, logger: Logger) -> None:
    """Tear down event sources, sockets, dispatch, and contextor.

    Goal state is archived unconditionally first -- dismiss_completed/
    dismiss_failed only ever ran for terminal goals, so without this any
    still-PENDING/ACTIVE/DEFERRED goal had zero on-disk trace once the
    process exited (#146).
    """
    app._running = False
    archived = app.goals.archive_all()
    if archived:
        logger.info(f"JARVIS: Archived {len(archived)} in-flight goal(s) on shutdown")
    app.output_manager.remove_output_callback(app._on_output_for_broadcast)
    app.output_manager.remove_output_callback(app._on_gui_output)
    await app.events.stop()
    await app.dispatch.disconnect()
    if app.contextor:
        app.contextor.disconnect()
    llm_runner.stop_all()
    logger.info("JARVIS: Shutdown complete")
