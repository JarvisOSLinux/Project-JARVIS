"""One engine per data folder (#348).

`jarvis tui` started while the `jarvis run` service was up ran a second engine
on the same folder: its own dispatch and contextor over the same stores, and
it took over the service's sockets. Every engine now locks engine.lock in the
data folder before it builds anything. The OS lets go of the lock when the
process ends, so an engine that crashed leaves no stale lock behind.
"""

from __future__ import annotations

import os

try:
    import fcntl
except ImportError:  # Windows
    import msvcrt

    fcntl = None  # type: ignore[assignment]

from .ownership import keep_owner, make_dirs

# Lock path -> its fd, open until the process ends: closing it drops the lock.
# A process locks a folder once, so it can build more than one Jarvis (tests).
_held: dict[str, int] = {}


class EngineLockedError(RuntimeError):
    """Another engine holds the data folder."""


def acquire(data_dir: str) -> None:
    """Lock ``data_dir`` for this process's engine and record its pid in the
    lock file; raise EngineLockedError naming the engine that holds it."""
    path = os.path.join(os.path.abspath(data_dir), "engine.lock")
    if path in _held:
        return
    make_dirs(data_dir)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    keep_owner(path)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            # Lock a byte past the pid: Windows locks are mandatory, and one
            # over the pid would stop the second engine from reading it.
            os.lseek(fd, 64, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except (BlockingIOError, PermissionError):
        os.lseek(fd, 0, os.SEEK_SET)
        pid = os.read(fd, 32).decode(errors="replace").strip()
        os.close(fd)
        raise EngineLockedError(_refusal(data_dir, pid)) from None
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, str(os.getpid()).encode())
    _held[path] = fd


def _refusal(data_dir: str, pid: str) -> str:
    who = "Another JARVIS engine" + (f" (pid {pid})" if pid.isdigit() else "")
    message = (
        f"{who} is already running on {data_dir}. Only one engine can use "
        "a data folder at a time; stop it first."
    )
    if pid.isdigit() and _is_jarvis_service(pid):
        message += " It is the jarvis service: systemctl --user stop jarvis"
    return message


def _is_jarvis_service(pid: str) -> bool:
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as f:
            return "/jarvis.service" in f.read()
    except OSError:  # gone, or no /proc (macOS, Windows)
        return False
