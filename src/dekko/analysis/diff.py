"""Compare the working tree's symbols against an earlier git rev.

``dekko diff [REV]`` maps the current working tree and the sources at a
git rev, then reports which symbols were added, removed, or changed
(their source text differs) — each with the symbols that call them, so
a reviewer sees the blast radius. The default rev is the commit the map
on disk was generated at; ``REV`` overrides it.

The old-side snapshot (a full export + tree-sitter re-parse of ``REV``)
is cached under ``.dekko/rev-cache/<sha>.json`` (see ``revcache.py``),
keyed on the rev's resolved commit SHA — repeated ``diff``/``affected``
calls against the same rev after the first reuse the cached snapshot
instead of paying the export/re-parse cost again.
"""

import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache as memoize
from pathlib import Path

from dekko import repo_ops
from dekko import selfcheck
from dekko.storage import cache as cache_mod
from dekko.render import mapfile
from dekko.storage import filelock, resolvecache, revcache
from dekko.core import languages, walker
from dekko.core.model import CallGraph, FileMap, Import, Symbol
from dekko.textutil import fit_to_budget, signature
from dekko.core.resolver import MODULE_CALLER_SUFFIX, ResolveReuse, resolve

EXIT_SAME = 0
EXIT_DIFFERENT = 1
EXIT_ERROR = 2

# Default token budget for the symbol rows. Most diffs fit in it with
# room to spare; one across hundreds of commits (cline `diff HEAD~500`,
# 2 MB) gets an "N of M omitted" footer instead.
DEFAULT_BUDGET = 4000

# A bare `diff`/`affected`/`workset` invocation with no rev-cache entry for
# its target commit falls into old_snapshot()'s cache-miss path,
# which -- at the default `--jobs 1` -- re-parses and resolves every
# tracked file at that rev single-threaded. On the fleet's largest
# repos this produced several minutes of zero-feedback silence
# indistinguishable from a hang (tensorflow, 14,285 files: 5+ minutes
# sequential vs. ~35s with `--jobs 0`). Chosen empirically from
# measured per-repo file counts: comfortably above cline/zed/
# claude-code (up to ~2,730 files, none flagged as slow) and well
# below spring-boot/tensorflow (9,942/14,285 files, the two repos
# where this was actually noticeable), so the note only fires where
# it's likely to matter.
_SEQUENTIAL_DISCLOSURE_THRESHOLD = 5000

# Past this many files moved since the map, reading each one at the
# old rev stops being cheaper than exporting it.
_MAP_AS_OLD_SIDE_MAX_MOVED = 500

# How often to re-check the rev-cache while another
# process is already building the old-side snapshot for the same SHA,
# and how long to wait before giving up and building an uncoordinated
# copy locally. Mirrors repo_ops._REGEN_LOCK_POLL_INTERVAL/
# _REGEN_LOCK_WAIT_CAP's own values for consistency. A flat 30s cap is
# a starting guess, not a measured one -- a rev-cache-miss build on a
# tensorflow-scale repo can itself run into the hundreds of seconds
# (see daemon._TIMEOUT_SECONDS_PER_TRACKED_FILE's own comment), so a
# losing process waiting only 30s before falling open to its own
# redundant multi-minute build may rarely help on the largest repos.
# Scaling this the way daemon._scaled_client_timeout_for_revcache_miss
# already scales the client's own request timeout is a reasonable
# fast-follow once real wait-time data exists; not done here to avoid
# guessing a scaling constant with no measurement behind it.
_REV_CACHE_LOCK_POLL_INTERVAL = repo_ops._REGEN_LOCK_POLL_INTERVAL
_REV_CACHE_LOCK_WAIT_CAP = repo_ops._REGEN_LOCK_WAIT_CAP


@dataclass
class Snapshot:
    """Symbols and inbound adjacency for one mapped tree.

    Attributes:
        symbols: Symbol id → symbol.
        callers: Symbol id → caller ids (resolved + module-level).
        body: Symbol id → short hash of the definition's source text.
        imports: File path → imports declared in it (used by
            ``affected`` for its import-edge fallback).
        ambiguous_in: Candidate id → ``(caller_id, name)`` pairs for
            calls that matched it among 2+ candidates, same as
            ``MapIndex.ambiguous_in`` (used by ``affected``'s possible
            impacts). Only the working-tree side fills it; the
            rev-cache neither stores nor needs it.
    """

    symbols: dict[str, Symbol] = field(default_factory=dict)
    callers: dict[str, list[str]] = field(default_factory=dict)
    body: dict[str, str] = field(default_factory=dict)
    imports: dict[str, list[Import]] = field(default_factory=dict)
    ambiguous_in: dict[str, list[tuple[str, str]]] = field(
        default_factory=dict
    )


@dataclass
class Remap:
    """A tree mapped in memory, as ``snapshot`` built it.

    Attributes:
        files: Every mapped file.
        skipped: ``(path, reason)`` pairs from discovery.
        graph: The resolved call graph for ``files``.
        cache: The extraction cache ``files`` came through, if any.
        elapsed_ms: Extraction wall time.
    """

    files: list[FileMap]
    skipped: list[tuple[str, str]]
    graph: CallGraph
    cache: cache_mod.IncrementalCache | None
    elapsed_ms: int


@dataclass
class SymbolDelta:
    """One changed symbol and the symbols that call it."""

    symbol: Symbol
    callers: list[str]


@dataclass
class DiffResult:
    """Added/removed/changed symbols between two snapshots."""

    rev: str
    added: list[SymbolDelta] = field(default_factory=list)
    removed: list[SymbolDelta] = field(default_factory=list)
    changed: list[SymbolDelta] = field(default_factory=list)

    def empty(self) -> bool:
        """True when nothing was added, removed, or changed."""
        return not (self.added or self.removed or self.changed)


def _body_hashes_for_path(
    root: Path, path: str, syms: list[Symbol]
) -> dict[str, str]:
    """Hash every symbol defined in one file from a single read+split.

    Reading and re-splitting a symbol's whole defining file from disk
    once per symbol (the previous approach) meant a file with several
    symbols paid that cost once per symbol. Grouping by path first
    cuts snapshot construction from O(total symbols) file reads to
    O(total files).
    """
    try:
        lines = (
            (root / path)
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()
        )
    except OSError:
        return {s.id: "" for s in syms}
    return _hash_bodies(lines, syms)


def _hash_bodies(lines: list[str], syms: list[Symbol]) -> dict[str, str]:
    """Hash each symbol's lines out of one file's ``lines``."""
    out: dict[str, str] = {}
    for s in syms:
        body = "\n".join(lines[s.start_line - 1 : s.end_line])
        out[s.id] = hashlib.sha256(body.encode()).hexdigest()[:16]
    return out


def _body_hashes(root: Path, syms: list[Symbol]) -> dict[str, str]:
    """Body-hash every symbol in ``syms``, reading each file once."""
    by_path: dict[str, list[Symbol]] = {}
    for sym in syms:
        by_path.setdefault(sym.path, []).append(sym)
    out: dict[str, str] = {}
    for path, path_syms in by_path.items():
        out.update(_body_hashes_for_path(root, path, path_syms))
    return out


def snapshot(
    root: Path,
    subpath: str | None,
    excludes: tuple[str, ...],
    max_file_size: int,
    cache: cache_mod.IncrementalCache | None = None,
    candidates: list[str] | None = None,
    jobs: int = 1,
    reuse_resolution: bool = False,
    follow_symlinks: bool = False,
    cache_root: Path | None = None,
    on_remap: Callable[[Remap], None] | None = None,
) -> Snapshot:
    """Map a tree and capture its symbols, callers, and body hashes.

    Args:
        root: Directory to map.
        subpath: Optional repo-relative subtree restriction.
        excludes: Extra glob patterns to skip.
        max_file_size: Size cap in bytes.
        cache: Optional incremental extraction cache. Entries are keyed
            on file content hash, not path, so passing the *current*
            tree's cache in for an old-rev extraction still pays off:
            any file whose content at the old rev is byte-identical to
            the current tree's cached entry skips its tree-sitter parse.
        candidates: Explicit repo-relative paths to map, bypassing
            ``walker.discover``'s own tracked-file discovery. ``root``
            for the old side of a diff is a plain ``git archive``
            extraction with no ``.git/`` of its own, so discovery there
            falls back to a bare filesystem walk that reapplies
            ``.gitignore`` with no tracked/untracked distinction — wrong
            for any ignore pattern that happens to match an
            already-tracked path. Callers building the old side should
            pass ``tracked_at_rev(root, rev)`` (queried against the
            *real* repo, which does have ``.git/``) here instead.
        jobs: Resolved worker count (1 = sequential) for both file
            extraction (``repo_ops.map_repository``) and call-graph
            resolution (``resolve``). This call used to always run
            both single-threaded regardless of ``dekko map --full``'s
            own ``--jobs`` fix — a separate, unparallelized code path
            that made a first-touch/cold-rev-cache ``diff``/
            ``affected``/``workset`` call minutes slower than it
            needed to be on a large repo. Callers pass an
            already-resolved concrete count (see
            ``repo_ops.resolve_workers``), not the raw ``--jobs`` CLI
            value (which allows ``0`` for "all cores").
        reuse_resolution: Also reuse ``root``'s cached call resolution
            for files the edit can't have affected, the way an
            incremental ``dekko map`` does. ``cache`` must be loaded
            from the ``.dekko/`` that holds the resolve cache (see
            ``cache_root``). Resolution is most of a snapshot's cost on
            a large repo, so this is what makes a stale-map diff cheap.
            Nothing is saved here; see ``on_remap``.
        follow_symlinks: See ``walker.discover``; pass the map's own
            recorded setting so both sides discover what the map did.
        cache_root: The repository whose resolve cache to reuse when
            ``root`` is not that repository: a diff's old side, an
            exported rev with no ``.dekko/`` of its own. Its slow-path
            note is the rev-cache one, printed only when nothing can be
            reused. ``None`` means ``root`` itself, the working tree.
        on_remap: Called with the mapped files and resolved graph
            before the snapshot is built, so a stale map's re-map can
            be written as the map (``snapshot_pair``).
    """
    start = time.perf_counter()
    files, skipped = repo_ops.map_repository(
        root,
        subpath,
        excludes,
        max_file_size,
        cache=cache,
        jobs=jobs,
        candidates=candidates,
        follow_symlinks=follow_symlinks,
    )
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    reuse = None
    if reuse_resolution and cache is not None:
        reuse = resolvecache.build_reuse(
            root, files, cache, cache_root=cache_root
        )
        if cache_root is None:
            _maybe_warn_stale_new_side(
                len(files), reuse, jobs, writes=on_remap is not None
            )
        elif reuse is None:
            _maybe_warn_sequential(jobs, candidates)
    graph = resolve(files, workers=jobs, root=root, reuse=reuse)
    if on_remap is not None:
        on_remap(Remap(files, skipped, graph, cache, elapsed_ms))
    snap = Snapshot()
    all_syms: list[Symbol] = []
    for fm in files:
        for sym in fm.symbols:
            snap.symbols[sym.id] = sym
            all_syms.append(sym)
        if fm.imports:
            snap.imports[fm.path] = fm.imports
    snap.body = _body_hashes(root, all_syms)
    snap.callers = graph.calls_in
    snap.ambiguous_in, _ = mapfile.index_ambiguous(iter(graph.ambiguous))
    return snap


def snapshot_from_index(index: mapfile.MapIndex, root: Path) -> Snapshot:
    """Build a ``Snapshot`` directly from an already-loaded ``MapIndex``.

    Reuses the index's symbol/caller/import tables outright instead of
    a full tree-sitter re-parse plus ``resolve()`` pass — only each
    symbol's body hash needs fresh work (one file read + hash per
    distinct path, via ``_body_hashes``). This is the fix for the
    redundant-reparse performance defect: ``affected.changes()``/
    ``diff.run()`` already load a fully-populated ``MapIndex`` for the
    current working tree before ever touching ``snapshot()``; using it
    here instead of re-parsing every file from scratch is the dominant
    cost saving on a large repo.

    Callers must confirm ``index`` is fresh against the working tree
    first (see ``snapshot_new_side``) — a stale index's symbol table no
    longer reflects what's on disk, and using it here would silently
    reintroduce drift between what ``diff``/``affected`` report and
    what actually changed.
    """
    snap = Snapshot()
    snap.symbols = dict(index.symbols_by_id)
    snap.callers = index.calls_in
    snap.ambiguous_in = index.ambiguous_in
    # Match snapshot()'s own construction exactly: only files with at
    # least one import get an entry. index.imports_by_path (loaded from
    # map.json) has a key for every mapped file, even ones with an
    # empty import list, so this isn't a no-op — leaving it as a plain
    # reassignment would diverge from the "real" extraction path.
    snap.imports = {
        path: imports
        for path, imports in index.imports_by_path.items()
        if imports
    }
    snap.body = _body_hashes(root, list(snap.symbols.values()))
    return snap


def snapshot_new_side(
    root: Path,
    subpath: str | None,
    excludes: tuple[str, ...],
    max_file_size: int,
    index: mapfile.MapIndex | None,
    jobs: int = 1,
    load_cache: Callable[[], dict[str, dict]] | None = None,
    follow_symlinks: bool = False,
    fresh: bool | None = None,
    on_remap: Callable[[Remap], None] | None = None,
) -> Snapshot:
    """New-side (working tree) snapshot, reusing a fresh index when possible.

    Falls back to re-mapping the working tree (``snapshot``) whenever
    ``index`` is missing or stale, so a caller that forgot to
    regenerate the map first still gets an accurate diff. That
    fallback reuses the last ``dekko map``'s extraction cache and
    cached call resolution for everything the edit can't have
    affected, so it costs about what an incremental map does. It
    writes nothing itself; ``on_remap`` lets the caller write it.
    ``jobs`` (see ``snapshot``) only matters on the fallback.

    Args:
        root: Repository root (the working tree).
        subpath: Optional repo-relative subtree restriction.
        excludes: Extra glob patterns to skip.
        max_file_size: Size cap in bytes.
        index: The current-tree index, or ``None``.
        jobs: Resolved worker count for the fallback.
        load_cache: Returns ``root``'s extraction-cache entries; lets
            ``snapshot_pair`` parse the file once for both sides.
            ``None`` loads it here.
        follow_symlinks: The map's recorded setting.
        fresh: ``index``'s freshness verdict when the caller already
            has one (``snapshot_pair``); ``None`` checks it here.
        on_remap: Passed to ``snapshot`` on the fallback; never called
            when the fresh index serves.
    """
    if index is not None:
        if fresh is None:
            fresh = mapfile.check_freshness(root, index).fresh
        if fresh:
            return snapshot_from_index(index, root)

    entries = load_cache() if load_cache is not None else cache_mod.load(root)
    return snapshot(
        root,
        subpath,
        excludes,
        max_file_size,
        cache=cache_mod.IncrementalCache(entries),
        jobs=jobs,
        reuse_resolution=True,
        follow_symlinks=follow_symlinks,
        on_remap=on_remap,
    )


def old_snapshot(
    root: Path,
    target_rev: str,
    subpath: str | None,
    excludes: tuple[str, ...],
    max_file_size: int,
    load_cache: Callable[[], dict[str, dict]],
    jobs: int = 1,
    follow_symlinks: bool = False,
) -> Snapshot:
    """Old-side snapshot for ``target_rev``, from the rev-cache when possible.

    Shared by ``diff.run`` and ``affected.changes`` — both need the
    identical old-side snapshot (export + re-map of a historical git
    rev), the dominant cost of either command on a large repo.
    ``target_rev`` is resolved to its full commit SHA first; a
    commit's tree is immutable once it exists, so a cache hit here is
    unconditionally safe to reuse without any freshness check (unlike
    the working tree's own map). Falls back to the always-correct
    export/extract/parse path — which also populates the cache for
    next time — on a cache miss, an unresolvable SHA, or a corrupt
    cache entry.

    Args:
        root: Repository root (the real repo, with ``.git/``).
        target_rev: Git rev for the old side (already defaulted by the
            caller — see ``run``/``affected.changes``).
        subpath: Optional repo-relative subtree restriction.
        excludes: Extra glob patterns to skip.
        max_file_size: Size cap in bytes.
        load_cache: Returns the current tree's extraction-cache
            entries. Called only on a rev-cache miss, where
            ``snapshot()`` reuses any file whose old content is
            byte-identical to a cached entry.
        jobs: Resolved worker count for the rev-cache-miss export/
            re-parse/resolve path — see ``snapshot``. No effect on a
            rev-cache hit, which skips ``snapshot()`` entirely.
        follow_symlinks: The map's recorded setting.

    Returns:
        The old-side ``Snapshot``.

    Raises:
        ExportError: If ``target_rev`` can't be exported (unknown rev,
            not a git repo, or a failed extraction such as a full disk).
    """
    sha = revcache.resolve_sha(root, target_rev)
    if sha is not None:
        cached = revcache.load(root, sha)
        if cached is not None:
            return cached
        with filelock.try_named_lock(
            root, f"rev-cache/{sha}.lock"
        ) as acquired:
            if not acquired:
                waited = _wait_for_other_rev_cache_build(root, sha)
                if waited is not None:
                    return waited
                # Wait cap hit without the other process's build
                # landing -- fail open, fall through to an
                # uncoordinated local build below (same fail-open
                # philosophy filelock.py's own docstring states
                # explicitly).
            return _build_and_cache_old_snapshot(
                root,
                target_rev,
                subpath,
                excludes,
                max_file_size,
                load_cache,
                sha,
                jobs=jobs,
                follow_symlinks=follow_symlinks,
            )
    return _build_and_cache_old_snapshot(
        root,
        target_rev,
        subpath,
        excludes,
        max_file_size,
        load_cache,
        sha,
        jobs=jobs,
        follow_symlinks=follow_symlinks,
    )


def check_rev(root: Path, rev: str, hint: str = "") -> bool:
    """Whether an explicit ``rev`` resolves, saying why on stderr if not.

    Run before any map load or regen, so a bad rev fails in a
    ``git rev-parse`` rather than after a stale map's full regen. A
    defaulted rev (the map's commit or ``HEAD``) is not checked here.

    Args:
        root: Repository root.
        rev: The rev the caller passed.
        hint: A command-specific tail for the unknown-rev message,
            e.g. how to seed from a symbol instead.

    Returns:
        ``True`` when ``rev`` resolves to an object; otherwise ``False``
        after printing the reason.
    """
    if revcache.resolve_sha(root, rev) is not None:
        return True
    if not walker.git_owns(root):
        message = f"cannot resolve git rev '{rev}': not a git repository"
    else:
        message = f"unknown git rev '{rev}'"
        if not rev.startswith("-") and (root / rev).exists():
            message += f"; '{rev}' is a path in this repo, not a rev"
        if hint:
            message += f" ({hint})"
    print(f"dekko: {message}", file=sys.stderr)

    return False


def _worktree_clean(root: Path) -> bool:
    """Whether ``git status`` shows nothing outside dekko's own dir.

    Untracked files count (a new mappable file changes the new side);
    ``.dekko/`` doesn't, since it holds the map, not source. Any git
    failure reads as "not clean", which only costs the shortcut.
    """
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--",
                ":(exclude).dekko",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    return proc.returncode == 0 and not proc.stdout.strip()


def worktree_matches_rev(root: Path, rev: str) -> bool:
    """Whether the working tree is exactly ``rev``'s tree.

    True when ``rev`` resolves to the same commit as ``HEAD`` and the
    working tree has no changes or untracked files outside ``.dekko/``.
    The old side of a diff against such a rev is then the working tree
    itself, so there's nothing to export.

    Args:
        root: Repository root.
        rev: Git rev the old side would be built from.

    Returns:
        ``True`` only when both conditions provably hold.
    """
    head = revcache.resolve_sha(root, "HEAD")
    if head is None or revcache.resolve_sha(root, rev) != head:
        return False

    return _worktree_clean(root)


def snapshot_pair(
    root: Path,
    target_rev: str,
    current: repo_ops.CurrentSide,
    jobs: int = 1,
    persist: bool = False,
) -> tuple[Snapshot, Snapshot] | None:
    """Old- and new-side snapshots for working tree vs. ``target_rev``.

    Shared by ``diff.run`` and ``affected.changes``. When the working
    tree provably equals ``target_rev`` (see
    :func:`worktree_matches_rev`) and the map is fresh, both sides are
    the same snapshot built from the index, and the export + re-parse
    of ``target_rev`` is skipped: it could only rebuild what is
    already on disk. No rev-cache entry is written on that path, since
    the rev-cache only holds snapshots built from the commit itself.
    A stale map built from a clean tree at ``target_rev`` is that
    commit's snapshot too, and serves as the old side without an
    export (see ``_old_side_from_map``).

    A stale map's new side is re-mapped in memory. With ``persist``,
    that re-map is also written as the map (see ``_persist_hook``), so
    the next call of any read command finds it fresh. Otherwise, in a
    long-lived process, it is kept for the next call on the same tree
    (see ``_recall_new_side``).

    Args:
        root: Repository root (its working tree is the new side).
        target_rev: Git rev for the old side, already defaulted.
        current: The current-tree map and its freshness verdict
            (``repo_ops.load_current_side``).
        jobs: Worker count for a rev-cache-miss old side or a
            stale-index new side; see ``snapshot``.
        persist: Write a stale map's re-map over it. ``False`` (the
            ``--no-regen`` path) leaves the map on disk untouched.

    Returns:
        ``(old, new)``, or ``None`` when ``root`` has no git history
        or ``target_rev`` can't be exported (the reason is printed to
        stderr first).
    """
    if not walker.git_owns(root):
        print(
            f"dekko: {root} has no git history to compare against "
            "(not in a git work tree, or its repository ignores it)",
            file=sys.stderr,
        )
        return None

    if current.fresh:
        _forget_new_side(root)
        if worktree_matches_rev(root, target_rev):
            same = snapshot_from_index(current.index, root)
            return same, same

    prov = current.provenance
    subpath = prov.get("subpath")
    excludes = tuple(prov.get("excludes", []))
    max_file_size = prov.get("max_file_size", walker.DEFAULT_MAX_FILE_SIZE)
    follow_symlinks = prov.get("follow_symlinks", False)
    # Parsed at most once, and only if a side actually extracts: a
    # rev-cache hit with a fresh index needs neither side's cache.
    load_cache = memoize(lambda: cache_mod.load(root))
    old = _old_side_from_map(root, target_rev, current)
    if old is None:
        try:
            old = old_snapshot(
                root,
                target_rev,
                subpath,
                excludes,
                max_file_size,
                load_cache,
                jobs=jobs,
                follow_symlinks=follow_symlinks,
            )
        except ExportError as exc:
            print(
                f"dekko: cannot export git rev '{target_rev}': {exc}",
                file=sys.stderr,
            )
            return None

    new = _recall_new_side(root, current)
    if new is not None:
        return old, new

    on_remap = _persist_hook(root, current) if persist else None
    # Hashed before the new side reads a byte: see _NewSideMemo. A
    # written re-map needs no memo: the next call finds the map fresh.
    changes = None if on_remap else _memo_changes(root, current)
    start = time.perf_counter()
    new = snapshot_new_side(
        root,
        subpath,
        excludes,
        max_file_size,
        current.index,
        jobs=jobs,
        load_cache=load_cache,
        follow_symlinks=follow_symlinks,
        fresh=current.fresh,
        on_remap=on_remap,
    )
    if on_remap is not None and not current.fresh:
        repo_ops.note_regen_time(time.perf_counter() - start)

    if changes is not None:
        _remember_new_side(root, changes, new)
    return old, new


def _old_side_from_map(
    root: Path, target_rev: str, current: repo_ops.CurrentSide
) -> Snapshot | None:
    """A stale map as ``target_rev``'s snapshot, or ``None`` if unproven.

    A map built from a clean tree at ``target_rev`` holds what exporting
    and re-mapping that commit would build, so this skips the export,
    which costs about a full ``dekko map`` on a large repo. Proof: the
    same dekko build recorded ``git_clean`` at that commit, every file
    code file the map holds is tracked there, and every code file that
    moved since the map still matches the commit in the map's recorded
    hash. Docs never reach the snapshot, so an untracked or edited doc
    doesn't block this. Moved files' bodies are hashed from the
    commit's content. The result is saved to the rev-cache like an
    exported one.
    """
    prov = current.provenance
    freshness = current.freshness
    if (
        not prov.get("git_clean")
        or freshness is None
        or freshness.reason != "content"
        or freshness.process_outdated
    ):
        return None
    sha = revcache.resolve_sha(root, target_rev)
    if (
        sha is None
        or sha != prov.get("git_commit")
        or revcache.has_entry(root, sha)
    ):
        return None
    old_text = _moved_code_at(root, sha, prov, freshness)
    if old_text is None:
        return None
    index = mapfile.load_map(root)
    if index is None or index.provenance != prov:
        return None  # rewritten since its provenance was judged
    snap = snapshot_from_index(index, root)
    for rel, data in old_text.items():
        lines = data.decode("utf-8", errors="replace").splitlines()
        snap.body.update(
            _hash_bodies(lines, index.symbols_by_path.get(rel, []))
        )
    revcache.save(root, sha, snap)
    return snap


def _moved_code_at(
    root: Path, sha: str, prov: dict, freshness: mapfile.Freshness
) -> dict[str, bytes] | None:
    """Each moved code file's content at ``sha``, or ``None`` on a doubt.

    ``None`` unless every code file the map recorded is tracked at
    ``sha`` and every moved one still has, at ``sha``, the hash the map
    recorded. A file new since the map and absent from ``sha`` is
    skipped.
    """
    moved = [*freshness.added, *freshness.removed, *freshness.changed]
    if len(moved) > _MAP_AS_OLD_SIDE_MAX_MOVED:
        return None
    recorded: dict[str, str] = prov.get("files", {})
    docs = prov.get("doc_files", {})
    tracked = tracked_at_rev(root, sha)
    if tracked is None or not recorded.keys() <= set(tracked):
        return None
    old_text: dict[str, bytes] = {}
    for rel in moved:
        if rel in docs:
            continue
        data = _content_at(root, sha, rel)
        if data is None and rel not in recorded:
            continue  # new since the map, and not in the commit either
        if data is None or _short_hash(data) != recorded.get(rel):
            return None
        old_text[rel] = data
    return old_text


def _short_hash(data: bytes) -> str:
    """The content hash a map records for a file (see ``mapfile``)."""
    return hashlib.sha256(data).hexdigest()[:16]


def _content_at(root: Path, sha: str, rel: str) -> bytes | None:
    """``rel``'s content at ``sha`` as a checkout writes it, or ``None``."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "cat-file",
                "--filters",
                f"{sha}:./{rel}",
            ],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _persist_hook(
    root: Path, current: repo_ops.CurrentSide
) -> Callable[[Remap], None] | None:
    """A stale map's writer for its re-map, or ``None`` to leave it be.

    Only over a map that already exists: ``diff``/``affected`` are what
    people point at a tree they never mapped (CI, a pre-commit hook),
    and that tree stays unmapped. Never from an outdated long-lived
    process either, whose extractor code is older than the installed
    one's; its repeats are what the new-side memo is for.
    """
    prov = current.provenance
    freshness = current.freshness
    if not prov or freshness is None or freshness.process_outdated:
        return None

    def write(remap: Remap) -> None:
        repo_ops.persist_remap(
            root,
            prov,
            remap.files,
            remap.graph,
            remap.cache,
            remap.skipped,
            remap.elapsed_ms,
        )

    return write


@dataclass
class _NewSideMemo:
    """A stale map's in-memory new side, kept for the next call.

    A stale-map ``diff``/``affected`` that may not write the map (the
    ``--no-regen`` path, an outdated long-lived process) re-maps the
    working tree and throws the result away, so an agent's edit,
    ``impacted_tests``, ``impacted_tests`` pays the full re-map every
    time (3 s on cline, 28 s on tensorflow). A long-lived process (the
    daemon, the MCP server) keeps the last one here and reuses it while
    the tree still holds the same content.

    Attributes:
        root: The repository it was built for.
        map_signature: ``mapfile.map_signature`` of the map it was
            judged against. A rewritten map (a ``dekko map`` from
            anywhere) misses.
        changes: ``mapfile.content_changes`` for that map's stale
            verdict, hashed *before* the snapshot read the files. A
            file edited after the hash but before the read leaves the
            snapshot newer than ``changes``, and the next call's
            hashes then differ: a miss, never a stale hit. A file
            outside the verdict edited mid-build shows up in the next
            verdict's lists: also a miss.
        snapshot: The new-side ``Snapshot``. Nothing downstream
            mutates one, so it is safe to hand out again.
    """

    root: Path
    map_signature: list[int]
    changes: dict[str, str | None]
    snapshot: Snapshot


# One entry for the whole process, the most recent root's: the
# snapshot is map-sized, and a daemon serves one root anyway.
_new_side_memo: _NewSideMemo | None = None
_new_side_memo_lock = threading.Lock()


def _memo_changes(
    root: Path, current: repo_ops.CurrentSide
) -> dict[str, str | None] | None:
    """The memo key for this call's new side, or ``None`` to not keep it.

    Only a long-lived process keeps anything (a one-shot CLI never
    makes a second call), and only on a content verdict, the one kind
    that says exactly which files moved. A version-stale map lists
    none, and a map-less tree has nothing to compare against.
    """
    freshness = current.freshness
    if (
        not selfcheck.is_long_lived()
        or freshness is None
        or freshness.reason != "content"
    ):
        return None
    return mapfile.content_changes(root, freshness)


def _forget_new_side(root: Path) -> None:
    """Drop ``root``'s memo entry: its map is fresh again.

    From then on the fresh path is cheap and the snapshot is dead
    weight.
    """
    global _new_side_memo
    with _new_side_memo_lock:
        if _new_side_memo is not None and _new_side_memo.root == root:
            _new_side_memo = None


def _recall_new_side(
    root: Path, current: repo_ops.CurrentSide
) -> Snapshot | None:
    """The kept new side when the tree still matches it, else ``None``."""
    with _new_side_memo_lock:
        memo = _new_side_memo
    if memo is None or memo.root != root:
        return None

    changes = _memo_changes(root, current)
    if (
        changes is None
        or changes != memo.changes
        or mapfile.map_signature(root) != memo.map_signature
    ):
        return None
    return memo.snapshot


def _remember_new_side(
    root: Path, changes: dict[str, str | None], snapshot: Snapshot
) -> None:
    """Keep ``snapshot`` as the process's one new-side memo entry."""
    global _new_side_memo
    memo = _NewSideMemo(
        root=root,
        map_signature=mapfile.map_signature(root),
        changes=changes,
        snapshot=snapshot,
    )
    with _new_side_memo_lock:
        _new_side_memo = memo


def _wait_for_other_rev_cache_build(root: Path, sha: str) -> Snapshot | None:
    """Poll for another process's in-flight old-snapshot build to land.

    Called after ``filelock.try_named_lock`` reports that a different
    process already holds the per-SHA rev-cache build lock -- rather
    than redundantly building the same old-side snapshot in parallel,
    wait a short bounded interval for that process's build to finish
    and land in the rev-cache.

    Args:
        root: Repository root another process is building an
            old-snapshot for.
        sha: Full commit SHA being built.

    Returns:
        The cached snapshot if it landed within the wait cap; ``None``
        if the cap was hit first (caller should fail open and build
        locally).
    """
    print(
        "note: another dekko process is already building the "
        f"old-side snapshot for rev {sha[:12]} -- waiting up to "
        f"{_REV_CACHE_LOCK_WAIT_CAP:.0f}s for it to finish",
        file=sys.stderr,
    )
    deadline = time.monotonic() + _REV_CACHE_LOCK_WAIT_CAP
    while time.monotonic() < deadline:
        time.sleep(_REV_CACHE_LOCK_POLL_INTERVAL)
        cached = revcache.load(root, sha)
        if cached is not None:
            return cached
    print(
        "note: gave up waiting for the other process's rev-cache "
        "build -- running an independent build now (the other "
        "process may still be in progress)",
        file=sys.stderr,
    )
    return None


def _build_and_cache_old_snapshot(
    root: Path,
    target_rev: str,
    subpath: str | None,
    excludes: tuple[str, ...],
    max_file_size: int,
    load_cache: Callable[[], dict[str, dict]],
    sha: str | None,
    jobs: int = 1,
    follow_symlinks: bool = False,
) -> Snapshot:
    """Export, re-parse, and (if resolvable) cache the old-side snapshot.

    The always-correct fallback path shared by every branch of
    :func:`old_snapshot`, whether or not per-SHA lock coordination
    applies (an unresolvable ``target_rev`` never has a SHA to lock
    on).

    The old side gets its own ``IncrementalCache`` over the shared
    entries: its ``store()`` calls record old-rev content, which the
    new side's reuse plan would otherwise read as the current tree.

    It also reuses the working tree's cached call resolution. The rev
    is usually the commit the map was built at, so the old tree is the
    cached tree or a few files off it, and the reuse gate only asks how
    a file list differs from the cached one. Resolving it from scratch
    was most of a cold ``diff`` on a large repo.
    """
    with tempfile.TemporaryDirectory(prefix="dekko-diff-") as tmp:
        old_root = Path(tmp)
        export_rev(root, target_rev, old_root)
        candidates = tracked_at_rev(root, target_rev)
        old = snapshot(
            old_root,
            subpath,
            excludes,
            max_file_size,
            cache=cache_mod.IncrementalCache(load_cache()),
            candidates=candidates,
            jobs=jobs,
            reuse_resolution=True,
            follow_symlinks=follow_symlinks,
            cache_root=root,
        )
    if sha is not None:
        revcache.save(root, sha, old)
    return old


def sequential_disclosure_message(
    tracked_count: int, *, workers: int
) -> str | None:
    """Build the "no rev-cache ... may take a while" note text.

    Factored out so the two places this note can fire -- the in-
    process warning below (daemon-side or direct-execution, always
    single-threaded by the time it's called) and the daemon client's
    pre-dispatch disclosure (``daemon.py::_timeout_and_args_for_
    command``, which knows *before sending the request* whether the
    ``--jobs 0`` override will apply) -- can't drift apart in wording.

    Args:
        tracked_count: Git-tracked file count at the target rev (see
            ``_maybe_warn_sequential``'s ``candidates`` docstring for
            why this is a ``git ls-tree`` count, not the mapped-file
            count).
        workers: The resolved worker count the resolve will run with:
            ``1`` is sequential, ``0`` means every core, any other
            value is an explicit ``--jobs N``. This used to be a
            bool that read every ``N > 1`` as "with all cores", which
            was true when the only parallel path *was* the daemon's
            all-cores override and stopped being true once ``--jobs
            N`` became a real choice on these commands.

    Returns:
        The note text (no trailing newline, not yet routed to
        stderr), or ``None`` when ``tracked_count`` is below
        ``_SEQUENTIAL_DISCLOSURE_THRESHOLD`` (small repos stay quiet).
    """
    if tracked_count < _SEQUENTIAL_DISCLOSURE_THRESHOLD:
        return None
    if workers != 1:
        return (
            f"note: no rev-cache for this commit; resolving "
            f"{tracked_count} git-tracked files with "
            f"{_workers_phrase(workers)} may take a while"
        )
    return (
        f"note: no rev-cache for this commit; single-threaded resolve "
        f"on {tracked_count} git-tracked files may take a while -- "
        f"pass --jobs 0 to use all cores"
    )


def _workers_phrase(workers: int) -> str:
    """``all 11 cores``, ``4 workers (of 11 cores)`` or ``1 worker``."""
    cores = os.cpu_count() or 1
    if workers <= 0 or workers >= cores:
        return f"all {cores} cores"
    if workers == 1:
        return "1 worker"

    return f"{workers} workers (of {cores} cores)"


def _maybe_warn_stale_new_side(
    file_count: int,
    reuse: ResolveReuse | None,
    jobs: int,
    writes: bool = False,
) -> None:
    """Disclose a stale-map new-side resolve before it starts.

    With a reuse plan this is roughly an incremental ``dekko map``
    (20 s on tensorflow); without one (a file added, removed or
    renamed, or a type changed) it resolves the whole repo, which is
    minutes on the largest repos. Both used to be silent. The count is
    *mapped* files, unlike the rev-cache note's git-tracked count.

    Args:
        file_count: Mapped files in the working tree.
        reuse: The plan ``resolvecache.build_reuse`` returned.
        jobs: Resolved worker count the resolve will run with.
        writes: The re-map will be written as the map, so the note
            says that instead of pointing at ``dekko map``.
    """
    if file_count < _SEQUENTIAL_DISCLOSURE_THRESHOLD:
        return
    if reuse is not None:
        message = (
            f"note: map is stale; reusing cached call resolution for all "
            f"but {len(reuse.dirty)} of {file_count} mapped files "
        )
        message += (
            "and updating the map"
            if writes
            else "(`dekko map` makes repeat calls faster)"
        )
    else:
        message = (
            f"note: map is stale and this change can't reuse cached call "
            f"resolution (a file was added, removed or renamed, or a type "
            f"changed); resolving all {file_count} mapped files with "
            f"{_workers_phrase(jobs)} may take a while -- "
        )
        message += (
            "the map is updated after, so repeat calls are fast"
            if writes
            else "`dekko map` pays this once and makes repeat calls fast"
        )
    print(message, file=sys.stderr)


def _maybe_warn_sequential(jobs: int, candidates: list[str] | None) -> None:
    """Disclose a slow rev-cache-miss re-parse/resolve before it starts.

    ``diff``/``affected``/``workset`` now default to all cores,
    which makes the sequential case below an explicit
    ``--jobs 1`` choice. The note still fires for the parallel path,
    with its own wording: a cold tensorflow snapshot is a four-minute
    silence even with every core busy. The name predates that.

    At the old default ``--jobs 1``, a first-touch
    ``diff``/``affected``/``workset`` call on a large repo re-parses
    and resolves every tracked file at the target rev single-threaded
    with no progress output -- on the largest repos in the fleet this
    ran for several minutes, indistinguishable from a hang (see
    ``_SEQUENTIAL_DISCLOSURE_THRESHOLD``). Mirrors the pattern
    ``render_lean.run`` already uses for its own budget-floor
    disclosure: a one-line ``note:`` to stderr, printed once, before
    the slow work starts -- no behavior change, purely additive.

    Called only when the old side can't reuse the working tree's
    cached call resolution. When it can, the wait is a few seconds
    and a "may take a while" note would be wrong.

    Args:
        jobs: Resolved worker count about to be passed to
            ``snapshot()`` (1 = sequential).
        candidates: The file list about to be re-parsed, or ``None``
            (an unreadable rev -- ``snapshot()`` will fall back to its
            own discovery, so there's nothing to count here).
    """
    if candidates is None:
        return
    # `candidates` is `git ls-tree`'s full
    # tracked-file count at the target rev -- before `walker.discover`
    # excludes vendored/no-parser/too-large files -- so it can read
    # much larger than the repo's actual mapped file count (36,518
    # tracked vs. 14,285 mapped on tensorflow) and mislead a reader
    # into thinking the wait scales with the mapped set. Naming it
    # "git-tracked" makes that distinction explicit instead of
    # implying it's the same count `dekko map`'s own summary reports.
    message = sequential_disclosure_message(len(candidates), workers=jobs)
    if message is None:
        return
    print(message, file=sys.stderr)


def changed_paths(root: Path, rev: str) -> tuple[list[str], list[str]] | None:
    """Code files and docs that differ between ``rev`` and the working tree.

    Tracked changes (staged or not) plus untracked files git doesn't
    ignore, outside dekko's own dir (its ``MAP.md`` is not a doc). The
    code list keeps the files a grammar maps; the doc list the
    Markdown/RST files. Used to tell "nothing changed" from "a file
    changed but none of its symbols did" (a comment, whitespace,
    top-level code, or a doc).

    Args:
        root: Repository root.
        rev: The old side's rev.

    Returns:
        ``(code, docs)`` as sorted repo-relative paths, or ``None`` when
        git can't answer.
    """
    paths: set[str] = set()
    for args in (
        ["diff", "--name-only", "-z", rev, "--", ":(exclude).dekko"],
        [
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            ":(exclude).dekko",
        ],
    ):
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        text = proc.stdout.decode("utf-8", errors="replace")
        paths.update(p for p in text.split("\0") if p)

    code = sorted(
        p
        for p in paths
        if languages.spec_for_path(p) is not None
        or languages.tier2_grammar_for_path(p) is not None
    )
    docs = sorted(
        p for p in paths if p.lower().endswith(walker.DOC_EXTENSIONS)
    )
    return code, docs


_NOTE_DOCS_SHOWN = 3


def unchanged_note(files: int, docs: list[str]) -> str | None:
    """What changed when no symbol did, or ``None`` when nothing did.

    ``files`` counts changed code files; ``docs`` lists changed docs,
    each named with the ``docs --stale`` call that checks its links.
    """
    parts = []
    if files:
        noun, pronoun = ("file", "it") if files == 1 else ("files", "them")
        parts.append(
            f"{files} {noun} changed, no symbol in {pronoun} changed "
            "(comments, whitespace, or top-level code)"
        )
    if docs:
        shown = docs[:_NOTE_DOCS_SHOWN]
        names = ", ".join(shown)
        if len(docs) > len(shown):
            names += f", +{len(docs) - len(shown)} more"
        # Past the cap, check every doc rather than an arbitrary few.
        targets = shown if len(docs) == len(shown) else []
        command = " ".join(["dekko docs --stale", *map(shlex.quote, targets)])
        noun = "doc" if len(docs) == 1 else "docs"
        parts.append(f"{len(docs)} {noun} changed: {names} (`{command}`)")
    return "; ".join(parts) or None


def tracked_at_rev(root: Path, rev: str) -> list[str] | None:
    """Repo-relative paths tracked at ``rev``, or ``None`` on failure.

    Queried against ``root`` (the real repository, which has ``.git/``)
    rather than a ``git archive`` extraction of that rev — see
    ``snapshot``'s ``candidates`` parameter for why the extraction
    directory can't answer this question on its own.
    """
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-tree",
                "-r",
                "--name-only",
                "-z",
                rev,
            ],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.decode("utf-8", errors="replace")
    return [p for p in text.split("\0") if p]


def _safe_extractall(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract every member into ``dest``, refusing path traversal.

    On 3.12+ this delegates to the stdlib ``data`` filter. On the
    3.10/3.11 floor (no ``filter`` argument) it drops any member whose
    resolved path would escape ``dest``. ``git archive`` output is
    trusted, but the guard is cheap and correct.
    """
    if sys.version_info >= (3, 12):
        tf.extractall(dest, filter="data")
        return
    dest_resolved = dest.resolve()
    safe = []
    for member in tf.getmembers():
        target = (dest / member.name).resolve()
        if target == dest_resolved or dest_resolved in target.parents:
            safe.append(member)
    tf.extractall(dest, members=safe)


class ExportError(RuntimeError):
    """``git archive`` of a rev, or extracting it, failed; the message
    says which, in words a user can act on."""


_ARCHIVE_TIMEOUT_S = 120


def export_rev(root: Path, rev: str, dest: Path) -> None:
    """Extract the tracked sources at ``rev`` into ``dest``.

    Every failure used to collapse into one "unknown rev or not a git
    repo" message, including a full disk during extraction, which sent
    the user hunting for a typo in a valid SHA.

    Args:
        root: Repository root.
        rev: Git revision to export.
        dest: Empty directory to receive the sources.

    Raises:
        ExportError: Naming git's own error, the timeout, or the
            extraction failure.
    """
    try:
        archive = subprocess.run(
            ["git", "-C", str(root), "archive", "--format=tar", rev],
            capture_output=True,
            timeout=_ARCHIVE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise ExportError(
            f"git archive timed out after {_ARCHIVE_TIMEOUT_S}s"
        ) from None
    except OSError as exc:
        raise ExportError(f"could not run git: {exc.strerror}") from None
    if archive.returncode != 0:
        detail = archive.stderr.decode("utf-8", "replace").strip()
        first = detail.splitlines()[0] if detail else "git archive failed"
        raise ExportError(f"{first} (unknown rev or not a git repo?)")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
            _safe_extractall(tf, dest)
    except tarfile.TarError as exc:
        raise ExportError(f"could not read git's archive: {exc}") from None
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise ExportError(
            f"could not extract it to {dest}: {reason}"
        ) from None


def _render_caller(caller_id: str, syms: dict[str, Symbol]) -> str:
    """One-line label for a caller id (resolved or module-level)."""
    if caller_id.endswith(MODULE_CALLER_SUFFIX):
        return f"{caller_id[: -len(MODULE_CALLER_SUFFIX)]} (module level)"
    sym = syms.get(caller_id)
    if sym is not None:
        return f"{sym.path}:{sym.start_line} {sym.qualname}"
    return caller_id


def _callers_of(snap: Snapshot, sym_id: str) -> list[str]:
    """Caller labels for a symbol id within a snapshot."""
    return [
        _render_caller(cid, snap.symbols)
        for cid in snap.callers.get(sym_id, [])
    ]


# A corrupted rev-cache entry (every old-side symbol
# hashed to an empty body, see revcache._is_all_empty_body) makes
# every shared symbol report as "changed" with nothing added or
# removed -- exactly the tensorflow repro (171706 changed, 0 added, 0
# removed). Layer 1 (revcache.save's guard) stops *new* corrupted
# entries from being written, but an already-corrupted entry from
# before that fix (or one hand-placed, or the cache-side guard
# somehow bypassed) is still served as-is by design (a rev-cache hit
# needs no freshness check). This is the loud, consumer-side backstop:
# it fires regardless of *why* the old side looks this way, so it
# still helps someone carrying a pre-existing corrupted entry.
# Mirrors _SEQUENTIAL_DISCLOSURE_THRESHOLD's own "only fire where it's
# likely to matter" sizing convention -- avoids noise on tiny repos
# where "everything changed" is unremarkable.
_SUSPICIOUS_CHANGE_RATIO_MIN_SYMBOLS = 500


def _warn_if_suspicious(
    old: Snapshot, new: Snapshot, result: DiffResult
) -> None:
    """Warn on the known corrupted-rev-cache "everything changed" shape.

    Args:
        old: Old-side snapshot.
        new: New-side snapshot.
        result: The just-computed diff result to inspect.
    """
    common = set(old.symbols) & set(new.symbols)
    if (
        not result.added
        and not result.removed
        and len(common) >= _SUSPICIOUS_CHANGE_RATIO_MIN_SYMBOLS
        and len(result.changed) == len(common)
    ):
        print(
            "note: every symbol shared between both sides reports as "
            "changed, with none added or removed -- this can mean a "
            "real repo-wide rewrite, but also matches a known "
            "corrupted-rev-cache signature; if this is unexpected, "
            "retry with --no-daemon --jobs 0, or delete "
            f".dekko/rev-cache/{result.rev[:12]}*.json and re-run",
            file=sys.stderr,
        )


def compare(rev: str, old: Snapshot, new: Snapshot) -> DiffResult:
    """Diff two snapshots into added/removed/changed deltas."""
    old_ids, new_ids = set(old.symbols), set(new.symbols)
    result = DiffResult(rev=rev)
    result.added = [
        SymbolDelta(new.symbols[i], _callers_of(new, i))
        for i in sorted(new_ids - old_ids)
    ]
    result.removed = [
        SymbolDelta(old.symbols[i], _callers_of(old, i))
        for i in sorted(old_ids - new_ids)
    ]
    result.changed = [
        SymbolDelta(new.symbols[i], _callers_of(new, i))
        for i in sorted(old_ids & new_ids)
        if old.body.get(i) != new.body.get(i)
    ]
    _warn_if_suspicious(old, new, result)
    return result


def _delta_json(delta: SymbolDelta) -> dict:
    """Structured rendering of one symbol delta."""
    sym = delta.symbol
    return {
        "id": sym.id,
        "kind": sym.kind,
        "path": sym.path,
        "line": sym.start_line,
        "signature": signature(sym),
        "callers": delta.callers,
    }


def _delta_text(marker: str, delta: SymbolDelta, limit: int) -> str:
    """One symbol delta and a capped list of its callers, as one row."""
    sym = delta.symbol
    lines = [f"{marker} {sym.path}:{sym.start_line}  {signature(sym)}"]
    lines.extend(
        f"    called by: {caller}" for caller in delta.callers[:limit]
    )
    extra = len(delta.callers) - limit
    if extra > 0:
        lines.append(f"    ... and {extra} more callers")
    return "\n".join(lines)


def _ordered_deltas(result: DiffResult) -> list[tuple[str, SymbolDelta]]:
    """Every delta with its marker: changed, then added, then removed.

    Changed symbols come first because they are what callers already
    depend on, so they are the last to go under a budget.
    """
    return [
        (marker, delta)
        for marker, deltas in (
            ("~", result.changed),
            ("+", result.added),
            ("-", result.removed),
        )
        for delta in deltas
    ]


def _render_json(
    result: DiffResult,
    budget: int | None,
    changed: tuple[list[str], list[str]] | None = None,
) -> None:
    """``render``'s JSON form, with the budget applied across all three
    lists in ``_ordered_deltas`` order."""
    ordered = _ordered_deltas(result)
    entries = [_delta_json(d) for _, d in ordered]
    kept, meter = fit_to_budget([json.dumps(e) for e in entries], budget, None)
    doc: dict = {"rev": result.rev, "changed": [], "added": [], "removed": []}
    key = {"~": "changed", "+": "added", "-": "removed"}
    for (marker, _), entry in zip(ordered[: len(kept)], entries):
        doc[key[marker]].append(entry)
    doc["meta"] = meter.as_dict()
    if changed is not None:
        doc["changed_files"], doc["changed_docs"] = len(changed[0]), changed[1]
    print(json.dumps(doc, indent=2))


def render(
    result: DiffResult,
    as_json: bool,
    limit: int,
    budget: int | None = DEFAULT_BUDGET,
    changed: tuple[list[str], list[str]] | None = None,
) -> None:
    """Emit a diff result as text or JSON.

    Args:
        result: The compared snapshots.
        as_json: Emit structured JSON instead of text.
        limit: Max callers listed per symbol.
        budget: Approximate token budget for the symbol rows; ``0`` or
            ``None`` for no cap. A diff across hundreds of commits
            printed megabytes before there was one.
        changed: ``changed_paths``'s code files and docs, when known,
            so a result with no symbol change can say what did change.
    """
    if as_json:
        _render_json(result, budget, changed)
        return

    if result.empty():
        line = f"dekko: no symbol changes vs {result.rev[:12]}"
        note = (
            unchanged_note(len(changed[0]), changed[1])
            if changed is not None
            else None
        )
        print(f"{line}; {note}" if note else line)
        return

    header = (
        f"dekko: {len(result.changed)} changed, {len(result.added)} added, "
        f"{len(result.removed)} removed vs {result.rev[:12]}"
    )
    rows = [_delta_text(m, d, limit) for m, d in _ordered_deltas(result)]
    kept, meter = fit_to_budget(rows, budget, None, prefix=header)
    print(header)
    for row in kept:
        print(row)
    if meter.omitted:
        print(meter.footer())


def run(
    root: Path,
    rev: str | None,
    as_json: bool,
    limit: int,
    jobs: int = 1,
    budget: int | None = DEFAULT_BUDGET,
    no_regen: bool = False,
) -> int:
    """Execute ``dekko diff`` against a repository.

    Args:
        root: Repository root (its working tree is the new side).
        rev: Git rev for the old side, or ``None`` to derive a default.
        as_json: Emit structured JSON instead of text.
        limit: Max impacted callers shown per symbol.
        jobs: Resolved worker count for a rev-cache-miss old-side
            snapshot or a stale-index new-side re-parse — see
            ``snapshot``. No effect when both sides are already warm
            (rev-cache hit, fresh index).
        budget: Approximate token budget for the symbol rows; ``0`` or
            ``None`` for no cap.
        no_regen: Leave a stale map on disk as it is; the re-map
            answers this call only.

    Returns:
        Process exit code (0 no changes, 1 changes, 2 error).
    """
    if rev and not check_rev(root, rev):
        return EXIT_ERROR

    current = repo_ops.load_current_side(root)
    target_rev = rev or current.provenance.get("git_commit") or "HEAD"
    pair = snapshot_pair(
        root, target_rev, current, jobs=jobs, persist=not no_regen
    )
    if pair is None:
        return EXIT_ERROR

    old, new = pair
    result = compare(target_rev, old, new)
    render(result, as_json, limit, budget, changed_paths(root, target_rev))
    return EXIT_SAME if result.empty() else EXIT_DIFFERENT
