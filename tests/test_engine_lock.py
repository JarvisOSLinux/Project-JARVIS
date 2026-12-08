"""One engine per data folder (#348).

`jarvis tui` started while the `jarvis run` service was up ran a second engine
on the same data folder and took over the service's sockets. Every engine now
locks engine.lock in the data folder first. The other engine here is a real
process holding a temp folder, never the user's.
"""

import asyncio
import errno
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, mock_open, patch

import pytest

from jarvis.config import Config
from jarvis.platform import engine_lock
from jarvis.platform.engine_lock import EngineLockedError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HOLD = (
    "import sys\n"
    "from jarvis.platform import engine_lock\n"
    "engine_lock.acquire(sys.argv[1])\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.fixture
def holder(tmp_path):
    """Another engine's process, holding tmp_path until it ends."""
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(tmp_path)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    # Log lines may come first: JARVIS's console log is stdout.
    if not any(line.strip() == "held" for line in proc.stdout):
        pytest.fail("the other engine never took the lock")
    yield proc
    proc.kill()
    proc.wait()


@pytest.fixture
def second_engine(tmp_path, monkeypatch):
    """Build a Jarvis on the held folder; building components means it got in."""
    monkeypatch.setattr(Config, "JARVIS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("jarvis.main.JarvisLogger", Mock())
    with patch(
        "jarvis.core.component_factory.ComponentFactory.create_all_components",
        side_effect=AssertionError("a second engine was built"),
    ):
        yield


@pytest.mark.parametrize("end", ["exit", "crash"])
def test_second_engine_is_refused_until_the_first_ends(holder, tmp_path, end):
    with pytest.raises(EngineLockedError) as refused:
        engine_lock.acquire(str(tmp_path))
    assert f"(pid {holder.pid})" in str(refused.value)
    assert str(tmp_path) in str(refused.value)

    if end == "exit":
        holder.stdin.close()
    else:
        holder.kill()
    holder.wait(timeout=10)

    engine_lock.acquire(str(tmp_path))
    assert (tmp_path / "engine.lock").read_text() == str(os.getpid())


def test_windows_lock_leaves_the_pid_readable(tmp_path, monkeypatch):
    """Windows locks are mandatory: a lock over the pid kept the second engine
    from reading it, so the refusal named nobody."""
    locked = []

    def locking(fd, mode, nbytes):
        if locked:
            raise PermissionError(errno.EACCES, "locked")
        locked.append(os.lseek(fd, 0, os.SEEK_CUR))

    monkeypatch.setattr(engine_lock, "fcntl", None)
    monkeypatch.setattr(
        engine_lock,
        "msvcrt",
        SimpleNamespace(LK_NBLCK=2, locking=locking),
        raising=False,
    )
    monkeypatch.setattr(engine_lock, "_held", {})
    engine_lock.acquire(str(tmp_path))
    os.close(engine_lock._held.popitem()[1])  # as if another process held it
    assert (tmp_path / "engine.lock").read_text() == str(os.getpid())

    with pytest.raises(EngineLockedError) as refused:
        engine_lock.acquire(str(tmp_path))
    assert f"(pid {os.getpid()})" in str(refused.value)
    assert locked[0] >= 32, "the lock covers the bytes the refusal reads"


def test_refusal_names_the_service_only_when_it_holds_the_lock():
    service = (
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/jarvis.service\n"
    )
    terminal = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app.scope\n"
    with patch("builtins.open", mock_open(read_data=service)):
        message = engine_lock._refusal("/data", "4242")
    assert "(pid 4242)" in message
    assert message.endswith("systemctl --user stop jarvis")
    with patch("builtins.open", mock_open(read_data=terminal)):
        assert "systemctl" not in engine_lock._refusal("/data", "4242")


@pytest.mark.parametrize("argv", [["run"], ["chat"], ["ask", "hi"]])
def test_cli_prints_the_refusal_and_exits_1(
    holder, second_engine, monkeypatch, capsys, argv
):
    from jarvis import cli

    monkeypatch.setattr(cli, "_has_llm_configured", lambda: True)
    monkeypatch.setattr(sys, "argv", ["jarvis", *argv])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1
    assert f"(pid {holder.pid})" in capsys.readouterr().err


def test_tui_exits_with_the_refusal(holder, second_engine):
    pytest.importorskip("textual")
    from jarvis.tui import lifecycle

    exits = []
    app = SimpleNamespace(exit=lambda **kw: exits.append(kw))
    asyncio.run(lifecycle.start_jarvis(app, Mock()))
    assert [e["return_code"] for e in exits] == [1]
    assert f"(pid {holder.pid})" in str(exits[0]["message"])


def test_jarvis_tui_exits_with_the_app_s_code(monkeypatch):
    pytest.importorskip("textual")
    from jarvis.tui import app as tui_app

    monkeypatch.setattr(tui_app.JarvisLogger, "apply_tui_root_mitigation", Mock())
    monkeypatch.setattr(
        tui_app, "JarvisTUI", lambda: SimpleNamespace(run=Mock(), return_code=1)
    )
    with pytest.raises(SystemExit) as exited:
        tui_app.run_tui()
    assert exited.value.code == 1
