"""Best-effort reads of repository source files.

Shared by the read commands that need raw file text (context-pack
source inlining, outline size estimates). Reads never raise: an
unreadable file yields empty content so callers degrade gracefully.
"""

import os
import posixpath
from pathlib import Path

from dekko.core import languages
from dekko.core.walker import DOC_EXTENSIONS


def read_lines(root: Path, rel: str) -> list[str]:
    """Read a repo file's lines, or an empty list on failure.

    Args:
        root: Repository root the path is relative to.
        rel: Repo-relative POSIX path of the file.

    Returns:
        The file's lines (newlines stripped), or ``[]`` if the file
        cannot be read.
    """
    try:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()


def repo_path(root: Path | None, text: str) -> str:
    """A typed path as the map spells it: repo-relative POSIX.

    Agents copy absolute paths from Read and Grep, and shells add
    ``./`` or doubled slashes; all must name the same mapped file. A
    path that starts with ``./`` or ``../``, or is ``.``, is read from
    the working directory when that lies inside ``root``, as a shell
    would. A path that leaves ``root`` comes back absolute or with a
    leading ``..``, and so matches nothing in the map.

    Args:
        root: The repository root (resolved), or ``None`` when unknown.
        text: A path or trailing path suffix, as typed.

    Returns:
        The normalized path; ``.`` for the root itself.
    """
    if not text:
        return text
    if root is not None and (
        text == "." or text.startswith(("./", "../")) or text == ".."
    ):
        cwd = Path.cwd().resolve()
        if cwd != root and cwd.is_relative_to(root):
            text = os.path.join(cwd, text)
    if root is not None and _is_abs(text):
        rel = _relative_to(root, text)
        if rel is None:
            return posixpath.normpath(text)
        text = rel
    return posixpath.normpath(text)


def _relative_to(root: Path, text: str) -> str | None:
    """``text`` (absolute) relative to ``root``, or ``None`` outside it.

    Compared as typed first, then with symlinks resolved, since either
    side may be spelled through a link (``/tmp`` is ``/private/tmp`` on
    macOS).
    """
    path = Path(posixpath.normpath(text))
    for candidate in (path, path.resolve()):
        if candidate.is_relative_to(root):
            return candidate.relative_to(root).as_posix() or "."
    return None


def _is_abs(text: str) -> bool:
    """``os.path.isabs``, plus a rooted path with no drive on Windows.

    Python 3.13 stopped calling ``/etc/passwd`` absolute on Windows; it
    still names a place outside any repository there.
    """
    return os.path.isabs(text) or text.startswith(("/", "\\"))


def outside_root(rel: str) -> bool:
    """Whether a ``repo_path`` result names a place outside the root."""
    return _is_abs(rel) or rel == ".." or rel.startswith("../")


def inside_root(root: Path, rel: str) -> bool:
    """Whether ``root / rel``, links followed, stays inside ``root``."""
    if outside_root(rel):
        return False
    return (root / rel).resolve().is_relative_to(root.resolve())


def unmapped_reason(
    root: Path | None, target: str, provenance: dict | None
) -> str | None:
    """Why a path that exists on disk has nothing in the map.

    For the "no mapped file" replies: without it, ``outline README.md``
    and ``outline nope.py`` printed the same line, and the agent can't
    tell a typo from a file dekko skipped.

    Args:
        root: Repository root, or ``None`` when the caller has none.
        target: The path from ``repo_path``.
        provenance: The map's provenance, for its size-cap list.

    Returns:
        A short clause for the reply's parentheses, or ``None`` when
        the path doesn't exist (or there is no root to look in).
    """
    if root is None or not target:
        return None
    if outside_root(target):
        return f"outside the repository at {root}"
    if not inside_root(root, target):
        # A link out of the repository: never say whether its target
        # exists.
        return None
    path = root / target
    if path.is_dir():
        return "exists, but holds no mapped files"
    if not path.is_file():
        return None
    name = path.name
    # Docs are indexed without a grammar, so only code gets this reply.
    if (
        not name.lower().endswith(DOC_EXTENSIONS)
        and languages.spec_for_path(name) is None
        and languages.tier2_grammar_for_path(name) is None
    ):
        suffix = path.suffix
        what = f"{suffix} files" if suffix else "it"
        return f"exists, but no grammar maps {what}"
    if path.is_symlink():
        return "a symlink; pass --follow-symlinks to map it"
    too_large = ((provenance or {}).get("too_large") or {}).get("paths", [])
    if target in too_large:
        return (
            "exists, but exceeded the size cap; pass --max-file-size N to "
            "map it"
        )

    return "exists, but isn't mapped: ignored, vendored, or excluded"
