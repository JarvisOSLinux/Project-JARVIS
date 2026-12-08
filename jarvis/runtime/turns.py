"""One model turn at a time (#284; for every request since 2026-12-06).

Every dispatch signal was its own turn, and turns only queued for the model,
each with the context it built on arrival. Two tasks of one request that ended
together got two answers, the first saying the other was still running; and a
reminder that came in while JARVIS was answering the request answered again,
nine seconds later ("System update is in progress…", then "System update
progressing…"). A request then got a lane of its own, and lanes of different
requests ran side by side. Their model calls still went one at a time, so one
request's turn stepped in between two steps of another's, and the model's
history, which every request shares, read as one conversation: in Yakup's
Test A (2026-12-06) the system update's turn for its send_input result came
in between the first and second step of "Do I have anything on my outlook
for today?", went on searching for Outlook itself, and filed the calendar
calls under the update; the Outlook request never ended, and the update's
messages told the calendar. Now:

- one turn runs at a time, from its first model call to its last, as in one
  Claude conversation (`_turn_lock`); a turn for a request (the user's
  message, a confirmation answered, a setup finished, its tasks' signals)
  waits for the one running, whichever request that is. The model's calls
  were one at a time already, so nothing is slower; what changes is that
  another turn no longer steps in between;
- a reply written while news for its request came in is held, and the turn
  that answers the news gets it (`hold_draft`, `take_draft`): Test A showed
  "the y is queued" after it had gone through, and "I need that sign-in
  result" after it had come. So is a step that does something (`hold_step`):
  its third run wrote a second "y" for pacman as pacman finished. If the news
  needed no turn, the reply is shown and the step taken as written;
- a turn its own task, card or setup started is kept to its request
  (`only_for`): told so in every context it builds, it may not check or end
  another request, which gets turns of its own. A turn for the user's message
  is not kept, since the user may ask about anything (2026-12-07);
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
- while an approval card of the request waits for the user, a turn of the
  request may only wait or speak (`words_only`). Each turn in between had
  planned again, so one request showed nine cards, and approving the stale
  ones ran steps the model had moved past, a password popup each
  (2026-11-30). A request that ends closes its waiting cards (`close_cards`),
  so approving one later cannot start it again;
- a turn's actions belong to its own request (`working_for`), not to the
  newest one. With a wishlist question asked after a system update, every
  update turn filed its card under the wishlist, never saw a card of its
  own waiting, and showed another: three cards for one "Y" (2026-11-30).
  Signals keep coming while a card waits (Yakup, 2026-12-01: "don't
  pause"). One of another request gets its usual turn. One of the card's own
  request, a result included, gets a turn that may only wait or speak: the
  model may tell the user, and cannot send anything or end the request under
  the card. A task that ends meanwhile is not taken off the card: a call the
  user approves after it fails, and the model is told why (`approved_after`).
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

# Whether the turn that runs may only wait or speak (a signal under a card).
_WORDS_ONLY: ContextVar[bool] = ContextVar("jarvis_words_only", default=False)

# Whether the turn that runs answers reminders that show nothing new.
_NOTHING_NEW: ContextVar[bool] = ContextVar("jarvis_nothing_new", default=False)

# The news count of the turn's request when its latest model call began.
_NEWS_AT_CALL: ContextVar[Optional[int]] = ContextVar(
    "jarvis_news_at_call", default=None
)

# Whether the turn that runs was handed a held reply (it is not held again).
_CARRYING: ContextVar[bool] = ContextVar("jarvis_carrying", default=False)

# The request a turn is kept to: one its own task, card or setup started.
_ONLY_FOR: ContextVar[Optional[str]] = ContextVar("jarvis_only_for", default=None)

# Whether the turn that runs answers plain reminders only.
_REMINDERS: ContextVar[bool] = ContextVar("jarvis_reminders", default=False)


@dataclass
class _Lane:
    pending: List[Any] = field(default_factory=list)
    draining: bool = False
    turns: int = 0  # turns of the request waiting for the turn or running
    running: bool = False
    news: int = 0  # signals queued for a turn, ever


def _lanes(app: Any) -> Dict[str, _Lane]:
    lanes = getattr(app, "_turn_lanes", None)
    if lanes is None:
        lanes = app._turn_lanes = {}
    return lanes


def _lane(app: Any, goal_id: str) -> _Lane:
    return _lanes(app).setdefault(goal_id, _Lane())


def _release(app: Any, goal_id: str, lane: _Lane) -> None:
    """Forget an idle lane, so finished requests leave nothing behind."""
    if lane.draining or lane.pending or lane.turns:
        return
    if _lanes(app).get(goal_id) is lane:
        del _lanes(app)[goal_id]
    _drafts(app).pop(goal_id, None)


def _turn_lock(app: Any) -> asyncio.Lock:
    lock = getattr(app, "_turn_lock", None)
    if lock is None:
        lock = app._turn_lock = asyncio.Lock()
    return lock


@asynccontextmanager
async def _the_turn(
    app: Any, goal_id: str, lane: _Lane, kept: bool
) -> AsyncIterator[None]:
    """Hold the one turn for the request; `kept` keeps it to that request."""
    async with _turn_lock(app):
        lane.running = True
        token = _TURN_FOR.set(goal_id)
        kept_token = _ONLY_FOR.set(goal_id if kept else None)
        try:
            yield
        finally:
            _ONLY_FOR.reset(kept_token)
            _TURN_FOR.reset(token)
            lane.running = False


def busy(app: Any, goal_id: Optional[str]) -> bool:
    """True while a turn for the request runs."""
    lane = _lanes(app).get(goal_id) if goal_id else None
    return lane is not None and lane.running


def active(app: Any, goal_id: Optional[str]) -> bool:
    """True while the request has a turn running or waiting, or signals waiting."""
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
    for pid in pids or ():
        _approved_after(app).pop(pid, None)


@asynccontextmanager
async def turn(
    app: Any, goal_id: Optional[str], *, kept: bool = False
) -> AsyncIterator[None]:
    """Run one turn for the request, once the turn running has ended.

    A turn its own card or setup started is `kept` to the request, like one
    its tasks' signals start (`deliver`); one for the user's message is not,
    since the user may ask about anything.
    """
    if not goal_id:
        yield
        return
    lane = _lane(app, goal_id)
    lane.turns += 1
    try:
        async with _the_turn(app, goal_id, lane, kept):
            yield
    finally:
        lane.turns -= 1
        _release(app, goal_id, lane)


def only_for() -> Optional[str]:
    """The request the running turn is kept to, or None.

    In Yakup's Test A (2026-12-07) the system update's reminder turn came
    right after the Outlook question's turn had sent its calendar call, read
    that in the history every request shares, checked the Outlook request,
    and answered and closed it, by way of eleven replies with no action and
    three and a half minutes; Outlook's own result, there since 05:21:14,
    then found its request gone. A turn its own task, card or setup started
    now works on that request only: it is told so in every context it
    builds, and checking or ending another request is refused.
    """
    return _ONLY_FOR.get()


@contextmanager
def answering_reminders(on: bool) -> Iterator[None]:
    """While on, the turn answers plain reminders only."""
    token = _REMINDERS.set(on)
    try:
        yield
    finally:
        _REMINDERS.reset(token)


def reminders_only() -> bool:
    return _REMINDERS.get()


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
    lane.news += 1
    if lane.draining:
        return
    lane.draining = True
    stop.claim_turn(app, goal_id)
    try:
        if wait:
            await asyncio.sleep(COALESCE_SECONDS)
        while lane.pending:
            async with _the_turn(app, goal_id, lane, True):
                batch, lane.pending = lane.pending, []
                try:
                    await answer(batch)
                except Exception as e:  # one failed turn must not strand the rest
                    logger.error(f"JARVIS: a signal turn failed: {e}", exc_info=e)
        # The news a held reply waited for was dropped unanswered (a result
        # the model had already read): nothing newer stands against it.
        try:
            await _show_held(app, logger, goal_id, lane)
        except Exception as e:
            logger.error(f"JARVIS: a held step failed: {e}", exc_info=e)
    finally:
        lane.draining = False
        lane.pending = []
        _release(app, goal_id, lane)


# --- a reply written while news for its request came in -----------------------


@dataclass
class Draft:
    """A reply, or a step (the model's whole response), held for the news."""

    output: str
    goal_updates: List[Any]
    step: Optional[Dict[str, Any]] = None


def _drafts(app: Any) -> Dict[str, Draft]:
    drafts = getattr(app, "_held_drafts", None)
    if drafts is None:
        drafts = app._held_drafts = {}
    return drafts


def model_called(app: Any) -> None:
    """A model call of the running turn begins: news after this is news to it."""
    goal_id = _TURN_FOR.get()
    lane = _lanes(app).get(goal_id) if goal_id else None
    _NEWS_AT_CALL.set(lane.news if lane is not None else None)


def news_while_writing(app: Any) -> bool:
    """True when news for the turn's request was queued during its last call.

    Only news queued for a turn counts: that turn is sure to come, after this
    one, and answers with the held reply. A plain reminder dropped while the
    request's turn runs is not such news.
    """
    goal_id = _TURN_FOR.get()
    lane = _lanes(app).get(goal_id) if goal_id else None
    seen = _NEWS_AT_CALL.get()
    return (
        lane is not None
        and seen is not None
        and lane.news > seen
        and not _CARRYING.get()
    )


def hold_draft(app: Any, output: str, goal_updates: List[Any]) -> None:
    """Keep the turn's reply for the turn that answers the news."""
    goal_id = _TURN_FOR.get()
    if goal_id:
        _drafts(app)[goal_id] = Draft(output, list(goal_updates or []))


def hold_step(app: Any, step: Dict[str, Any], shown: str) -> None:
    """Keep the turn's step, unrun, for the turn that answers the news.

    Test A (2026-12-07, third run): pacman's end and the "y"'s result came in
    while the model wrote a second "y" for pacman; a step written before its
    news is as stale as a reply, and a second "y" is a card and a password.
    """
    goal_id = _TURN_FOR.get()
    if goal_id:
        _drafts(app)[goal_id] = Draft(shown, [], step=dict(step))


def take_draft(app: Any, goal_id: Optional[str]) -> Optional[Draft]:
    """The request's held reply or step, once."""
    return _drafts(app).pop(goal_id, None) if goal_id else None


@contextmanager
def carrying(on: bool) -> Iterator[None]:
    """While on, the turn was handed a held reply, and its own is not held."""
    token = _CARRYING.set(on)
    try:
        yield
    finally:
        _CARRYING.reset(token)


async def _show_held(app: Any, logger: Logger, goal_id: str, lane: _Lane) -> None:
    from .root_actions import show_reply

    draft = _drafts(app).pop(goal_id, None)
    if draft is None:
        return
    if draft.step is not None:
        # Nothing newer stands against it, and nothing else would move the
        # request on.
        logger.info(
            f"JARVIS: taking the step held for goal [{goal_id}]: the news it "
            "waited for needed no turn"
        )
        async with _the_turn(app, goal_id, lane, True):
            with carrying(True):
                await app._act_on_root_response(draft.step)
        return
    logger.info(
        f"JARVIS: showing the reply held for goal [{goal_id}]: the news it "
        "waited for needed no turn"
    )
    show_reply(app, logger, draft.output, draft.goal_updates)


# --- a request waiting on the user's approval ---------------------------------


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


@contextmanager
def nothing_new(on: bool) -> Iterator[None]:
    """While on, the turn's model says nothing to the user (PROGRESS_MESSAGES off)."""
    token = _NOTHING_NEW.set(on)
    try:
        yield
    finally:
        _NOTHING_NEW.reset(token)


def keeps_quiet() -> bool:
    return _NOTHING_NEW.get()


def _ended_under_card(app: Any) -> Dict[str, List[str]]:
    ended = getattr(app, "_ended_under_card", None)
    if ended is None:
        ended = app._ended_under_card = {}
    return ended


def ended_under_card(app: Any, goal_id: Optional[str], tasks: List[str]) -> None:
    """These tasks of the request ended while its card waited."""
    if goal_id and tasks:
        _ended_under_card(app).setdefault(goal_id, []).extend(tasks)


def take_ended_under_card(app: Any, goal_id: Optional[str]) -> List[str]:
    """What ended while the request's card waited; the card is decided now."""
    return _ended_under_card(app).pop(goal_id, []) if goal_id else []


def _approved_after(app: Any) -> Dict[Any, List[str]]:
    late = getattr(app, "_approved_after", None)
    if late is None:
        late = app._approved_after = {}
    return late


def approved_after(app: Any, pids: Any, ended: List[str]) -> None:
    """These tasks were approved after the request's `ended` tasks had ended."""
    if ended:
        for pid in pids or ():
            _approved_after(app)[pid] = list(ended)


def take_approved_after(app: Any, pid: Any) -> List[str]:
    """What had ended before the task's approval, once; [] for any other task."""
    return _approved_after(app).pop(pid, [])


def close_cards(app: Any, goal_ids: Any, status: str, why: str) -> int:
    """Close the requests' waiting cards without a model turn; how many closed.

    What ended under the cards is forgotten too: those requests have ended.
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
        take_ended_under_card(app, goal_id)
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
