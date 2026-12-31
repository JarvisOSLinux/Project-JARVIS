"""JARVIS answers its sockets before the tool index sync ends.

On 2026-12-30 a restart's sockets answered 80 s after the daemon started: the
start-up waited for dispatch's server count (`dmcp count`, 42 to 58 s: it
fetched each registry source and each entry's manifest) and the index sync
before serving anyone, and the phone page, turned away meanwhile, never asked
again. The gateway said nothing about turning it away.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from jarvis import main as jarvis_main
from jarvis.runtime import lifecycle

_LOG = logging.getLogger("test-sockets-first")


class _Events:
    """The merged event queue: runs `check` once the loop is reached, then ends."""

    def __init__(self, check):
        self.check = check

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0)
        self.check()
        raise StopAsyncIteration


def _run(sync):
    """Jarvis.run with stand-ins; `sync` replaces the index bootstrap."""
    order = []

    async def services(app, logger):
        order.append("sockets")
        return {}

    app = SimpleNamespace(
        _running=False,
        dispatch=SimpleNamespace(),
        _embeddings=object(),
        _gui_clients=[],
        events=_Events(lambda: order.append(("loop", list(order)))),
    )
    with (
        patch.object(jarvis_main, "install_signal_handlers"),
        patch.object(jarvis_main, "start_askpass_relay", AsyncMock(return_value=None)),
        patch.object(jarvis_main, "connect_dispatch_nonfatal", AsyncMock()),
        patch.object(jarvis_main, "start_runtime_services", services),
        patch.object(jarvis_main, "bootstrap_tool_index_nonfatal", sync),
        patch.object(jarvis_main, "broadcast_shutdown_notice", AsyncMock()),
        patch.object(jarvis_main, "shutdown", AsyncMock()),
    ):
        # Bounded: when start-up waits for a sync that never ends, that is
        # the failure.
        asyncio.run(asyncio.wait_for(jarvis_main.Jarvis.run(app), timeout=5))
    return order


@pytest.mark.unit
class TestTheSocketsComeFirst:
    def test_the_sockets_start_before_the_sync_ends(self):
        seen = {}

        async def slow_sync(dispatch, embeddings, logger):
            seen["started"] = True
            await asyncio.Event().wait()

        order = _run(slow_sync)
        assert order[0] == "sockets"
        assert order[1][0] == "loop"
        assert seen.get("started")

    def test_a_stop_cancels_a_sync_still_running(self):
        seen = {}

        async def slow_sync(dispatch, embeddings, logger):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                seen["cancelled"] = True
                raise

        _run(slow_sync)
        assert seen.get("cancelled")


def _dispatch(**overrides):
    calls = []

    def recorder(name, result=None):
        async def call(*_a, **_k):
            calls.append(name)
            return result

        return call

    d = SimpleNamespace(
        is_connected=True,
        ensure_embedding_model=recorder("ensure"),
        server_count=recorder("count", {"total": 109}),
        sync_index=recorder("sync", {"output": "Synced: 88 server vectors"}),
    )
    for name, value in overrides.items():
        setattr(d, name, value)
    return d, calls


@pytest.mark.unit
class TestTheSync:
    def test_it_syncs_with_no_count_first(self):
        d, calls = _dispatch()
        asyncio.run(lifecycle.bootstrap_tool_index_nonfatal(d, object(), _LOG))
        assert calls == ["ensure", "sync"]

    def test_a_failed_sync_is_logged_not_raised(self, caplog):
        async def fails(*_a, **_k):
            raise RuntimeError("no network")

        d, _ = _dispatch(sync_index=fails)
        with caplog.at_level(logging.WARNING, logger=_LOG.name):
            asyncio.run(lifecycle.bootstrap_tool_index_nonfatal(d, object(), _LOG))
        assert "no network" in caplog.text

    def test_nothing_without_dispatch_or_embeddings(self):
        d, calls = _dispatch(is_connected=False)
        asyncio.run(lifecycle.bootstrap_tool_index_nonfatal(d, object(), _LOG))
        d2, calls2 = _dispatch()
        asyncio.run(lifecycle.bootstrap_tool_index_nonfatal(d2, None, _LOG))
        assert calls == [] and calls2 == []
