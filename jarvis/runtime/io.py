"""Socket and output-broadcast runtime helpers."""

from __future__ import annotations

import asyncio
import json
import time
from logging import Logger
from typing import Any, Optional, Sequence

from ..config import Config
from ..core import settings
from ..core.providers import (
    KEY_REMOVED,
    add_provider,
    edit_provider,
    list_providers,
    move_provider,
    remove_provider,
)
from ..core.secret_scrubber import redact_secrets
from ..core.voice_state import VoiceState
from ..platform import current as platform
from . import action_events
from .attachments import AttachmentError, Uploads


async def run_socket_listener(app: Any, logger: Logger) -> None:
    """Listen on IPC endpoint for external text/JSON input."""
    path = Config.JARVIS_INPUT_SOCKET
    if not path:
        return
    server = await platform.create_ipc_server(
        path, lambda r, w: handle_socket_connection(app, logger, r, w)
    )
    try:
        await asyncio.Future()
    except asyncio.CancelledError:
        pass
    finally:
        server.close()
        await server.wait_closed()
        platform.ipc_cleanup(path)


async def handle_socket_connection(
    app: Any,
    logger: Logger,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Handle one input socket connection; route lines into the event loop."""
    if not await platform.ipc_verify_peer(reader, writer):
        logger.warning("JARVIS: Rejected socket connection — peer verification failed")
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return
    try:
        while app._running:
            line = await reader.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue

            # Check for confirmation responses / queries — handled here,
            # never treated as chat input.
            if text.startswith("{"):
                try:
                    msg = json.loads(text)
                    handled = await _handle_confirmation_query(
                        app, msg, writer
                    ) or await _handle_setup_query(app, msg, writer)
                    if handled:
                        continue
                    if msg.get("type") == "confirmation_response":
                        app.events.inject_confirmation_response(msg)
                        continue
                except json.JSONDecodeError:
                    pass

            app.events.inject_user_input(text)
            on_user_message(app, text)
            logger.info(f"JARVIS: Socket input: {text[:80]}...")
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def enrich_pending_with_goals(app: Any) -> list[dict[str, Any]]:
    """list_pending() plus each item's owning goal description (#192).

    ``session_id`` is the goal id (#190); resolve it here rather than in
    ConfirmationManager, which has no GoalManager reference.
    """
    pending = app.confirmation.list_pending()
    goals = getattr(app, "goals", None)
    for item in pending:
        goal = (
            goals.get_goal(item["session_id"])
            if goals and item.get("session_id")
            else None
        )
        item["goal_description"] = goal.description if goal else None
    return pending


async def _handle_confirmation_query(
    app: Any, msg: dict, writer: asyncio.StreamWriter
) -> bool:
    """Handle list/approve/deny confirmation queries, shared by both sockets.

    Returns True if `msg` was a confirmation query and has been handled (the
    caller should not fall through to its own message routing for it).
    """
    msg_type = msg.get("type")

    if msg_type == "list_confirmations":
        await _gui_write(
            writer,
            {
                "type": "confirmation_list",
                "confirmations": enrich_pending_with_goals(app),
            },
        )
        return True

    ack = apply_confirmation_decision(app, msg)
    if ack is None:
        return False
    await _gui_write(writer, {"type": "ack", "for": msg_type, "message": ack})
    return True


async def _handle_setup_query(
    app: Any, msg: dict, writer: asyncio.StreamWriter
) -> bool:
    """`jarvis setups` over either socket (#254): list, complete, cancel.

    Completing carries only the setup's id. The values were already written to
    dmcp by whoever filled the form, so no setting ever crosses the socket.
    Returns True if `msg` was a setup message and has been answered.
    """
    msg_type = msg.get("type")
    if msg_type == "list_setups":
        await _gui_write(writer, {"type": "setup_list", "setups": app.setups.list()})
        return True
    if msg_type not in ("setup_completed", "cancel_setup"):
        return False
    setup = app.setups.find(str(msg.get("id") or ""))
    if setup is None:
        await _gui_write(
            writer,
            {"type": "error", "message": f"No pending setup {msg.get('id')!r}"},
        )
        return True
    app.events.inject_setup_result({"type": msg_type, "id": setup.setup_id})
    done = "is finishing" if msg_type == "setup_completed" else "dropped"
    await _gui_write(
        writer,
        {
            "type": "ack",
            "for": msg_type,
            "message": f"JARVIS {done} the setup of {setup.server_id}.",
        },
    )
    return True


def apply_confirmation_decision(app: Any, msg: dict) -> str | None:
    """Turn one approve/deny protocol message into injected event(s).

    Returns the ack text, or None if `msg` is not a decision. This is the sole
    translation from the wire protocol to `CONFIRMATION_RESPONSE` events, so
    every client — socket, GUI, and the offline queue replayed at startup —
    resolves through identical injections.
    """
    msg_type = msg.get("type")

    if msg_type == "approve_confirmation":
        response = {
            "type": "confirmation_response",
            "id": msg.get("id", ""),
            "approved": True,
        }
        # "Allow for this chat" (#353); the manager grants it only where the
        # card offered it.
        if msg.get("for_chat") is True:
            response["for_chat"] = True
        app.events.inject_confirmation_response(response)
        if response.get("for_chat"):
            return f"Approved {msg.get('id', '')} and allowed it for this chat"
        return f"Approved {msg.get('id', '')}"

    if msg_type == "deny_confirmation":
        app.events.inject_confirmation_response(
            {
                "type": "confirmation_response",
                "id": msg.get("id", ""),
                "approved": False,
            }
        )
        return f"Denied {msg.get('id', '')}"

    if msg_type == "partial_approve_confirmation":
        # Per-task decision (#187): approve a subset of a batched confirmation
        # by index; the rest are denied. `approved_indices` is a list of ints
        # into the confirmation's items (as sent in the request `details`).
        indices = msg.get("approved_indices", [])
        app.events.inject_confirmation_response(
            {
                "type": "confirmation_response",
                "id": msg.get("id", ""),
                "approved_indices": indices,
            }
        )
        return f"Resolved {msg.get('id', '')} ({len(indices)} approved)"

    if msg_type == "approve_all_confirmations":
        ids = [c["id"] for c in app.confirmation.list_pending()]
        shown = msg.get("ids")
        if isinstance(shown, list):
            # Only what the client showed: a request that came in after it
            # drew its list was never seen by whoever pressed the button.
            ids = [cid for cid in ids if cid in shown]
        for cid in ids:
            app.events.inject_confirmation_response(
                {"type": "confirmation_response", "id": cid, "approved": True}
            )
        return f"Approved {len(ids)} confirmation(s)"

    return None


def on_output_for_broadcast(app: Any, response: dict[str, Any]) -> None:
    """Schedule async broadcast of response to output subscribers."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(broadcast_to_output_clients(app, response))
    except RuntimeError:
        pass


async def broadcast_to_output_clients(app: Any, response: dict[str, Any]) -> None:
    """Send response JSON line to all connected output clients."""
    line = json.dumps(response, ensure_ascii=False) + "\n"
    data = line.encode("utf-8")
    dead: list[asyncio.StreamWriter] = []
    for writer in app._output_clients:
        try:
            writer.write(data)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            dead.append(writer)
    for writer in dead:
        if writer in app._output_clients:
            app._output_clients.remove(writer)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def run_output_socket_listener(app: Any, logger: Logger) -> None:
    """Listen on IPC endpoint for output subscribers (apps/widgets)."""
    path = Config.JARVIS_OUTPUT_SOCKET
    if not path:
        return
    server = await platform.create_ipc_server(
        path, lambda r, w: handle_output_connection(app, logger, r, w)
    )
    try:
        await asyncio.Future()
    except asyncio.CancelledError:
        pass
    finally:
        app._output_clients.clear()
        server.close()
        await server.wait_closed()
        platform.ipc_cleanup(path)


async def handle_output_connection(
    app: Any,
    logger: Logger,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Handle output subscriber lifecycle."""
    if not await platform.ipc_verify_peer(reader, writer):
        logger.warning("JARVIS: Rejected output connection — peer verification failed")
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return

    app._output_clients.append(writer)
    logger.info(
        f"JARVIS: Output subscriber connected ({len(app._output_clients)} total)"
    )
    try:
        await reader.read()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        if writer in app._output_clients:
            app._output_clients.remove(writer)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        logger.debug("JARVIS: Output subscriber disconnected")


# ---------------------------------------------------------------------------
# GUI socket — bidirectional structured JSON for desktop apps
# ---------------------------------------------------------------------------


async def run_gui_socket_listener(app: Any, logger: Logger) -> None:
    """Listen on IPC endpoint for GUI app connections (bidirectional)."""
    path = Config.JARVIS_GUI_SOCKET
    if not path:
        return
    server = await platform.create_ipc_server(
        path, lambda r, w: handle_gui_connection(app, logger, r, w)
    )
    try:
        await asyncio.Future()
    except asyncio.CancelledError:
        pass
    finally:
        app._gui_clients.clear()
        server.close()
        await server.wait_closed()
        platform.ipc_cleanup(path)


DEFAULT_CLIENT_LABEL = "unlabeled"

# Pushed events a client receives only when its `hello` asks for them. A
# client that predates them would choke on an unknown type: jarvis-app shows
# every unknown message as an alert.
SUBSCRIBABLE = frozenset(
    {
        "activity",
        "action",
        "user_message",
        # The sudo password popup (runtime/askpass.py, #310).
        "password_request",
        "password_request_done",
    }
)


def _subscriptions(app: Any) -> dict:
    subs = getattr(app, "_gui_subscriptions", None)
    if subs is None:
        subs = app._gui_subscriptions = {}
    return subs


def _uploads(app: Any, writer: Any) -> Uploads:
    """The files this connection is uploading or has uploaded and not sent."""
    uploads = getattr(app, "_gui_uploads", None)
    if uploads is None:
        uploads = app._gui_uploads = {}
    return uploads.setdefault(writer, Uploads())


async def handle_gui_connection(
    app: Any,
    logger: Logger,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Handle a bidirectional GUI client connection."""
    if not await platform.ipc_verify_peer(reader, writer):
        logger.warning("JARVIS: Rejected GUI connection — peer verification failed")
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return

    app._gui_clients[writer] = DEFAULT_CLIENT_LABEL
    logger.info(f"JARVIS: GUI client connected ({len(app._gui_clients)} total)")

    try:
        await _gui_write(writer, {"type": "state", "state": app._gui_state})
    except Exception:
        pass

    try:
        while app._running:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=60.0)
            except asyncio.TimeoutError:
                try:
                    await _gui_write(writer, {"type": "ping"})
                except Exception:
                    break
                continue

            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue

            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue

            await _process_gui_message(app, logger, msg, writer)

    except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
        pass
    finally:
        app._gui_clients.pop(writer, None)
        _subscriptions(app).pop(writer, None)
        _uploads(app, writer).close()
        app._gui_uploads.pop(writer, None)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        logger.info("JARVIS: GUI client disconnected")


async def _process_gui_message(
    app: Any,
    logger: Logger,
    msg: dict,
    writer: asyncio.StreamWriter,
) -> None:
    """Route an incoming GUI protocol message."""
    msg_type = msg.get("type")

    if await _handle_confirmation_query(app, msg, writer) or await _handle_setup_query(
        app, msg, writer
    ):
        return

    if msg_type == "message":
        content = msg.get("content", "").strip()
        ids = msg.get("attachments")
        try:
            attached = _uploads(app, writer).take(ids) if ids else []
        except AttachmentError as e:
            await _gui_write(writer, {"type": "error", "message": str(e)})
            # The client shows "working" once it sends; nothing was started.
            await _gui_write(writer, {"type": "state", "state": app._gui_state})
            return
        if content or attached:
            await set_gui_state(app, VoiceState.PROCESSING)
            app.events.inject_user_input(content, attachments=attached)
            on_user_message(app, content, sender=writer, attachments=attached)
            logger.info(
                f"JARVIS: GUI input: {content[:80]}... ({len(attached)} attached)"
            )

    elif msg_type == "upload_chunk":
        reply = _uploads(app, writer).chunk(msg)
        if reply is not None:
            await _gui_write(writer, reply)

    elif msg_type == "upload_cancel":
        _uploads(app, writer).cancel(msg.get("upload"))

    elif msg_type == "confirmation_response":
        app.events.inject_confirmation_response(msg)

    elif msg_type == "hello":
        label = str(msg.get("label", "")).strip()
        if label:
            app._gui_clients[writer] = label
            logger.info(f"JARVIS: GUI client identified as '{label}'")
        wanted = msg.get("subscribe")
        if isinstance(wanted, list):
            _subscriptions(app)[writer] = SUBSCRIBABLE & {str(w) for w in wanted}
            relay = getattr(app, "askpass", None)
            if relay is not None and "password_request" in _subscriptions(app)[writer]:
                # A request made before this client connected still waits.
                for request in relay.pending():
                    await _gui_write(writer, request)

    elif msg_type == "list_password_requests":
        # A client that started after a request went out (jarvis-app's page
        # listens only once it has loaded) asks for what still waits.
        relay = getattr(app, "askpass", None)
        for request in relay.pending() if relay is not None else []:
            await _gui_write(writer, request)

    elif msg_type in ("password_response", "password_cancel"):
        # Never logged: the message carries the password.
        relay = getattr(app, "askpass", None)
        if relay is None:
            why: Optional[str] = "JARVIS is not asking for a password."
        elif msg_type == "password_response":
            why = relay.answer(msg.get("id"), msg.get("password"))
        else:
            why = relay.cancel(msg.get("id"))
        if why:
            await _gui_write(writer, {"type": "error", "message": why})

    elif msg_type == "list_clients":
        await _gui_write(
            writer,
            {"type": "client_list", "clients": list(app._gui_clients.values())},
        )

    elif msg_type == "shutdown_request":
        logger.info("JARVIS: shutdown_request received over the GUI socket")
        app.stop()

    elif msg_type == "start_listening":
        # Toggles whether the wake-word listener is enabled at all -- a
        # separate, orthogonal concept from the WOKEN/CAPTURING/PROCESSING/
        # SPEAKING session lifecycle in VoiceState, so it keeps its own
        # plain-string state rather than reusing VoiceState.IDLE.
        vm = app.voice_manager
        if not (
            vm
            and hasattr(vm, "activation")
            and getattr(vm, "wake_loop_running", False)
            and vm.activation.start_listening()
        ):
            await _gui_write(
                writer,
                {
                    "type": "error",
                    "message": "The wake word can't start: voice isn't working "
                    "on the computer JARVIS runs on.",
                },
            )
            # jarvis-app shows "listening" as soon as it asks; put it back.
            await _gui_write(writer, {"type": "state", "state": app._gui_state})
            return
        await set_gui_state(app, "listening")
        note_change_from_phone(app, writer, "Voice listening turned on")

    elif msg_type == "stop_listening":
        if app.voice_manager and hasattr(app.voice_manager, "activation"):
            app.voice_manager.activation.stop_listening()
        await set_gui_state(app, "idle")
        note_change_from_phone(app, writer, "Voice listening turned off")

    elif msg_type == "stop_stream":
        await broadcast_to_gui_clients(
            app, {"type": "response", "content": "", "done": True}
        )
        await set_gui_state(app, VoiceState.IDLE)

    elif msg_type == "get_settings":
        await _gui_write(writer, {"type": "settings", "settings": settings.describe()})

    elif msg_type == "set_setting":
        await _handle_set_setting(app, msg, writer)

    elif msg_type == "list_providers":
        await _gui_write(
            writer, {"type": "provider_list", "providers": list_providers()}
        )

    elif msg_type == "list_models":
        await _gui_write(writer, await _handle_list_models(msg))

    elif msg_type == "pull_model":
        await _handle_pull_model(msg, writer)

    elif msg_type == "add_provider":
        await _reply_or_broadcast_providers(
            app,
            writer,
            _handle_add_provider(msg),
            f"Provider {msg.get('ptype')}/{msg.get('model')} added",
        )

    elif msg_type == "edit_provider":
        fields = msg.get("fields") if isinstance(msg.get("fields"), dict) else {}
        response, notice = _handle_edit_provider(msg)
        await _reply_or_broadcast_providers(
            app,
            writer,
            response,
            f"Provider {msg.get('name')} changed"
            + (", with a new API key" if fields.get("key") else "")
            + (", its old key removed" if notice else ""),
        )
        if notice:
            await _gui_write(writer, {"type": "provider_error", "message": notice})

    elif msg_type == "remove_provider":
        await _reply_or_broadcast_providers(
            app,
            writer,
            _handle_remove_provider(msg),
            f"Provider {msg.get('name')} removed",
        )

    elif msg_type == "move_provider":
        await _reply_or_broadcast_providers(
            app,
            writer,
            _handle_move_provider(msg),
            f"Provider {msg.get('name')} moved to position {msg.get('position')}",
        )

    elif msg_type in ("stop", "stop_all"):
        from .stop import handle_command

        reply = await handle_command(
            app, logger, "/stop all" if msg_type == "stop_all" else "/stop"
        )
        await _gui_write(writer, {"type": "ack", "for": msg_type, "message": reply})
        await broadcast_to_gui_clients(
            app, {"type": "response", "content": "", "done": True}
        )
        await set_gui_state(app, VoiceState.IDLE)

    elif msg_type == "stop_task":
        from .stop import stop_task

        pid = msg.get("pid")
        reply = (
            await stop_task(app, logger, pid)
            if isinstance(pid, int) and not isinstance(pid, bool)
            else "stop_task needs the task's pid, a number (list_work shows it)."
        )
        await _gui_write(writer, {"type": "ack", "for": msg_type, "message": reply})

    elif msg_type == "get_status":
        await _gui_write(writer, await _status_reply(app, bool(msg.get("full"))))

    elif msg_type == "list_work":
        from .work import collect_work

        await _gui_write(writer, {"type": "work", "work": await collect_work(app)})

    elif msg_type == "list_sessions":
        await _gui_write(writer, _handle_list_sessions(app, msg))

    elif msg_type == "create_session":
        await _reply_or_broadcast(app, writer, _handle_create_session(app, msg))

    elif msg_type == "switch_session":
        await _reply_or_broadcast(app, writer, _handle_switch_session(app, msg))

    elif msg_type == "rename_session":
        await _reply_or_broadcast(app, writer, _handle_rename_session(app, msg))

    elif msg_type == "delete_session":
        await _reply_or_broadcast(app, writer, _handle_delete_session(app, msg))

    elif msg_type == "ping":
        try:
            await _gui_write(writer, {"type": "pong"})
        except Exception:
            pass


# ---------------------------------------------------------------------------
# GUI socket — settings
# ---------------------------------------------------------------------------


async def _handle_set_setting(
    app: Any, msg: dict, writer: asyncio.StreamWriter
) -> None:
    """Change one setting from ``core/settings.py``'s list, checked first.

    Any other key is refused: the list is the whole of what a client may
    change. Every client hears of the change; only the asker of the error.
    """
    key = str(msg.get("key", ""))
    val, error = settings.apply(key, msg.get("value"))
    if error:
        await _gui_write(writer, {"type": "config_error", "key": key, "message": error})
        return
    await broadcast_setting(app, key, val)
    note_change_from_phone(app, writer, _setting_change(key, val))


def _setting_change(key: str, val: Any) -> str:
    setting = settings.find(key)
    if setting is None:
        return f"{key} set to {val}"
    if setting.kind == "select":
        val = dict(setting.options).get(val, val).split(":")[0]
    elif setting.kind == "bool":
        val = "on" if val else "off"
    elif setting.kind == "sound" and not val:
        val = "the default"
    return f"{setting.label} set to {val}"


def note_change_from_phone(app: Any, writer: Any, what: str) -> None:
    """A change made on a phone shows on every screen and stays with the session.

    `jarvis web` labels each phone's connection ``web:<login>``. The laptop may
    be left alone while a phone changes how it behaves, so the change is a
    finished block, like any other thing done, rather than a passing line.
    """
    clients = getattr(app, "_gui_clients", None)
    label = clients.get(writer, "") if isinstance(clients, dict) else ""
    if not label.startswith("web:"):
        return
    action = action_events.start(app, "remote", f"{what} (from {label[4:]}'s phone)")
    action_events.end(app, action, "ok")


async def broadcast_setting(app: Any, key: str, val: Any) -> None:
    """Tell every GUI client a setting changed, wherever it was changed."""
    await broadcast_to_gui_clients(
        app, {"type": "config_updated", "key": key, "value": val}
    )


# ---------------------------------------------------------------------------
# GUI socket — provider CRUD
# ---------------------------------------------------------------------------


def _provider_error(message: str) -> dict:
    return {"type": "provider_error", "message": message}


def _handle_add_provider(msg: dict) -> dict:
    try:
        add_provider(
            msg.get("ptype", ""),
            msg.get("model", ""),
            name=msg.get("name") or None,
            url=msg.get("url") or None,
            api_key=msg.get("api_key") or None,
            temperature=msg.get("temperature"),
            vision=msg.get("vision") is True,
        )
    except ValueError as e:
        return _provider_error(str(e))
    return {"type": "provider_list", "providers": list_providers()}


def _handle_edit_provider(msg: dict) -> tuple[dict, str]:
    """The reply, and what the editor must hear besides (a key removed)."""
    name = msg.get("name", "")
    fields = msg.get("fields") or {}
    if not name or not isinstance(fields, dict) or not fields:
        return _provider_error("edit_provider requires 'name' and 'fields'"), ""
    if "name" in fields:
        return (
            _provider_error(
                "A provider's name can't be edited; remove it and add it again "
                "under the new name."
            ),
            "",
        )
    try:
        updated = edit_provider(name, **fields)
    except (TypeError, ValueError) as e:
        return _provider_error(str(e)), ""
    notice = (
        f"Saved. {name} now points at another host, so its old key was removed; "
        "edit it again to add the key for the new host."
        if KEY_REMOVED in updated
        else ""
    )
    return {"type": "provider_list", "providers": list_providers()}, notice


def _handle_remove_provider(msg: dict) -> dict:
    name = msg.get("name", "")
    if not name:
        return _provider_error("remove_provider requires 'name'")
    try:
        remove_provider(name)
    except ValueError as e:
        return _provider_error(str(e))
    return {"type": "provider_list", "providers": list_providers()}


def _handle_move_provider(msg: dict) -> dict:
    name = str(msg.get("name") or "").strip()
    try:
        position = int(msg.get("position"))
    except (TypeError, ValueError):
        return _provider_error("move_provider needs a name and a position (1 = first)")
    try:
        move_provider(name, position)
    except ValueError as e:
        return _provider_error(str(e))
    return {"type": "provider_list", "providers": list_providers()}


def _error_text(e: Exception, api_key: Optional[str]) -> str:
    """An error for the GUI with the request's own API key and known secrets removed."""
    text = str(e)
    if api_key:
        text = text.replace(api_key, "[redacted]")
    return redact_secrets(text)[0]


async def _handle_list_models(msg: dict) -> dict:
    """The models an Ollama server (local, or Ollama Cloud with a key) offers."""
    from ..llm.ollama_models import list_models

    url = msg.get("url") or None
    try:
        models = await asyncio.to_thread(list_models, url, msg.get("api_key") or None)
    except Exception as e:
        return {
            "type": "model_list",
            "url": url,
            "models": [],
            "error": _error_text(e, msg.get("api_key")),
        }
    return {"type": "model_list", "url": url, "models": models}


async def _handle_pull_model(msg: dict, writer: asyncio.StreamWriter) -> None:
    """Download a model, streaming ``model_pull`` progress to the requester."""
    from ..llm.ollama_models import pull_model

    model = str(msg.get("model") or "").strip()
    loop = asyncio.get_running_loop()
    sent = {"model": model, "type": "model_pull"}

    def progress(chunk: dict) -> None:
        asyncio.run_coroutine_threadsafe(
            _gui_write(writer, {**sent, **chunk, "done": False}), loop
        ).result(timeout=30)

    try:
        await asyncio.to_thread(
            pull_model,
            model,
            msg.get("url") or None,
            msg.get("api_key") or None,
            progress,
        )
    except Exception as e:
        await _gui_write(
            writer,
            {**sent, "done": True, "error": _error_text(e, msg.get("api_key"))},
        )
        return
    await _gui_write(writer, {**sent, "done": True})


async def _status_reply(app: Any, full: bool) -> dict:
    """The /status health check (#272) as data: sections of named checks."""
    from .health import as_dicts, collect_status

    try:
        sections = await collect_status(app, full=full)
    except Exception as e:  # a broken check must not cost the client its reply
        return {"type": "error", "message": f"Status check failed: {e}"}
    return {"type": "status", "full": full, "sections": as_dicts(sections)}


async def _reply_or_broadcast_providers(
    app: Any, writer: asyncio.StreamWriter, response: dict, change: str = ""
) -> None:
    """Provider config is shared daemon state (providers.json), so a
    successful mutation broadcasts the refreshed list to every GUI client,
    matching `_reply_or_broadcast`'s session-CRUD pattern; errors are
    specific to the requester's malformed/invalid request."""
    if response.get("type") == "provider_error":
        await _gui_write(writer, response)
    else:
        await broadcast_to_gui_clients(app, response)
        note_change_from_phone(app, writer, change)


# ---------------------------------------------------------------------------
# GUI socket — session CRUD
# ---------------------------------------------------------------------------

SESSION_HISTORY_LIMIT = 200

_ROLE_BY_ENTRY_TYPE = {"user_prompt": "user", "assistant_reply": "assistant"}


def _session_error(message: str) -> dict:
    return {"type": "session_error", "message": message}


def _entries_to_messages(entries: list) -> list:
    """Map conversation_log entries (chronological) to {role, content, timestamp}."""
    messages = []
    for entry in entries:
        metadata = entry.get("metadata") or {}
        role = _ROLE_BY_ENTRY_TYPE.get(metadata.get("type"))
        if not role:
            continue
        message = {
            "role": role,
            "content": entry.get("content", ""),
            "timestamp": entry.get("stored_at"),
        }
        if metadata.get("comment"):
            message["comment"] = True
        messages.append(message)
    return messages


def session_history(
    app: Any, session_id: str, limit: int = SESSION_HISTORY_LIMIT
) -> list[dict[str, Any]]:
    """A session's messages and action blocks (role "action"), in the order they came.

    A block stands where it started, as it did live. Blocks older than the
    oldest message shown are left out with it.
    """
    entries = app.contextor.recall(
        "conversation_log", limit=limit, session_id=session_id
    ).get("entries", [])
    messages = _entries_to_messages(entries)
    blocks = action_events.history(app, session_id, limit)
    if len(entries) >= limit and messages:
        oldest = messages[0]["timestamp"] or 0
        blocks = [b for b in blocks if (b.get("started_at") or 0) >= oldest]
    for block in blocks:
        messages.append(
            {"role": "action", "timestamp": block.get("started_at"), **block}
        )
    # Stable: a message and a block stored at the same instant keep their order.
    messages.sort(key=lambda m: m.get("timestamp") or 0)
    return messages


def _handle_list_sessions(app: Any, msg: dict) -> dict:
    if not app.sessions.available:
        return _session_error("Sessions unavailable (memory disabled)")
    limit = msg.get("limit", 50)
    offset = msg.get("offset", 0)
    sessions = app.sessions.list(limit=limit, offset=offset)
    return {"type": "session_list", "sessions": [s.to_dict() for s in sessions]}


def session_list(app: Any) -> dict:
    """The `session_list` a change to the list broadcasts."""
    sessions = app.sessions.list(limit=50)
    return {"type": "session_list", "sessions": [s.to_dict() for s in sessions]}


def session_switched(app: Any, session: Any, new: bool = False) -> dict:
    """The `session_switched` a move to `session` broadcasts; a new one has
    no history, and None (the current one deleted) is no session."""
    return {
        "type": "session_switched",
        "session": session.to_dict() if session else None,
        "messages": session_history(app, session.id) if session and not new else [],
    }


def _handle_create_session(app: Any, msg: dict) -> dict:
    if not app.sessions.available:
        return _session_error("Sessions unavailable (memory disabled)")
    session = app.sessions.new_session(title=msg.get("title") or None)
    if not session:
        return _session_error("Failed to create session")
    return session_switched(app, session, new=True)


def _handle_switch_session(app: Any, msg: dict) -> dict:
    session_id = msg.get("id", "")
    if not session_id:
        return _session_error("switch_session requires 'id'")
    if not app.sessions.available:
        return _session_error("Sessions unavailable (memory disabled)")
    found, why = app.sessions.find(session_id)
    session = app.sessions.switch(found.id) if found else None
    if not session:
        return _session_error(why or f"Could not switch to '{session_id}'")
    return session_switched(app, session)


def _handle_rename_session(app: Any, msg: dict) -> dict:
    session_id = msg.get("id", "")
    title = msg.get("title", "")
    if not session_id or not title:
        return _session_error("rename_session requires 'id' and 'title'")
    if not app.sessions.available:
        return _session_error("Sessions unavailable (memory disabled)")
    session, why = app.sessions.find(session_id)
    if session is None:
        return _session_error(why)
    if not app.sessions.rename(title, session_id=session.id):
        return _session_error(f"Rename failed for '{session_id}'")
    return session_list(app)


def _handle_delete_session(app: Any, msg: dict) -> dict:
    session_id = msg.get("id", "")
    if not session_id:
        return _session_error("delete_session requires 'id'")
    if not app.sessions.available:
        return _session_error("Sessions unavailable (memory disabled)")
    session, why = app.sessions.find(session_id)
    if session is None:
        return _session_error(why)
    was_current = session.id == app.sessions.current_id
    if not app.sessions.delete(session.id):
        return _session_error(f"Delete failed for '{session_id}'")
    if was_current:
        # Every screen leaves the deleted chat, as the TUI does (on_switch).
        broadcast_soon(app, session_switched(app, None))
    return session_list(app)


async def _reply_or_broadcast(
    app: Any, writer: asyncio.StreamWriter, response: dict
) -> None:
    """Session mutations reflect shared daemon state, so success broadcasts
    to every GUI client; errors are specific to the requester's malformed
    request and go back to them alone."""
    if response.get("type") == "session_error":
        await _gui_write(writer, response)
    else:
        await broadcast_to_gui_clients(app, response)


async def set_gui_state(
    app: Any, state: VoiceState | str, meta: dict | None = None
) -> None:
    """Update tracked GUI state and broadcast to all GUI clients.

    `state` is normally a VoiceState member; the manual start_listening/
    stop_listening toggle passes a plain string instead (see its call site).
    `meta` carries transition-specific detail (e.g. a discard reason) and is
    omitted from the wire payload entirely when empty, keeping the common
    case a plain `{"type": "state", "state": ...}` message.
    """
    state_value = state.value if isinstance(state, VoiceState) else state
    app._gui_state = state_value
    message: dict[str, Any] = {"type": "state", "state": state_value}
    if meta:
        message["meta"] = meta
    await broadcast_to_gui_clients(app, message)


def broadcast_soon(app: Any, message: dict) -> None:
    """Schedule a broadcast to every GUI client from code that cannot await."""
    try:
        asyncio.get_running_loop().create_task(broadcast_to_gui_clients(app, message))
    except RuntimeError:
        pass


def on_gui_output(app: Any, response: dict[str, Any]) -> None:
    """Schedule async broadcast of response to GUI clients."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_gui_output_and_idle(app, response))
    except RuntimeError:
        pass


def _broadcast_soon(app: Any, message: dict, skip: Any = None) -> None:
    """Send a subscribable event to the clients that asked for its type."""
    subs = _subscriptions(app)
    kind = message.get("type")
    writers = [
        w
        for w in getattr(app, "_gui_clients", {})
        if w is not skip and kind in subs.get(w, ())
    ]
    if not writers:
        return
    try:
        asyncio.get_running_loop().create_task(
            broadcast_to_gui_clients(app, message, writers)
        )
    except RuntimeError:
        pass


def on_gui_activity(app: Any, event: dict[str, Any]) -> None:
    """What JARVIS is doing now, for a client's activity line (#267)."""
    _broadcast_soon(
        app,
        {"type": "activity", "text": event.get("text", ""), "kind": event.get("kind")},
    )


def on_gui_action(app: Any, event: dict[str, Any]) -> None:
    """An action's start, update or end (runtime/action_events.py), as is."""
    _broadcast_soon(app, event)


def on_user_message(
    app: Any, text: str, sender: Any = None, attachments: Sequence[Any] = ()
) -> None:
    """What the user said, typed on any screen or spoken, for the other
    clients' chats; the client it came from (`sender`) has drawn it already.
    Redacted as the session stores it: a phone may be another account's.
    `attachments` (runtime/attachments.Attachment) are named, never located."""
    text, _ = redact_secrets(text.strip())
    if not text and not attachments:
        return
    message: dict[str, Any] = {
        "type": "user_message",
        "content": text,
        "at": time.time(),
    }
    if attachments:
        message["attachments"] = [
            {"name": a.name, "kind": a.kind, "size": a.size} for a in attachments
        ]
    _broadcast_soon(app, message, sender)


async def _gui_output_and_idle(app: Any, response: dict[str, Any]) -> None:
    """Translate daemon output into GUI protocol and reset state to idle.

    Skips the idle reset when the response is about to be spoken -- the
    OutputManager's own SPEAKING/IDLE bracket around the actual TTS call
    (wired in lifecycle.py) is the accurate signal for when speech ends,
    and firing idle here first would just flash it prematurely.
    """
    text = response.get("output", "")
    if text:
        message = {"type": "response", "content": text, "done": True}
        # A comment says what JARVIS is about to do (#273) and a command's reply
        # belongs to the command (#271); clients may show them differently.
        for flag in ("comment", "command"):
            if response.get(flag):
                message[flag] = True
        await broadcast_to_gui_clients(app, message)
    # After a comment JARVIS carries on working, so it is not idle.
    if response.get("comment"):
        return
    about_to_speak = Config.OUTPUT_MODE == "voice" and app.output_manager.has_tts()
    if not about_to_speak:
        await set_gui_state(app, VoiceState.IDLE)


async def broadcast_to_gui_clients(
    app: Any, message: dict, writers: Optional[list] = None
) -> None:
    """Send a JSON message to all connected GUI clients, or to `writers`."""
    if not app._gui_clients:
        return
    data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    dead: set[asyncio.StreamWriter] = set()
    for writer in list(app._gui_clients if writers is None else writers):
        try:
            writer.write(data)
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            dead.add(writer)
    for writer in dead:
        app._gui_clients.pop(writer, None)


async def _gui_write(writer: asyncio.StreamWriter, message: dict) -> None:
    data = (json.dumps(message) + "\n").encode("utf-8")
    writer.write(data)
    await writer.drain()
