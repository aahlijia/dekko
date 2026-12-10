"""File discovery: enumerate mappable source files in a repository."""

import fnmatch
import itertools
import os
import re
import subprocess
from pathlib import Path

import pathspec

from dekko.core import languages

# VCS metadata and tool-generated caches. Never first-party source, so
# files under these are ignored silently (no skip-reason entry at
# all) — a coverage note about ``.git/`` would be pure noise.
_NOISE_DIRS = {
    # dekko's own output: its MAP.md pages are generated from the map,
    # and a filesystem walk would otherwise count them as oversized docs.
    ".dekko",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    ".tox",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

# Excluded by default because they're overwhelmingly third-party or
# build output, but occasionally hold real first-party source (e.g. a
# Bazel monorepo's ``third_party/xla``) — worth a coverage note rather
# than silent, unqualified exclusion. See ``_classify``.
_VENDORED_DIRS = {
    "node_modules",
    "target",
    "dist",
    "build",
    "vendor",
    "third_party",
}

# JVM package-naming conventions can put an ordinary directory named
# after a ``_VENDORED_DIRS`` entry (most commonly ``build``, per Spring
# Boot's own ``org.springframework.boot.build`` package) directly
# beneath a language source root — nothing to do with build output.
# Once a ``src/main/<lang>`` or ``src/test/<lang>`` prefix is seen,
# everything beneath it is package path, not a vendored/build-output
# directory, and is exempted from ``_VENDORED_DIRS`` matching. See
# ``_source_root_end``.
_SOURCE_ROOT_LANGS = {"java", "kotlin", "groovy", "scala"}

DEFAULT_EXCLUDE_DIRS = _NOISE_DIRS | _VENDORED_DIRS

GENERATED_PATTERNS = (
    "*.min.js",
    "*.min.css",
    "*_pb2.py",
    "*_pb2_grpc.py",
    "*.pb.go",
    "*.generated.*",
    "*.d.ts",
)

DEFAULT_MAX_FILE_SIZE = 1_000_000

# Prose files the map indexes as doc sections, matched case-insensitively.
# ``.txt`` is left out: in real repos it is mostly CMakeLists.txt,
# requirements files and licenses, none of which have headings.
DOC_EXTENSIONS = (".md", ".mdx", ".rst")

# First line of every MAP.md index ``render_md`` writes; a map written
# with ``--output`` elsewhere is found by it, with its ``map/`` pages.
MAP_HEADING = "# Code Map — "

# Heuristic for vendored/minified files that don't follow a `.min.`
# naming convention (e.g. a vendored `book.js`/`highlight.js` under a
# docs theme directory). Sampled over just the first few dozen lines,
# so the cost is bounded even relative to a full parse; a false
# positive here just means one legitimately dense file goes unmapped,
# versus a false negative polluting every fuzzy-match/search result
# derived from it.
_MINIFIED_SAMPLE_LINES = 50
_MINIFIED_AVG_LINE_LEN = 300

# ``.scm`` is Scheme, and it is also what tree-sitter names its query
# files (``highlights.scm``, ``injections.scm``). A query is a list of
# patterns, so read as Scheme each pattern is a call to ``identifier``,
# ``comment`` or ``string``. An editor's repo can hold over a hundred
# of them. A capture (a closing bracket or quote, an optional
# quantifier, then ``@name``) marks a query; a ``(define`` anywhere
# marks real Scheme, which wins.
_QUERY_EXTENSION = ".scm"
_QUERY_CAPTURE = re.compile(r"[)\]\"][+*?]?\s*@[A-Za-z_]")
_SCHEME_DEFINE = re.compile(r"^\s*\(define", re.MULTILINE)


def _git_files(root: Path) -> list[str] | None:
    """List repo files via git, or ``None`` when not a git repo.

    Args:
        root: Directory to enumerate.

    Returns:
        Repo-relative POSIX paths of tracked and untracked
        (non-ignored) files, or ``None`` if git is unavailable or the
        directory is not inside a work tree.
    """
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.split("\0") if p]


def git_owns(root: Path) -> bool:
    """Whether a git work tree that can read its repository tracks ``root``.

    ``False`` outside any work tree, under a ``.git`` git can't read,
    and in a folder its enclosing repository ignores: git answers
    there for the parent repository, whose commits hold none of the
    folder's files.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", "."],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # 0: ignored, 1: not ignored, 128: no readable repository.
    return proc.returncode == 1


def load_pathspec(path: Path) -> pathspec.PathSpec | None:
    """Build a ``gitwildmatch`` ``PathSpec`` from a file, or ``None``.

    Args:
        path: Path to a gitignore-syntax file.

    Returns:
        The compiled spec, or ``None`` when ``path`` doesn't exist.
    """
    if not path.is_file():
        return None
    return pathspec.PathSpec.from_lines(
        "gitwildmatch",
        path.read_text(encoding="utf-8", errors="replace").splitlines(),
    )


def _load_dekkoignore(root: Path) -> pathspec.PathSpec | None:
    """Load the persistent ``.dekko/.dekkoignore``, if present.

    Read live from disk on every call — not cached, not stamped into
    provenance — so a hand-edit takes effect on the very next
    ``discover()`` call and staleness falls out of the existing
    freshness check's file-set diff.

    Args:
        root: Repository root.

    Returns:
        The compiled spec, or ``None`` when no ``.dekkoignore`` exists.
    """
    # Deferred import: `cache` depends on `mapfile`, which imports this
    # module at load time, so a top-level
    # `from dekko.storage.cache import ...` here would be a circular
    # import. By call time, both modules are fully initialized.
    from dekko.storage.cache import CACHE_DIR, DEKKOIGNORE_FILE

    return load_pathspec(root / CACHE_DIR / DEKKOIGNORE_FILE)


def _walk_files(root: Path) -> list[str]:
    """Walk the tree manually, honoring a root ``.gitignore``.

    Only prunes ``_NOISE_DIRS`` (VCS metadata, tool caches) from the
    walk itself — ``_VENDORED_DIRS`` (``node_modules``, ``vendor``,
    ``third_party``, ...) are still walked into and yielded as
    candidates, so ``_classify`` can see and record them with a
    ``"vendored (<dirname>)"`` reason instead of them vanishing before
    classification ever runs. Pruning both sets here would silently
    reintroduce the "no signal at all" gap this module's vendored-dir
    handling exists to fix, for any repo without a ``.git/`` (the
    ``_git_files`` path has no equivalent pruning step to begin with).
    """
    spec = load_pathspec(root / ".gitignore")
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        dirnames[:] = [d for d in dirnames if d not in _NOISE_DIRS]
        if spec is not None:
            dirnames[:] = [
                d
                for d in dirnames
                if not spec.match_file(_join(rel_dir, d) + "/")
            ]
        for fname in filenames:
            rel = _join(rel_dir, fname)
            if spec is not None and spec.match_file(rel):
                continue
            found.append(rel)
    return found


def list_files(root: Path) -> list[str]:
    """Every candidate file: ``git ls-files``, else a filesystem walk.

    Pass the result as ``candidates`` when one caller runs both
    ``discover`` and ``discover_docs``, so the repo is listed once.
    """
    found = _git_files(root)
    # Git lists nothing for a folder its parent repository ignores (or
    # one whose own ``.git`` git can't read); the folder was asked for
    # by name, so walk it instead.
    return found or _walk_files(root)


def _join(rel_dir: str, name: str) -> str:
    """Join a relative POSIX dir (possibly ``.``) and a name."""
    if rel_dir in ("", "."):
        return name
    return f"{rel_dir}/{name}"


def _in_noise_dir(rel: str) -> bool:
    """Check whether any path component is a silent-exclusion dir."""
    return any(part in _NOISE_DIRS for part in rel.split("/"))


def _source_root_end(parts: list[str]) -> int | None:
    """Index right past a ``src/main|test/<lang>`` prefix, if any.

    Args:
        parts: ``rel.split("/")`` path components (directories and,
            last, the filename).

    Returns:
        The index of the first component *beneath* a recognized JVM
        source root (e.g. ``3`` for ``src/main/java/...``), or
        ``None`` if no such prefix is present anywhere in ``parts``.
    """
    for i in range(len(parts) - 2):
        if (
            parts[i] == "src"
            and parts[i + 1] in ("main", "test")
            and parts[i + 2] in _SOURCE_ROOT_LANGS
        ):
            return i + 3
    return None


def _vendored_dir_hit(rel: str) -> str | None:
    """The first vendored-dir path component in ``rel``, if any.

    Components at or beyond a ``src/main/<lang>``/``src/test/<lang>``
    prefix (see ``_source_root_end``) are exempt — a directory literally
    named ``build`` there is a Java/Kotlin/Groovy/Scala package
    segment (e.g. ``org.springframework.boot.build``), not vendored
    build output.
    """
    parts = rel.split("/")
    root_end = _source_root_end(parts)
    for i, part in enumerate(parts[:-1]):  # last part is the filename
        if root_end is not None and i >= root_end:
            continue
        if part in _VENDORED_DIRS:
            return part
    return None


def find_config_files(
    root: Path,
    basenames: frozenset[str],
    patterns: tuple[str, ...] = (),
) -> list[str]:
    """Find repo-relative config files matching ``basenames`` anywhere
    in the tree, reusing ``discover()``'s own exclude-aware file
    enumeration rather than a second filesystem walk with its own
    exclusion rules.

    Built on the same ``_git_files``/``_walk_files`` pair ``discover()``
    calls, so results already respect a root ``.gitignore`` (via ``git
    ls-files --exclude-standard`` when the root is a git work tree, or
    a manual ``.gitignore``-aware walk otherwise). ``_NOISE_DIRS`` (VCS
    metadata, tool caches) and ``_VENDORED_DIRS`` (``node_modules``,
    ``vendor``, ``third_party``, ...) matches are both dropped here --
    unlike ``discover()``'s own ``_classify``, which records a vendored
    hit as a skip reason for coverage reporting, a config file under
    ``node_modules`` has no equivalent "worth flagging" use case, so it
    is silently excluded rather than returned for the caller to filter.

    Args:
        root: Repository root.
        basenames: Exact filenames to match (e.g. ``{"tsconfig.json",
            "jsconfig.json"}``) -- matched against each candidate's
            final path segment only, not a glob pattern.
        patterns: Basename glob patterns (``tsconfig*.json``) that
            also match.

    Returns:
        Sorted repo-relative POSIX paths of every matching file outside
        a noise/vendored directory.
    """
    candidates = list_files(root)

    found: list[str] = []
    for rel in candidates:
        name = rel.rsplit("/", 1)[-1]
        if name not in basenames and not _matches_any(rel, patterns):
            continue
        if _in_noise_dir(rel) or _vendored_dir_hit(rel):
            continue
        found.append(rel)
    return sorted(found)


def _matches_any(rel: str, patterns: tuple[str, ...]) -> bool:
    """Match the basename against glob patterns."""
    base = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(base, pat) for pat in patterns)


def _looks_minified(path: Path) -> bool:
    """Whether a file's sampled average line length flags it as dense.

    Reads only the first ``_MINIFIED_SAMPLE_LINES`` lines rather than
    the whole file. Returns ``False`` (never skip) on any read error
    or an empty file — this heuristic only ever adds a skip, it never
    overrides another gate.

    Args:
        path: Absolute path to a candidate file that has already
            passed every other classification gate.

    Returns:
        ``True`` when the sampled average line length exceeds
        ``_MINIFIED_AVG_LINE_LEN``.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            lines = list(itertools.islice(f, _MINIFIED_SAMPLE_LINES))
    except OSError:
        return False
    if not lines:
        return False
    avg_len = sum(len(line) for line in lines) / len(lines)
    return avg_len > _MINIFIED_AVG_LINE_LEN


def _looks_like_tree_sitter_query(path: Path) -> bool:
    """Whether a ``.scm`` file holds tree-sitter queries, not Scheme.

    Returns ``False`` (never skip) on a read error, like
    ``_looks_minified``.

    Args:
        path: Absolute path to a ``.scm`` file that has already passed
            the size gate, so reading it whole is bounded.

    Returns:
        ``True`` when the file has a query capture and no ``define``.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    if _QUERY_CAPTURE.search(text) is None:
        return False

    return _SCHEME_DEFINE.search(text) is None


def discover(
    root: Path,
    subpath: str | None = None,
    excludes: tuple[str, ...] = (),
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
    candidates: list[str] | None = None,
    *,
    follow_symlinks: bool = False,
    known_stat: dict[str, list[int]] | None = None,
    stat_out: dict[str, list[int]] | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Find all mappable source files under a root directory.

    Args:
        root: Repository root.
        subpath: Optional repo-relative prefix to restrict the map to.
        excludes: Extra glob patterns (matched against basenames and
            full relative paths) to skip.
        max_file_size: Files larger than this many bytes are skipped.
        candidates: Explicit repo-relative paths to classify, bypassing
            this function's own tracked-file discovery (``git
            ls-files``, falling back to a bare filesystem walk). Used
            when the caller already knows the exact file set — e.g. a
            ``git archive`` extraction of a historical rev, where
            ``root`` has no ``.git/`` of its own and the fallback walk
            can't distinguish tracked from untracked paths against a
            ``.gitignore`` pattern (see ``diff.snapshot``'s
            ``candidates`` parameter).
        follow_symlinks: When ``False`` (the default), a symlinked
            source file is skipped (reason ``"symlink"``) rather than
            indexed under its own path — indexing it would parse the
            symlink target's content a second time, producing a
            phantom duplicate of every symbol the target defines. Set
            ``True`` to restore indexing symlinked files as-is.
        known_stat: ``[mtime_ns, size]`` per path from the map being
            checked. A candidate that passes every path-based gate and
            still has its recorded signature is ``"ok"`` without the
            size check or a content read: the map admitted that file
            with that content, and the freshness check already trusts
            the same signature to skip re-hashing. ``dekko map`` never
            passes it.
        stat_out: When given, filled with the ``[mtime_ns, size]`` read
            for each candidate that reached the size gate, so a caller
            can reuse it instead of a second ``stat``.

    Returns:
        A pair ``(files, skipped)``: sorted repo-relative paths to
        map, and ``(path, reason)`` pairs for files that were skipped
        — including files in a confirmed-unsupported language (reason
        ``"no parser (<language>)"``, see ``languages.KNOWN_UNSUPPORTED``),
        build scripts (reason ``"build script (<language>)"``, see
        ``languages.BUILD_SCRIPTS``), ``.scm`` files that hold
        tree-sitter queries rather than Scheme (reason
        ``"tree-sitter query"``),
        files under a default-excluded directory that sometimes holds
        first-party code (reason ``"vendored (<dirname>)"``, see
        ``_VENDORED_DIRS`` — distinct from the purely-silent VCS/cache
        dirs in ``_NOISE_DIRS``, which are never recorded here at
        all), files matched by the persistent
        ``.dekko/.dekkoignore`` (reason ``"ignored"``, distinct from
        ``"excluded"`` — see ``_classify``), and symlinked files
        (reason ``"symlink"``, see ``follow_symlinks`` above).
        Extensions dekko simply doesn't recognize at all (non-code
        files) are still omitted with no entry here.
    """
    if candidates is None:
        candidates = list_files(root)

    prefix = None
    if subpath:
        prefix = Path(subpath).as_posix().strip("/")

    ignore_spec = _load_dekkoignore(root)

    files: list[str] = []
    skipped: list[tuple[str, str]] = []
    for rel in sorted(set(candidates)):
        verdict = _classify(
            root,
            rel,
            prefix,
            excludes,
            ignore_spec,
            max_file_size,
            follow_symlinks,
            known_stat=known_stat,
            stat_out=stat_out,
        )
        if verdict is None:
            continue
        if verdict == "ok":
            files.append(rel)
        else:
            skipped.append((rel, verdict))
    return files, skipped


def discover_docs(
    root: Path,
    subpath: str | None = None,
    excludes: tuple[str, ...] = (),
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
    candidates: list[str] | None = None,
    *,
    follow_symlinks: bool = False,
) -> list[str]:
    """Find the Markdown and reStructuredText files a map indexes.

    Same candidates and path gates as ``discover`` (subpath, noise and
    vendored dirs, symlinks, generated patterns, ``--exclude``,
    ``.dekkoignore``) plus the size cap, so a doc and the code beside
    it are in or out together. Docs get no content gate: the minified
    and tree-sitter-query checks are about code. A doc that fails a
    gate is dropped without a skip reason, as docs always were.

    Args:
        root: Repository root.
        subpath: Optional repo-relative prefix to restrict to.
        excludes: Extra glob patterns to skip.
        max_file_size: Docs larger than this many bytes are skipped.
        candidates: Explicit repo-relative paths, as for ``discover``.
        follow_symlinks: As for ``discover``.

    Returns:
        Sorted repo-relative doc paths.
    """
    if candidates is None:
        candidates = list_files(root)
    prefix = Path(subpath).as_posix().strip("/") if subpath else None
    ignore_spec = _load_dekkoignore(root)

    docs: list[str] = []
    for rel in sorted(set(candidates)):
        if not rel.lower().endswith(DOC_EXTENSIONS):
            continue
        verdict = _path_verdict(
            root, rel, prefix, excludes, ignore_spec, follow_symlinks
        )
        if verdict == "ok" and _within_size(root / rel, max_file_size):
            docs.append(rel)
    return _without_generated_maps(root, docs)


def _without_generated_maps(root: Path, docs: list[str]) -> list[str]:
    """Drop dekko's own MAP.md indexes and their ``map/`` shard pages."""
    generated = [
        rel
        for rel in docs
        if rel.rsplit("/", 1)[-1] == "MAP.md" and _is_map_index(root / rel)
    ]
    shard_dirs = tuple(
        (rel.rsplit("/", 1)[0] + "/map/" if "/" in rel else "map/")
        for rel in generated
    )
    return [
        rel
        for rel in docs
        if rel not in generated and not rel.startswith(shard_dirs)
    ]


def _is_map_index(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(len(MAP_HEADING.encode()))
    except OSError:
        return False
    return head == MAP_HEADING.encode()


def _within_size(path: Path, max_file_size: int) -> bool:
    """Whether a file exists and is no larger than the cap."""
    try:
        return path.stat().st_size <= max_file_size
    except OSError:
        return False


def _is_symlink(root: Path, rel: str) -> bool:
    """Whether the candidate path itself is a symlink.

    Only the leaf path needs checking -- a symlinked *directory* never
    produces file candidates through either discovery path (os.walk's
    default followlinks=False, and git's own symlink-blob
    representation for a tracked directory symlink), so there is no
    intermediate path component to check.
    """
    try:
        return (root / rel).is_symlink()
    except OSError:
        return False


def _classify(
    root: Path,
    rel: str,
    prefix: str | None,
    excludes: tuple[str, ...],
    ignore_spec: pathspec.PathSpec | None,
    max_file_size: int,
    follow_symlinks: bool = False,
    *,
    known_stat: dict[str, list[int]] | None = None,
    stat_out: dict[str, list[int]] | None = None,
) -> str | None:
    """Categorize one candidate path.

    ``known_stat``/``stat_out`` are ``discover``'s.

    Returns:
        ``"ok"`` to map the file, ``None`` to ignore it silently, or
        a skip reason to report.
    """
    verdict = _path_verdict(
        root, rel, prefix, excludes, ignore_spec, follow_symlinks
    )
    if verdict != "ok":
        return verdict
    if not languages.is_supported(rel):
        if rel.lower().endswith(DOC_EXTENSIONS) and not _within_size(
            root / rel, max_file_size
        ):
            # Docs are indexed beside code, so a doc the size cap drops
            # is reported with the code the cap drops.
            return "too large"
        return _unindexed_verdict(rel)
    return _size_and_content_gate(
        root, rel, max_file_size, known_stat=known_stat, stat_out=stat_out
    )


def _path_verdict(
    root: Path,
    rel: str,
    prefix: str | None,
    excludes: tuple[str, ...],
    ignore_spec: pathspec.PathSpec | None,
    follow_symlinks: bool,
) -> str | None:
    """The gates that judge a candidate by its path alone.

    Shared by code and doc discovery so both honor the same subpath,
    noise and vendored dirs, symlink rule, generated patterns,
    ``--exclude`` globs and ``.dekkoignore``.

    Returns:
        ``"ok"`` when every path gate passes, ``None`` to ignore the
        file silently, or a skip reason to report.
    """
    if prefix and not (rel == prefix or rel.startswith(prefix + "/")):
        return None
    if _in_noise_dir(rel):
        return None
    vendored = _vendored_dir_hit(rel)
    if vendored:
        # Unlike a noise dir, this is recorded (not just dropped) —
        # `mapfile._vendored_summary` aggregates it into a coverage
        # note, since a default-excluded dir occasionally holds real
        # first-party code (see this function's module docstring
        # note on `_VENDORED_DIRS`).
        return f"vendored ({vendored})"
    if not follow_symlinks and _is_symlink(root, rel):
        return "symlink"
    if _matches_any(rel, GENERATED_PATTERNS):
        return "generated"
    if _matches_any(rel, excludes) or any(
        fnmatch.fnmatch(rel, pat) for pat in excludes
    ):
        return "excluded"
    if ignore_spec is not None and ignore_spec.match_file(rel):
        # Distinct from "excluded": a different matching engine
        # (gitwildmatch vs. fnmatch) and a different source (the
        # committed .dekko/.dekkoignore vs. this run's CLI flags), so
        # a user debugging a vanished file knows where to look.
        return "ignored"
    return "ok"


def _unindexed_verdict(rel: str) -> str | None:
    """The skip reason for a file no registered language handles.

    Args:
        rel: Repo-relative candidate path.

    Returns:
        ``"build script (<language>)"`` for a build script,
        ``"no parser (<language>)"`` for a confirmed-unsupported
        language, or ``None`` for an extension dekko doesn't recognize
        at all (non-code files, ignored without an entry).
    """
    script = languages.build_script_language(rel)
    if script is not None:
        return f"build script ({script})"

    unsupported = languages.known_unsupported_language(rel)
    return f"no parser ({unsupported})" if unsupported else None


def _size_and_content_gate(
    root: Path,
    rel: str,
    max_file_size: int,
    *,
    known_stat: dict[str, list[int]] | None = None,
    stat_out: dict[str, list[int]] | None = None,
) -> str | None:
    """Final classification gate: file size, then what the file holds.

    Only reached for a candidate that already passed every path-based
    gate (noise/vendored dirs, generated-name patterns, excludes,
    dekkoignore, and language support) — i.e. it's about to be marked
    ``"ok"`` unless it trips one of these checks. Split out of
    ``_classify`` to keep that function's branch count under the
    project's complexity cap.

    Args:
        root: Repository root.
        rel: Repo-relative candidate path.
        max_file_size: Files larger than this many bytes are skipped.
        known_stat: See ``discover``; a matching signature is ``"ok"``.
        stat_out: See ``discover``.

    Returns:
        ``"too large"``, ``"generated"`` (minified-content heuristic),
        ``"tree-sitter query"`` (a ``.scm`` file that is not Scheme),
        ``"ok"``, or ``None`` when the file can't be stat'd.
    """
    try:
        st = (root / rel).stat()
    except OSError:
        return None
    sig = [st.st_mtime_ns, st.st_size]
    if stat_out is not None:
        stat_out[rel] = sig
    if known_stat is not None and known_stat.get(rel) == sig:
        return "ok"
    if st.st_size > max_file_size:
        return "too large"
    if _looks_minified(root / rel):
        return "generated"
    if rel.lower().endswith(_QUERY_EXTENSION):
        if _looks_like_tree_sitter_query(root / rel):
            return "tree-sitter query"

    return "ok"
