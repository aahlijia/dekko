"""Select the tests impacted by a change.

``dekko affected [REV]`` diffs the working tree against a git rev, then
reports which test files a runner should exercise. Two independent
kinds of evidence are combined:

1. **Call edges** — reverse-BFS the call graph from every added/changed
   symbol; any test symbol reached is impacted, labelled ``direct``
   (reached in one hop) or ``transitive`` (further away).
2. **Imports** (always on) — any test file whose imports resolve to a
   changed *file* is impacted, labelled ``import``. This catches tests
   that touch changed code through fixtures, references, or deleted
   symbols, where no static call edge survives.

Only test *files* are reported: test directories and test filename
patterns (``classify.is_test_file``), plus Rust source files holding
code compiled only under ``cargo test`` (an inline ``#[cfg(test)] mod
tests``, or a whole file declared ``#[cfg(test)] mod x;``), which is
where most Rust unit tests live. Test-support code under a
``testing/`` directory (mocks, matchers, fixtures, generators) is test
code for ``--no-tests``/``unused`` purposes but is not something a
runner executes, so reaching it is not an impacted test; the walk
still passes through it to any test file beyond.

The walk follows resolved calls only. A test calling changed code
through a call the resolver couldn't pin to one target
(``handler.createMessage()`` with nine same-named definitions) is a
*possible* impact: counted and named in a note, listed by
``--possible``, never mixed into the impacted list, the runner hint or
the exit code. Following those calls instead reaches most of a large
test suite.

Static analysis cannot see fixture injection, parametrization, or
dynamic dispatch, so the report is a set of strong leads — run them,
don't treat the absence of a test as proof it is unaffected.
"""

import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from dekko import repo_ops
from dekko.analysis import diff
from dekko.render import mapfile
from dekko.classify import is_test_file, is_test_path
from dekko.core.model import Import, Symbol
from dekko.textutil import fit_to_budget, signature
from dekko.core.resolver import _module_matches

EXIT_NONE = 0
EXIT_IMPACTED = 1
EXIT_ERROR = 2

# Evidence tiers, strongest first.
_TIERS = ("direct", "transitive", "import")

# Mirrors workset.DEFAULT_BUDGET: without a cap, a single large-repo
# commit can render an unbounded report (~124K tokens for one
# tensorflow commit) — a sane default keeps `affected` cheap
# by default like every other read command, while `--budget 0` (read
# as no cap by `textutil.fit_to_budget`) still opts back out.
DEFAULT_BUDGET = 6000


@dataclass
class TestImpact:
    """One impacted test file and why it is impacted.

    Attributes:
        path: Repo-relative path of the test file.
        tier: Strongest evidence — ``direct``, ``transitive``, or
            ``import``.
        symbols: Impacted test symbols reached through call edges
            (empty when the only evidence is an import).
    """

    path: str
    tier: str
    symbols: list[Symbol] = field(default_factory=list)


@dataclass
class PossibleImpact:
    """A test file that calls reached code through an unresolved call.

    Attributes:
        path: Repo-relative path of the test file.
        name: The ambiguous call's name; when the file makes several
            such calls, the strongest (see ``shared_dirs``).
        candidates: How many repo symbols share ``name``.
        shared_dirs: Leading directories the test file shares with the
            reached symbol that call may target. Tests usually sit
            beside the code they test, so this ranks before
            ``candidates``.
        callers: Test caller ids in the file making such calls.
    """

    path: str
    name: str
    candidates: int
    shared_dirs: int = 0
    callers: list[str] = field(default_factory=list)

    def rank(self) -> tuple[int, int, str]:
        """Sort key, strongest first: nearest, then fewest candidates."""
        return (-self.shared_dirs, self.candidates, self.name)


def _shared_dirs(a: str, b: str) -> int:
    """How many leading directory components two repo paths share."""
    shared = 0
    for x, y in zip(a.split("/")[:-1], b.split("/")[:-1]):
        if x != y:
            break
        shared += 1
    return shared


def _changed_for_calls(result: diff.DiffResult) -> set[str]:
    """Symbol ids present in the new tree (added + changed)."""
    return {d.symbol.id for d in result.added + result.changed}


def _changed_files(result: diff.DiffResult) -> set[str]:
    """Every file touched by the diff (added, changed, or removed)."""
    deltas = result.added + result.changed + result.removed
    return {d.symbol.path for d in deltas}


def _reverse_hops(
    seed_ids: set[str], callers: dict[str, list[str]]
) -> dict[str, int]:
    """Minimum reverse-call distance from any seed to each reachable id.

    Seeds are distance 0; their direct callers 1, and so on. Module-level
    caller ids (``path::<module>``) are included so a test module's
    top-level call still registers.
    """
    dist = dict.fromkeys(seed_ids, 0)
    frontier = list(seed_ids)
    hop = 0
    while frontier:
        hop += 1
        nxt: list[str] = []
        for sid in frontier:
            for caller in callers.get(sid, []):
                if caller in dist:
                    continue
                dist[caller] = hop
                nxt.append(caller)
        frontier = nxt
    return dist


def _id_path(sym_id: str) -> str:
    """Repo-relative file path embedded in a symbol or module id."""
    return sym_id.split("::", 1)[0]


def _is_test_unit(sym_id: str, symbols: dict[str, Symbol]) -> bool:
    """Whether a symbol or module id lives in a file a runner executes.

    A test file by path, or a symbol flagged as test code whose path is
    *not* test code. The second case is Rust's ``cfg(test)`` scope (the
    only source of ``Symbol.test`` besides the path): the file is
    ordinary source that ``cargo test`` compiles tests from. Path-based
    test-support code (``testing/``) passes ``is_test_path`` and so
    stays excluded.
    """
    path = _id_path(sym_id)
    if is_test_file(path):
        return True
    sym = symbols.get(sym_id)
    return sym is not None and sym.test and not is_test_path(path)


def _call_impacts(
    seed_ids: set[str],
    callers: dict[str, list[str]],
    symbols: dict[str, Symbol],
) -> dict[str, TestImpact]:
    """Test files reached from seed symbols through call edges.

    Args:
        seed_ids: Symbol ids to walk back from (added/changed, or a
            single symbol for ``workset``'s symbol seed).
        callers: Symbol id → caller ids (a snapshot's or the index's).
        symbols: Symbol id → symbol, for tagging impacted test symbols.
    """
    dist = _reverse_hops(seed_ids, callers)
    impacts: dict[str, TestImpact] = {}
    for sym_id, hop in dist.items():
        if not _is_test_unit(sym_id, symbols):
            continue
        path = _id_path(sym_id)
        tier = "direct" if hop <= 1 else "transitive"
        impact = impacts.get(path)
        if impact is None:
            impact = TestImpact(path=path, tier=tier)
            impacts[path] = impact
        elif _TIERS.index(tier) < _TIERS.index(impact.tier):
            impact.tier = tier
        sym = symbols.get(sym_id)
        if sym is not None and sym.test:
            impact.symbols.append(sym)
    return impacts


def _possible_impacts(
    seed_ids: set[str],
    callers: dict[str, list[str]],
    ambiguous_in: dict[str, list[tuple[str, str]]],
    symbols: dict[str, Symbol],
    confirmed: set[str],
) -> list[PossibleImpact]:
    """Test files calling reached code through an unresolved call.

    Walks the resolved callers back from the seeds, then takes one
    step through ``ambiguous_in``: a test caller whose ambiguous call
    names a reached symbol. Only that one step, and only into test
    code: walking ambiguous edges further reaches most of a large
    suite. Files already in ``confirmed`` are skipped.

    Returns:
        One entry per file, strongest first (``PossibleImpact.rank``),
        then by path.
    """
    found: dict[str, PossibleImpact] = {}
    counts: Counter[str] | None = None
    for sym_id in _reverse_hops(seed_ids, callers):
        for caller, name in ambiguous_in.get(sym_id, ()):
            path = _id_path(caller)
            if path in confirmed or not _is_test_unit(caller, symbols):
                continue
            if counts is None:
                counts = Counter(s.name for s in symbols.values())
            here = PossibleImpact(
                path=path,
                name=name,
                candidates=counts[name],
                shared_dirs=_shared_dirs(path, _id_path(sym_id)),
            )
            hit = found.setdefault(path, here)
            if here.rank() < hit.rank():
                hit.name = here.name
                hit.candidates = here.candidates
                hit.shared_dirs = here.shared_dirs
            if caller not in hit.callers:
                hit.callers.append(caller)
    return sorted(found.values(), key=lambda p: (p.rank(), p.path))


def possible_from_diff(
    result: diff.DiffResult,
    new: diff.Snapshot,
    impacts: list[TestImpact],
) -> list[PossibleImpact]:
    """``analyze()``'s possible impacts: tests past an unresolved call.

    Args:
        result: The diff between the rev and the working tree.
        new: Snapshot of the working tree.
        impacts: ``analyze()``'s confirmed impacts, never repeated.
    """
    return _possible_impacts(
        _changed_for_calls(result),
        new.callers,
        new.ambiguous_in,
        new.symbols,
        {i.path for i in impacts},
    )


def possible_from_symbol(
    index: mapfile.MapIndex,
    seed_ids: set[str],
    impacts: list[TestImpact],
) -> list[PossibleImpact]:
    """``impacts_from_symbol()``'s possible impacts, for a symbol seed."""
    return _possible_impacts(
        seed_ids,
        index.calls_in,
        index.ambiguous_in,
        index.symbols_by_id,
        {i.path for i in impacts},
    )


def possible_note(possible: list[PossibleImpact]) -> str | None:
    """The always-on one-line disclosure for possible impacts, or ``None``.

    Names the strongest lead (nearest the code it may reach, then fewest
    same-named candidates) so the note points somewhere instead of
    saying "might be incomplete".
    """
    if not possible:
        return None
    top = possible[0]
    return (
        f"note: {len(possible)} more test file(s) call changed code "
        "through a call dekko couldn't resolve to one target "
        f"(strongest: {top.path} -> {top.name}, {top.candidates} "
        "candidates); they may be impacted. --possible lists them."
    )


def _possible_json(p: PossibleImpact) -> dict:
    """Structured rendering of one possible impact."""
    return {
        "path": p.path,
        "via": p.name,
        "candidates": p.candidates,
        "shared_dirs": p.shared_dirs,
        "callers": p.callers,
    }


def _possible_row(p: PossibleImpact) -> str:
    """One possible impact's text row."""
    return f"  {p.path}  via {p.name} ({p.candidates} candidates)"


def _finalize(impacts: dict[str, TestImpact]) -> list[TestImpact]:
    """Order each file's symbols, then files strongest-evidence first."""
    for impact in impacts.values():
        impact.symbols.sort(key=lambda s: s.start_line)
    return sorted(
        impacts.values(), key=lambda i: (_TIERS.index(i.tier), i.path)
    )


def _import_hits(
    imports_by_path: dict[str, list[Import]], changed_files: set[str]
) -> set[str]:
    """Test files whose imports resolve to any changed file."""
    hits: set[str] = set()
    for path, imports in imports_by_path.items():
        if not is_test_file(path):
            continue
        for imp in imports:
            if any(_module_matches(imp.source, cf) for cf in changed_files):
                hits.add(path)
                break
    return hits


def analyze(result: diff.DiffResult, new: diff.Snapshot) -> list[TestImpact]:
    """Combine call-edge and import evidence into impacted test files.

    Args:
        result: The diff between the rev and the working tree.
        new: Snapshot of the working tree (symbols, callers, imports).

    Returns:
        Impacted test files, strongest evidence first then by path.
    """
    impacts = _call_impacts(
        _changed_for_calls(result), new.callers, new.symbols
    )
    for path in _import_hits(new.imports, _changed_files(result)):
        if path not in impacts:
            impacts[path] = TestImpact(path=path, tier="import")
    return _finalize(impacts)


def impacts_from_symbol(
    index: mapfile.MapIndex, seed_ids: set[str]
) -> list[TestImpact]:
    """Call-edge and same-file-import impacts for a static symbol seed.

    Used by ``workset``'s symbol seed: walks the index's call graph back
    from ``seed_ids`` and reports the test files reached, same as
    ``analyze()``'s call-edge tier. Also includes an import-tier
    fallback for test files that import/``#include`` a seed symbol's own
    file — the same evidence ``analyze()``'s ``_import_hits`` uses for a
    diff's changed-file set, narrowed here to the seed symbols' files.
    This closes a real false-negative for languages (C++ in particular)
    whose whole-file-include model leaves same-named cross-file calls
    unresolved as ``ambiguous`` in the resolver, never reaching
    ``calls_in`` at all.
    It is narrower than ``analyze()``'s tier (a whole diff's changed
    files vs. one seed's own file), since a bare symbol seed has no
    diff to draw a broader changed-file set from.
    """
    impacts = _call_impacts(seed_ids, index.calls_in, index.symbols_by_id)
    seed_files = {
        sym.path
        for sid in seed_ids
        if (sym := index.symbols_by_id.get(sid)) is not None
    }
    for path in _import_hits(index.imports_by_path, seed_files):
        if path not in impacts:
            impacts[path] = TestImpact(path=path, tier="import")
    return _finalize(impacts)


def _impact_json(impact: TestImpact) -> dict:
    """Structured rendering of one impacted test file."""
    return {
        "path": impact.path,
        "tier": impact.tier,
        "symbols": [
            {"id": s.id, "line": s.start_line, "signature": signature(s)}
            for s in impact.symbols
        ],
    }


def _impact_rows(impacts: list[TestImpact], limit: int) -> list[str]:
    """Flatten impacted files and their symbols into display rows.

    File-header rows and symbol rows share one list so a token budget
    can trim from the weakest-tier end (impacts are strongest first).
    """
    rows: list[str] = []
    for impact in impacts:
        rows.append(f"  [{impact.tier}] {impact.path}")
        rows.extend(
            f"      {sym.start_line}  {signature(sym)}"
            for sym in impact.symbols[:limit]
        )
        extra = len(impact.symbols) - limit
        if extra > 0:
            rows.append(f"      ... and {extra} more")
    return rows


def render(
    impacts: list[TestImpact],
    rev: str,
    as_json: bool,
    limit: int,
    root: Path,
    budget: int | None = None,
    provenance: dict | None = None,
    possible: list[PossibleImpact] | None = None,
    show_possible: bool = False,
    changed: tuple[int, int] | None = None,
    changed_docs: list[str] | None = None,
) -> None:
    """Emit the impacted-test report as text or JSON.

    ``changed`` is ``(files, symbols)`` changed since ``rev``, and
    ``changed_docs`` the docs changed since it, when known, so an empty
    answer can say whether anything changed at all.

    ``possible`` (see ``_possible_impacts``) is always counted, in a
    note line (text) or ``possible_total``/``possible_example`` (JSON),
    and listed only when ``show_possible`` is set, budgeted on its own
    so it can't displace the confirmed list.

    ``provenance`` (a map's provenance dict, see ``mapfile.load_map``)
    qualifies the report with the same "some files weren't mapped"
    caveat ``query``'s not-found replies already carry — a "no
    impacted tests" result on a diff that touched only
    vendored-excluded or unparseable files (e.g. tensorflow's
    ``third_party/xla``) would otherwise read identically to a
    genuinely safe change. Omitted (``None``) by default so existing
    callers that don't have a provenance dict handy are unaffected.
    """
    coverage = mapfile.format_unsupported(provenance)
    possible = possible or []
    if as_json:
        _render_json(
            impacts,
            rev,
            root,
            budget,
            coverage,
            possible,
            show_possible,
            changed,
            changed_docs,
        )
        return
    if not impacts:
        print(_no_impact_headline(rev, len(possible), changed, changed_docs))
        if coverage:
            print(
                f"  note: {coverage} — this answer may be incomplete",
                file=sys.stderr,
            )
    else:
        header = f"dekko: {len(impacts)} impacted test files vs {rev[:12]}"
        rows = _impact_rows(impacts, limit)
        kept, meter = fit_to_budget(rows, budget, None, prefix=header)
        print(header)
        for row in kept:
            print(row)
        hint = _test_hint(impacts, root, hint_path_cap(budget))
        if hint:
            print(f"\n{hint}")
        print(meter.footer())
    _print_possible(possible, show_possible, budget)


def _no_impact_headline(
    rev: str,
    possible: int,
    changed: tuple[int, int] | None,
    changed_docs: list[str] | None = None,
) -> str:
    """The first line of an answer with no certain impacted test.

    "no impacted tests" alone read as "safe" when tests may call the
    changed code through an ambiguous call, and as "nothing changed"
    when a file or a doc changed but no symbol did.
    """
    if possible:
        return (
            f"dekko: no certain impacted tests vs {rev[:12]}; {possible} "
            "possible ('--possible' lists them)"
        )
    line = f"dekko: no impacted tests vs {rev[:12]}"
    note = (
        diff.unchanged_note(changed[0], changed_docs or [])
        if changed is not None and not changed[1]
        else None
    )

    return f"{line}; {note}" if note else line


def _render_json(
    impacts: list[TestImpact],
    rev: str,
    root: Path,
    budget: int | None,
    coverage: str | None,
    possible: list[PossibleImpact],
    show_possible: bool,
    changed: tuple[int, int] | None = None,
    changed_docs: list[str] | None = None,
) -> None:
    """``render``'s JSON form."""
    entries = [_impact_json(i) for i in impacts]
    serialized = [json.dumps(e) for e in entries]
    kept_ser, meter = fit_to_budget(serialized, budget, None)
    doc = {
        "rev": rev,
        "impacted": entries[: len(kept_ser)],
        "command": _test_hint(impacts, root, hint_path_cap(budget)),
        "meta": meter.as_dict(),
        "possible_total": len(possible),
        "possible_example": (
            _possible_json(possible[0]) if possible else None
        ),
    }
    if show_possible:
        rows = [_possible_json(p) for p in possible]
        kept_rows, possible_meter = fit_to_budget(
            [json.dumps(r) for r in rows], budget, None
        )
        doc["possible"] = rows[: len(kept_rows)]
        doc["possible_meta"] = possible_meter.as_dict()
    if coverage:
        doc["coverage_warning"] = coverage
    if changed is not None:
        doc["changed_files"], doc["changed_symbols"] = changed
    if changed_docs is not None:
        doc["changed_docs"] = changed_docs
    print(json.dumps(doc, indent=2))


def _print_possible(
    possible: list[PossibleImpact], show: bool, budget: int | None
) -> None:
    """The possible-impact note, and with ``show`` its own listing."""
    note = possible_note(possible)
    if note is None:
        return
    if not show:
        print(note)
        return
    header = (
        f"possible: {len(possible)} test file(s) call changed code "
        "through a call dekko couldn't resolve to one target (nearest "
        "the changed code first, then fewest same-named candidates). "
        "Not in the list above or the runner hint; check before "
        "trusting it."
    )
    kept, meter = fit_to_budget(
        [_possible_row(p) for p in possible], budget, None, prefix=header
    )
    print()
    print(header)
    for row in kept:
        print(row)
    if meter.omitted:
        print(f"  {meter.footer()}")


# Cap on how many paths a "ready to paste" test-runner invocation
# embeds per language group. Without this, the hint is unbounded
# regardless of budget — a real ~1,500-impact repo embedded every path
# in this one line, blowing a workset budget 3.6x over its stated
# cap. A command holding hundreds/thousands of paths also
# stops being "ready to paste" long before it stops being technically
# valid. ``--budget 0`` lifts it: with no budget to blow, the runner
# line lists every impacted path.
_MAX_HINT_PATHS = 20

# Extensions grouped by their (confidently known, static) test runner.
# Extensions not covered here get no hint line at all — silence beats
# a wrong guess, matching the existing "no impacts -> empty string"
# contract.
# Several extensions share one runner (``.ts``/``.tsx``, ``.java``/
# ``.kt``), so paths group by family: one family, one hint line.
_RUNNER_FAMILIES = {
    "py": (".py",),
    "rust": (".rs",),
    "go": (".go",),
    "js": (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"),
    "jvm": (".java", ".kt", ".kts", ".groovy"),
}
_FAMILY_OF_EXT = {
    ext: family for family, exts in _RUNNER_FAMILIES.items() for ext in exts
}

# Lockfile -> package-manager test invocation, strongest signal first.
_JS_LOCKFILE_RUNNERS = (
    ("bun.lock", "bun run test"),
    ("bun.lockb", "bun run test"),
    ("pnpm-lock.yaml", "pnpm test"),
    ("yarn.lock", "yarn test"),
)


def hint_path_cap(budget: int | None) -> int | None:
    """How many paths a runner hint may embed under ``budget``.

    ``0`` is the documented "no cap" budget, so the hint lists every
    impacted path; any other budget (or none) keeps
    ``_MAX_HINT_PATHS``.
    """
    return None if budget == 0 else _MAX_HINT_PATHS


def _cap_paths(
    paths: list[str],
    max_paths: int | None,
) -> tuple[list[str], int]:
    """Cap a path list at ``max_paths`` (``None``: no cap).

    Returns:
        The shown paths and how many were left out.
    """
    if max_paths is None or len(paths) <= max_paths:
        return paths, 0
    return paths[:max_paths], len(paths) - max_paths


def _py_hint(paths: list[str], max_paths: int | None) -> str:
    """A ready-to-paste ``pytest`` invocation for impacted ``.py`` files."""
    shown, extra = _cap_paths(paths, max_paths)
    hint = "pytest " + " ".join(shown)
    if extra:
        hint += (
            f"  # +{extra} more impacted test files not shown;"
            " --budget 0 lists all"
        )
    return hint


def _named_hint(
    command: str,
    paths: list[str],
    max_paths: int | None,
) -> str:
    """A whole-suite runner invocation, with impacted paths as a comment.

    Used for runners (``cargo test``, ``go test ./...``) that don't
    accept arbitrary source paths the way ``pytest`` does.
    """
    shown, extra = _cap_paths(paths, max_paths)
    names = ", ".join(shown)
    if extra:
        names += f", +{extra} more (--budget 0 lists all)"
    return f"{command}  # impacted: {names}"


def _js_hint(root: Path) -> str:
    """The repo's own declared JS/TS test command, or empty if unknown.

    Reads ``package.json``'s ``scripts.test`` as a presence check (a
    declared test script at all) rather than embedding its text, then
    picks the matching package-manager invocation from the strongest
    lockfile signal at ``root`` — this is what actually runs whatever
    ``scripts.test`` says, correctly, for the package manager the repo
    uses (``bun test``, `vitest`, etc. are invoked *through* it).
    """
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(pkg, dict) or not pkg.get("scripts", {}).get("test"):
        return ""
    for lockfile, command in _JS_LOCKFILE_RUNNERS:
        if (root / lockfile).is_file():
            return command
    return "npm test"


def _jvm_hint(root: Path) -> str:
    """A Gradle/Maven test invocation, or empty when neither is present."""
    if (root / "gradlew").is_file():
        return "./gradlew test"
    if (root / "pom.xml").is_file():
        return "mvn test"
    return ""


def _group_hint(
    family: str,
    paths: list[str],
    root: Path,
    max_paths: int | None,
) -> str:
    """One runner family's hint, or empty when none applies."""
    if family == "py":
        return _py_hint(paths, max_paths)
    if family == "rust":
        return _named_hint("cargo test", paths, max_paths)
    if family == "go":
        return _named_hint("go test ./...", paths, max_paths)
    if family == "js":
        return _js_hint(root)
    if family == "jvm":
        return _jvm_hint(root)
    return ""


def _test_hint(
    impacts: list[TestImpact],
    root: Path,
    max_paths: int | None = _MAX_HINT_PATHS,
) -> str:
    """Ready-to-paste test-runner invocation(s), one per runner family.

    Impacted files are grouped by runner family (every JS/TS extension
    is one family, every JVM extension another), in first-seen order,
    so a runner shared across extensions prints once; each group with a
    confidently known, static runner gets its own hint line — ``pytest``
    for Python (byte-identical to the historical Python-only behavior),
    ``cargo test``/``go test ./...`` for Rust/Go, the repo's own
    declared ``package.json`` test script (run through the strongest
    lockfile-inferred package manager) for JS/TS, and a Gradle/Maven
    invocation for JVM languages. A group with no confident mapping is
    silently omitted, same as today's "no impacts -> empty string"
    contract. Each group is capped at ``max_paths`` paths
    independently (``None``: uncapped, see ``hint_path_cap``).
    """
    if not impacts:
        return ""
    groups: dict[str, list[str]] = {}
    for impact in impacts:
        family = _FAMILY_OF_EXT.get(Path(impact.path).suffix)
        if family is not None:
            groups.setdefault(family, []).append(impact.path)

    hints = [
        hint
        for family, paths in groups.items()
        if (hint := _group_hint(family, paths, root, max_paths))
    ]
    return "\n".join(hints)


def changes(
    root: Path,
    rev: str | None,
    index: mapfile.MapIndex | None = None,
    jobs: int = 1,
    persist: bool = False,
) -> tuple[list[TestImpact], diff.DiffResult, diff.Snapshot, str, dict] | None:
    """Impacted tests plus the underlying diff for worktree-vs-rev.

    Maps the working tree and the sources at ``rev``, diffs them, and
    runs :func:`analyze`. Shared by ``affected`` (which keeps only the
    impacts) and ``workset`` (which also needs the diff for its touched
    symbols).

    Args:
        root: Repository root (its working tree is the new side).
        rev: Git rev for the old side, or ``None`` to derive a default.
        index: An already-loaded current-tree index, if the caller has
            one (e.g. ``workset.seed_from_rev``, which loads its own
            index before calling here). Avoids a second, redundant
            ``mapfile.load_map`` for the same map.json. ``None``
            (``affected.run``) goes through
            ``repo_ops.load_current_side``, which parses map.json only
            when it is fresh.
        jobs: Resolved worker count passed through to
            ``diff.old_snapshot``/``diff.snapshot_new_side`` — see
            ``diff.snapshot``. This is the dominant cost on a
            first-touch/cold-rev-cache call, a separate code path
            ``dekko map --full``'s own ``--jobs`` fix never reached.
        persist: Write a stale map's in-memory re-map as the map; see
            ``diff.snapshot_pair``.

    Returns:
        ``(impacts, result, new, target_rev, provenance)``, or ``None``
        when the rev cannot be exported (the explanatory message is
        printed to stderr before returning). ``provenance`` is the
        current map's provenance dict (possibly empty), so callers can
        qualify a "no impacted tests" result the way ``affected.run``
        does — see ``render``.
    """
    if index is None:
        current = repo_ops.load_current_side(root)
    else:
        current = repo_ops.current_side_from_index(root, index)
    prov = current.provenance
    target_rev = rev or prov.get("git_commit") or "HEAD"
    pair = diff.snapshot_pair(
        root, target_rev, current, jobs=jobs, persist=persist
    )
    if pair is None:
        return None

    old, new = pair
    result = diff.compare(target_rev, old, new)
    impacts = analyze(result, new)
    return impacts, result, new, target_rev, prov


def run(
    root: Path,
    rev: str | None,
    as_json: bool,
    limit: int,
    budget: int | None = None,
    jobs: int = 1,
    show_possible: bool = False,
    no_regen: bool = False,
) -> int:
    """Execute ``dekko affected`` against a repository.

    Args:
        root: Repository root (its working tree is the new side).
        rev: Git rev for the old side, or ``None`` to derive a default.
        as_json: Emit structured JSON instead of text.
        limit: Max impacted symbols shown per test file.
        budget: Approximate token budget for the report, or ``None``.
        jobs: Resolved worker count — see ``changes``.
        show_possible: List the possible impacts too, not just their
            count (``--possible``).
        no_regen: Leave a stale map on disk as it is; the re-map
            answers this call only.

    Returns:
        ``0`` no impact, ``1`` impacted tests found, ``2`` bad rev.
        Possible impacts never change the code: they are leads, and
        ``1`` means a runner has confirmed tests to execute.
    """
    if rev and not diff.check_rev(root, rev):
        return EXIT_ERROR

    outcome = changes(root, rev, jobs=jobs, persist=not no_regen)
    if outcome is None:
        return EXIT_ERROR
    impacts, result, new, target_rev, prov = outcome
    possible = possible_from_diff(result, new, impacts)
    paths = diff.changed_paths(root, target_rev)
    render(
        impacts,
        target_rev,
        as_json,
        limit,
        root,
        budget,
        prov,
        possible=possible,
        show_possible=show_possible,
        changed=(
            None
            if paths is None
            else (
                len(paths[0]),
                len(result.changed) + len(result.added) + len(result.removed),
            )
        ),
        changed_docs=None if paths is None else paths[1],
    )
    return EXIT_IMPACTED if impacts else EXIT_NONE
