"""Per-file extraction cache stored under ``.dekko/``.

Parsing every file with tree-sitter dominates a map run. The cache
keys each file's extracted ``FileMap`` on the same content hash used
for provenance: on the next run, files whose hash is unchanged reuse
their cached ``FileMap`` and skip re-parsing. Resolution still runs
repo-wide (it is cheap relative to parsing).

The cache lives in ``<root>/.dekko/cache.json``. On first creation the
directory is made self-ignoring with an inner ``.dekko/.gitignore`` that
ignores generated files (cache, maps) while keeping ``notes.json`` and
``.dekkoignore`` (and the ignore file itself) tracked, so symbol
annotations and persisted exclude patterns can both be committed. The
repository ``.gitignore`` is left untouched — a blanket ``.dekko/``
entry there would make ``notes.json``/``.dekkoignore`` impossible to
track.
"""

from dataclasses import asdict
from pathlib import Path

from dekko import selfcheck
from dekko.core.languages import spec_fingerprint
from dekko.render.mapfile import (
    _file_hash,
    _json_dumps,
    _json_loads,
    _symbol_from_dict,
    atomic_write_bytes,
)
from dekko.core.model import (
    EnvRead,
    FileMap,
    Import,
    RawCall,
    RawCatch,
    RawHeritage,
    RawRead,
    RawRef,
    RawThrow,
    Reexport,
    Submodule,
    TypeUse,
)

CACHE_VERSION = 1
CACHE_DIR = ".dekko"
CACHE_FILE = "cache.json"
DEKKOIGNORE_FILE = ".dekkoignore"
STALEIGNORE_FILE = ".staleignore"

# Inner ``.dekko/.gitignore``: ignore everything the tool generates, but
# keep this file, committable symbol notes, and the persistent ignore
# file itself tracked.
_INNER_GITIGNORE = (
    "*\n!.gitignore\n!notes.json\n!.dekkoignore\n!.staleignore\n"
)
# The pre-staleignore inner ignore; migrated in place when seen.
_PRE_STALEIGNORE_INNER_GITIGNORE = (
    "*\n!.gitignore\n!notes.json\n!.dekkoignore\n"
)
# The pre-dekkoignore inner ignore (notes tracked, ignore file not yet
# introduced); migrated in place when seen.
_PRE_DEKKOIGNORE_INNER_GITIGNORE = "*\n!.gitignore\n!notes.json\n"
# The pre-notes inner ignore; migrated in place when seen.
_LEGACY_INNER_GITIGNORE = "*\n"


def _tool_version() -> str:
    """This process's dekko version, used to invalidate stale extractions.

    The *loaded* version (``selfcheck``), not a live dist-info read: a
    long-lived process must stamp its caches with the code that
    actually produced them.
    """
    return selfcheck.loaded_version()


def _filemap_to_dict(fm: FileMap) -> dict:
    """Serialize a ``FileMap`` for the cache."""
    return asdict(fm)


def _filemap_from_dict(d: dict) -> FileMap:
    """Rebuild a ``FileMap`` from its cached dict."""
    return FileMap(
        path=d["path"],
        language=d["language"],
        symbols=[_symbol_from_dict(s) for s in d.get("symbols", [])],
        calls=[_rawcall_from_dict(c) for c in d.get("calls", [])],
        refs=[RawRef(**r) for r in d.get("refs", [])],
        reads=[RawRead(**r) for r in d.get("reads", [])],
        heritage=[RawHeritage(**h) for h in d.get("heritage", [])],
        throws=[RawThrow(**t) for t in d.get("throws", [])],
        catches=[RawCatch(**c) for c in d.get("catches", [])],
        env_reads=[EnvRead(**e) for e in d.get("env_reads", [])],
        imports=[Import(**i) for i in d.get("imports", [])],
        type_aliases=list(d.get("type_aliases", [])),
        enum_variants=list(d.get("enum_variants", [])),
        cpp_using=list(d.get("cpp_using", [])),
        cpp_decls=list(d.get("cpp_decls", [])),
        type_uses=[TypeUse(**t) for t in d.get("type_uses", [])],
        submodules=[Submodule(**m) for m in d.get("submodules", [])],
        reexports=[Reexport(**r) for r in d.get("reexports", [])],
        error=d.get("error"),
        doc=d.get("doc"),
    )


def _rawcall_from_dict(d: dict) -> RawCall:
    """Rebuild a ``RawCall``; JSON stores ``arg_kinds`` as a list."""
    call = RawCall(**d)
    if call.arg_kinds is not None:
        call.arg_kinds = tuple(call.arg_kinds)

    return call


class IncrementalCache:
    """A read-old / write-new view over the per-file extraction cache.

    Attributes:
        entries: Cache entries to persist after the run — populated by
            both reused and freshly extracted files.
        reused: Count of files served from the prior cache this run.
        parsed: Count of files freshly extracted this run.
        parsed_paths: Repo-relative paths freshly extracted this run,
            i.e. the ones whose content changed (or that had no prior
            entry). The set form of ``parsed``, needed by
            ``resolvecache.build_reuse`` to decide which files' cached
            *resolution* is still valid.
    """

    def __init__(self, old: dict[str, dict]) -> None:
        """Initialize with the entries loaded from a prior run.

        Args:
            old: Previous ``path -> {"hash", "file"}`` entries, or an
                empty dict to force every file to re-parse.
        """
        self._old = old
        self.entries: dict[str, dict] = {}
        self.reused = 0
        self.parsed = 0
        self.parsed_paths: set[str] = set()

    def old_symbols(self, rel: str) -> list[dict] | None:
        """Previously cached symbol dicts for ``rel``, if any.

        Lets a caller compare a re-extracted file's symbols against what
        the last run saw without re-reading or re-parsing anything — the
        prior extraction is already in memory.

        Args:
            rel: Repo-relative path of the file.

        Returns:
            The cached symbol dicts, or ``None`` when this file had no
            prior cache entry at all.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("symbols", [])

    def old_refs(self, rel: str) -> list[dict] | None:
        """Previously cached raw value-reference dicts for ``rel``, if
        any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("refs", [])

    def old_cpp_using(self, rel: str) -> list[str] | None:
        """Previously cached ``FileMap.cpp_using`` for ``rel``, if any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("cpp_using", [])

    def old_cpp_decls(self, rel: str) -> list[str] | None:
        """Previously cached ``FileMap.cpp_decls`` for ``rel``, if any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("cpp_decls", [])

    def old_heritage(self, rel: str) -> list[dict] | None:
        """Previously cached heritage clause dicts for ``rel``, if any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("heritage", [])

    def old_reexports(self, rel: str) -> list[dict] | None:
        """Previously cached re-export record dicts for ``rel``, if any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("reexports", [])

    def old_imports(self, rel: str) -> list[dict] | None:
        """Previously cached import binding dicts for ``rel``, if any.

        ``None`` when this file had no prior cache entry at all, like
        ``old_symbols``.
        """
        entry = self._old.get(rel)
        if entry is None:
            return None
        return entry.get("file", {}).get("imports", [])

    def old_hash(self, rel: str) -> str | None:
        """Content hash the prior cache recorded for ``rel``, if any."""
        entry = self._old.get(rel)
        return None if entry is None else entry.get("hash")

    def reuse(self, root: Path, rel: str) -> FileMap | None:
        """Return the cached ``FileMap`` for an unchanged file.

        Args:
            root: Repository root.
            rel: Repo-relative path of the file.

        Returns:
            The cached ``FileMap`` when a prior entry's hash matches the
            current file, else ``None``.
        """
        entry = self._old.get(rel)
        if entry is None or entry.get("hash") != _file_hash(root / rel):
            return None
        self.entries[rel] = entry
        self.reused += 1
        return _filemap_from_dict(entry["file"])

    def store(self, root: Path, rel: str, fm: FileMap) -> None:
        """Record a freshly extracted ``FileMap`` for persistence."""
        self.entries[rel] = {
            "hash": _file_hash(root / rel),
            "file": _filemap_to_dict(fm),
        }
        self.parsed += 1
        self.parsed_paths.add(rel)

    def unchanged(self, paths: list[str]) -> bool:
        """True when every currently discovered path was already cached.

        Guards ``dekko map``'s no-op fast path: ``self.parsed == 0``
        alone doesn't catch a file removed from the repo since the
        cache was written (discovery simply stops seeing it, so no
        extraction is attempted either way) — this additionally
        requires the current and previous path sets to match exactly,
        so an add/remove with an otherwise all-cache-hit run still
        falls through to a real re-render.

        Args:
            paths: Currently discovered repo-relative paths.

        Returns:
            True when ``paths`` and the prior cache's entries are the
            same set.
        """
        return set(paths) == set(self._old)


def load(root: Path) -> dict[str, dict]:
    """Load the prior cache entries for a repository.

    Args:
        root: Repository root.

    A cache written by a different dekko version, or whose extraction
    spec fingerprint no longer matches (an unreleased extractor change
    that didn't bump the version string), is discarded, so extractor
    changes always take effect on the next run without a manual
    ``--full``.

    Returns:
        ``path -> entry`` mapping, or an empty dict when no usable
        cache exists.
    """
    path = root / CACHE_DIR / CACHE_FILE
    try:
        doc = _json_loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    if doc.get("version") != CACHE_VERSION:
        return {}
    if doc.get("tool_version") != _tool_version():
        return {}
    if doc.get("spec_hash") != spec_fingerprint():
        return {}
    files = doc.get("files")
    return files if isinstance(files, dict) else {}


def save(root: Path, cache: IncrementalCache) -> None:
    """Persist a cache, wiring gitignore only if ``.dekko/`` is new.

    Args:
        root: Repository root.
        cache: The cache whose ``entries`` should be written.
    """
    cache_dir = _make_cache_dir(root)
    doc = {
        "version": CACHE_VERSION,
        "tool_version": _tool_version(),
        "spec_hash": spec_fingerprint(),
        "files": cache.entries,
    }
    atomic_write_bytes(cache_dir / CACHE_FILE, _json_dumps(doc) + b"\n")


def ensure_dir(root: Path) -> Path:
    """Create ``.dekko/``, wiring gitignore only when it is new.

    Safe to call on every map run. The inner ``.gitignore`` and the
    repo ``.gitignore`` entry are written only when this call actually
    creates the directory; an existing ``.dekko/`` is left untouched.

    Args:
        root: Repository root.

    Returns:
        Path to the ``.dekko/`` directory.
    """
    return _make_cache_dir(root)


def ensure_notes_tracked(root: Path) -> Path:
    """Ensure ``.dekko/`` exists and its inner gitignore tracks notes.

    Unlike the map-run path, this migrates a legacy inner ``.gitignore``
    (the bare ``*``) to the notes-aware form even when ``.dekko/``
    already exists, so adding a note makes ``notes.json`` committable.

    Args:
        root: Repository root.

    Returns:
        Path to the ``.dekko/`` directory.
    """
    cache_dir = _make_cache_dir(root)
    _write_inner_gitignore(cache_dir)
    return cache_dir


def _make_cache_dir(root: Path) -> Path:
    """Return ``.dekko/``, creating it and wiring gitignore if absent.

    The inner ``.gitignore`` is written only when this call creates the
    directory. An existing ``.dekko/`` is returned untouched, so a user
    who edits the ignore file will not have it overwritten on a map run.

    Args:
        root: Repository root.

    Returns:
        Path to the ``.dekko/`` directory.
    """
    cache_dir = root / CACHE_DIR
    if cache_dir.exists():
        return cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)
    _write_inner_gitignore(cache_dir)
    return cache_dir


def _write_inner_gitignore(cache_dir: Path) -> None:
    """Write the current inner ``.gitignore`` if safe to do so.

    Writes when the file is absent or still holds one of the known
    older forms (bare ``*``, or notes-aware but pre-``.dekkoignore``);
    a user-customized ignore file is left untouched.
    """
    inner = cache_dir / ".gitignore"
    current = inner.read_text(encoding="utf-8") if inner.exists() else None
    if current in (
        None,
        _LEGACY_INNER_GITIGNORE,
        _PRE_DEKKOIGNORE_INNER_GITIGNORE,
        _PRE_STALEIGNORE_INNER_GITIGNORE,
    ):
        inner.write_text(_INNER_GITIGNORE, encoding="utf-8")


def persist_dekkoignore(root: Path, patterns: list[str]) -> None:
    """Append new ``--exclude`` globs to ``.dekko/.dekkoignore``, deduped.

    Creates ``.dekko/`` (and wires its inner ``.gitignore``) if this is
    the first write. Existing lines are preserved verbatim, including
    user comments and ordering; only patterns not already present (as
    exact line matches) are appended.

    Args:
        root: Repository root.
        patterns: Glob patterns to persist (typically ``args.exclude``
            from a ``dekko map`` invocation).
    """
    cache_dir = _make_cache_dir(root)
    path = cache_dir / DEKKOIGNORE_FILE
    existing = (
        path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    )
    existing_set = set(existing)
    new = [p for p in patterns if p not in existing_set]
    if not new:
        return
    lines = existing + new
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
