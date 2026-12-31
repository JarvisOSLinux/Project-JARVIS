"""The confirmations panel (#235): what waits for approval, and what was decided.

Under the session list: pending confirmations with the command of each task,
their age and the request they belong to, then the last ones resolved and
how. Tab reaches it like the other panes. ↑/↓ choose a task, y approves its
whole confirmation and n denies it, Space marks a task and Enter approves the
marked ones and denies the rest; ←/→ switch between All and This session; Esc
goes back to typing. A decision goes through `io.apply_confirmation_decision`,
as one from jarvis-app or `jarvis confirm` does. The modal (confirm_modal.py)
still asks when a request comes in; this is where requests are reviewed.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple

from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.geometry import Region
from textual.widgets import Static

from .tasks_view import _ago

_MARKS = {
    "approved": ("✓ approved", "green"),
    "partial": ("◐ partial", "yellow"),
    "denied": ("✗ denied", "red"),
    "unanswered": ("■ no answer", "yellow"),
}


class ConfirmationsPanel(VerticalScroll):
    BINDINGS = [
        Binding("up", "move(-1)", "Previous task", show=False),
        Binding("down", "move(1)", "Next task", show=False),
        Binding("left,right", "scope", "All / This session", show=False),
        Binding("y", "decide(True)", "Approve", show=False),
        Binding("a", "allow_chat", "Allow for this chat", show=False),
        Binding("n", "decide(False)", "Deny", show=False),
        Binding("space", "mark", "Mark task", show=False),
        Binding("enter", "apply", "Approve marked", show=False),
    ]

    DEFAULT_CSS = """
    ConfirmationsPanel {
        height: 1fr;
        border-top: solid $primary 40%;
    }
    ConfirmationsPanel:focus {
        border-top: solid $accent;
    }
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._body = Static("", id="confirmations-body")
        self._pending: List[Dict[str, Any]] = []
        self._history: List[Dict[str, Any]] = []
        self._session: Optional[str] = None
        self._this_session = False
        self._cursor: Optional[Tuple[str, int]] = None
        self._marked: Dict[str, Set[int]] = {}

    def compose(self) -> Any:
        yield self._body

    def on_mount(self) -> None:
        self._draw()
        # Redraws what is already here so the ages stay true; reads nothing.
        self.set_interval(30, self._draw)

    def watch_has_focus(self, focused: bool) -> None:
        rows = self._rows()
        if focused and self._cursor is None and rows:
            self._cursor = rows[0]
        self._draw()

    def show(
        self,
        pending: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        session: Optional[str],
    ) -> None:
        self._pending, self._history, self._session = pending, history, session
        ids = {e["id"] for e in pending}
        self._marked = {k: v for k, v in self._marked.items() if k in ids}
        self._draw()

    def _shown(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not self._this_session:
            return entries
        return [
            e
            for e in entries
            if self._session is not None and e.get("chat_session") == self._session
        ]

    def _rows(self) -> List[Tuple[str, int]]:
        return [
            (e["id"], i)
            for e in self._shown(self._pending)
            for i in range(max(1, len(e.get("tool_lines") or [])))
        ]

    def _draw(self) -> None:
        if self._cursor not in self._rows():
            # Gone (decided elsewhere, or filtered out): never slide onto another
            # request, or a second y would approve one the user did not pick.
            self._cursor = None
        now = time.time()
        spot: Optional[Tuple[int, int]] = None
        out = Text()

        # Built from parts, not markup: commands are shown exactly as they run.
        def line(*parts: Any) -> None:
            out.append_text(Text.assemble(*parts, "\n"))

        line(("Confirmations", "bold"))
        here = "reverse" if self._this_session else ""
        line(("All", "" if here else "reverse"), "  ", ("This session", here))
        line()
        line(("Pending", "bold"))
        pending = self._shown(self._pending)
        for e in pending:
            chosen = self._cursor is not None and self._cursor[0] == e["id"]
            head = f"{e['id']}  {_ago(now - e['created_at'])} ago"
            line("  ", (head, "bold" if chosen else ""))
            owner = [f"chat {e['chat_session'][:8]}"] if e.get("chat_session") else []
            if e.get("goal_description"):
                owner.append(f"for: {e['goal_description'][:100]}")
            if owner:
                line("  ", (" · ".join(owner), "dim"))
            marked = self._marked.get(e["id"], set())
            for i, tool_line in enumerate(e.get("tool_lines") or ["(no details)"]):
                row = f"[{'x' if i in marked else ' '}] {tool_line}"
                if (e["id"], i) == self._cursor:
                    start = len(out)
                    line(
                        ("▶ ", "bold yellow"),
                        (row, "reverse" if self.has_focus else ""),
                    )
                    spot = (start, len(out) - 1)
                else:
                    line("  ", row)
        if not pending:
            line("  ", ("nothing waiting", "dim"))
        if self.has_focus:
            line()
            line(
                (
                    "↑/↓ choose · y approve · n deny · a allow for this chat · Space mark · "
                    "Enter approve marked · ←/→ All/This session · Esc back",
                    "dim",
                )
            )
        line()
        line(("History", "bold"))
        history = self._shown(self._history)
        for e in history:
            at = e.get("resolved_at")
            when = time.strftime("%m-%d %H:%M", time.localtime(at)) if at else ""
            mark = _MARKS.get(e.get("outcome"), (str(e.get("outcome")), ""))
            line("  ", mark, f"  {e['id']}  ", (when, "dim"))
            for tool_line in e.get("tool_lines") or []:
                line("    ", (str(tool_line), "dim"))
        if not history:
            line("  ", ("nothing decided yet", "dim"))
        out.rstrip()
        self._body.update(out)
        if spot is not None and self.has_focus:
            self.call_after_refresh(self._scroll_to_cursor, out.plain, *spot)

    def _scroll_to_cursor(self, plain: str, start: int, end: int) -> None:
        """Keep the highlighted task on screen: y must never act on a hidden one."""

        def height(text: str) -> int:
            return Content(text).get_height(self._body.styles, self._body.size.width)

        top = height(plain[:start]) - 1
        self.scroll_to_region(
            Region(0, top, 1, height(plain[start:end])), animate=False
        )

    def action_move(self, step: int) -> None:
        rows = self._rows()
        if not rows:
            return
        at = rows.index(self._cursor) + step if self._cursor in rows else 0
        self._cursor = rows[max(0, min(at, len(rows) - 1))]
        self._draw()

    def action_scope(self) -> None:
        self._this_session = not self._this_session
        self._draw()

    def action_mark(self) -> None:
        if self._cursor is None:
            return
        cid, i = self._cursor
        self._marked.setdefault(cid, set()).symmetric_difference_update({i})
        self._draw()

    def action_decide(self, approve: bool) -> None:
        if self._cursor is None:
            self.notify("↑/↓ choose a confirmation first.")
            return
        kind = "approve_confirmation" if approve else "deny_confirmation"
        self._send({"type": kind, "id": self._cursor[0]})

    def action_allow_chat(self) -> None:
        if self._cursor is None:
            self.notify("↑/↓ choose a confirmation first.")
            return
        entry = next((e for e in self._pending if e.get("id") == self._cursor[0]), {})
        if entry.get("allow_for_chat") is not True:
            self.notify(
                "Only a card of elevated calls can be allowed for the chat; "
                "y approves this one."
            )
            return
        self._send(
            {"type": "approve_confirmation", "id": self._cursor[0], "for_chat": True}
        )

    def action_apply(self) -> None:
        if self._cursor is None:
            self.notify("↑/↓ choose a confirmation first.")
            return
        cid = self._cursor[0]
        marked = sorted(self._marked.get(cid, ()))
        if not marked:
            self.notify("Space marks the tasks to approve; n denies them all.")
            return
        self._send(
            {
                "type": "partial_approve_confirmation",
                "id": cid,
                "approved_indices": marked,
            }
        )

    def _send(self, msg: Dict[str, Any]) -> None:
        from ..runtime.io import apply_confirmation_decision

        jarvis = getattr(self.app, "jarvis", None)
        if jarvis is None:
            return
        self._marked.pop(msg["id"], None)
        self.notify(apply_confirmation_decision(jarvis, msg))


def refresh_confirmations(app: Any) -> None:
    """Show the engine's pending confirmations and history in the panel."""
    from ..runtime.io import enrich_pending_with_goals

    jarvis = app.jarvis
    if jarvis is None or not hasattr(jarvis, "confirmation"):
        return
    try:
        panel = app.query_one(ConfirmationsPanel)
    except Exception:
        return
    panel.show(
        enrich_pending_with_goals(jarvis),
        jarvis.confirmation.history(),
        jarvis.sessions.current_id,
    )


def watch_confirmations(app: Any) -> None:
    """Follow every change to the engine's confirmations, from any channel."""
    app.jarvis.confirmation.on_change = lambda: app.call_next(
        refresh_confirmations, app
    )
    refresh_confirmations(app)
