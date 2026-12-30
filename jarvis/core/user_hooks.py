"""User-defined hooks: a shell command the user runs on a JARVIS event.

Claude Code's hooks, in the smallest form that is useful here: a file the user
writes, at ``$JARVIS_DATA_DIR/hooks.json``, naming a command per event. Today
two events:

- ``pre_tool`` — before a batch is sent to dispatch, after the shell guard and
  the standing constraints have had their say. Exit code 2 refuses the whole
  batch; any other outcome lets it through. It sits ahead of the confirmation
  gate on purpose, so ``allow_all`` cannot bypass it, exactly as FORBIDDEN and
  the standing constraints are placed.
- ``post_tool`` — when a task ends (EXIT/KILL/TIMEOUT). Never blocks, and its
  output reaches the user only; a hook is user-authored text about untrusted
  tool output, and feeding it to the model would be a laundering path around
  the provenance boundary.

Security — the file is the authorization, so the file's owner and mode are the
check:

1. No API writes hooks. No ROOT action, no socket message, no setup field. The
   model has no verb that reaches ``save()``; only the user's own terminal.
2. ``_trusted()`` refuses the whole file when it belongs to another uid or is
   group/other writable. A root-owned hooks.json in the user's data dir is not
   the user's to trust.
3. Read once at startup and cached. A file dropped mid-run (a prompt-injected
   ``echo > hooks.json`` the user approved as harmless) does nothing until the
   next start, and every loaded hook is logged at WARNING so it is visible.
4. A shell batch that names the file is refused whole, in ``dispatch_flow``'s
   shell guard. Best-effort like its neighbour ``_runs_jarvis_cli``; the real
   stop is point 3.

Failure is fail-open: a typo, a crash, a hung script or a timeout logs a
warning and lets the call proceed. A user's mistake configures nothing.

Every public entry point catches its own errors and returns "" / [] — the same
fail-safe contract as ``constraint_store``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

from ..config import Config
from ..platform.ownership import keep_owner, make_dirs

logger = logging.getLogger(__name__)

EVENTS = ("pre_tool", "post_tool")
DEFAULT_TIMEOUT_S = 10
MAX_TIMEOUT_S = 30
MAX_HOOKS_PER_EVENT = 3
MAX_COMMAND_CHARS = 2000
MAX_STDIN_BYTES = 32768
MAX_REASON_CHARS = 500

# Kept in the daemon's environment, never handed to a hook.
_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME")

_cache: Optional[list[dict]] = None


def hooks_path() -> Path:
    return Path(Config.JARVIS_DATA_DIR).expanduser() / "hooks.json"


def _trusted(path: Path) -> tuple[bool, str]:
    """Is this file ours, and nobody else's to have written?"""
    try:
        st = path.stat()
    except OSError as e:
        return False, f"cannot stat {path}: {e}"
    if st.st_uid != os.geteuid():
        return False, f"{path} belongs to uid {st.st_uid}, not ours"
    if st.st_mode & 0o022:
        return False, f"{path} is group/other writable"
    return True, ""


def _valid(record: Any) -> Optional[dict]:
    """Shape only. Safety is the file's ownership, not anything here."""
    if not isinstance(record, dict):
        return None
    event = record.get("event")
    if event not in EVENTS:
        return None
    command = record.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    if len(command) > MAX_COMMAND_CHARS:
        return None
    timeout = record.get("timeout", DEFAULT_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        timeout = DEFAULT_TIMEOUT_S
    timeout = max(1, min(timeout, MAX_TIMEOUT_S))
    hook_id = record.get("id")
    if not isinstance(hook_id, str) or not hook_id:
        hook_id = f"{event}-{abs(hash(command)) % 10**8:08x}"
    return {"id": hook_id, "event": event, "command": command, "timeout": timeout}


def load(*, force: bool = False) -> list[dict]:
    """The user's hooks, read once. Empty on any error (fail-safe)."""
    global _cache
    if _cache is not None and not force:
        return _cache
    _cache = []
    try:
        path = hooks_path()
        if not path.exists():
            return _cache
        ok, why = _trusted(path)
        if not ok:
            logger.error("JARVIS: user hooks not loaded: %s", why)
            return _cache
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            logger.error("JARVIS: user hooks not loaded: %s is not a list", path)
            return _cache
        per_event: dict[str, int] = {}
        kept: list[dict] = []
        for raw in data:
            hook = _valid(raw)
            if hook is None:
                logger.warning("JARVIS: user hook dropped (bad shape): %.120r", raw)
                continue
            if per_event.get(hook["event"], 0) >= MAX_HOOKS_PER_EVENT:
                logger.warning(
                    "JARVIS: user hook %s dropped: at most %d %s hooks run",
                    hook["id"],
                    MAX_HOOKS_PER_EVENT,
                    hook["event"],
                )
                continue
            per_event[hook["event"]] = per_event.get(hook["event"], 0) + 1
            kept.append(hook)
        for hook in kept:
            logger.warning(
                "JARVIS: user hook %s on %s runs: %s",
                hook["id"],
                hook["event"],
                hook["command"],
            )
        _cache = kept
    except Exception:
        logger.exception("JARVIS: user hooks could not be read")
        _cache = []
    return _cache


def save(records: list[dict]) -> None:
    """Write the hooks file atomically, owner-only. Raises on failure."""
    import tempfile

    path = hooks_path()
    make_dirs(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".hooks_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(records, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.chmod(tmp, 0o600)
        keep_owner(tmp)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    reset()


def reset() -> None:
    """Forget the cache (after a write, and in tests)."""
    global _cache
    _cache = None


def _enabled() -> bool:
    return bool(getattr(Config, "HOOKS_ENABLED", True))


def _payload(event: str, fields: dict) -> str:
    line = json.dumps({"event": event, **fields}, ensure_ascii=False) + "\n"
    if len(line.encode()) > MAX_STDIN_BYTES:
        line = json.dumps({"event": event, "truncated": True}) + "\n"
    return line


def _env(hook: dict) -> dict:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env["JARVIS_DATA_DIR"] = str(Config.JARVIS_DATA_DIR)
    env["JARVIS_HOOK_EVENT"] = hook["event"]
    env["JARVIS_HOOK_ID"] = hook["id"]
    return env


def _kill_group(proc: Any) -> None:
    """Kill the hook and everything it started.

    Killing only the shell leaves `sleep 60` (in `sh -c 'sleep 60'`) holding
    the pipes, and communicate() then waits out the full sleep -- the CI
    runner showed 60 s against a 1 s timeout. A process group of its own
    fixes that.
    """
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, 9)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


async def _run_one(hook: dict, payload: str) -> dict:
    """Run one hook. Returns {"id", "code", "out", "error"}; never raises."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_shell(
            hook["command"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_env(hook),
            start_new_session=True,
        )
        out, err = await asyncio.wait_for(
            proc.communicate(payload.encode()), timeout=hook["timeout"]
        )
        return {
            "id": hook["id"],
            "code": proc.returncode,
            "out": out.decode(errors="replace").strip()[:MAX_REASON_CHARS],
            "error": err.decode(errors="replace").strip()[:MAX_REASON_CHARS],
        }
    except asyncio.TimeoutError:
        if proc is not None:
            _kill_group(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
        return {"id": hook["id"], "code": None, "out": "", "error": "timed out"}
    except asyncio.CancelledError:
        # /stop during a hung hook must not leave the script running.
        if proc is not None:
            _kill_group(proc)
        raise
    except Exception as e:
        if proc is not None:
            _kill_group(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
        return {"id": hook["id"], "code": None, "out": "", "error": str(e)}


async def run(event: str, fields: dict) -> list[dict]:
    """Every hook for `event`, in order. Never raises; results are per-hook."""
    try:
        if not _enabled():
            return []
        hooks = [h for h in load() if h["event"] == event]
        if not hooks:
            return []
        payload = _payload(event, fields)
        results = []
        for hook in hooks:
            result = await _run_one(hook, payload)
            if result["code"] not in (0, None) or result["error"]:
                logger.warning(
                    "JARVIS: user hook %s on %s ended %.60s %.60s",
                    hook["id"],
                    event,
                    result["error"],
                    result["out"],
                )
            results.append(result)
        return results
    except Exception:
        logger.exception("JARVIS: user hooks failed to run %s", event)
        return []


def _denial(results: list[dict]) -> Optional[str]:
    """The first hook that refused (exit 2), as the reason to show."""
    for result in results:
        if result.get("code") == 2:
            return (
                result.get("out")
                or result.get("error")
                or f"denied by hook {result.get('id', '?')}"
            )
    return None


async def pre_tool_refusal(
    app: Any, logger_: Any, tasks: list, session_id: Optional[str] = None
) -> str:
    """The pre_tool refusal text for this batch, or "" to send it."""
    try:
        results = await run(
            "pre_tool",
            {
                "session_id": session_id,
                "tasks": [
                    {
                        "server": t.get("server"),
                        "tool": t.get("tool"),
                        "params": t.get("params"),
                    }
                    for t in tasks
                ],
            },
        )
        denial = _denial(results)
    except Exception:
        logger.exception("JARVIS: pre_tool hook check failed; sending the batch")
        return ""
    if not denial:
        return ""
    return (
        f"Dispatch refused: a hook you set (pre_tool) blocked this call: {denial}. "
        "Nothing in this batch was sent. The user wrote that hook on purpose and "
        "it cannot be overridden here. Do not retry it or look for another route "
        "to the same effect; tell the user what was blocked and why."
    )


async def note(event: str, fields: dict) -> None:
    """A fire-and-forget hook event (post_tool). Its output goes to the log."""
    try:
        await run(event, fields)
    except Exception:
        logger.exception("JARVIS: %s hook failed", event)
