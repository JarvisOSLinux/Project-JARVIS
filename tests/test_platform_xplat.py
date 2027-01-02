"""Tests for the xplat BasePlatform additions (Project-JARVIS #171/#173/#168/#169/#174).

ipc_verify_peer is exercised over a real socket for Linux (SO_PEERCRED) and
for the Windows interim token mechanism (pure Python, so it can run here
without an actual Windows box) — those are the parts with real runtime
behavior to check. macOS's LOCAL_PEERCRED path cannot get a real Darwin
socket here, but its xucred struct layout is pinned below; the Windows
named-pipe / WinRT toast code cannot be exercised on Linux CI and is not
covered here.
"""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import struct
import sys

import pytest

from jarvis.platform.linux import LinuxPlatform
from jarvis.platform.macos import (
    _XUCRED_FMT,
    _XUCRED_SIZE,
    MacOSPlatform,
    _applescript_quote,
)
from jarvis.platform.windows import WindowsPlatform


class TestResolveSidecar:
    def test_config_override_wins_if_file_exists(self, tmp_path):
        p = LinuxPlatform()
        fake_binary = tmp_path / "dispatch"
        fake_binary.write_text("#!/bin/sh\n")
        fake_binary.chmod(0o755)
        assert p.resolve_sidecar("dispatch", str(fake_binary)) == str(fake_binary)

    def test_config_override_ignored_if_missing(self, tmp_path):
        p = LinuxPlatform()
        result = p.resolve_sidecar("ls", str(tmp_path / "nonexistent"))
        assert result is not None  # falls through to PATH and finds real `ls`

    def test_falls_back_to_search_dirs(self, tmp_path, monkeypatch):
        p = LinuxPlatform()
        monkeypatch.setattr(p, "sidecar_search_dirs", lambda: [tmp_path])
        monkeypatch.setattr("shutil.which", lambda name: None)
        target = tmp_path / "dispatch"
        target.write_text("#!/bin/sh\n")
        assert p.resolve_sidecar("dispatch") == str(target)

    def test_not_found_returns_none(self, tmp_path, monkeypatch):
        p = LinuxPlatform()
        monkeypatch.setattr(p, "sidecar_search_dirs", lambda: [tmp_path])
        monkeypatch.setattr("shutil.which", lambda name: None)
        assert p.resolve_sidecar("definitely-not-a-real-binary") is None


class TestSystemIpcCandidates:
    def test_linux_has_run_jarvis(self):
        assert LinuxPlatform().system_ipc_candidates() == ["/run/jarvis/input.sock"]

    def test_macos_and_windows_empty(self):
        assert MacOSPlatform().system_ipc_candidates() == []
        assert WindowsPlatform().system_ipc_candidates() == []


class TestLinuxIpcVerifyPeer:
    @pytest.mark.asyncio
    async def test_same_user_connection_accepted(self, tmp_path):
        p = LinuxPlatform()
        sock_path = str(tmp_path / "test.sock")
        results = []

        async def handler(reader, writer):
            results.append(await p.ipc_verify_peer(reader, writer))
            writer.close()

        server = await p.create_ipc_server(sock_path, handler)
        async with server:
            _, writer = await asyncio.open_unix_connection(sock_path)
            writer.close()
            await asyncio.sleep(0.1)
        p.ipc_cleanup(sock_path)

        assert results == [True]


class TestMacosXucredLayout:
    """Pin the xucred byte layout MacOSPlatform.ipc_verify_peer unpacks.

    LOCAL_PEERCRED hands back Darwin's `struct xucred`
    (`xnu bsd/sys/ucred.h`): u_int cr_version, uid_t cr_uid, short
    cr_ngroups, gid_t cr_groups[16] — 4 + 4 + 2 + (2 padding to align
    cr_groups) + 64 = 76 bytes. struct.calcsize("IIh16i") reproduces that
    under native alignment on every platform Python ships for Darwin
    (LP64: int/uid_t/gid_t 4 bytes, short 2), which is why this passes on
    Linux CI too. Real-Darwin acceptance is issue #226; this pins the
    layout so edits to _XUCRED_FMT can't silently break it.
    """

    def test_format_string_size_is_76(self):
        # Native alignment, exactly as struct.unpack(_XUCRED_FMT, ...) reads
        # it in ipc_verify_peer: the leading "@" is implicit.
        assert struct.calcsize(_XUCRED_FMT) == 76
        assert _XUCRED_SIZE == 76

    def test_hand_built_blob_parses_uid(self, monkeypatch):
        p = MacOSPlatform()
        blob = struct.pack(_XUCRED_FMT, 0, 1000, 1, *[42] * 16)
        assert (
            len(blob) == _XUCRED_SIZE
        ), "hand-built blob must match the size requested from getsockopt"

        class FakeSock:
            def getsockopt(self, level, optname, buflen):
                assert (level, optname) == (0, 0x001)  # SOL_LOCAL, LOCAL_PEERCRED
                return blob

        class FakeWriter:
            def get_extra_info(self, name):
                assert name == "socket"
                return FakeSock()

        monkeypatch.setattr("jarvis.platform.macos.os.getuid", lambda: 1000)
        assert asyncio.run(p.ipc_verify_peer(None, FakeWriter())) is True

        # A different uid in the same layout must be rejected...
        blob = struct.pack(_XUCRED_FMT, 0, 1001, 1, *[42] * 16)
        assert asyncio.run(p.ipc_verify_peer(None, FakeWriter())) is False

        # ...and a socket error falls back to True (file-mode boundary).
        class BrokenSock:
            def getsockopt(self, level, optname, buflen):
                raise OSError

        class BrokenWriter:
            def get_extra_info(self, name):
                return BrokenSock()

        assert asyncio.run(p.ipc_verify_peer(None, BrokenWriter())) is True

    def test_native_layout_matches_member_offsets(self):
        # Byte-by-byte pin of the documented member layout: version at 0,
        # uid at 4, ngroups at 8, 2 bytes of padding, groups at 12.
        fmt = "=IIh2x16i"
        assert struct.calcsize(fmt) == 76  # same 76 with explicit padding
        packed = struct.pack(fmt, 0, 1000, 1, *range(12, 28))
        fields = struct.unpack(_XUCRED_FMT, packed)
        assert fields[0] == 0  # cr_version (XUCRED_VERSION)
        assert fields[1] == 1000  # cr_uid
        assert fields[2] == 1  # cr_ngroups
        assert list(fields[3:]) == list(range(12, 28))  # cr_groups


class TestIpcServerTakeover:
    """A second engine replaced the running one's sockets (#348)."""

    @staticmethod
    async def _handler(reader, writer):
        writer.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform_cls", [LinuxPlatform, MacOSPlatform])
    async def test_dead_socket_replaced_live_one_kept(self, platform_cls, tmp_path):
        p = platform_cls()
        path = str(tmp_path / "s.sock")
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(path)
        dead.close()  # the file stays, nothing listens on it

        server = await p.create_ipc_server(path, self._handler)
        async with server:
            with pytest.raises(OSError) as refused:
                await p.create_ipc_server(path, self._handler)
            assert refused.value.errno == errno.EADDRINUSE
            reader, writer = await asyncio.open_unix_connection(path)
            assert await reader.read() == b"", "the first server still answers"
            writer.close()
            await writer.wait_closed()
        p.ipc_cleanup(path)

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform != "linux", reason="EAGAIN is Linux's answer")
    @pytest.mark.parametrize("platform_cls", [LinuxPlatform, MacOSPlatform])
    async def test_busy_socket_kept(self, platform_cls, tmp_path):
        """A full backlog refuses with EAGAIN, but a listener is still there."""
        p = platform_cls()
        path = str(tmp_path / "s.sock")
        busy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        busy.bind(path)
        busy.listen(0)
        queued = p.ipc_connect(path)  # fills the backlog
        inode = os.stat(path).st_ino
        try:
            with pytest.raises(OSError) as refused:
                await p.create_ipc_server(path, self._handler)
            assert refused.value.errno == errno.EADDRINUSE
            assert os.stat(path).st_ino == inode
        finally:
            queued.close()
            busy.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("platform_cls", [LinuxPlatform, MacOSPlatform])
    async def test_another_user_s_live_socket_replaced(
        self, platform_cls, tmp_path, monkeypatch
    ):
        """A squatter in a group-writable run dir must not keep JARVIS off it."""
        p = platform_cls()
        path = str(tmp_path / "s.sock")
        squatter = await asyncio.start_unix_server(self._handler, path=path)
        monkeypatch.setattr(p, "ipc_verify_owner", lambda path: False)
        inode = os.stat(path).st_ino
        async with squatter:
            server = await p.create_ipc_server(path, self._handler)
            async with server:
                assert os.stat(path).st_ino != inode
        p.ipc_cleanup(path)

    @pytest.mark.asyncio
    async def test_windows_dead_port_replaced_live_one_kept(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "jarvis.platform.windows._lock_down_to_current_user", lambda path: None
        )
        p = WindowsPlatform()
        path = str(tmp_path / "s.sock")
        server = await p.create_ipc_server(path, self._handler)
        server.close()  # its .port file stays, nothing listens on the port
        await server.wait_closed()

        server = await p.create_ipc_server(path, self._handler)
        async with server:
            with pytest.raises(OSError) as refused:
                await p.create_ipc_server(path, self._handler)
            assert refused.value.errno == errno.EADDRINUSE
            p.ipc_connect(path).close()
        p.ipc_cleanup(path)


class TestWindowsTokenAuth:
    @pytest.mark.asyncio
    async def test_client_via_ipc_connect_is_authenticated(self, tmp_path, monkeypatch):
        p = WindowsPlatform()
        monkeypatch.setattr(
            "jarvis.platform.windows._lock_down_to_current_user", lambda path: None
        )
        base_path = str(tmp_path / "input")
        seen = []

        async def handler(reader, writer):
            seen.append(await p.ipc_verify_peer(reader, writer))
            writer.close()

        server = await p.create_ipc_server(base_path, handler)
        async with server:
            sock = p.ipc_connect(base_path)
            await asyncio.sleep(0.1)
            sock.close()
        p.ipc_cleanup(base_path)

        assert seen == [True]

    @pytest.mark.asyncio
    async def test_connection_without_token_is_rejected(self, tmp_path, monkeypatch):
        p = WindowsPlatform()
        monkeypatch.setattr(
            "jarvis.platform.windows._lock_down_to_current_user", lambda path: None
        )
        base_path = str(tmp_path / "input")
        seen = []

        async def handler(reader, writer):
            seen.append(await p.ipc_verify_peer(reader, writer))
            writer.close()

        server = await p.create_ipc_server(base_path, handler)
        async with server:
            import socket

            port = server.sockets[0].getsockname()[1]
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.connect(("127.0.0.1", port))
            raw.sendall(b"not-the-real-token\n")
            await asyncio.sleep(0.1)
            raw.close()
        p.ipc_cleanup(base_path)

        assert seen == [False]


class TestApplescriptQuote:
    def test_escapes_quotes_and_backslashes(self):
        assert _applescript_quote('he said "hi"') == 'he said \\"hi\\"'
        assert _applescript_quote("back\\slash") == "back\\\\slash"


class TestModelsDirNotCwdRelative:
    def test_models_dir_is_absolute(self, monkeypatch):
        monkeypatch.delenv("MODELS_DIR", raising=False)
        monkeypatch.delenv("JARVIS_MODELS_DIR", raising=False)
        import importlib

        import jarvis.config as config_module

        importlib.reload(config_module)
        assert os.path.isabs(config_module.Config.MODELS_DIR)


class TestNotificationKillSwitch:
    """JARVIS_DISABLE_NOTIFICATIONS beats backend detection on every platform (#174)."""

    PLATFORMS = [LinuxPlatform, MacOSPlatform, WindowsPlatform]

    @pytest.mark.parametrize("platform_cls", PLATFORMS)
    def test_env_set_disables_even_with_backend_present(
        self, platform_cls, monkeypatch
    ):
        p = platform_cls()
        monkeypatch.setattr(p, "_detect_desktop_notifications", lambda: True)
        monkeypatch.setenv("JARVIS_DISABLE_NOTIFICATIONS", "1")
        assert p.has_desktop_notifications() is False

    @pytest.mark.parametrize("platform_cls", PLATFORMS)
    def test_env_absent_falls_through_to_detection(self, platform_cls, monkeypatch):
        p = platform_cls()
        monkeypatch.setattr(p, "_detect_desktop_notifications", lambda: True)
        monkeypatch.delenv("JARVIS_DISABLE_NOTIFICATIONS", raising=False)
        assert p.has_desktop_notifications() is True


class TestWindowsMultiSocketToken:
    """`platform.current` is a singleton and the daemon opens three endpoints
    (input, output, GUI). A per-call token overwrote its predecessor, so only
    the last-created socket authenticated and `jarvis send`/`jarvis confirm`
    were rejected on Windows (#174 Phase 3).

    Runs on any OS: the Windows backend is pure Python TCP plus files.
    """

    @staticmethod
    def _endpoints(tmp_path):
        return [
            str(tmp_path / name)
            for name in ("input.sock", "output.sock", "jarvis.sock")
        ]

    def _serve_all(self, tmp_path):
        p = WindowsPlatform()

        async def handler(reader, writer):
            pass

        async def build():
            servers = []
            for path in self._endpoints(tmp_path):
                servers.append(await p.create_ipc_server(path, handler))
            return servers

        servers = asyncio.run(build())
        for s in servers:
            s.close()
        return p

    def test_every_endpoint_publishes_the_verifiable_token(self, tmp_path):
        p = self._serve_all(tmp_path)
        for path in self._endpoints(tmp_path):
            published = (
                (tmp_path / (os.path.basename(path) + ".token")).read_text().strip()
            )
            assert (
                published == p._startup_token
            ), f"{os.path.basename(path)} published a token the daemon will reject"

    def test_closing_one_endpoint_does_not_lock_out_the_others(self, tmp_path):
        p = self._serve_all(tmp_path)
        paths = self._endpoints(tmp_path)
        p.ipc_cleanup(paths[0])
        assert (
            p._startup_token is not None
        ), "the surviving sockets can still be reached"
        p.ipc_cleanup(paths[1])
        assert p._startup_token is not None
        p.ipc_cleanup(paths[2])
        assert p._startup_token is None, "the last endpoint gone: forget the secret"
