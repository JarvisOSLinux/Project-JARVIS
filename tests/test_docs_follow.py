"""A server called without its docs read keeps them in view (Test D, 2027-01-01).

The model called the user shell's execute_command nine times with pipes it
does not run, never having read the docs that say so. The docs of a server it
calls now join ACTIVE_SERVER_DOCS for the turns after the call.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jarvis.dispatch.goal_manager import GoalManager
from jarvis.runtime import dispatch_flow, turns

_LOG = logging.getLogger("test")

_SHELL = "com.github.yakupatahanov.jarvis-shell-mcp"
_BIG = "com.github.jarvisoslinux.mcp.microsoft-365"


def _tool(name, description):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
        },
    }


_LISTINGS = {
    _SHELL: {
        "tools": [
            _tool("execute_command", "Runs one program without a shell."),
            _tool("execute_script", "Runs a script through /bin/sh."),
        ]
    },
    _BIG: {
        "tools": [_tool(f"tool-{n}", "x" * 400) for n in range(60)]
        + [_tool("create-event", "Creates an event.")]
    },
}


class _Dispatch:
    is_connected = True

    def __init__(self, listings):
        self.listings = listings
        self.listed = []

    async def list_server_tools(self, server):
        self.listed.append(server)
        return self.listings[server]


@pytest.fixture
def execute(tmp_path, monkeypatch):
    def go(tasks, listings=_LISTINGS, kept=None, result=None, send=None):
        goals = GoalManager(archive_dir=str(tmp_path))
        goal = goals.add_goal("five biggest files", chat_session="s1")
        app = SimpleNamespace(
            goals=goals,
            dispatch=_Dispatch(listings),
            mcp_dispatch_docs=dict(kept or {}),
            llm=SimpleNamespace(switch_mode=lambda mode: None),
            _act_on_root_response=AsyncMock(),
        )
        monkeypatch.setattr(turns, "working_for", lambda a: goal)
        monkeypatch.setattr(
            dispatch_flow,
            "dispatch_send",
            AsyncMock(side_effect=send, return_value=result or {"pids": [1]}),
        )
        monkeypatch.setattr(dispatch_flow, "emit_activity", lambda *a, **k: None)
        contexts = []

        def context(a, logger):
            contexts.append(dict(a.mcp_dispatch_docs))
            return "CTX"

        monkeypatch.setattr(dispatch_flow, "build_root_context", context)
        monkeypatch.setattr(
            dispatch_flow,
            "ask_llm",
            AsyncMock(return_value={"action": "respond", "output": "ok"}),
        )
        asyncio.run(dispatch_flow.dispatch_execute_tasks(app, _LOG, tasks, depth=0))
        return app, contexts

    return go


def _call(server, tool):
    return {"server": server, "tool": tool, "params": {"command": "ls | head"}}


class TestTheDocsFollowTheCall:
    def test_a_server_called_blind_keeps_its_docs(self, execute):
        app, _ = execute([_call(_SHELL, "execute_command")])

        block = app.mcp_dispatch_docs[_SHELL]
        assert block.startswith("SERVER_DOCS")
        assert "Runs one program without a shell." in block
        assert "execute_script" in block and "/bin/sh" in block

    def test_docs_already_in_view_are_left_alone(self, execute):
        app, _ = execute(
            [_call(_SHELL, "execute_command")], kept={_SHELL: "READ EARLIER"}
        )

        assert app.mcp_dispatch_docs[_SHELL] == "READ EARLIER"
        assert app.dispatch.listed == []

    def test_a_big_server_keeps_the_tools_called(self, execute):
        app, _ = execute([_call(_BIG, "create-event")])

        block = app.mcp_dispatch_docs[_BIG]
        assert "create-event" in block and "tool-3" not in block
        assert "60 more tools; get_server_docs lists them all." in block
        assert len(block) < dispatch_flow.DOCS_FOLLOW_CHARS

    @pytest.mark.parametrize(
        "listing",
        [{"tools": []}, {"error": "Server not found", "tools": []}],
    )
    def test_a_listing_with_nothing_keeps_nothing(self, execute, listing):
        app, _ = execute([_call(_SHELL, "execute_command")], listings={_SHELL: listing})

        assert _SHELL not in app.mcp_dispatch_docs

    def test_a_refused_calls_turn_already_has_them(self, execute):
        # The refusal's turn is the next one: a missing parameter, say.
        _, contexts = execute(
            [_call(_SHELL, "execute_command")],
            result={"error": "Dispatch refused: execute_command needs command"},
        )

        assert _SHELL in contexts[0]

    def test_a_call_held_back_beside_others_keeps_its_docs(self, execute):
        # dispatch_send leaves in the caller's list only what it sent.
        async def send(app, logger, tasks, **kwargs):
            tasks[:] = tasks[:1]
            return {"pids": [1], "not_sent": "NOT_SENT: create-event …"}

        app, _ = execute(
            [_call(_SHELL, "execute_command"), _call(_BIG, "create-event")],
            send=send,
        )

        assert _SHELL in app.mcp_dispatch_docs
        assert "create-event" in app.mcp_dispatch_docs[_BIG]
