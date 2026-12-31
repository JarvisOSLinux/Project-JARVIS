"""Use what is installed before adding more (#351).

Yakup's rule (2026-12-28): prefer the installed servers, unless the user
prefers another one that is not installed. Asked about the calendar on
2026-11-20, the model installed CalDAV, which the user had removed that
morning, while Microsoft 365 was installed and signed in. SEARCH_RESULTS and
INSTALLED_SERVERS already say to prefer what is installed, and prompt rules
barely move the model, so an install is checked here: one of a server that
came up in a search of this request beside an installed one is sent back once,
naming the installed ones. Sent again, it goes on: the user may have asked for
it, earlier or in a way this cannot read.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from . import action_events, turns

# How many searches of one request are kept, and of how many requests.
SEARCHES_KEPT = 8
REQUESTS_KEPT = 50


def _server_id(entry: Any) -> Optional[str]:
    if not isinstance(entry, dict):
        return None
    sid = entry.get("server_id") or entry.get("id")
    return sid if isinstance(sid, str) and sid else None


def remember_search(app: Any, entries: Any) -> None:
    """Keep what a search of the request this turn works for found."""
    goal = turns.working_for(app)
    if goal is None or not isinstance(entries, list):
        return
    found = [e for e in entries if _server_id(e)]
    if not found:
        return
    searches = getattr(app, "_request_searches", None)
    if searches is None:
        searches = app._request_searches = {}
    kept = searches.setdefault(goal.id, [])
    kept.append(found)
    del kept[:-SEARCHES_KEPT]
    while len(searches) > REQUESTS_KEPT:
        searches.pop(next(iter(searches)))


def installed_beside(app: Any, goal: Any, server_id: str) -> List[dict]:
    """Installed servers a search of this request found beside `server_id`.

    Empty when `server_id` came up in none of them, or is installed itself.
    """
    searches = (getattr(app, "_request_searches", None) or {}).get(goal.id) or []
    beside: Dict[str, dict] = {}
    for found in searches:
        ids = {_server_id(e): e for e in found}
        target = ids.get(server_id)
        if target is None:
            continue
        if target.get("installed"):
            return []
        for sid, entry in ids.items():
            if sid != server_id and entry.get("installed"):
                beside.setdefault(sid, entry)
    return list(beside.values())


def _words(text: Any) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip() + " "


def _names(server_id: str, entry: dict) -> List[str]:
    """How a user would name the server: what it calls itself, or its id's end."""
    names = []
    for value in (entry.get("server_name"), entry.get("name")):
        if isinstance(value, str):
            names.append(value)
    tail = action_events.short_server(server_id)
    names.append(re.sub(r"(^|[-_])mcp($|[-_])", " ", tail))
    return [w for w in (_words(n).strip() for n in names) if len(w) >= 3]


def _users_words(app: Any, goal: Any) -> str:
    """What the user asked, in this request and the other open ones of its chat."""
    texts = [goal.description]
    goals = getattr(app, "goals", None)
    for other in goals.get_active_goals() if goals is not None else []:
        if other is not goal and other.chat_session == goal.chat_session:
            texts.append(other.description)
    return _words(" ".join(t for t in texts if t))


def install_note(app: Any, server_id: str) -> str:
    """INSTALL_HELD for an install to send back, or "" to let it go on."""
    if not getattr(app, "_request_searches", None):
        return ""
    goal = turns.working_for(app)
    if goal is None:
        return ""
    beside = installed_beside(app, goal, server_id)
    if not beside:
        return ""
    target = {}
    for found in getattr(app, "_request_searches", {}).get(goal.id) or []:
        target = next((e for e in found if _server_id(e) == server_id), target)
    said = _users_words(app, goal)
    if any(f" {name} " in said for name in _names(server_id, target)):
        return ""
    sent = getattr(app, "_installs_sent_back", None)
    if sent is None:
        sent = app._installs_sent_back = set()
    if (goal.id, server_id) in sent:
        return ""
    sent.add((goal.id, server_id))
    name = target.get("server_name") or action_events.short_server(server_id)
    lines = [
        f"INSTALL_HELD: {name} ({server_id}) was not installed. The search that "
        "found it also found these, which are installed:"
    ]
    for entry in beside:
        about = str(entry.get("server_description") or "").strip().splitlines()
        line = f"  {_server_id(entry)} — {entry.get('server_name') or ''}".rstrip(" —")
        lines.append(line + (f": {about[0][:160]}" if about else ""))
    lines.append(
        "Use an installed one if it can do this: read its tools with "
        f"get_server_docs. Install {name} only if the user asked for it or said "
        "they prefer it; then send the same install_server again."
    )
    return "\n".join(lines)
