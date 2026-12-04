"""One model turn at a time per request (#284).

Every dispatch signal was its own turn, and turns only queued for the model,
each with the context it built on arrival. Two tasks of one request that ended
together got two answers, the first saying the other was still running; and a
reminder that came in while JARVIS was answering the request answered again,
nine seconds later ("System update is in progress…", then "System update
progressing…"). A request now has one lane:

- a turn for the request (the user's message, a confirmation answered, a
  setup finished, its tasks' signals) holds the lane, and another waits;
- signals that come in while the lane is busy are answered together, in one
  turn, once it is free; while other tasks of the request still run, a
  signal waits a moment first, so tasks that end together answer once;
- a plain reminder that comes in while the request's turn runs is dropped:
  dispatch repeats reminders while the task runs, so the next one carries
  anything new, a question such as pacman's "[Y/n]" included;
- a task's result the model already read during a turn (a status check of
  the request shows finished tasks' output) is not answered again when its
  own signal's turn comes. In the app, "The system update has completed
  successfully!" came twice: the status check read pacman's result while
  its EXIT waited for the turn, and the EXIT's turn said it again;
- while an approval card of the request waits for the user, its results
  wait too (`hold`), and are answered once the user decides. Each turn in
  between had planned again, so one request showed nine cards, and
  approving the stale ones ran steps the model had moved past, a password
  popup each (2026-11-30). A request that ends closes its waiting cards
  (`close_cards`), so approving one later cannot start it again;
- a turn's actions belong to its own request (`working_for`), not to the
  newest one. With a wishlist question asked after a system update, every
  update turn filed its card under the wishlist, never saw a card of its
  own waiting, and showed another: three cards for one "Y" (2026-11-30).
  Reminders of running tasks keep coming while a card waits. One of another
  request gets its usual turn. One of the card's own request gets a turn
  that may only wait or speak (`words_only`): the model may remind the user,
  and cannot send anything or end the request under the card.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from logging import Logger
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
)

# How long a signal waits for the request's other tasks before its turn.
COALESCE_SECONDS = 1.0

# The request whose turn runs, in the task that runs it.
_TURN_FOR: ContextVar[Optional[str]] = ContextVar("jarvis_turn_for", default=None)

# Whether the turn that runs may only wait or speak (a reminder under a card).
_WORDS_ONLY: ContextVar[bool] = ContextVar("jarvis_words_only", default=False)


@dataclass
class _Lane:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: List[Any] = field(default_factory=list)
    draining: bool = False


def _lanes(app: Any) -> Dict[str, _Lane]:
    lanes = getattr(app, "_turn_lanes", None)
    if lanes is None:
        lanes = app._turn_lanes = {}
    return lanes


def _lane(app: Any, goal_id: str) -> _Lane:
    return _lanes(app).setdefault(goal_id, _Lane())


def _release(app: Any, goal_id: str, lane: _Lane) -> None:
    """Forget an idle lane, so finished requests leave nothing behind."""
    if lane.draining or lane.pending or lane.lock.locked():
        return
    if _lanes(app).get(goal_id) is lane:
        del _lanes(app)[goal_id]


def busy(app: Any, goal_id: Optional[str]) -> bool:
    """True while a turn for the request runs."""
    lane = _lanes(app).get(goal_id) if goal_id else None
    return lane is not None and lane.lock.locked()


def active(app: Any, goal_id: Optional[str]) -> bool:
    """True while the request has a turn running or signals waiting for one."""
    return bool(goal_id) and goal_id in _lanes(app)


def _seen(app: Any) -> set:
    seen = getattr(app, "_results_seen", None)
    if seen is None:
        seen = app._results_seen = set()
    return seen


def saw_results(app: Any, pids: Any) -> None:
    """The model read these tasks' results in a turn for their request."""
    _seen(app).update(p for p in pids or () if p is not None)


def result_seen(app: Any, pid: Any) -> bool:
    return pid in _seen(app)


def forget(app: Any, pids: Any) -> None:
    """A new task took these PIDs: dispatch counts from 1 again after a restart."""
    _seen(app).difference_update(pids or ())


@asynccontextmanager
async def turn(app: Any, goal_id: Optional[str]) -> AsyncIterator[None]:
    """Hold the request's lane for one turn."""
    if not goal_id:
        yield
        return
    lane = _lane(app, goal_id)
    token = _TURN_FOR.set(goal_id)
    try:
        async with lane.lock:
            yield
    finally:
        _TURN_FOR.reset(token)
        _release(app, goal_id, lane)


def working_for(app: Any) -> Any:
    """The open request a turn's actions belong to: its own, else the newest."""
    goals = getattr(app, "goals", None)
    active = goals.get_active_goals() if goals is not None else []
    goal_id = _TURN_FOR.get()
    for goal in active:
        if goal.id == goal_id:
            return goal
    return active[-1] if active else None


async def deliver(
    app: Any,
    logger: Logger,
    goal_id: str,
    items: List[Any],
    answer: Callable[[List[Any]], Awaitable[None]],
    *,
    wait: bool = False,
) -> None:
    """Answer `items` in the request's next turn.

    The caller that finds nobody draining the lane drains it: it waits
    COALESCE_SECONDS when `wait` (other tasks of the request still run), then
    answers everything pending in one turn, and again for whatever came in
    meanwhile, until nothing is left. Other callers return at once. A stop
    cancels the drain, and what was pending goes with it.
    """
    from . import stop

    lane = _lane(app, goal_id)
    lane.pending.extend(items)
    if lane.draining:
        return
    lane.draining = True
    stop.claim_turn(app, goal_id)
    try:
        if wait:
            await asyncio.sleep(COALESCE_SECONDS)
        while lane.pending:
            async with lane.lock:
                batch, lane.pending = lane.pending, []
                token = _TURN_FOR.set(goal_id)
                try:
                    await answer(batch)
                except Exception as e:  # one failed turn must not strand the rest
                    logger.error(f"JARVIS: a signal turn failed: {e}", exc_info=e)
                finally:
                    _TURN_FOR.reset(token)
    finally:
        lane.draining = False
        lane.pending = []
        _release(app, goal_id, lane)


# --- a request waiting on the user's approval ---------------------------------


def card_waiting(app: Any, goal_id: Optional[str]) -> bool:
    """True while an approval card of the request waits for the user."""
    confirmation = getattr(app, "confirmation", None)
    if not goal_id or confirmation is None:
        return False
    return any(p.get("session_id") == goal_id for p in confirmation.list_pending())


def card_lines(app: Any, goal_id: Optional[str]) -> List[str]:
    """What the request's waiting cards ask, one line per call."""
    confirmation = getattr(app, "confirmation", None)
    if not goal_id or confirmation is None:
        return []
    return [
        line
        for p in confirmation.list_pending()
        if p.get("session_id") == goal_id
        for line in p.get("tool_lines") or p.get("tool_names") or []
    ]


@contextmanager
def words_only(on: bool) -> Iterator[None]:
    """While on, the turn's model may only wait or speak."""
    token = _WORDS_ONLY.set(on)
    try:
        yield
    finally:
        _WORDS_ONLY.reset(token)


def may_only_speak() -> bool:
    return _WORDS_ONLY.get()


def _held(app: Any) -> Dict[str, List[Any]]:
    held = getattr(app, "_held_for_card", None)
    if held is None:
        held = app._held_for_card = {}
    return held


def hold(app: Any, goal_id: str, items: List[Any]) -> None:
    """Keep the request's results until the user decides on its card."""
    if items:
        _held(app).setdefault(goal_id, []).extend(items)


def take_held(app: Any, goal_id: Optional[str]) -> List[Any]:
    """The request's held results, which are then no longer held."""
    return _held(app).pop(goal_id, []) if goal_id else []


def close_cards(app: Any, goal_ids: Any, status: str, why: str) -> int:
    """Close the requests' waiting cards without a model turn; how many closed.

    What the cards' requests held goes too: those requests have ended.
    """
    from . import action_events

    goal_ids = {g for g in goal_ids or () if g}
    confirmation = getattr(app, "confirmation", None)
    closed = 0
    for item in confirmation.list_pending() if confirmation is not None else []:
        if item.get("session_id") in goal_ids:
            confirmation.resolve({"id": item["id"], "approved": False})
            action_events.end(app, f"confirm:{item['id']}", status, why)
            closed += 1
    for goal_id in goal_ids:
        take_held(app, goal_id)
    if closed and getattr(app, "_gui_clients", None):
        from .io import broadcast_to_gui_clients, enrich_pending_with_goals

        message = {
            "type": "confirmation_list",
            "confirmations": enrich_pending_with_goals(app),
        }
        try:
            asyncio.get_running_loop().create_task(
                broadcast_to_gui_clients(app, message)
            )
        except RuntimeError:
            pass
    return closed
