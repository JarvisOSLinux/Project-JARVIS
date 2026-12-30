"""Diff-preview file edits: a change is shown before it is written.

Claude Code's Edit with a preview. The model proposes `path`, `old` and `new`;
the daemon renders a unified diff, the user approves it in the same card every
other gated call uses (`confirmation_manager`), and only then is the file
written.

What keeps it safe:

- The path must be absolute and realpath'd; a symlink cannot be used to write
  somewhere the path did not name, because the final write goes through the
  resolved path and into the same directory as a temp file (`os.replace`).
- Standing constraints (`constraint_store`) are checked before the card, so a
  path prefix the user denied cannot be edited even with `allow_all`.
- Between the card and the approval the file may change. The write re-reads it
  and refuses when it no longer matches `old`, telling the model to look again.
- The diff rides the card's own `preview` field and is capped well under the
  GUI socket frame (64 KiB), so a large file does not break a phone.
"""

from __future__ import annotations

import difflib
import os
import tempfile
from pathlib import Path
from typing import Optional

from ..platform.ownership import keep_owner

MAX_PREVIEW_CHARS = 4000  # a card, not a file: well under the 64 KiB frame
MAX_FILE_BYTES = 2 * 1024 * 1024


class EditError(Exception):
    """An edit that must be refused, with the sentence the model is told."""


def unified_diff(path: str, old: str, new: str) -> str:
    diff = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{os.path.basename(path)}",
        tofile=f"b/{os.path.basename(path)}",
    )
    return "".join(diff)


def preview(path: str, old: str, new: str) -> str:
    """The diff as the card shows it: capped, with a note when it was cut."""
    text = unified_diff(path, old, new)
    if not text:
        return "(no textual change)"
    if len(text) > MAX_PREVIEW_CHARS:
        cut = len(text) - MAX_PREVIEW_CHARS
        return text[:MAX_PREVIEW_CHARS] + f"\n… [{cut} more characters not shown]"
    return text


def check(path: str, old: str, new: str, allowed_roots: Optional[list[str]] = None):
    """Refuse a proposal that cannot be carried out, before it is offered.

    `allowed_roots` defaults to nothing (any path the user may write); a
    caller that wants a boundary passes one.
    """
    if not path:
        raise EditError("the edit names no path")
    if not os.path.isabs(path):
        raise EditError(f"the path must be absolute, got {path!r}")
    target = os.path.realpath(path)
    if allowed_roots and not any(
        target == root or target.startswith(root.rstrip(os.sep) + os.sep)
        for root in allowed_roots
    ):
        raise EditError(f"{target} is outside the folders this edit may touch")
    if old and not os.path.isfile(target):
        raise EditError(f"{target} does not exist, so `old` cannot match it")
    if os.path.isfile(target):
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            raise EditError(
                f"{target} is {size} bytes; edits here are capped at {MAX_FILE_BYTES}"
            )
    if os.path.isdir(target):
        raise EditError(f"{target} is a folder, not a file")
    return target


def constraint_refusal(target: str) -> str:
    """The standing constraint that forbids `target`, or ""."""
    from .constraint_store import active_constraints

    for c in active_constraints():
        pattern = str(c.get("pattern") or "")
        if not pattern:
            continue
        if target == pattern or target.startswith(pattern.rstrip(os.sep) + os.sep):
            return f'path "{target}" matches constraint #{c["id"]}: {c["text"]!r}'
    return ""


def apply(target: str, old: str, new: str) -> None:
    """Write `new` to `target`, refusing when it changed since the preview.

    Atomic: a temp file in the same directory, owner kept, then os.replace, so
    a crash mid-write cannot leave a half-written file.
    """
    if os.path.isfile(target):
        try:
            current = Path(target).read_text(encoding="utf-8", errors="surrogateescape")
        except OSError as e:
            raise EditError(f"could not read {target} before writing it: {e}")
        if current != old:
            raise EditError(
                f"{target} changed since it was previewed; read it again and "
                "propose the edit from what is there now"
            )
    directory = os.path.dirname(target) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".edit_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write(new)
            if os.path.isfile(target):
                mode = os.stat(target).st_mode & 0o777
                os.chmod(tmp, mode)
            keep_owner(tmp)
            os.replace(tmp, target)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as e:
        raise EditError(f"could not write {target}: {e}")
