"""dmcp-backed registry operations (browse/install/tools and command runner)."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from logging import Logger
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config


def _dmcp_timeout(base: int) -> int:
    """How long a dmcp command may take; with the sudo popup on, a phone gets
    as long to answer as dmcp gives polkit."""
    if Config.SUDO_PASSWORD_POPUP:
        return max(base, Config.DMCP_ELEVATION_TIMEOUT_SECS)
    return base


async def _dmcp(
    *args: str, stdin: Optional[bytes] = None, timeout: int = 30
) -> tuple[Any, bytes, bytes]:
    """Run dmcp; (process, stdout, stderr). A system-scope command may
    elevate, and with the sudo popup on JARVIS shows it only for a dmcp
    command it ran itself (`askpass.expect_command`). On a timeout dmcp is
    killed, so a password typed later cannot run what JARVIS already reported
    as failed (the relay then ends that sudo too). Raises FileNotFoundError
    and asyncio.TimeoutError."""
    from ..runtime import askpass

    expected = askpass.expect_command(args)
    try:
        proc = await asyncio.create_subprocess_exec(
            Config.DMCP_BINARY,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin), timeout=_dmcp_timeout(timeout)
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return proc, stdout, stderr
    finally:
        askpass.forget(expected)


# A setup runs again inside an update, after a fresh clone.
SETUP_SECONDS = 120
UPDATE_SECONDS = SETUP_SECONDS + 60

# How much of a dmcp command's output is kept: its end, where an error is. A
# native build's warnings filled 3,900 lines of the log, and the model and the
# user were told only "Failed to update server" (Test B, 2026-12-12).
OUTPUT_TAIL_CHARS = 2000


def output_tail(text: str) -> str:
    """The end of a dmcp command's output, from a line's start, at most
    OUTPUT_TAIL_CHARS."""
    text = text.strip()
    if len(text) <= OUTPUT_TAIL_CHARS:
        return text
    tail = text[-OUTPUT_TAIL_CHARS:]
    newline = tail.find("\n")
    if 0 <= newline < len(tail) - 1:
        tail = tail[newline + 1 :]
    return "…\n" + tail


async def _dmcp_result(
    logger: Logger,
    *args: str,
    stdin: Optional[str] = None,
    timeout: int = 30,
) -> tuple[Optional[str], str]:
    """(stdout, "") when the dmcp command succeeded, else (None, why)."""
    try:
        proc, stdout, stderr = await _dmcp(
            *args,
            stdin=stdin.encode() if stdin is not None else None,
            timeout=timeout,
        )
    except FileNotFoundError:
        logger.warning("Dispatch: dmcp binary not found")
        return None, "dmcp binary not found"
    except asyncio.TimeoutError:
        logger.warning(f"Dispatch: dmcp {args[0]} timed out")
        return None, f"dmcp {args[0]} did not finish within {_dmcp_timeout(timeout)} s"

    if proc.returncode != 0:
        why = output_tail(stderr.decode().strip() or stdout.decode())
        logger.warning(f"Dispatch: dmcp {' '.join(args)} failed: {why}")
        return None, why

    return stdout.decode(), ""


async def run_dmcp(
    logger: Logger, *args: str, stdin: Optional[str] = None
) -> Optional[str]:
    """Run a dmcp command and return stdout, or None on failure.

    `stdin` is written to the command's standard input. Use it for anything
    secret (`config set KEY --stdin`): an argument is readable by any local
    user from the process list, and a failure below logs the arguments.
    """
    out, _ = await _dmcp_result(logger, *args, stdin=stdin)
    return out


async def _local_installed_servers(logger: Logger) -> List[Dict[str, Any]]:
    """Return installed servers (with manifest keywords) via `dmcp list --json`."""
    raw = await run_dmcp(logger, "list", "--json")
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(entries, list):
        return []

    result = []
    for entry in entries:
        manifest_path = entry.get("manifest_path", "")
        keywords: List[str] = []
        description = ""
        if manifest_path and os.path.isfile(manifest_path):
            try:
                with open(manifest_path) as f:
                    mf = json.load(f)
            except (OSError, ValueError) as e:
                logger.warning(f"Dispatch: cannot read manifest {manifest_path}: {e}")
                mf = None
            if isinstance(mf, dict):
                keywords = mf.get("keywords", [])
                description = mf.get("description", "")
        result.append(
            {
                "id": entry.get("id", ""),
                "name": entry.get("name", entry.get("id", "")),
                "description": description,
                "keywords": keywords,
                "installed": True,
            }
        )
    return result


def _annotate_registry_state(
    servers: List[Dict[str, Any]], update_cache: Dict[str, Any]
) -> None:
    """Mark drifted and revoked servers in-place from a sweep cache (#39).

    A revoked server stays in the results, marked: hiding it leaves the LLM
    unable to explain why the server it used yesterday is gone, and it would
    just install it again.
    """
    for server in servers:
        sid = server.get("id") or server.get("server_id")
        row = update_cache.get(sid) if sid else None
        if not isinstance(row, dict):
            continue
        key = "description" if "description" in server else "summary"
        text = str(server.get(key) or "").strip()
        if row.get("trust_status") == "removed":
            server[key] = f"[REVOKED — do not use] {text}".strip()
        elif row.get("update_available"):
            server[key] = f"{text} [update available]".strip()


async def search_servers(
    logger: Logger,
    keywords: List[str],
    update_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Search for MCP servers by keywords via `dmcp browse` + locally installed manifests."""
    logger.info(f"Dispatch: Searching MCP servers with keywords: {keywords}")

    # dmcp browse treats multiple -k values as a strict filter (often effectively AND).
    # For natural language intents that's too restrictive and frequently yields only a
    # single match. Prefer an OR-style union: browse once per keyword, then merge.
    merged_by_id: Dict[str, Dict[str, Any]] = {}

    cleaned: List[str] = []
    for kw in keywords:
        kw = str(kw).strip()
        if not kw:
            continue
        # Shell-ish intents often include flags like "--version"; those don't help
        # find a server and can confuse both parsing and relevance.
        if kw.startswith("-"):
            continue
        cleaned.append(kw)

    # If everything was filtered out, fall back to the original list so the caller
    # can still see an explicit error rather than silently returning nothing.
    query_terms = cleaned or [str(k).strip() for k in keywords if str(k).strip()]

    for kw in query_terms:
        cmd_args = ["browse", "--json"]
        if kw.startswith("-"):
            cmd_args.append(f"--keyword={kw}")
        else:
            cmd_args.extend(["-k", kw])

        raw = await run_dmcp(logger, *cmd_args)
        if raw is None:
            continue

        try:
            servers = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if not isinstance(servers, list):
            servers = servers.get("servers", []) if isinstance(servers, dict) else []

        for s in servers:
            if not isinstance(s, dict):
                continue
            sid = s.get("id") or s.get("server_id")
            if not sid:
                continue
            existing = merged_by_id.get(sid)
            if not existing:
                merged_by_id[sid] = s
                continue
            # Prefer installed=True if any query reports it installed.
            if s.get("installed") and not existing.get("installed"):
                merged_by_id[sid] = {**existing, **s, "installed": True}

    servers = list(merged_by_id.values())

    # Also search locally installed servers not covered by remote registries.
    local_servers = await _local_installed_servers(logger)
    registry_ids = {s.get("id") for s in servers}
    kw_lower = [k.lower() for k in keywords]

    for ls in local_servers:
        if ls["id"] in registry_ids:
            continue
        # Match against description and keywords only — not the server ID.
        # Server IDs encode implementation details (e.g. "-py" suffix) that
        # would cause false positives when users search by language intent.
        searchable = " ".join([ls["name"], ls["description"]] + ls["keywords"]).lower()
        if any(kw in searchable for kw in kw_lower):
            servers.append(ls)

    installed = [s for s in servers if s.get("installed")]
    available = [s for s in servers if not s.get("installed")]
    sorted_servers = installed + available

    if update_cache:
        _annotate_registry_state(sorted_servers, update_cache)

    logger.info(
        f"Dispatch: Found {len(installed)} installed, "
        f"{len(available)} available server(s) for keywords {keywords}"
    )

    return {"servers": sorted_servers}


async def install_server(logger: Logger, server_id: str) -> Dict[str, Any]:
    """Install an MCP server without running its setup script (`dmcp install --no-setup`)."""
    logger.info(f"Dispatch: Installing MCP server '{server_id}' (no setup)")
    raw, why = await _dmcp_result(logger, "install", "--no-setup", server_id)
    if raw is None:
        return {"error": why or f"Failed to install server '{server_id}'"}
    return {"installed": server_id, "output": raw.strip()}


async def update_server(logger: Logger, server_id: str) -> Dict[str, Any]:
    """Re-install a server whose registry manifest drifted (`dmcp update <id>`).

    It clones the server again and runs its setup, so it gets the setup's
    time and more: with the 30 s every other dmcp command gets, an update
    with a build in its setup was killed halfway through.
    """
    logger.info(f"Dispatch: Updating MCP server '{server_id}'")
    raw, why = await _dmcp_result(logger, "update", server_id, timeout=UPDATE_SECONDS)
    if raw is None:
        return {"error": why or f"Failed to update server '{server_id}'"}
    return {"updated": server_id, "output": output_tail(raw)}


async def check_updates(
    logger: Logger, server_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Return dmcp's drift report (`dmcp update --check --json`).

    Rows are {id, installed_hash, registry_hash, trust_status, update_available}.
    Every failure — no binary, timeout, non-JSON — answers with an empty list:
    this is advisory information, and no caller may be broken by its absence.
    """
    args = (
        ("update", "--check", "--json", server_id)
        if server_id
        else ("update", "--check", "--all", "--json")
    )
    raw = await run_dmcp(logger, *args)
    if raw is None:
        return []
    try:
        rows = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        logger.debug("Dispatch: dmcp update --check returned invalid JSON")
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


async def uninstall_server(logger: Logger, server_id: str) -> Dict[str, Any]:
    """Uninstall an MCP server via `dmcp uninstall`."""
    logger.info(f"Dispatch: Uninstalling MCP server '{server_id}'")
    raw = await run_dmcp(logger, "uninstall", server_id)
    if raw is None:
        return {"error": f"Failed to uninstall server '{server_id}'"}
    return {"uninstalled": server_id, "output": raw.strip()}


def _extract_mcp_docstrings(source_file: Path) -> Dict[str, str]:
    """Return {tool_name: first_docstring_line} for @mcp.tool-decorated fns."""
    try:
        tree = ast.parse(source_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}

    result: Dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        is_tool = False
        explicit_name: Optional[str] = None
        for dec in node.decorator_list:
            # @tool, @mcp.tool, @server.tool, @app.tool
            if isinstance(dec, ast.Attribute) and dec.attr == "tool":
                is_tool = True
            elif isinstance(dec, ast.Name) and dec.id == "tool":
                is_tool = True
            elif isinstance(dec, ast.Call):
                f = dec.func
                if (isinstance(f, ast.Attribute) and f.attr == "tool") or (
                    isinstance(f, ast.Name) and f.id == "tool"
                ):
                    is_tool = True
                    # Look for name= kwarg
                    for kw in dec.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            explicit_name = str(kw.value.value)

        if not is_tool:
            continue

        docstring = ast.get_docstring(node)
        if not docstring:
            continue

        first_line = docstring.split("\n")[0].strip()
        name = explicit_name or node.name
        result[name] = first_line

    return result


def _find_python_source(manifest: Dict[str, Any]) -> Optional[Path]:
    """Locate the main Python source file referenced by a server manifest."""
    transports = manifest.get("transports") or []
    if not transports:
        return None

    primary = transports[0]
    if primary.get("type") != "stdio":
        return None

    install_dir = manifest.get("installDir") or manifest.get("install_dir")
    if not install_dir:
        return None
    base = Path(install_dir)
    if not base.is_dir():
        return None

    # Try each arg for a .py file
    for arg in primary.get("args") or []:
        p = Path(arg)
        if p.suffix != ".py":
            continue
        candidate = base / p if not p.is_absolute() else p
        if candidate.exists():
            return candidate

    # Fallback: well-known entry-point names
    for name in ("server.py", "main.py", "app.py", "__main__.py"):
        f = base / name
        if f.exists():
            return f

    # Last resort: single .py file in install dir
    py_files = list(base.glob("*.py"))
    if len(py_files) == 1:
        return py_files[0]

    return None


async def list_server_tools(logger: Logger, server_id: str) -> Dict[str, Any]:
    """List tools available on an installed MCP server."""
    logger.info(f"Dispatch: Listing tools for server '{server_id}'")
    try:
        proc, stdout, stderr = await _dmcp("tools", server_id, "--json")
    except FileNotFoundError:
        return {"error": "dmcp binary not found", "tools": []}
    except asyncio.TimeoutError:
        return {"error": "dmcp tools timed out", "tools": []}

    stderr_text = stderr.decode().strip()

    if proc.returncode != 0:
        logger.warning(f"Dispatch: dmcp tools {server_id} failed: {stderr_text}")
        return {
            "error": stderr_text or f"Failed to list tools for '{server_id}'",
            "tools": [],
        }

    raw = stdout.decode()
    try:
        tools = json.loads(raw)
    except json.JSONDecodeError:
        return {"error": "dmcp returned invalid JSON", "tools": []}

    if isinstance(tools, dict) and "tools" in tools:
        tools = tools["tools"]
    if not isinstance(tools, list):
        tools = []

    logger.info(f"Dispatch: Server '{server_id}' has {len(tools)} tool(s)")

    # Docstring fallback: if any tools lack descriptions, parse Python source.
    if any(not t.get("description") for t in tools if isinstance(t, dict)):
        manifest_path = next(
            (
                d / server_id / "manifest.json"
                for d in _install_dirs()
                if (d / server_id / "manifest.json").exists()
            ),
            None,
        )
        if manifest_path is not None:
            try:
                manifest = json.loads(manifest_path.read_text())
                src = _find_python_source(manifest)
                if src:
                    docstrings = _extract_mcp_docstrings(src)
                    if docstrings:
                        for tool in tools:
                            if not isinstance(tool, dict):
                                continue
                            if not tool.get("description"):
                                name = tool.get("name", "")
                                if name in docstrings:
                                    tool["description"] = docstrings[name]
                        logger.debug(
                            f"Dispatch: applied docstring fallback for {server_id}"
                            f" ({len(docstrings)} found)"
                        )
            except Exception as e:
                logger.debug(f"Dispatch: docstring fallback error for {server_id}: {e}")

    return {"server": server_id, "tools": tools}


def _dmcp_paths() -> Dict[str, Any]:
    """`dmcp paths --json`, or {} when dmcp is missing or too old to say."""
    try:
        result = subprocess.run(
            ["dmcp", "paths", "--json"],
            capture_output=True,
            timeout=3,
            text=True,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                return data
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    return {}


def _install_dirs() -> List[Path]:
    """Where dmcp installs servers: the user's scope, then the system's.

    A system-scope server (the root shell server) lives under
    /usr/share/mcp/installed, and JARVIS read only the user's directory, so
    every system server had no manifest here: no threat levels, no sign-in or
    settings, and "no readable manifest" on each dispatch.
    """
    paths = _dmcp_paths()
    # dmcp reports its install directory, which MCP_USER_INSTALL_DIR moves
    # away from data_dir/installed; the guess is for a dmcp too old to say.
    user = paths.get("install_dir")
    dirs = [Path(user) if user else _dmcp_base_dir(paths) / "installed"]
    system = paths.get("system_install_dir") or (
        "/usr/share/mcp/installed" if sys.platform.startswith("linux") else ""
    )
    if system:
        dirs.append(Path(system))
    return dirs


def _dmcp_base_dir(paths: Optional[Dict[str, Any]] = None) -> Path:
    """dmcp's own per-OS data directory (the parent of ``installed/``).

    Ask dmcp directly first (``dmcp paths --json`` exposes ``data_dir``,
    the directory containing ``installed/``) so this stays correct if its
    layout ever changes; fall back to dmcp's own convention only when the
    binary isn't on PATH yet or is too old to support ``paths --json``.

    dmcp uses the ``dirs`` crate and joins the literal ``"mcp"`` onto the
    platform's data-local dir — NOT ``directories``'s
    ``ProjectDirs::from("", "", "dmcp")`` (an earlier version of this note
    claimed that and pointed the macOS/Windows fallbacks at the wrong
    directory, #171). Every fallback therefore ends in ``mcp``:
    ``LOCALAPPDATA/mcp`` on Windows, ``~/Library/Application Support/mcp``
    on macOS, and ``$XDG_DATA_HOME`` (or ``~/.local/share``) ``/mcp`` on Linux.
    """
    data = _dmcp_paths() if paths is None else paths
    if data.get("data_dir"):
        return Path(data["data_dir"])

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "mcp"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / "mcp"
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return data_home / "mcp"


async def get_server_manifest(logger: Logger, server_id: str) -> Dict[str, Any]:
    """Return the manifest dict for a server, reading locally with no network call.

    Checks the installed manifest first, in the user's scope and then the
    system's; falls back to the registry clone.
    Returns an empty dict if neither exists.
    """
    installed = _install_dirs()
    candidates = [d / server_id / "manifest.json" for d in installed] + [
        installed[0].parent / "registry" / server_id / "manifest.json"
    ]
    for path in candidates:
        if path.exists():
            try:
                with open(path) as f:
                    return json.load(f)
            except Exception as e:
                logger.warning(f"Dispatch: failed to read manifest at {path}: {e}")
    logger.debug(f"Dispatch: no local manifest found for '{server_id}'")
    return {}


async def run_server_setup(logger: Logger, server_id: str) -> Dict[str, Any]:
    """Run the setup script for an installed server via `dmcp setup <id>`."""
    logger.info(f"Dispatch: Running setup for '{server_id}'")
    try:
        proc, stdout, stderr = await _dmcp("setup", server_id, timeout=SETUP_SECONDS)
    except FileNotFoundError:
        return {"error": "dmcp binary not found"}
    except asyncio.TimeoutError:
        return {"error": f"dmcp setup '{server_id}' timed out"}

    stderr_text = output_tail(stderr.decode())
    stdout_text = stdout.decode().strip()

    if proc.returncode != 0:
        logger.warning(f"Dispatch: dmcp setup '{server_id}' failed: {stderr_text}")
        return {"error": stderr_text or f"Setup failed for '{server_id}'"}

    logger.info(f"Dispatch: Setup succeeded for '{server_id}'")
    return {"ok": True, "output": stdout_text}
