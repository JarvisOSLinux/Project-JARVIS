"""Apply structured goal updates from parsed LLM responses."""

from __future__ import annotations

from typing import Any

from . import turns

# What a waiting card of a request that has ended reads as.
ENDED_CARD = "Not asked any more: its request had ended."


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
    """A dispatch's goal updates, without one that ends the request it is sent for.

    The model completed its request in the same reply that dispatched for
    it, so the tasks went out with no request (session None): dispatch
    paired the new block with an old task's PID (#356), and the result had
    no request to answer. The request ends in a later turn, once the
    results are in.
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
