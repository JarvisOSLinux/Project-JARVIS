"""Apply structured goal updates from parsed LLM responses."""

from __future__ import annotations

import re
from typing import Any

from . import turns

# What a waiting card of a request that has ended reads as.
ENDED_CARD = "Not asked any more: its request had ended."

_ID = r"[0-9a-f]{8}"
_IN_BRACKETS = re.compile(
    rf"\s*\((?:(?P<label>(?:goal|request)\s*(?:id\s*)?:?\s*)|id\s*:?\s*)?"
    rf"\[?(?P<id>{_ID})\]?\)",
    re.IGNORECASE,
)
_LABELLED = re.compile(
    rf"\b(?P<label>goal|request)(?:\s+id)?(?:\s*:\s*|\s+)\[?(?P<id>{_ID})\]?",
    re.IGNORECASE,
)
_BARE = re.compile(rf"\[?\b(?P<id>{_ID})\b\]?")


def without_ids(app: Any, text: str) -> str:
    """The text with the request ids the model echoed taken out.

    The model reads each request by its id and wrote it back to the user:
    "System update (goal 451ba96b) completed", "Goal 451ba96b (system
    update) is still active" (Yakup's Test A, 2026-12-06), "The goal …
    (ID: f860a9fc) remains pending" (Test B, 2026-12-12). An id after
    "goal" or "request" goes whatever it is; any other, "ID:" before it or
    not, only when it is a request JARVIS has, since eight hex digits can
    be something else.
    """
    listed = getattr(getattr(app, "goals", None), "get_all_goals", None)
    known = {g.id for g in listed()} if callable(listed) else set()

    def in_brackets(m: re.Match) -> str:
        return "" if m.group("label") or m.group("id") in known else m.group(0)

    def labelled(m: re.Match) -> str:
        return "The request" if m.group("label")[0].isupper() else "the request"

    def bare(m: re.Match) -> str:
        return "" if m.group("id") in known else m.group(0)

    out = _BARE.sub(bare, _LABELLED.sub(labelled, _IN_BRACKETS.sub(in_brackets, text)))
    if out == text:
        return text
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r"[ \t]+([,.:;!?)])", r"\1", out).strip()


def apply_goal_updates(app: Any, updates: Any, *, tell: bool = True) -> list:
    """Apply the model's goal updates; a request that ends closes its waiting cards.

    A card left waiting outlived its request: approved half an hour later,
    it started the request again (2026-11-30). The user is told of each task
    an ended request leaves running, now or, with `tell` off, by the caller
    after its reply (`stop.tell_left_running`). Returns the requests ended.
    """
    ended = []
    for update in updates:
        goal_id = update.get("id")
        status = update.get("status")
        if not goal_id or not status:
            continue

        if status == "completed":
            app.goals.complete_goal(goal_id, update.get("result"))
            turns.close_cards(app, [goal_id], "stopped", ENDED_CARD)
            ended.append(goal_id)
        elif status == "failed":
            app.goals.fail_goal(goal_id, update.get("result"))
            turns.close_cards(app, [goal_id], "stopped", ENDED_CARD)
            ended.append(goal_id)
        elif status == "active":
            app.goals.link_tasks(goal_id, update.get("pids", []))
    if tell and ended:
        from . import stop

        stop.tell_left_running(app, ended)
    return ended


def open_while_sending(app: Any, updates: Any) -> list:
    """A dispatch's or an edit's goal updates, without one that ends their request.

    The model completed its request in the same reply that dispatched for
    it, so the tasks went out with no request (session None): dispatch
    paired the new block with an old task's PID (#356), and the result had
    no request to answer. The request ends in a later turn, once the
    results are in. An edit's card waits under its request, which ending
    would close.
    """
    goal = turns.working_for(app)
    sending = goal.id if goal else None
    if not isinstance(updates, list):
        return []
    return [
        u
        for u in updates
        if not (
            isinstance(u, dict)
            and u.get("id") == sending
            and u.get("status") in ("completed", "failed")
        )
    ]
