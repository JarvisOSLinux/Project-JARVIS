"""Plan mode: explore read-only, then execute on the user's go-ahead.

Claude Code's plan mode is two things: the model may read anything, and it may
not act until the user approves. JARVIS already has the second half (the
confirmation gate) and the first half (the SAFE tier). What it lacked was a
switch that says "every action below this line waits for the user".

Kept as one module-level flag on the app rather than config: plan mode is a
conversation-scoped state, like Claude Code's, not a saved setting.
"""

from __future__ import annotations

from typing import Any

# The read-only actions — a plan turn may always take these, whatever the flag.
# `search_tools`, `get_server_docs`, `status`, `list_memory` and friends only
# look; everything that can change the world is refused.
READ_ONLY_ACTIONS = frozenset(
    {
        "respond",
        "wait",
        "status",
        "search_tools",
        "get_server_docs",
        "recall",
        "search_memory",
        "list_memory",
        "analyze_image",  # vision provider reads an image, changes nothing
        "web_search",  # reads the web, changes nothing
        "web_fetch",
        "plan",
    }
)


def in_plan_mode(app: Any) -> bool:
    """Is this conversation in plan mode?

    ``is True`` rather than truthiness: an app built from a MagicMock hands back
    a mock for any attribute, and a mock must not read as "plan mode on".
    """
    return getattr(app, "plan_mode", False) is True


def set_plan_mode(app: Any, on: bool) -> None:
    """Turn plan mode on or off for the conversation."""
    app.plan_mode = bool(on)


def refusal(action: str) -> str:
    """What the model is told when it tries to act in plan mode."""
    return (
        f'PLAN_MODE: "{action}" changes things, so it was not run. You are in '
        "plan mode: read, search, and look all you like, then tell the user "
        "the plan and wait for them to say go ahead (/plan to leave plan mode)."
    )


def note() -> str:
    """The context line every ROOT turn carries while plan mode is on."""
    return (
        "PLAN MODE is on. Do not dispatch, install, configure, store, or stop "
        "anything — read and search only, then answer with your plan as "
        '{"action": "respond"}. The user leaves plan mode with /plan.'
    )
