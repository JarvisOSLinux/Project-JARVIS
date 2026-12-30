"""Subagents: ROOT hands a self-contained brief to a child that runs its own loop.

Claude Code's subagent, in the shape that fits JARVIS: the child is a *nested
chain inside the parent's turn*, not a second agent with a turn of its own.
That is forced by the one-turn-at-a-time rule (``turns._turn_lock``): a child
that asked for its own turn would deadlock waiting for the lock its parent
holds. So a subtask behaves like a long tool call — the conversation waits,
exactly as it does for any single tool call in Claude Code.

The child gets:

- its own goal, so the tasks it dispatches link to it and not to the parent's
  request (its results then never answer the parent's turn);
- a context of its own: the brief, what it has found so far, and the
  read/search capability set — not the parent's goals, files or memories;
- a step budget and a time budget, so a confused child returns a summary
  rather than running forever.

It cannot: nest another subtask, install/configure anything, write a skill,
store memory, open an approval card, or end its parent's request. Those are
refused with a sentence the child can act on.

Results: dispatch is sent and awaited inline (``wait_task``), and every signal
is marked seen before the parent's turn ends so nothing is answered twice.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

MAX_SUBTASK_STEPS = 8
MAX_SUBTASK_DEPTH = 1
SUBTASK_WAIT_SECONDS = 120
SUBTASK_BRIEF_MAX = 4000

# What a child may do. Everything that installs, configures, writes, stores or
# nests is absent on purpose; `edit_file` is present because it still opens a
# card — and a child cannot open one, so it is refused there instead.
READ_ACTIONS = frozenset(
    {
        "respond",
        "wait",
        "dispatch",
        "search_tools",
        "get_server_docs",
        "status",
        "recall",
        "search_memory",
        "list_memory",
        "analyze_image",
        "web_search",
        "web_fetch",
    }
)

_depth: ContextVar[int] = ContextVar("subtask_depth", default=0)
_child_goal: ContextVar[Optional[str]] = ContextVar("subtask_goal", default=None)
_summary: ContextVar[Optional[str]] = ContextVar("subtask_summary", default=None)


def active() -> bool:
    """Is a child running right now?"""
    return _depth.get() > 0


def child_goal_id() -> Optional[str]:
    """The goal the child's work belongs to, while it runs."""
    return _child_goal.get()


def take_summary() -> Optional[str]:
    """The child's final reply, once it has answered."""
    return _summary.get()


@contextmanager
def running(goal_id: str) -> Iterator[None]:
    """Mark the current chain as a child's, and remember its goal."""
    depth = _depth.set(_depth.get() + 1)
    goal = _child_goal.set(goal_id)
    summary = _summary.set(None)
    try:
        yield
    finally:
        _depth.reset(depth)
        _child_goal.reset(goal)
        _summary.reset(summary)


def set_summary(text: str) -> None:
    _summary.set(text)


def refusal(action: str) -> str:
    """What the child is told when it may not do something."""
    if action == "subtask":
        return (
            "SUBTASK_NOT_ALLOWED: a subtask cannot start another one. Do the "
            "work yourself, or answer that it needs a bigger job than this."
        )
    return (
        f"SUBTASK_NOT_ALLOWED: {action} changes things a subtask must not "
        f"change. Use: {', '.join(sorted(READ_ACTIONS - {'respond', 'wait'}))}. "
        "If the user has to change something, say so in your answer."
    )


def note(step: int, budget: int) -> str:
    """The block every child step carries, so it knows what it is."""
    return (
        "YOU ARE A SUBTASK. Your brief is above. Do the work with read and "
        f'dispatch actions only, then answer with {{"action": "respond"}} '
        f"and your result in 'output'. Step {step} of {budget}. You cannot "
        "install, configure, store, edit or open approvals; you cannot start "
        "another subtask. Your answer goes back to the main assistant, not to "
        "the user."
    )
