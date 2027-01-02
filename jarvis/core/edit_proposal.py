"""Diff-preview file edits: a change is shown before it is written.

Claude Code's Edit with a preview. The model proposes `path`, `old` and `new`:
`old` is text that occurs exactly once in the file and is replaced by `new`, or
empty for a new file (`propose`). The daemon renders the whole file's diff, the
user approves it in the same card every other gated call uses
(`confirmation_manager`), and only then is the file written. `old` was the
whole file, byte for byte, at first (2026-12-30), so an edit whose copy of
the file differed by a trailing newline was refused as "changed since it was
read".

What keeps it safe:

- The path must be absolute and realpath'd; a symlink cannot be used to write
  somewhere the path did not name, because the final write goes through the
  resolved path and into the same directory as a temp file (`os.replace`).
- Standing constraints (`constraint_store`) are checked before the card, so a
  path prefix the user denied cannot be edited even with `allow_all`.
- Between the card and the approval the file may change. The write re-reads it
  and refuses when it is no longer the file the card showed (or a new file has
  appeared at the path), telling the model to look again.
- The diff rides the card's own `preview` field and is capped well under the
  GUI socket frame (64 KiB), so a large file does not break a phone.
"""

from __future__ import annotations

import difflib
import os
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from ..platform.ownership import keep_owner

MAX_PREVIEW_CHARS = 4000  # a card, not a file: well under the 64 KiB frame
MAX_FILE_BYTES = 2 * 1024 * 1024


class EditError(Exception):
    """An edit that must be refused, with the sentence the model is told."""


def unified_diff(path: str, before: str, after: str) -> str:
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{os.path.basename(path)}",
        tofile=f"b/{os.path.basename(path)}",
    )
    return "".join(diff)


def preview(path: str, before: str, after: str) -> str:
    """The whole file's diff as the card shows it: capped, with a note when cut."""
    text = unified_diff(path, before, after)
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
    # The user's "~/notes.txt", as the ROOT prompt writes it. JARVIS runs as
    # the user, so ~ is their home; "~alice/x" and a relative path stay refused.
    if path == "~" or path.startswith("~/"):
        path = os.path.expanduser(path)
    if not os.path.isabs(path):
        raise EditError(f"the path must be absolute or start with ~/, got {path!r}")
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
    if not old and os.path.exists(target):
        raise EditError(
            f"{target} already exists; to change it, give `old`, the text to "
            "replace, as it is in the file"
        )
    return target


def _read(target: str) -> str:
    try:
        return Path(target).read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as e:
        raise EditError(f"could not read {target}: {e}")


def propose(target: str, old: str, new: str) -> Tuple[Optional[str], str]:
    """The whole file before and after the edit; before is None for a new file.

    `old` must occur exactly once, so the edit names one place.
    """
    if not old:
        return None, new
    current = _read(target)
    found = current.count(old)
    if found == 0:
        raise EditError(
            f"`old` is not in {target}; read the file again and copy the text "
            "to replace exactly as it is there"
        )
    if found > 1:
        raise EditError(
            f"`old` occurs {found} times in {target}; give more of the text around "
            "the place to change, so it occurs once"
        )
    after = current.replace(old, new, 1)
    if after == current:
        raise EditError("the edit changes nothing: `old` and `new` are the same")
    return current, after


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


def apply(target: str, before: Optional[str], after: str) -> None:
    """Write `after` to `target` if it is still the file the card showed.

    `before` is the whole file as previewed, or None for a new file, which
    must still not exist. Atomic: a temp file in the same directory, owner
    kept, then os.replace, so a crash mid-write cannot leave a half-written
    file.
    """
    if before is None:
        if os.path.exists(target):
            raise EditError(
                f"{target} was created since the edit was previewed; read it and "
                "propose the edit from what is there now"
            )
    elif not os.path.isfile(target):
        raise EditError(f"{target} is gone since the edit was previewed")
    elif _read(target) != before:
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
                f.write(after)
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
