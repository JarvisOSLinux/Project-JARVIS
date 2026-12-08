"""The TUI's confirmations panel (#235).

Confirmations could only be answered in the modal that pops up when one comes
in; one left waiting (or restored after a restart) was out of reach in the
TUI, and nothing showed what had been decided. The panel under the session
list shows both and resolves through the same `apply_confirmation_decision`
jarvis-app and `jarvis confirm` use.
"""

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from jarvis.core.confirmation_manager import ConfirmationManager

textual = pytest.importorskip("textual")


def _detail(command):
    task = {"server": "sys", "tool": "execute_command", "params": {"command": command}}
    return {"tool_name": "sys.execute_command", "task": task, "params": task["params"]}


def _jarvis():
    """A real manager behind the fakes, so a decision really resolves."""
    manager = ConfirmationManager()
    goals = {"g1": SimpleNamespace(description="clean up /tmp")}
    jarvis = SimpleNamespace(
        confirmation=manager,
        goals=SimpleNamespace(get_goal=goals.get, get_active_goals=lambda: []),
        sessions=SimpleNamespace(current_id="chat-1", list=lambda limit=50: []),
        injected=[],
    )
    jarvis.events = SimpleNamespace(
        inject_confirmation_response=lambda m: jarvis.injected.append(m)
    )
    return jarvis


def _engine(jarvis):
    """Give the fakes what `lifecycle.start_jarvis` touches when it boots."""

    async def run():
        return None

    jarvis.output_manager = Mock()
    jarvis.setups = SimpleNamespace(list=lambda: [])
    jarvis.sessions.current = None
    jarvis.llm = None
    jarvis.run = run
    return jarvis


async def _request(manager, request_id, commands, chat_session="chat-1"):
    details = [_detail(c) for c in commands]
    with (
        patch.object(ConfirmationManager, "_has_tty", return_value=False),
        patch.object(
            ConfirmationManager, "_has_desktop_notifications", return_value=False
        ),
    ):
        await manager.request_confirmation(
            request_id=request_id,
            tasks=[d["task"] for d in details],
            tools_needing_confirmation=details,
            approved_tasks=[],
            denied_tools=[],
            timeout=0,
            session_id="g1",
            chat_session=chat_session,
        )


def _tui(drive, prepare=None, size=(120, 50)):
    from jarvis.tui import app as tui_app
    from jarvis.tui import lifecycle as tui_lifecycle
    from jarvis.tui.confirmations_panel import watch_confirmations

    async def no_unmount(app):
        return None

    async def run():
        app = tui_app.JarvisTUI()
        app.jarvis = _jarvis()
        if prepare is not None:
            await prepare(app.jarvis.confirmation)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            watch_confirmations(app)
            await pilot.pause()
            return await drive(app, pilot)

    with (
        patch.object(tui_lifecycle, "on_mount", lambda app: None),
        patch.object(tui_lifecycle, "on_unmount", no_unmount),
    ):
        return asyncio.run(run())


def _text(app):
    return str(app.query_one("#confirmations-body").render())


def _reversed(app):
    shown = app.query_one("#confirmations-body").render()
    return [shown.plain[s.start : s.end] for s in shown.spans if s.style.reverse]


async def _batch_and_single(manager):
    await _request(manager, "aaaa1111", ["ls /tmp", "rm -r /tmp/x", "df -h"])
    await _request(manager, "bbbb2222", ["pacman -Syu"], chat_session="chat-2")


async def _focus_panel(app, pilot):
    app.query_one("#confirmations").focus()
    await pilot.pause()


@pytest.mark.unit
def test_shows_what_waits_and_what_was_decided():
    async def prepare(manager):
        await _batch_and_single(manager)
        await _request(manager, "cccc3333", ["whoami"])
        await _request(manager, "dddd4444", ["id", "uname"])
        manager.resolve({"id": "cccc3333", "approved": True})
        manager.resolve({"id": "dddd4444", "approved_indices": [1]})

    async def drive(app, pilot):
        return _text(app), app.jarvis.confirmation.history()

    text, kept = _tui(drive, prepare)
    pending, history = text.split("History")
    at = {e["id"]: e["resolved_at"] for e in kept}
    assert "aaaa1111" in pending and "bbbb2222" in pending
    assert "sys.execute_command: rm -r /tmp/x" in pending
    assert re.search(r"aaaa1111  \d+s ago", pending)
    assert "chat chat-1 · for: clean up /tmp" in pending
    when = time.strftime("%m-%d %H:%M", time.localtime(at["cccc3333"]))
    assert f"✓ approved  cccc3333  {when}" in history
    assert "◐ partial  dddd4444" in history
    assert "sys.execute_command: uname" in history
    assert "cccc3333" not in pending


@pytest.mark.unit
def test_tab_reaches_the_panel_and_esc_goes_back_to_typing():
    async def drive(app, pilot):
        panel = app.query_one("#confirmations")
        app.query_one("#input").focus()
        # Input → session list → panel, and back the other way past the chat.
        await pilot.press("tab", "tab")
        forward = app.focused is panel
        await pilot.press("escape")
        back = app.focused.id
        await pilot.press("shift+tab", "shift+tab")
        backward = app.focused is panel
        return forward, back, backward

    forward, back, backward = _tui(drive, _batch_and_single)
    assert forward and backward
    assert back == "input"


@pytest.mark.unit
def test_arrows_move_one_unambiguous_highlight():
    async def drive(app, pilot):
        unfocused = _reversed(app)
        await _focus_panel(app, pilot)
        first, lit = _text(app), _reversed(app)
        await pilot.press("down", "down", "down")
        return unfocused, first, lit, _text(app), _reversed(app)

    unfocused, first, lit, moved, moved_lit = _tui(drive, _batch_and_single)
    assert unfocused == ["All"]
    assert first.count("▶") == 1
    assert "▶ [ ] sys.execute_command: ls /tmp" in first
    assert "y approve · n deny" in first
    assert lit == ["All", "[ ] sys.execute_command: ls /tmp"]
    assert moved.count("▶") == 1
    assert moved_lit == ["All", "[ ] sys.execute_command: pacman -Syu"]


@pytest.mark.unit
def test_the_highlight_stays_on_screen_and_stops_at_the_ends():
    """At 80x24 the panel shows 9 rows; y must never act on a row out of sight."""

    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        await pilot.press("up")
        top = app.query_one("#confirmations")._cursor, app.export_screenshot()
        await pilot.press("down", "down", "down", "down")
        await pilot.pause()
        return top, (app.query_one("#confirmations")._cursor, app.export_screenshot())

    (top, top_screen), (bottom, bottom_screen) = _tui(
        drive, _batch_and_single, size=(80, 24)
    )
    assert top == ("aaaa1111", 0) and "▶" in top_screen
    assert bottom == ("bbbb2222", 0)
    assert "▶" in bottom_screen and "pacman" in bottom_screen


@pytest.mark.unit
def test_a_decided_request_takes_the_highlight_with_it():
    """Decided elsewhere, the highlighted request leaves no cursor behind: the next
    y must not approve whatever request slid into its place."""

    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        app.jarvis.confirmation.resolve({"id": "aaaa1111", "approved": True})
        await pilot.pause()
        await pilot.press("y")
        stray = list(app.jarvis.injected)
        await pilot.press("down", "y")
        return stray, app.jarvis.injected

    stray, injected = _tui(drive, _batch_and_single)
    assert stray == []
    assert injected == [
        {"type": "confirmation_response", "id": "bbbb2222", "approved": True}
    ]


@pytest.mark.unit
def test_y_and_n_decide_the_highlighted_confirmation_at_once():
    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        await pilot.press("y")
        await pilot.press("down", "down", "down", "n")
        return app.jarvis.injected

    assert _tui(drive, _batch_and_single) == [
        {"type": "confirmation_response", "id": "aaaa1111", "approved": True},
        {"type": "confirmation_response", "id": "bbbb2222", "approved": False},
    ]


@pytest.mark.unit
def test_space_marks_tasks_and_enter_approves_only_those():
    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        await pilot.press("enter")
        nothing_marked = list(app.jarvis.injected)
        # rm is marked and unmarked again: Space toggles.
        await pilot.press("space", "down", "space", "space", "down", "space")
        marked = _text(app)
        await pilot.press("enter")
        return nothing_marked, marked, app.jarvis.injected

    nothing_marked, marked, injected = _tui(drive, _batch_and_single)
    assert nothing_marked == []
    assert "[x] sys.execute_command: ls /tmp" in marked
    assert "[ ] sys.execute_command: rm -r /tmp/x" in marked
    assert "▶ [x] sys.execute_command: df -h" in marked
    assert injected == [
        {
            "type": "confirmation_response",
            "id": "aaaa1111",
            "approved_indices": [0, 2],
        }
    ]


@pytest.mark.unit
def test_this_session_shows_only_the_current_chat():
    async def prepare(manager):
        await _batch_and_single(manager)
        await _request(manager, "eeee5555", ["date"], chat_session="chat-2")
        manager.resolve({"id": "eeee5555", "approved": False})

    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        await pilot.press("right")
        this_session = _text(app)
        await pilot.press("y")
        await pilot.press("left")
        return this_session, _text(app), app.jarvis.injected

    this_session, everything, injected = _tui(drive, prepare)
    assert "aaaa1111" in this_session
    assert "bbbb2222" not in this_session and "eeee5555" not in this_session
    assert "bbbb2222" in everything and "✗ denied  eeee5555" in everything
    assert [m["id"] for m in injected] == ["aaaa1111"]


@pytest.mark.unit
def test_follows_changes_made_on_any_channel():
    async def drive(app, pilot):
        manager = app.jarvis.confirmation
        before = _text(app)
        await _request(manager, "ffff6666", ["reboot"])
        await pilot.pause()
        arrived = _text(app)
        manager.resolve({"id": "ffff6666", "approved": False})
        await pilot.pause()
        return before, arrived, _text(app)

    before, arrived, decided = _tui(drive)
    assert "ffff6666" not in before
    assert "ffff6666" in arrived.split("History")[0]
    pending, history = decided.split("History")
    assert "ffff6666" not in pending
    assert "✗ denied  ffff6666" in history


@pytest.mark.unit
def test_a_session_switch_refilters():
    async def drive(app, pilot):
        await _focus_panel(app, pilot)
        await pilot.press("right")
        before = _text(app)
        app.jarvis.sessions.current_id = "chat-2"
        app._on_session_switch(None)
        await pilot.pause()
        return before, _text(app)

    before, after = _tui(drive, _batch_and_single)
    assert "aaaa1111" in before and "bbbb2222" not in before
    assert "bbbb2222" in after and "aaaa1111" not in after


@pytest.mark.unit
def test_the_booted_tui_follows_the_engine():
    """`start_jarvis` hooks the panel to the engine it builds: what waited before
    the TUI came up shows at once, and a decision made later still arrives."""
    from jarvis.tui import app as tui_app
    from jarvis.tui import lifecycle as tui_lifecycle

    async def no_unmount(app):
        return None

    async def run():
        jarvis = _engine(_jarvis())
        await _request(jarvis.confirmation, "gggg7777", ["sync"])
        app = tui_app.JarvisTUI()
        with patch("jarvis.main.Jarvis", lambda tui_mode: jarvis):
            async with app.run_test(size=(120, 50)) as pilot:
                await app._start_jarvis()
                await pilot.pause()
                booted = _text(app)
                jarvis.confirmation.resolve({"id": "gggg7777", "approved": True})
                await pilot.pause()
                return booted, _text(app)

    with (
        patch.object(tui_lifecycle, "on_mount", lambda app: None),
        patch.object(tui_lifecycle, "on_unmount", no_unmount),
    ):
        booted, decided = asyncio.run(run())

    assert "gggg7777" in booted.split("History")[0]
    pending, history = decided.split("History")
    assert "gggg7777" not in pending
    assert "✓ approved  gggg7777" in history
