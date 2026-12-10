"""Query the loaded map index: callers, callees, symbols, files.

Targets use the agreed syntax: bare ``name``, ``Class.method``,
``file.py:name``, or ``file.py:Class.method``. File qualifiers match
on the full repo-relative path or any trailing path suffix. When two
or more candidates share the same ``(path, qualname)`` — Java/C++-style
overloads — append the candidate's own ``start_line`` as a third,
colon-separated segment (``file.py:Class.method:LINE``) to pick one;
``report_unresolved`` prints this form in its ambiguity hint whenever
plain ``path:qualname`` can't narrow the set.
"""

import difflib
import io
import json
from collections import Counter
from dataclasses import dataclass
import re
import shlex
import sys
from collections import deque
from collections.abc import Iterable
from contextlib import redirect_stdout

from dekko.classify import is_test_path, relevance_key
from dekko.analysis.communities import louvain
from dekko.render.mapfile import (
    MapIndex,
    callee_segments,
    format_build_scripts,
    format_unsupported,
)
from dekko.analysis import docs as docs_mod
from dekko.core import languages
from dekko.core.docs import DocSection
from dekko.source import repo_path, unmapped_reason
from dekko.core.model import (
    TYPE_KINDS,
    CatchSite,
    EnvRead,
    ExternalCall,
    Import,
    Symbol,
)
from dekko.textutil import (
    Meter,
    clip_middle,
    fit_to_budget,
    signature,
    strip_dot_slash,
    token_footer,
)
from dekko.core.resolver import (
    MODULE_CALLER_SUFFIX,
    bare_import_source,
)
from dekko.core.resolver import constructors_of as _resolver_constructors_of

EXIT_OK = 0
EXIT_NOT_FOUND = 3
EXIT_AMBIGUOUS = 4
# CLI-level usage error (a required TARGET missing for an action other
# than 'env --list') — mirrors ``workset.EXIT_ERROR``'s value; used by
# ``cli.run_query`` before ``run()`` is even called, not by anything
# in this module itself.
EXIT_USAGE_ERROR = 2

ACTIONS = (
    "callers",
    "callees",
    "symbol",
    "file",
    "uses",
    "type",
    "supertypes",
    "subtypes",
    "importers",
    "peers",
    "throws",
    "catches",
    "env",
    "cohesion",
    "docs",
    "refs",
)

# Valid ``--relation``/``relation=`` filter values for supertypes/
# subtypes. ``"impl"`` (Rust) and ``"embeds"`` (Go) are accepted here
# for forward compatibility (not every extractor produces them),
# matching the documented CLI/MCP shape; filtering by either today
# always yields an empty result set, same as filtering by any other relation a
# repo's languages simply don't produce.
HERITAGE_RELATIONS = ("extends", "implements", "impl", "embeds")

# Default token cap for relation-shaped actions (callers/callees/uses)
# when the caller passes no budget. Without this, a high-fan-in
# symbol's full caller/callee list (or an external name's every
# reference) renders unbounded text capped only by --limit's row
# count — ~3,524 tokens were measured on a 469-caller
# symbol with no budget passed, over 4x the advertised default.
# Callers can always pass a larger budget explicitly.
DEFAULT_RELATION_BUDGET = 800

# Default ``peers`` threshold: a single shared callee is common noise
# (both calling ``print``/``log``); two or more is a much stronger
# peer signal. Callers can raise this via ``--min-shared``.
DEFAULT_MIN_SHARED = 2

# Default ``throws --transitive`` walk depth: call-graph reachability
# can be very deep, and "everything this function's entire call tree
# might raise" degrades toward "every exception type in the repo" on a
# sufficiently connected codebase, hence a hard depth cap. Callers
# can raise this via ``--depth``; a capped walk always discloses truncation
# rather than silently stopping (mirrors ``_MAX_AMBIGUOUS_CANDIDATES``'s
# discipline).
DEFAULT_THROWS_DEPTH = 2

# Actions whose target isn't a symbol, so ``--lang`` has nothing to
# narrow (``catches`` reads it as a result filter instead).
_LANG_IGNORED_ACTIONS = (
    "file",
    "uses",
    "type",
    "importers",
    "env",
    "cohesion",
    "docs",
    "refs",
)

_BUDGETED_ACTIONS = (
    "callers",
    "callees",
    "uses",
    "type",
    "supertypes",
    "subtypes",
    "importers",
    "peers",
    "throws",
    "catches",
    "env",
    "cohesion",
    "docs",
    "refs",
)

# Identifier-token pattern for the default (non-``--exact``) ``type``
# match: the queried name must appear as a whole token inside the raw,
# unparsed type text (``Optional[Config]``, ``Vec<Config>``, ``*Config``,
# ``Config | None``), not merely as a substring — this is what keeps
# ``Config`` from matching ``ConfigManager``/``AppConfig``. Same
# word-boundary discipline as ``_is_qualname_near_miss``, applied to
# type text instead of qualnames.
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def paths_matching(
    index: MapIndex, path: str, pool: Iterable[str] | None = None
) -> list[str]:
    """File paths equal to ``path`` or ending in ``/path``.

    Args:
        index: Loaded map index.
        path: Bare filename or path suffix to match.
        pool: Path universe to search — defaults to
            ``index.symbols_by_path`` (symbol-bearing files only, the
            behavior every existing caller relies on). Pass
            ``index.languages_by_path`` for a wider universe that
            includes zero-symbol files (barrel/re-export files) — see
            ``deps.py``'s ``_run_file``.
    """
    universe = index.symbols_by_path if pool is None else pool
    path = repo_path(index.root_dir, path)
    if path in universe:
        return [path]
    suffix = "/" + path
    return sorted(p for p in universe if p.endswith(suffix))


DEFAULT_LIMIT = 50
# Large enough to never bind; a plain int keeps every ``[:limit]``
# slice and ``len(x) > limit`` comparison downstream untouched.
NO_ROW_LIMIT = 1_000_000


def effective_limit(limit: int | None, budget: int | None) -> int:
    """The row cap to apply, given what the caller actually asked for.

    ``--limit`` and ``--budget`` are independent caps, and both used
    to bind by default: ``query callers X --budget 20000`` returned 51
    of 203 rows because the *row* default (50) cut in long before the
    token budget did. An explicit budget
    with no explicit limit now means "the budget governs": the caller
    has already said how much output they can take, in the unit that
    actually matters to them. An explicit ``--limit`` is always
    honored, and with neither flag the 50-row default stands.

    Args:
        limit: The caller's explicit row limit, or ``None``.
        budget: The caller's explicit token budget, or ``None``.
    """
    if limit is not None:
        return limit
    return NO_ROW_LIMIT if budget is not None else DEFAULT_LIMIT


def resolve_target(
    index: MapIndex, target: str
) -> tuple[Symbol | None, list[Symbol]]:
    """Resolve a target string to a symbol.

    A ``::`` separator (the Rust/C++ habit agents fall into, e.g.
    ``file.py::name`` or ``Class::method``) is not part of the target
    grammar but is retried as both the ``path:qualname`` and the
    ``Class.method`` reading before giving up — a dead-end here ejects
    an agent into grep/Read, the exact cost the map exists to avoid.

    A symbol id (``path::qualname`` or ``path::qualname#N``, the form
    every command prints) is looked up first, so an id always names
    its own symbol, whatever the other readings of the string would
    match.

    A ``Class.method`` (or ``Class::method``) that is no symbol's whole
    qualname matches the qualnames it ends, segment for segment: C++
    and Rust qualnames start with their namespace or module
    (``tensorflow.Scope.ToGraph``), so the short form agents write
    would otherwise find nothing.

    A bare name shared only by one type and that type's own
    constructors (Java's ``ErrorPage`` class and its three
    ``ErrorPage`` constructors) resolves to the type, with a note on
    stderr: the class's callers are every construction, whichever
    overload each one picked.

    Args:
        index: Loaded map index.
        target: Symbol id, bare name, qualname, ``path:qualname``, or
            ``path:qualname:line`` form — the trailing ``:line`` picks
            one candidate out of an overload set that shares the same
            ``(path, qualname)`` (see ``_resolve_exact``).

    Returns:
        ``(match, candidates)``: a unique match (or ``None``) plus all
        candidates considered. No candidates means not found; several
        with no match means ambiguous.
    """
    target = strip_dot_slash(target)
    by_id = index.symbols_by_id.get(target)
    if by_id is not None:
        return by_id, [by_id]

    match, candidates = _resolve_exact(index, target)
    if not candidates and "::" in target:
        for variant in (
            target.replace("::", ":"),
            target.replace("::", "."),
        ):
            match, candidates = _resolve_exact(index, variant)
            if candidates:
                break
    if not candidates:
        match, candidates = _resolve_qualname_tail(index, target)

    if match is None:
        match = _type_over_own_constructors(index, target, candidates)
    return match, candidates


def _resolve_qualname_tail(
    index: MapIndex, target: str
) -> tuple[Symbol | None, list[Symbol]]:
    """The symbols whose qualname ends with dotted ``target``.

    ``Scope.ToGraph`` matches ``tensorflow.Scope.ToGraph``, never
    ``MyScope.ToGraph``. A target with a path (``:``) or no ``.``
    isn't read this way.
    """
    dotted = target.replace("::", ".")
    if ":" in dotted or "." not in dotted.strip("."):
        return None, []

    tail = "." + dotted.strip(".")
    name = tail.rsplit(".", 1)[1]
    candidates = [
        s
        for s in index.symbols_by_name.get(name, [])
        if ("." + s.qualname).endswith(tail)
    ]
    return (candidates[0] if len(candidates) == 1 else None), candidates


def constructors_of(index: MapIndex, cls: Symbol) -> list[Symbol]:
    """A type's own constructors, as the resolver pairs them.

    The same relation the resolver credits constructions by, read off
    the loaded map, so the read side can't drift from the edges it
    is reading.

    Args:
        index: Loaded map index.
        cls: Any symbol; only a type-kind one has constructors.

    Returns:
        The constructor symbols, or an empty list.
    """
    return _resolver_constructors_of(cls, index.symbols_by_name)


def _type_over_own_constructors(
    index: MapIndex, target: str, candidates: list[Symbol]
) -> Symbol | None:
    """The type among candidates that are one type plus its constructors.

    Two types, or a type plus anything that isn't one of its own
    constructors, stay ambiguous. The choice is disclosed on stderr,
    never silent.

    Args:
        index: Loaded map index.
        target: The target string, for the note.
        candidates: An ambiguous target's candidates.

    Returns:
        The type, or ``None`` when the candidates aren't that shape.
    """
    types = [c for c in candidates if c.kind in TYPE_KINDS]
    if len(types) != 1 or len(candidates) < 2:
        return None

    cls = types[0]
    ctor_ids = {c.id for c in constructors_of(index, cls)}
    others = [c for c in candidates if c is not cls]
    if not all(c.id in ctor_ids for c in others):
        return None

    print(
        f"dekko: note: '{target}' also names its {len(others)} "
        f"constructor(s); using the {cls.kind} at {cls.path}:"
        f"{cls.start_line}. For one constructor, pass its id or "
        f"{others[0].path}:{others[0].qualname}:LINE",
        file=sys.stderr,
    )
    return cls


# The ``#N`` suffix ``_make_symbol`` gives the second and later symbols
# sharing one ``path::qualname`` id.
_OVERLOAD_SUFFIX = re.compile(r"#\d+$")


def _resolve_exact(
    index: MapIndex, target: str
) -> tuple[Symbol | None, list[Symbol]]:
    """Resolve one target reading against the documented grammar.

    A target with 2+ ``:`` separators whose final segment is all
    digits is read as ``path:qualname:line`` — the line qualifier an
    agent copies verbatim from a candidate row printed by
    ``report_unresolved`` to disambiguate same-file, same-qualname
    overloads (Java/C++ overload sets) that plain
    ``path:qualname`` can never tell apart, since the resolution key
    is identical across every overload. Matched by exact
    ``start_line`` only — no fuzzy "nearest line". A stale or
    hand-typed line number that matches zero or more than one
    candidate is silently ignored (falls back to the unfiltered
    ``path:qualname`` candidate pool) rather than raising a distinct
    error, so ``report_unresolved`` handles it the same way it always
    has.
    """
    line = None
    body = target
    if target.count(":") >= 2:
        head, _, tail = target.rpartition(":")
        if tail.isdigit():
            body, line = head, int(tail)
    if ":" in body:
        path_part, _, qual = body.rpartition(":")
        if _OVERLOAD_SUFFIX.search(qual):
            # ``path:Q.f#2`` is an id written with one colon: printed
            # ids use ``::``, but agents copy the ``path:qualname`` form
            # and keep the overload suffix.
            by_id = [
                index.symbols_by_id[sid]
                for p in paths_matching(index, path_part)
                if (sid := f"{p}::{qual}") in index.symbols_by_id
            ]
            return (by_id[0] if len(by_id) == 1 else None), by_id
        in_files = [
            s
            for p in paths_matching(index, path_part)
            for s in index.symbols_by_path[p]
        ]
        # An exact qualname outranks a bare-name match: ``File.java:
        # ErrorPage`` is the class, not the class plus its same-named
        # constructors. The bare name is the fallback when nothing in
        # the file has that qualname.
        pool = [s for s in in_files if s.qualname == qual] or [
            s for s in in_files if s.name == qual
        ]
        candidates = pool
        if line is not None:
            narrowed = [s for s in pool if s.start_line == line]
            if len(narrowed) == 1:
                candidates = narrowed
    else:
        # Merge both pools (deduped by id) instead of short-circuiting
        # on whichever is non-empty first: a bare name can be both a
        # unique top-level symbol's full qualname (no "." in it) *and*
        # the shared bare name of several unrelated nested methods
        # (whose qualnames are `Foo.name`/`Bar.name`, never bare
        # `name`) — picking only the qualname hit silently ignores the
        # real collision.
        qual = index.symbols_by_qualname.get(target) or []
        name = index.symbols_by_name.get(target) or []
        candidates = list({s.id: s for s in (*qual, *name)}.values())
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def _related(
    index: MapIndex, sym: Symbol, direction: str
) -> tuple[list[Symbol], list[str]]:
    """Adjacent symbols plus module-level pseudo-callers.

    Args:
        index: Loaded map index.
        sym: Resolved target symbol.
        direction: ``"callers"`` or ``"callees"``.

    Returns:
        ``(symbols, module_paths)`` where module_paths are files whose
        top level calls the target.
    """
    adjacency = index.calls_in if direction == "callers" else index.calls_out
    symbols: list[Symbol] = []
    modules: list[str] = []
    for sid in adjacency.get(sym.id, []):
        if sid.endswith(MODULE_CALLER_SUFFIX):
            modules.append(sid[: -len(MODULE_CALLER_SUFFIX)])
        elif sid in index.symbols_by_id:
            symbols.append(index.symbols_by_id[sid])
    return symbols, modules


def ambiguous_counts(index: MapIndex, sym: Symbol) -> tuple[int, int]:
    """(incoming, outgoing) ambiguous-call counts for ``sym``.

    Incoming: additional call sites named ``sym.name`` that could have
    targeted ``sym`` but resolved ambiguously (2+ same-name repo
    candidates), so never became a ``calls_in`` edge. Outgoing: names
    ``sym`` itself called that resolved ambiguously, so never became a
    ``calls_out`` edge. Shared by every read-side surface that reports
    fan-in/fan-out or a caller/callee list, so "N ambiguous, not
    counted" is computed and worded identically everywhere.

    Args:
        index: Loaded map index.
        sym: Resolved symbol to look up.

    Returns:
        ``(ambig_in, ambig_out)`` counts.
    """
    return (
        len(index.ambiguous_in.get(sym.id, [])),
        len(index.ambiguous_out.get(sym.id, [])),
    )


def constructed_class(index: MapIndex, sym: Symbol) -> Symbol | None:
    """The type ``sym`` is a constructor of, if it is one.

    The inverse of ``constructors_of``, looked up through the
    constructor's container qualname, so it pairs exactly the symbols
    the resolver pairs. C++ pairs by qualname repo-wide, so several
    same-named classes (a ``DummyDevice`` in each of a dozen test
    files) all claim the same constructors; the class in the
    constructor's own file wins, then the header beside it
    (``graph.cc`` → ``graph.h``).

    Args:
        index: Loaded map index.
        sym: Any symbol.

    Returns:
        The type, or ``None`` when ``sym`` isn't a constructor.
    """
    container = sym.qualname.rpartition(".")[0]
    if sym.kind != "method" or not container:
        return None

    owners = [
        cls
        for cls in index.symbols_by_qualname.get(container, [])
        if cls.kind in TYPE_KINDS
        and any(c.id == sym.id for c in constructors_of(index, cls))
    ]
    if not owners:
        return None

    stem = sym.path.rpartition(".")[0]
    return min(
        owners,
        key=lambda c: (
            c.path != sym.path,
            c.path.rpartition(".")[0] != stem,
            c.path,
            c.start_line,
        ),
    )


@dataclass(frozen=True)
class OverloadTies:
    """How a constructor's ambiguous callers split.

    Attributes:
        cls: The class the constructor belongs to.
        siblings: The other overloads the tied calls could also mean.
        callers: Callers whose call fits this constructor and a
            sibling equally, so neither got the edge. The class did.
        collisions: Every other ambiguous caller: the name could mean
            something besides this class's constructors.
    """

    cls: Symbol
    siblings: list[Symbol]
    callers: int
    collisions: int


def overload_ties(index: MapIndex, sym: Symbol) -> OverloadTies | None:
    """Split a constructor's ambiguous callers into ties and collisions.

    A construction the resolver could place on the class but not on
    one overload is recorded as ambiguous among those overloads, with
    the class edge kept. That caller is answered by the class, unlike
    a call whose name could mean an unrelated symbol. ``ambiguous_in``
    keeps ``(caller, name)`` pairs per candidate, so a pair's full
    candidate set is every same-named symbol (plus the class's own
    constructors) holding that pair.

    Args:
        index: Loaded map index.
        sym: Any symbol.

    Returns:
        The split, or ``None`` when ``sym`` isn't a constructor or no
        ambiguous caller of it is an overload tie.
    """
    pairs = index.ambiguous_in.get(sym.id, [])
    cls = constructed_class(index, sym) if pairs else None
    if cls is None:
        return None

    ctors = {c.id: c for c in constructors_of(index, cls)}
    pair_sets: dict[str, set[tuple[str, str]]] = {}
    sibling_ids: set[str] = set()
    ties = 0
    for caller, name in pairs:
        pool = {s.id for s in index.symbols_by_name.get(name, [])}
        candidates = set()
        for sid in pool | ctors.keys():
            if sid not in pair_sets:
                pair_sets[sid] = _pair_set(index, sid)
            if (caller, name) in pair_sets[sid]:
                candidates.add(sid)
        if candidates <= ctors.keys():
            ties += 1
            sibling_ids |= candidates - {sym.id}
    if not ties:
        return None

    siblings = sorted(
        (ctors[sid] for sid in sibling_ids),
        key=lambda s: (s.path, s.start_line),
    )
    return OverloadTies(cls, siblings, ties, len(pairs) - ties)


def _pair_set(index: MapIndex, sid: str) -> set[tuple[str, str]]:
    """A candidate's ambiguous ``(caller, name)`` pairs, as a set."""
    return {tuple(p) for p in index.ambiguous_in.get(sid, [])}


def ambiguous_in_notes(index: MapIndex, sym: Symbol) -> list[str]:
    """The sentences that disclose ``sym``'s ambiguous callers.

    A constructor's overload ties name the class that holds those
    callers and the command that lists them; every other ambiguous
    caller keeps the plain "not counted" disclosure. Shared by
    ``query callers`` and the context pack, so both word it the same.

    Args:
        index: Loaded map index.
        sym: Resolved symbol.

    Returns:
        Zero, one or two sentences, without a ``note:`` prefix.
    """
    total = len(index.ambiguous_in.get(sym.id, []))
    if not total:
        return []

    ties = overload_ties(index, sym)
    if ties is None:
        return [
            f"{total} more caller(s) call something named "
            f"'{sym.name}' that resolved ambiguously — not counted here"
        ]

    cls = ties.cls
    where = ", ".join(f"{s.path}:{s.start_line}" for s in ties.siblings[:3])
    if len(ties.siblings) > 3:
        where += ", …"
    class_callers = len(index.calls_in.get(cls.id, []))
    notes = [
        f"{ties.callers} caller(s) construct {cls.name} with arguments "
        f"that fit this constructor and {len(ties.siblings)} other(s) "
        f"({where}); dekko can't tell which. Each is a caller of the "
        f"class: dekko query callers {cls.id}  ({class_callers} callers)"
    ]
    if ties.collisions:
        notes.append(
            f"{ties.collisions} more caller(s) call something named "
            f"'{sym.name}' that resolved ambiguously — not counted here"
        )
    return notes


def overload_ties_json(index: MapIndex, sym: Symbol) -> dict | None:
    """The ``overload_ties`` JSON object for ``sym``, if it has ties.

    Args:
        index: Loaded map index.
        sym: Resolved symbol.

    Returns:
        ``callers``, ``class``, ``class_callers`` and ``siblings``, or
        ``None``.
    """
    ties = overload_ties(index, sym)
    if ties is None:
        return None

    return {
        "callers": ties.callers,
        "class": ties.cls.id,
        "class_callers": len(index.calls_in.get(ties.cls.id, [])),
        "siblings": [s.id for s in ties.siblings],
    }


def _sym_line(sym: Symbol) -> str:
    """One-line text rendering of a symbol."""
    return f"{sym.path}:{sym.start_line}  {signature(sym)}"


def _sym_json(index: MapIndex, sym: Symbol) -> dict:
    """Structured rendering of a symbol."""
    return {
        "id": sym.id,
        "kind": sym.kind,
        "path": sym.path,
        "line": sym.start_line,
        "signature": signature(sym),
    }


def _emit_lines(
    lines: list[str],
    budget: int | None,
    limit: int,
    prefix: str = "",
    related_total: int = 0,
    related_label: str = "",
) -> Meter:
    """Print rows trimmed to the caps and return the cost meter.

    ``prefix`` holds non-droppable leading text (a summary/header line,
    printed once up front) — it counts toward the reported token cost
    but, critically, *not* toward ``Meter.total``/the "N of TOTAL
    omitted" row count, which must reflect data rows only. Passing a
    header inside ``lines`` instead would inflate that count by one
    (or more, for multi-line headers) whenever truncation kicks in.

    ``related_total``/``related_label`` are forwarded to ``fit_to_budget``
    unchanged — see ``Meter.related_total``/``Meter.related_label`` for
    what they add to the footer.
    """
    kept, meter = fit_to_budget(
        lines,
        budget,
        limit,
        prefix=prefix,
        related_total=related_total,
        related_label=related_label,
    )
    if prefix:
        print(prefix)
    for line in kept:
        print(line)
    return meter


def _fit_entries(
    entries: list[dict],
    budget: int | None,
    limit: int,
    related_total: int = 0,
    related_label: str = "",
) -> tuple[list[dict], Meter]:
    """Trim JSON result entries to the caps, metered on their JSON cost."""
    serialized = [json.dumps(e) for e in entries]
    kept, meter = fit_to_budget(
        serialized,
        budget,
        limit,
        related_total=related_total,
        related_label=related_label,
    )
    return entries[: len(kept)], meter


_MAX_SUGGESTIONS = 5
# Edit-distance fuzzy-suggestion tuning: a name shorter
# than this floor is only ever eligible via the exact/prefix/substring
# tiers, never the fuzzy edit-distance tier, and the cutoff itself is
# raised from difflib's permissive 0.6 default to trim genuinely
# unrelated matches while still surfacing real near-typos (tuned
# against claude-buddy's `buddyStateDr` case).
_MIN_FUZZY_NAME_LEN = 3
_FUZZY_CUTOFF = 0.72
# A single-character candidate name (a
# throwaway loop variable like `B`/`D`) is a coincidental substring of
# almost any sufficiently long, unrelated needle -- `totallyMade
# UpSymbolXYZ123` contains a "b" (from "symbol") and a "d" (from
# "made") purely by chance, so the substring tier surfaced both as
# "closest matches" for a query with no real relationship to either.
# Distinct from ``_MIN_FUZZY_NAME_LEN`` (which only gates the fuzzy
# edit-distance tier, and is deliberately looser so short symbol names
# stay reachable via a genuine prefix/substring match): this floor
# only gates the "tiny candidate happens to appear inside a much
# longer needle" direction of the substring tier, not the reverse
# (a short *query* matching inside a longer real candidate name stays
# fully eligible, and 2+ character names are unaffected either way).
_MIN_SUBSTRING_CANDIDATE_LEN = 2
# Cap on how many ambiguous candidates ``report_unresolved`` prints
# unconditionally. Without this, a very-high-cardinality bare-name
# collision (zed's 99 same-named ``fn main`` candidates across a Rust
# workspace) dumps every candidate path unconditionally,
# ~1,110 tokens for a list an agent almost never reads past the first
# handful of before narrowing the target with a ``path:`` qualifier.
_MAX_AMBIGUOUS_CANDIDATES = 20


def _close_names(
    needle: str, names: list[str], *, exclude_verbatim: bool = False
) -> list[str]:
    """Names close to ``needle``: exact (case-insensitive) first, then
    prefix, then substring either way, then edit-distance for typos.
    Deterministic, capped.

    ``exclude_verbatim`` drops any candidate that is character-for-
    character identical to ``needle`` — useful only when ``needle`` is
    itself the literal string a lookup already failed on, so a
    verbatim candidate would just echo the input back with no new
    information (``query type --exact``'s not-found path). It
    defaults to ``False`` because not every caller's
    ``needle`` has that shape: ``_suggest_symbols`` passes a *derived*
    bare qualname (stripped of a wrong/stale path qualifier), where a
    verbatim match in ``names`` is precisely the useful "right name,
    wrong path" suggestion, not an echo — excluding it there would
    silently drop the single most common case the suggester exists
    to catch.
    """
    low = needle.lower()
    if not low:
        return []
    scored: list[tuple[int, str]] = []
    rest: list[str] = []
    for name in names:
        if exclude_verbatim and name == needle:
            continue  # verbatim self-match: never a useful suggestion
        cand = name.lower()
        if cand == low:
            scored.append((0, name))
        elif cand.startswith(low) or low.startswith(cand):
            scored.append((1, name))
        elif low in cand or (
            cand in low and len(cand) >= _MIN_SUBSTRING_CANDIDATE_LEN
        ):
            scored.append((2, name))
        else:
            rest.append(name)
    scored.sort()
    out = [name for _, name in scored[:_MAX_SUGGESTIONS]]
    if len(out) < _MAX_SUGGESTIONS and rest:
        # Edit-distance matching is inherently biased toward short
        # strings, so a single-letter symbol (`B`, `t`, `A`, `D`) wins
        # this tier disproportionately even when it isn't a real
        # match. A length floor keeps such names eligible only via the
        # stricter exact/prefix/substring tiers above, and a higher
        # cutoff (0.72 vs difflib's default-ish 0.6) trims genuinely
        # unrelated names that a permissive cutoff still let through.
        by_low = {}
        for name in sorted(rest):
            if len(name) >= _MIN_FUZZY_NAME_LEN:
                by_low.setdefault(name.lower(), name)
        out += [
            by_low[m]
            for m in difflib.get_close_matches(
                low,
                list(by_low),
                _MAX_SUGGESTIONS - len(out),
                _FUZZY_CUTOFF,
            )
        ]
    return out


def _is_qualname_near_miss(qual: str, sym: Symbol) -> bool:
    """Whether ``sym`` looks like ``qual`` missing a namespace/module.

    True when the symbol's real qualname *is* the requested qualname,
    or ends with it after a ``.`` segment separator — the exact shape
    of a C++ "forgot the namespace" or a Rust/Java "forgot the outer
    module" guess (e.g. ``session.cc:ClientSession.Run`` failing to
    resolve when the real qualname is ``tensorflow.ClientSession.Run``;
    without a path, ``resolve_target`` reads the tail itself). Requiring
    a preceding ``.``
    (not a bare substring) avoids matching an unrelated qualname that
    merely ends with the same trailing characters. Only meaningful
    when ``qual`` itself has a container segment (a bare name has
    nothing to be "missing a prefix" from).
    """
    return "." in qual and (
        sym.qualname == qual or sym.qualname.endswith("." + qual)
    )


def _suggest_symbols(index: MapIndex, target: str) -> list[Symbol]:
    """Symbols worth offering for a target that resolved to nothing.

    Matches the qualname part of the target (and its last segment)
    against the name index, so a wrong or stale path qualifier still
    finds the right symbol. Candidates whose real qualname is the
    requested qualname with a namespace/module prefix missing (see
    ``_is_qualname_near_miss``) rank first; within each tier,
    production code ranks before test code.
    """
    qual = target.rpartition(":")[2]
    seen: dict[str, Symbol] = {}
    for needle in dict.fromkeys((qual, qual.rpartition(".")[2])):
        for name in _close_names(needle, list(index.symbols_by_name)):
            for sym in index.symbols_by_name[name]:
                seen.setdefault(sym.id, sym)
    ranked = sorted(
        seen.values(),
        key=lambda s: (
            not _is_qualname_near_miss(qual, s),
            is_test_path(s.path),
            s.path,
            s.qualname,
        ),
    )
    return ranked[:_MAX_SUGGESTIONS]


def render_candidates(candidates: list[Symbol]) -> list[str]:
    """Render an ambiguous candidate list: rows, cap note, overload hint.

    Factored out of ``report_unresolved`` so the same cap/hint
    rendering can be reused by ``ambiguous.py``'s ``--name`` drill-down
    (every caller's own full candidate set for one colliding name)
    without duplicating the ``_MAX_AMBIGUOUS_CANDIDATES`` cap logic or
    the same-``(path, qualname)`` overload hint. Candidates are shown
    production code first, test code last (presentation only —
    resolution itself is unchanged).

    Args:
        candidates: The 2+ same-name candidates that could not be
            disambiguated.

    Returns:
        Text rows: one per candidate (capped at
        ``_MAX_AMBIGUOUS_CANDIDATES``), an optional "... +N more" row,
        and an optional "can't disambiguate" hint row when every
        candidate shares ``(path, qualname)``.
    """
    ranked = sorted(
        candidates, key=lambda s: (is_test_path(s.path), s.path, s.qualname)
    )
    rows = [
        f"  {sym.path}:{sym.start_line}  {signature(sym)}"
        for sym in ranked[:_MAX_AMBIGUOUS_CANDIDATES]
    ]
    if len(ranked) > _MAX_AMBIGUOUS_CANDIDATES:
        more = len(ranked) - _MAX_AMBIGUOUS_CANDIDATES
        sample = ranked[0]
        # Build the hint from the sample's own qualname, not the raw
        # ``target`` string — ``target`` may already be a
        # ``path:qualname[:LINE]`` form (e.g. when path+qualname alone
        # still matched an overload set), and prepending ``sample.path``
        # to an already-qualified target duplicated the path segment.
        rows.append(
            f"  … +{more} more (qualify with "
            f"`{sample.path}:{sample.qualname}` to narrow)"
        )
    if (
        len(candidates) >= 2
        and len({(s.path, s.qualname) for s in candidates}) == 1
    ):
        # A *single* candidate trivially forms a
        # one-element (path, qualname) set too, so the bare set-size
        # check fired this "can't disambiguate" hint under a row that
        # has nothing to disambiguate (``ambiguous --name print``
        # showing Python's builtin ``print`` matched against exactly
        # one same-named Rust method, kept "ambiguous" on purpose --
        # the cross-language sole-candidate case -- but with a
        # nonsense hint attached). The hint is only meaningful for an
        # actual overload SET: 2+ candidates a plain `file.py:qualname`
        # qualifier can never narrow, since that's exactly the key they
        # collide on. The line-number qualifier is the
        # only escape hatch; point at it directly with a real
        # candidate's own line as an example.
        sample = ranked[0]
        if len({s.start_line for s in candidates}) == len(candidates):
            rows.append(
                "  … path+qualname alone can't disambiguate these (same "
                "file, same name) — append `:LINE` from a row above, "
                f"e.g. `{sample.path}:{sample.qualname}:"
                f"{sample.start_line}`"
            )
        else:
            # Two of them share a line too, so ``:LINE`` can't pick
            # one either; an id always can.
            rows.append(
                "  … these share file, name and line — pass a symbol "
                "id instead: "
                + ", ".join(
                    f"`{s.id}`" for s in ranked[:_MAX_AMBIGUOUS_CANDIDATES]
                )
            )
    return rows


def report_unresolved(
    target: str,
    candidates: list[Symbol],
    index: MapIndex | None = None,
) -> int:
    """Explain a failed resolution and return the exit code.

    Ambiguous candidates are listed production code first, test code
    last (presentation only — resolution itself is unchanged). When an
    ``index`` is given, a not-found reply names the closest symbols so
    the caller can retry inside the map instead of falling back to
    grep (a bare not-found ejects agents into reading whole files).

    Always prints plain text to stderr, regardless of ``--json`` —
    this is a deliberate, project-wide contract,
    not an oversight specific to this function. Every CLI error path
    behaves the same way (see ``docs/cli.md``'s ``--json`` section):
    ``--json`` governs the shape of successful (exit 0) output only. A
    caller should check the exit code first (``EXIT_AMBIGUOUS``/
    ``EXIT_NOT_FOUND`` here) and only parse stdout as JSON when it is
    0. This function is shared by ``query``, ``trace``, ``workset``,
    and ``contextpack`` — do not "fix" it as a one-off without also
    revisiting the other three call sites and the documented contract.
    """
    if not candidates:
        if index is not None and _doc_not_symbol(index, target):
            return EXIT_NOT_FOUND
        print(f"dekko: no symbol matches '{target}'", file=sys.stderr)
        suggestions = _suggest_symbols(index, target) if index else []
        if suggestions:
            print("closest matches:", file=sys.stderr)
            for sym in suggestions:
                print(
                    f"  {sym.path}:{sym.start_line}  {signature(sym)}",
                    file=sys.stderr,
                )
        coverage = _coverage_note(index) if index else None
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_NOT_FOUND
    print(f"dekko: '{target}' is ambiguous; candidates:", file=sys.stderr)
    for row in render_candidates(candidates):
        print(row, file=sys.stderr)
    return EXIT_AMBIGUOUS


def _doc_not_symbol(index: MapIndex, target: str) -> bool:
    """Name the doc commands when a symbol target is an indexed doc,
    rather than the closest symbols, which have nothing to do with it."""
    doc = target.partition("#")[0]
    if not doc or not docs_mod.match_doc(index, doc):
        return False
    quoted = shlex.quote(target)
    print(
        f"dekko: '{target}' is a doc, not a symbol; try `dekko query refs "
        f"{quoted}` (the code it names) or `dekko query docs {quoted}` "
        "(the docs that link to it)",
        file=sys.stderr,
    )
    return True


def _edge_key(action: str, sym: Symbol, other_id: str) -> tuple[str, str]:
    """The ``edge_lines`` key for a relation row."""
    if action == "callers":
        return (other_id, sym.id)
    return (sym.id, other_id)


def _site_rows(
    index: MapIndex, action: str, sym: Symbol, other: Symbol
) -> list[str]:
    """One row per call site for a relation, or a def-line fallback.

    Caller rows locate the call in the caller's file; callee rows
    locate it in the target's own file. Maps written before doc
    version 3 have no site lines and fall back to the symbol row.
    """
    lines = index.edge_lines.get(_edge_key(action, sym, other.id), [])
    if not lines:
        return [_sym_line(other)]
    site_path = other.path if action == "callers" else sym.path
    return [f"{site_path}:{line}  {signature(other)}" for line in lines]


def _module_site_lines(
    index: MapIndex, action: str, sym: Symbol, path: str
) -> list[int]:
    """Recorded call-site line numbers for one module-level pseudo-caller.

    Empty when the map predates per-site line tracking (doc version <
    3) or this specific edge has no recorded site line — callers fall
    back to a bare path/no-lines representation in that case. Shared
    by both the text (``_module_rows``) and JSON
    (``_module_level_entries``) renderers so they can't drift apart on
    where module-level line numbers come from.
    """
    module_id = f"{path}{MODULE_CALLER_SUFFIX}"
    return index.edge_lines.get(_edge_key(action, sym, module_id), [])


def _module_rows(
    index: MapIndex, action: str, sym: Symbol, path: str, sites: bool
) -> list[str]:
    """Rows for a module-level pseudo-caller.

    Always attempts the per-site line lookup, regardless of ``sites``
    (unlike ``_site_rows``, whose named-caller default deliberately
    stays gated on the flag). "path  (module level)" with several
    distinct anonymous-callback call sites in the same file is
    genuinely ambiguous in a way the named-caller default isn't, and
    the real per-line data is already sitting in ``index.edge_lines``
    whenever it was recorded. Falls
    back to the bare form only when the map predates per-site line
    tracking, or this specific edge has no recorded site line.
    """
    lines = _module_site_lines(index, action, sym, path)
    if lines:
        return [f"{path}:{line}  (module level)" for line in lines]
    return [f"{path}  (module level)"]


def _module_level_entries(
    index: MapIndex,
    action: str,
    sym: Symbol,
    modules: list[str],
) -> list[dict]:
    """JSON entries for module-level pseudo-callers, one per path.

    Mirrors ``_module_rows``'s "always attempt the per-site line
    lookup, regardless of ``sites``" convention so text and JSON agree
    on when lines are available — only omitted when the map predates
    per-site line tracking or this edge has no recorded site line.
    """
    entries = []
    for path in modules:
        entry: dict = {"path": path}
        lines = _module_site_lines(index, action, sym, path)
        if lines:
            entry["lines"] = lines
        entries.append(entry)
    return entries


def _coverage_note(index: MapIndex) -> str | None:
    """Caveat text when the map skipped confirmed-unsupported files.

    Qualifies a "no results" answer as "no results among parsed
    files" rather than unconditional truth — a symbol only used in a
    file dekko can't parse (e.g. ``.astro``) would otherwise read as a
    confident false negative.

    Args:
        index: Loaded map index.

    Returns:
        A one-line caveat, or ``None`` when nothing was skipped.
    """
    note = format_unsupported(index.provenance)
    return f"{note} — this answer may be incomplete" if note else None


# The one directory name Gradle itself fixes for a build's own logic.
# Code under it is on every build script's classpath, so it is the code
# a skipped build script can call.
_BUILD_LOGIC_DIR = "buildSrc"


def _build_logic_note(index: MapIndex, sym: Symbol, action: str) -> str | None:
    """Caveat for an empty callers answer on a build's own logic.

    Build scripts are skipped, and they are left out of the general
    coverage note because almost no symbol is reachable from one. A
    symbol under ``buildSrc/`` is the exception: a build script may be
    its only caller, so "no callers" there needs the caveat.

    Args:
        index: Loaded map index.
        sym: The symbol whose callers came back empty.
        action: ``"callers"`` or ``"callees"``; only the callers
            direction can be missing a build script's call.

    Returns:
        A one-line caveat, or ``None`` when the map skipped no build
        script, the symbol is not build logic, or the question was
        about callees.
    """
    if action != "callers":
        return None

    scripts = format_build_scripts(index.provenance)
    if scripts is None or _BUILD_LOGIC_DIR not in sym.path.split("/"):
        return None

    return (
        f"build scripts: {scripts}, and this symbol is under "
        f"{_BUILD_LOGIC_DIR}/; a build script may call it. Check with: "
        f"dekko sanity {sym.id}"
    )


def _print_notes(*notes: str | None) -> None:
    """Print each note that is set, as a ``note:`` line on stderr."""
    for note in notes:
        if note:
            print(f"  note: {note}", file=sys.stderr)


def _referenced_entries(
    index: MapIndex, sym: Symbol, sites: bool = False
) -> list[dict]:
    """JSON-shaped rows for symbols that reference (not call) ``sym``.

    A callback wired up by reference and never itself called (bug
    #2b — see ``model.RawRef``) is invisible to ``calls_in``; this is
    the ``get_callers`` surface for it, so "referenced_in nonzero, no
    called-in" doesn't read as "nothing uses this."

    When ``sites`` is true, each entry's ``"sites"`` key carries the
    actual reference-site lines (from ``index.ref_lines``) instead of
    only the referencer's own definition line — mirroring
    ``_print_relation_json``'s call-edge ``"sites"`` handling.
    """
    entries: list[dict] = []
    for rid in index.referenced_in.get(sym.id, []):
        if rid.endswith(MODULE_CALLER_SUFFIX):
            entries.append(
                {
                    "id": rid,
                    "path": rid[: -len(MODULE_CALLER_SUFFIX)],
                    "module_level": True,
                }
            )
            continue
        other = index.symbols_by_id.get(rid)
        if other is not None:
            entry = _sym_json(index, other)
            if sites:
                entry["sites"] = index.ref_lines.get((rid, sym.id), [])
            entries.append(entry)
    return entries


def _referenced_rows(
    index: MapIndex, sym: Symbol, sites: bool = False
) -> list[str]:
    """Text rows for symbols that reference (not call) ``sym``.

    When ``sites`` is true and a reference-site line is recorded (doc
    version 4+ maps), one row per actual reference line is emitted
    instead of the referencer's own definition line — the read-side
    fix for showing e.g. ``file.ts:680`` (the reference) rather than
    ``file.ts:209`` (the enclosing function's definition line). Falls
    back to the definition-line row when no site line is recorded
    (pre-v4 maps, or ``sites=False``), same graceful-degradation
    contract ``_site_rows`` already uses for call edges.
    """
    rows: list[str] = []
    for rid in index.referenced_in.get(sym.id, []):
        if rid.endswith(MODULE_CALLER_SUFFIX):
            path = rid[: -len(MODULE_CALLER_SUFFIX)]
            rows.append(f"{path}  (module level)")
            continue
        other = index.symbols_by_id.get(rid)
        if other is None:
            continue
        lines = index.ref_lines.get((rid, sym.id), []) if sites else []
        if lines:
            rows += [
                f"{other.path}:{line}  {signature(other)}" for line in lines
            ]
        else:
            rows.append(_sym_line(other))
    return rows


def _print_relation_json(
    index: MapIndex,
    action: str,
    sym: Symbol,
    symbols: list[Symbol],
    modules: list[str],
    sites: bool,
    budget: int | None,
    limit: int,
    coverage: str | None,
    ambig_in: int,
    ambig_out: int,
    build_logic: str | None = None,
) -> None:
    """JSON rendering for ``_run_relation`` (callers/callees)."""
    entries = []
    for s in symbols:
        entry = _sym_json(index, s)
        if sites:
            entry["sites"] = index.edge_lines.get(
                _edge_key(action, sym, s.id), []
            )
        entries.append(entry)
    related_total = (len(symbols) + len(modules)) if sites else 0
    related_label = (
        ("callers" if action == "callers" else "callees") if sites else ""
    )
    kept, meter = _fit_entries(
        entries,
        budget,
        limit,
        related_total=related_total,
        related_label=related_label,
    )
    meta = meter.as_dict()
    if sites:
        # Total call sites across all entries/modules, pre-cap — the
        # JSON counterpart to the text path's site-row footer total.
        # ``or [None]`` falls back to counting 1 for an entry/module
        # with no recorded site lines, matching ``_site_rows``'s and
        # ``_module_rows``'s own def-line-fallback-counts-as-one
        # convention so the two surfaces can't independently drift.
        meta["sites_total"] = sum(
            len(e.get("sites") or [None]) for e in entries
        ) + sum(
            len(_module_site_lines(index, action, sym, path) or [None])
            for path in modules
        )
    doc = {
        "action": action,
        "target": sym.id,
        "results": kept,
        "module_level": _module_level_entries(index, action, sym, modules),
        "meta": meta,
    }
    if coverage:
        doc["coverage_warning"] = coverage
    doc.update(_ambiguous_json(index, sym, ambig_in, ambig_out))
    referenced = (
        _referenced_entries(index, sym, sites) if action == "callers" else []
    )
    if referenced:
        kept_refs, ref_meter = _fit_entries(referenced, budget, limit)
        doc["referenced_not_called"] = kept_refs
        doc["referenced_meta"] = ref_meter.as_dict()
        # ``meta`` counts call rows only; a script that stops at
        # ``total == 0`` must still see that the symbol is used.
        meta["referenced"] = len(referenced)
    elif action == "callers" and not entries and not modules and build_logic:
        doc["build_script_warning"] = build_logic
    print(json.dumps(doc, indent=2))


def _ambiguous_json(
    index: MapIndex, sym: Symbol, ambig_in: int, ambig_out: int
) -> dict:
    """The ambiguity keys of a callers/callees JSON doc.

    ``ambiguous_in`` stays the total; ``overload_ties`` says how much
    of it the constructor's class answers.
    """
    doc: dict = {}
    if ambig_in:
        doc["ambiguous_in"] = ambig_in
        ties = overload_ties_json(index, sym)
        if ties is not None:
            doc["overload_ties"] = ties
    if ambig_out:
        doc["ambiguous_out"] = ambig_out
    return doc


def _print_ambiguous_notes(
    index: MapIndex, sym: Symbol, ambig_in: int, ambig_out: int
) -> None:
    """Print the ambiguous-caller and -callee notes on stderr."""
    if ambig_in:
        for note in ambiguous_in_notes(index, sym):
            print(f"  note: {note}", file=sys.stderr)
    if ambig_out:
        print(
            f"  note: {ambig_out} outgoing call(s) from this symbol "
            "resolved ambiguously (name matched 2+ candidates) — not "
            "counted here",
            file=sys.stderr,
        )


def _empty_relation_line(
    index: MapIndex, sym: Symbol, action: str, ambig_in: int
) -> str:
    """The line for a callers/callees answer with no rows.

    A constructor whose callers all tied between overloads isn't
    uncalled: the class holds them, and the note says where.
    """
    ties = overload_ties(index, sym) if ambig_in else None
    if ties is None:
        return f"(no {action} of {sym.id})"

    return (
        f"(no caller resolved to this constructor of {ties.cls.name}: "
        f"{sym.id})"
    )


def _run_relation(
    index: MapIndex,
    action: str,
    sym: Symbol,
    as_json: bool,
    limit: int,
    budget: int | None,
    sites: bool = False,
) -> tuple[int, Meter | None]:
    """Execute callers/callees for a resolved symbol."""
    symbols, modules = _related(index, sym, action)
    symbols.sort(key=lambda s: relevance_key(s, index))
    # Distinct related entities (callers/callees), as opposed to the
    # call-site row count ``--sites`` explodes each entity into — the
    # two diverge whenever a caller invokes the target more than once
    # in its own body. Computed unconditionally (cheap) but only
    # threaded into the footer when ``sites=True``, since plain-mode
    # rows already equal this count 1:1.
    caller_total = len(symbols) + len(modules)
    coverage = _coverage_note(index)
    build_logic = _build_logic_note(index, sym, action)
    # Ambiguous calls never become a resolved edge (see resolver.py's
    # module docstring), so a symbol's calls_in/calls_out can look
    # exhaustive when name-collision candidates were actually dropped.
    # ambig_in is meaningful for "who calls this" (candidates this
    # symbol could have been ambiguously called as); ambig_out is the
    # outgoing-side counterpart for "what does this call" (names this
    # symbol itself called ambiguously). Only the callers direction
    # used to disclose this gap.
    raw_ambig_in, raw_ambig_out = ambiguous_counts(index, sym)
    ambig_in = raw_ambig_in if action == "callers" else 0
    ambig_out = raw_ambig_out if action == "callees" else 0
    if as_json:
        _print_relation_json(
            index,
            action,
            sym,
            symbols,
            modules,
            sites,
            budget,
            limit,
            coverage,
            ambig_in,
            ambig_out,
            build_logic,
        )
        return EXIT_OK, None
    lines: list[str] = []
    for s in symbols:
        lines += _site_rows(index, action, sym, s) if sites else [_sym_line(s)]
    for path in modules:
        lines += _module_rows(index, action, sym, path, sites)
    _print_ambiguous_notes(index, sym, ambig_in, ambig_out)
    # A callback wired up by reference must not read as "nothing uses
    # this" when calls_in is empty, and a reference beside real callers
    # has no other command that lists it.
    referenced = (
        _referenced_rows(index, sym, sites) if action == "callers" else []
    )
    if not lines:
        if referenced:
            return EXIT_OK, _emit_lines(
                [f"  {row}" for row in referenced],
                budget,
                limit,
                prefix=_REFERENCED_HEADER,
            )
        print(_empty_relation_line(index, sym, action, ambig_in))
        _print_notes(coverage, build_logic)
        return EXIT_OK, None
    related_total = caller_total if sites else 0
    related_label = (
        ("callers" if action == "callers" else "callees") if sites else ""
    )
    meter = _emit_lines(
        lines,
        budget,
        limit,
        related_total=related_total,
        related_label=related_label,
    )
    if referenced:
        _print_referenced_after_callers(referenced, budget, limit)

    return EXIT_OK, meter


_REFERENCED_HEADER = "referenced (not called):"


def _print_referenced_after_callers(
    referenced: list[str], budget: int | None, limit: int
) -> None:
    """Print the value-reference section below the caller rows.

    Capped like the callers; the footer that follows belongs to the
    callers, so a cut here is disclosed on its own line.

    Args:
        referenced: ``_referenced_rows`` output.
        budget: Token budget, or ``None``.
        limit: Row cap.
    """
    kept, meter = fit_to_budget(
        [f"  {row}" for row in referenced],
        budget,
        limit,
        prefix=_REFERENCED_HEADER,
    )
    print(_REFERENCED_HEADER)
    for row in kept:
        print(row)
    if meter.omitted:
        print(
            f"  ({meter.omitted} of {meter.total} references omitted · "
            f"raise --{meter.truncated_by})"
        )


def _peer_relevance_key(
    index: MapIndex, sym_id: str
) -> tuple[bool, int, str, int]:
    """Sort key for a peer id, module-level-pseudo-caller aware.

    ``calls_out``'s keys (the side ``peers`` iterates) can be a
    module-level pseudo-caller id (``path::<module>``) alongside real
    symbol ids — ``relevance_key`` only accepts a ``Symbol``, so this
    builds the same ``(is_test, -degree, path, line)`` tuple shape by
    hand for the module-level case rather than looking it up in
    ``symbols_by_id`` and KeyError-ing, mirroring ``ambiguous.py``'s
    own ``_caller_path`` suffix-stripping for the identical id shape.
    """
    if sym_id.endswith(MODULE_CALLER_SUFFIX):
        path = sym_id[: -len(MODULE_CALLER_SUFFIX)]
        return (is_test_path(path), 0, path, 0)
    return relevance_key(index.symbols_by_id[sym_id], index)


def _shared_callee_names(index: MapIndex, shared: set[str]) -> list[str]:
    """Bare qualnames for a shared-callee id set, sorted.

    ``calls_out``'s callee side is always a resolved symbol id, never
    a module-level pseudo-caller (only the caller/key side of an edge
    can be module-level — a call can't target a module), so every id
    here is safe to look up directly.
    """
    return sorted(
        index.symbols_by_id[cid].qualname
        for cid in shared
        if cid in index.symbols_by_id
    )


def _peer_row(index: MapIndex, sym_id: str, shared: list[str]) -> str:
    """One text row for a ``peers`` hit."""
    if sym_id.endswith(MODULE_CALLER_SUFFIX):
        path = sym_id[: -len(MODULE_CALLER_SUFFIX)]
        head = f"{path}  (module level)"
    else:
        head = _sym_line(index.symbols_by_id[sym_id])
    return f"{head}  shares: {', '.join(shared)} ({len(shared)})"


def _peer_entry(index: MapIndex, sym_id: str, shared: list[str]) -> dict:
    """One JSON entry for a ``peers`` hit."""
    if sym_id.endswith(MODULE_CALLER_SUFFIX):
        path = sym_id[: -len(MODULE_CALLER_SUFFIX)]
        entry = {"id": sym_id, "path": path, "module_level": True}
    else:
        entry = _sym_json(index, index.symbols_by_id[sym_id])
    entry["shared_callees"] = shared
    entry["shared_count"] = len(shared)
    return entry


def _run_peers_empty(
    sym: Symbol, min_shared: int, base_size: int, ambig_out: int
) -> None:
    """Print the empty-result note for ``peers`` (text mode only).

    ``base_size == 0`` covers two different situations that must not
    share the same "leaf function" wording: a symbol with genuinely no
    outgoing calls, and one whose only outgoing call(s) resolved
    ambiguously (name matched 2+ candidates) and so aren't counted in
    ``calls_out`` at all — the same ambiguous-call case ``query
    symbol``/``query callees`` already disclose via ``ambig_out``.
    Calling the latter a "leaf function" asserts something the
    symbol's own body contradicts.
    """
    print(f"(no peers of {sym.id} sharing >= {min_shared} callee(s))")
    if base_size == 0 and ambig_out:
        print(
            f"  note: this symbol's only outgoing call(s) resolved "
            f"ambiguously ({ambig_out} name(s) matched 2+ candidates) "
            "— not counted, so no peers could be computed"
        )
    elif base_size == 0:
        print(
            "  note: this symbol has no outgoing calls (a leaf "
            "function) — it can't share callees with anything"
        )
    elif min_shared > 1:
        print(
            f"  note: try --min-shared {min_shared - 1} to loosen the "
            "threshold"
        )


def _run_peers(
    index: MapIndex,
    sym: Symbol,
    min_shared: int,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the peers action: symbols sharing >= min_shared callees.

    A symbol with zero callees (a pure leaf function) has no peers by
    construction — a clean, expected empty result, not an error.

    Args:
        index: Loaded map index.
        sym: Resolved target symbol.
        min_shared: Minimum shared-callee count to count as a peer.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        an empty result.
    """
    base = set(index.calls_out.get(sym.id, []))
    rows: list[tuple[str, list[str]]] = []
    if base:
        for other_id, callees in index.calls_out.items():
            if other_id == sym.id:
                continue
            shared = base & set(callees)
            if len(shared) >= min_shared:
                rows.append((other_id, _shared_callee_names(index, shared)))
    rows.sort(key=lambda r: (-len(r[1]), _peer_relevance_key(index, r[0])))
    coverage = _coverage_note(index)
    if as_json:
        entries = [_peer_entry(index, oid, names) for oid, names in rows]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "action": "peers",
            "target": sym.id,
            "min_shared": min_shared,
            "results": kept,
            "meta": meter.as_dict(),
        }
        if coverage:
            doc["coverage_warning"] = coverage
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    if not rows:
        ambig_out = len(index.ambiguous_out.get(sym.id, []))
        _run_peers_empty(sym, min_shared, len(base), ambig_out)
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_OK, None
    lines = [_peer_row(index, oid, names) for oid, names in rows]
    return EXIT_OK, _emit_lines(lines, budget, limit)


# ---------------------------------------------------------------------
# Throws/catches (exception/error-flow tracing — a scoped pilot:
# Python/Java/C++/JS/TS only, Rust/Go/C permanently
# out of scope; see ``languages.LanguageSpec.throw_query``'s
# docstring).


# Languages whose errors aren't exception syntax at all (``Result``/
# ``?``, returned ``error`` values, no exceptions), so throws/catches
# can never cover them. Any other uncovered language just has no
# query yet.
_NO_EXCEPTION_SYNTAX = frozenset({"rust", "go", "c"})


def _caller_label(index: MapIndex, caller_id: str) -> str:
    """Human-readable label for a throws/catches ``caller`` id.

    ``caller_id`` is either a real symbol id or a module pseudo-id
    (``path::<module>``, for a top-level throw/catch) — mirrors how
    ``_related`` already splits the two shapes for callers/callees.
    """
    if caller_id.endswith(MODULE_CALLER_SUFFIX):
        path = caller_id[: -len(MODULE_CALLER_SUFFIX)]
        return f"{path} <module level>"
    sym = index.symbols_by_id.get(caller_id)
    return sym.qualname if sym is not None else caller_id


def _caller_language(index: MapIndex, caller_id: str) -> str | None:
    """Language of a throws/calls-graph caller id.

    Handles both a resolved-symbol id (looked up directly) and the
    ``path::<module>`` pseudo-id convention used for module-level
    call sites (module-level throws/calls have no owning symbol) —
    see ``ExternalCall.caller``'s and ``CatchSite.caller``'s
    docstrings for the same convention used elsewhere.
    """
    sym = index.symbols_by_id.get(caller_id)
    if sym is not None:
        return sym.language
    path = caller_id.split("::", 1)[0]
    return index.languages_by_path.get(path)


def _throws_direct(
    index: MapIndex, caller_id: str
) -> tuple[list[tuple[Symbol, list[int]]], list[ExternalCall], int, int]:
    """One caller's own resolved/external/bare/ambiguous throw data.

    Returns ``(resolved, external, bare_count, ambiguous_count)`` —
    ``resolved`` pairs a repo-defined raised-type symbol with its
    throw-site lines; a resolved type id absent from ``symbols_by_id``
    (a stale map referencing a since-deleted type) is skipped
    defensively rather than raising.
    """
    resolved: list[tuple[Symbol, list[int]]] = []
    for type_id in index.throws_out.get(caller_id, []):
        sym = index.symbols_by_id.get(type_id)
        if sym is not None:
            lines = index.throws_lines.get((caller_id, type_id), [])
            resolved.append((sym, lines))
    external = index.throws_external_out.get(caller_id, [])
    bare_count = len(index.throws_bare_out.get(caller_id, []))
    ambiguous_count = len(index.throws_ambiguous_out.get(caller_id, []))
    return resolved, external, bare_count, ambiguous_count


def _walk_throws_transitive(
    index: MapIndex, start: str, depth_cap: int
) -> tuple[
    dict[str, tuple[int, list[int]]],
    list[tuple[int, ExternalCall]],
    int,
    bool,
]:
    """BFS ``calls_out`` from ``start`` up to ``depth_cap`` hops,
    collecting every resolved/external throw reachable.

    Depth 0 is ``start`` itself. Cycle-safe (a ``seen`` set, matching
    ``walk_heritage``'s own BFS pattern).

    Returns:
        ``(resolved, external, bare_count, truncated)`` — ``resolved``
        maps a raised-type symbol id to its shallowest discovery depth
        and that depth's throw-site lines; ``truncated`` is ``True``
        when the walk hit ``depth_cap`` with unvisited callees still
        remaining (disclosed, never silently dropped).
    """
    seen = {start}
    frontier: deque[tuple[str, int]] = deque([(start, 0)])
    resolved: dict[str, tuple[int, list[int]]] = {}
    external: list[tuple[int, ExternalCall]] = []
    bare_count = 0
    truncated = False
    while frontier:
        node, depth = frontier.popleft()
        for type_id in index.throws_out.get(node, []):
            lines = index.throws_lines.get((node, type_id), [])
            if type_id not in resolved or depth < resolved[type_id][0]:
                resolved[type_id] = (depth, lines)
        external.extend(
            (depth, ext) for ext in index.throws_external_out.get(node, [])
        )
        bare_count += len(index.throws_bare_out.get(node, []))
        callees = index.calls_out.get(node, [])
        if depth >= depth_cap:
            if any(c not in seen for c in callees):
                truncated = True
            continue
        for callee in callees:
            if callee in seen:
                continue
            seen.add(callee)
            frontier.append((callee, depth + 1))
    return resolved, external, bare_count, truncated


def _throws_row(sym: Symbol, lines: list[int]) -> str:
    """One text row for a resolved throw hit."""
    site = ",".join(str(n) for n in lines) if lines else "?"
    return f"{_sym_line(sym)}  (L{site})"


def _throws_external_row(ext: ExternalCall) -> str:
    """One text row for an external (stdlib/third-party) throw hit."""
    site = ",".join(str(n) for n in ext.lines) if ext.lines else "?"
    return f"  L{site}  (external) {clip_middle(ext.callee)}"


def _throws_lang_filter(
    index: MapIndex,
    resolved: list[tuple[Symbol, int, list[int]]],
    external: list[ExternalCall],
    lang: str,
) -> tuple[list[tuple[Symbol, int, list[int]]], list[ExternalCall], int]:
    """Narrow gathered throws hits to one language.

    ``resolved`` is filtered by each raised type's own
    ``Symbol.language`` (available directly); ``external`` is filtered
    by the call site's *caller* language via ``_caller_language``,
    since an external (stdlib/third-party) callee has no language of
    its own to check.

    Returns:
        ``(kept_resolved, kept_external, filtered_out)``.
    """
    kept_resolved = [r for r in resolved if r[0].language == lang]
    kept_external = [
        ext for ext in external if _caller_language(index, ext.caller) == lang
    ]
    filtered_out = (len(resolved) - len(kept_resolved)) + (
        len(external) - len(kept_external)
    )
    return kept_resolved, kept_external, filtered_out


def _throws_gather(
    index: MapIndex,
    sym: Symbol,
    transitive: bool,
    depth: int,
    lang: str | None,
) -> tuple[
    list[tuple[Symbol, int, list[int]]],
    list[ExternalCall],
    int,
    int,
    bool,
    int,
]:
    """Compute one throws query's result set, one level or transitive.

    Split out of ``_run_throws`` purely to keep that function's
    cyclomatic complexity under the project's Ruff limit — behaviorally
    this is still the same "gather, then render" split every other
    ``_run_*`` action already uses.

    Args:
        index: Loaded map index.
        sym: Resolved target symbol.
        transitive: Walk the call graph instead of one level.
        depth: Hop cap for a transitive walk (ignored otherwise).
        lang: Restrict the gathered ``resolved``/``external`` hits to
            one language (see ``_throws_lang_filter``). ``None``
            applies no filter.

    Returns:
        ``(resolved, external, bare_count, ambiguous_count,
        truncated, lang_filtered_out)`` — ``resolved`` is ``(symbol,
        depth, lines)`` triples (``depth`` always ``0`` for a
        one-level query); ``truncated``/non-zero ``ambiguous_count``
        only ever apply to a transitive walk / a one-level query
        respectively (ambiguous-name disclosure is scoped
        to the target itself, the same way ``_run_heritage`` already
        does for supertypes); ``lang_filtered_out`` is the count of
        hits ``lang`` excluded (always ``0`` when ``lang`` is
        ``None``).
    """
    if not transitive:
        direct, external, bare_count, ambiguous_count = _throws_direct(
            index, sym.id
        )
        resolved = [(s, 0, lines) for s, lines in direct]
        truncated = False
    else:
        resolved_map, external_hits, bare_count, truncated = (
            _walk_throws_transitive(index, sym.id, depth)
        )
        resolved = [
            (index.symbols_by_id[tid], d, lines)
            for tid, (d, lines) in resolved_map.items()
            if tid in index.symbols_by_id
        ]
        resolved.sort(key=lambda r: (r[1], relevance_key(r[0], index)))
        external = [ext for _depth, ext in external_hits]
        ambiguous_count = 0

    if lang is None:
        return resolved, external, bare_count, ambiguous_count, truncated, 0

    kept_resolved, kept_external, filtered_out = _throws_lang_filter(
        index, resolved, external, lang
    )
    return (
        kept_resolved,
        kept_external,
        bare_count,
        ambiguous_count,
        truncated,
        filtered_out,
    )


def _print_throws_json(
    index: MapIndex,
    sym: Symbol,
    resolved: list[tuple[Symbol, int, list[int]]],
    external: list[ExternalCall],
    bare_count: int,
    ambiguous_count: int,
    transitive: bool,
    depth: int,
    truncated: bool,
    budget: int | None,
    limit: int,
    coverage: str | None,
    language_supported: bool,
    lang: str | None,
    lang_filtered_out: int,
) -> None:
    """JSON rendering for ``_run_throws``."""
    entries = [
        {**_sym_json(index, s), "depth": d, "lines": lines}
        for s, d, lines in resolved
    ]
    entries.extend(
        {"external": True, "text": ext.callee, "lines": ext.lines}
        for ext in external
    )
    kept, meter = _fit_entries(entries, budget, limit)
    doc = {
        "action": "throws",
        "target": sym.id,
        "transitive": transitive,
        "results": kept,
        "repo_defined": len(resolved),
        "external": len(external),
        "bare_reraise": bare_count,
        "meta": meter.as_dict(),
    }
    if transitive:
        doc["depth"] = depth
        doc["truncated"] = truncated
    if ambiguous_count:
        doc["ambiguous"] = ambiguous_count
    if coverage:
        doc["coverage_warning"] = coverage
    if not language_supported:
        doc["language_supported"] = False
    if lang is not None:
        doc["lang_filter"] = lang
        doc["lang_filtered_out"] = lang_filtered_out
    print(json.dumps(doc, indent=2))


def _throws_text_lines(
    sym: Symbol,
    resolved: list[tuple[Symbol, int, list[int]]],
    external: list[ExternalCall],
    transitive: bool,
) -> tuple[str, list[str]]:
    """Build ``_run_throws``' text result prefix + data rows.

    Returns:
        ``(prefix, rows)`` — ``prefix`` holds the non-droppable summary
        line (and, under ``--transitive``, the ``[target]`` label
        line), kept separate from ``rows`` (one throw site each) so
        truncation's "N of TOTAL omitted" count reflects data rows
        only, not these header lines.
    """
    prefix_lines: list[str] = []
    if resolved or external:
        total = len(resolved) + len(external)
        prefix_lines.append(
            f"{total} throw site(s): {len(resolved)} repo-defined, "
            f"{len(external)} external"
        )
    if transitive and resolved:
        prefix_lines.append(f"{_sym_line(sym)}  [target]")
    rows: list[str] = []
    for s, d, throw_lines in resolved:
        row_prefix = "  " * d if transitive else ""
        rows.append(f"{row_prefix}{_throws_row(s, throw_lines)}")
    rows.extend(_throws_external_row(ext) for ext in external)
    return "\n".join(prefix_lines), rows


def _throws_text_notes(
    bare_count: int,
    ambiguous_count: int,
    truncated: bool,
    depth: int,
    lang: str | None,
    sym_language: str,
    lang_mismatch: bool,
    lang_filtered_out: int,
) -> None:
    """Print ``_run_throws``' disclosure notes (stderr, unconditional)."""
    if lang_mismatch:
        print(
            f"  note: target's own language ({sym_language}) doesn't "
            f"match --lang {lang} — no results can match",
            file=sys.stderr,
        )
    if lang is not None and lang_filtered_out:
        print(
            f"  note: --lang {lang} filter applied — "
            f"{lang_filtered_out} throw site(s) in another language "
            "excluded",
            file=sys.stderr,
        )
    if bare_count:
        print(
            f"  note: {bare_count} re-raise site(s) omitted — type "
            "depends on the enclosing handler, not tracked",
            file=sys.stderr,
        )
    if ambiguous_count:
        print(
            f"  note: {ambiguous_count} additional raised-type name(s) "
            "resolved ambiguously — not counted here",
            file=sys.stderr,
        )
    if truncated:
        print(
            f"  note: reached the transitive depth cap ({depth}) with "
            "callees still unwalked — results may be incomplete; "
            "raise --depth to widen",
            file=sys.stderr,
        )


def _run_throws(
    index: MapIndex,
    sym: Symbol,
    transitive: bool,
    depth: int,
    as_json: bool,
    limit: int,
    budget: int | None,
    lang: str | None = None,
) -> tuple[int, Meter | None]:
    """Execute the throws action: what calling ``sym`` can raise.

    One level (default) reads ``sym``'s own throw/raise sites (plus,
    Java only, its declared ``throws`` clause — indistinguishable in
    the data, both describe the same "error surface" question, see
    ``model.RawThrow``'s docstring). ``--transitive`` additionally
    walks ``sym``'s own call graph up to ``--depth`` hops (default
    ``DEFAULT_THROWS_DEPTH``), unioning every throw found along the
    way and disclosing when the depth cap truncated the walk.

    Args:
        index: Loaded map index.
        sym: Resolved target symbol.
        transitive: Walk the call graph instead of one level.
        depth: Hop cap for a transitive walk (ignored otherwise).
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.
        lang: Restrict results to one language (e.g. ``"java"``) —
            cuts cross-language noise on a multi-language repo.
            ``None`` (default) applies no filter. For a one-level
            query, a mismatch between ``lang`` and ``sym.language``
            necessarily empties the result (disclosed explicitly
            rather than reading as "target throws nothing").

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        an empty result.
    """
    language_supported = languages.exception_handling_supported(sym.language)
    if language_supported:
        (
            resolved,
            external,
            bare_count,
            ambiguous_count,
            truncated,
            lang_filtered_out,
        ) = _throws_gather(index, sym, transitive, depth, lang)
    else:
        resolved, external, bare_count, ambiguous_count = [], [], 0, 0
        truncated, lang_filtered_out = False, 0
    lang_mismatch = (
        lang is not None and not transitive and lang != sym.language
    )
    coverage = _coverage_note(index)
    if as_json:
        _print_throws_json(
            index,
            sym,
            resolved,
            external,
            bare_count,
            ambiguous_count,
            transitive,
            depth,
            truncated,
            budget,
            limit,
            coverage,
            language_supported,
            lang,
            lang_filtered_out,
        )
        return EXIT_OK, None

    prefix, rows = _throws_text_lines(sym, resolved, external, transitive)
    _throws_text_notes(
        bare_count,
        ambiguous_count,
        truncated,
        depth,
        lang,
        sym.language,
        lang_mismatch,
        lang_filtered_out,
    )
    if not rows:
        if not language_supported:
            scope = (
                "permanently excluded from"
                if sym.language in _NO_EXCEPTION_SYNTAX
                else "not covered by"
            )
            print(
                f"(throws not tracked for {sym.id} — {sym.language} is "
                f"{scope} this query; see `dekko query throws --help`)"
            )
        else:
            print(f"(no throws found for {sym.id})")
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_OK, None
    return EXIT_OK, _emit_lines(rows, budget, limit, prefix=prefix)


# JS/TS catch clauses are never type-discriminated at the syntax level
# (see ``languages.LanguageSpec.catch_query``'s docstring) — a real,
# disclosed precision gap worth stating in the
# command's own output, not just ``--help`` text, so an agent running
# this against a JS/TS-heavy repo doesn't over-trust a near-empty
# result.
_CATCHES_CAVEAT = (
    "JS/TS catch clauses are almost never type-annotated at the "
    "syntax level — a match here is either a rare typed `catch (e: "
    "Type)` (TS only) or a catch-all (which always matches regardless "
    "of type); a near-empty result on a JS/TS-heavy repo is a weak "
    "signal, not proof nothing catches this type. Also: matching is "
    "exact-name-only (v1) — a catch of a supertype of the queried "
    "type is not detected as a match."
)


def _catches_excluded_file_count(
    index: MapIndex,
) -> tuple[int, int, tuple[str, ...]]:
    """``(excluded, total, languages)`` mapped files not covered by
    throws/catches.

    ``excluded`` counts files whose recorded language (Rust/Go/C, or
    any Tier-2 generic-grammar language) never extracts throw/catch
    sites at all — see ``languages.exception_handling_supported``.
    ``total`` is every mapped file, so the caller can render a "N of
    TOTAL" disclosure. ``languages`` lists the distinct excluded
    languages actually present in this repo, sorted — the caller uses
    this instead of a static "Rust/Go/C" string so the disclosure
    names what's really excluded here (e.g. a JS/TS repo whose only
    excluded files are bash scripts should say "bash", not
    "Rust/Go/C", which would be actively misleading).
    """
    total = len(index.languages_by_path)
    excluded = 0
    excluded_langs: set[str] = set()
    for lang in index.languages_by_path.values():
        if not languages.exception_handling_supported(lang):
            excluded += 1
            excluded_langs.add(lang)
    return excluded, total, tuple(sorted(excluded_langs))


def _catch_site_matches(site: CatchSite, target: str) -> bool:
    """Whether one catch clause would handle a raised type named
    ``target`` — exact-name-or-catch-all only (the documented v1
    scope; no supertype-aware matching)."""
    return site.bare or target in site.type_names


def _catch_row(index: MapIndex, site: CatchSite) -> str:
    """One text row for a matching catch clause."""
    label = "catch-all" if site.bare else ", ".join(site.type_names)
    return (
        f"{site.path}:{site.line}  [{label}]  "
        f"{_caller_label(index, site.caller)}"
    )


def _catch_entry(site: CatchSite) -> dict:
    """One JSON entry for a matching catch clause."""
    return {
        "path": site.path,
        "line": site.line,
        "caller": site.caller,
        "type_names": site.type_names,
        "bare": site.bare,
    }


def _lang_filter_catches(
    index: MapIndex, hits: list[CatchSite], lang: str
) -> tuple[list[CatchSite], dict[str, int]]:
    """Narrow ``hits`` to one recorded language, tallying what was
    removed by the excluded site's own language for disclosure.

    Returns:
        ``(kept, removed_by_lang)`` — ``removed_by_lang`` maps each
        excluded site's language (``"unknown"`` if the path has no
        recorded language) to how many sites of that language were
        dropped.
    """
    kept: list[CatchSite] = []
    removed_by_lang: dict[str, int] = {}
    for site in hits:
        site_lang = index.languages_by_path.get(site.path)
        if site_lang == lang:
            kept.append(site)
        else:
            key = site_lang or "unknown"
            removed_by_lang[key] = removed_by_lang.get(key, 0) + 1
    return kept, removed_by_lang


def _lang_filter_breakdown_text(removed_by_lang: dict[str, int]) -> str:
    """Render a ``removed_by_lang`` tally as ``"28 javascript, 2
    typescript"`` — highest count first, alphabetical on ties."""
    ordered = sorted(removed_by_lang.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{count} {name}" for name, count in ordered)


def _print_catches_json(
    target: str,
    hits: list[CatchSite],
    exact_count: int,
    catch_all_count: int,
    budget: int | None,
    limit: int,
    coverage: str | None,
    has_jsts: bool,
    excluded: int,
    total: int,
    lang_list: str,
    lang: str | None,
    lang_filtered_out: int,
) -> None:
    """JSON rendering for ``_run_catches``."""
    entries = [_catch_entry(s) for s in hits]
    kept, meter = _fit_entries(entries, budget, limit)
    doc = {
        "action": "catches",
        "target": target,
        "results": kept,
        "exact_matches": exact_count,
        "catch_all_matches": catch_all_count,
        "meta": meter.as_dict(),
    }
    if lang is not None:
        doc["lang_filter"] = lang
        doc["lang_filtered_out"] = lang_filtered_out
    if has_jsts:
        doc["note"] = _CATCHES_CAVEAT
    if coverage:
        doc["coverage_warning"] = coverage
    if excluded:
        doc["language_coverage"] = {
            "excluded_files": excluded,
            "total_files": total,
            "reason": (f"{lang_list} are not covered by throws/catches"),
        }
    print(json.dumps(doc, indent=2))


def _catches_text_notes(
    lang: str | None,
    lang_filtered_out: int,
    lang_breakdown: dict[str, int],
    has_jsts: bool,
    excluded: int,
    total: int,
    lang_list: str,
) -> None:
    """Print ``_run_catches``' disclosure notes (stderr, unconditional)."""
    if lang is not None and lang_filtered_out:
        breakdown = _lang_filter_breakdown_text(lang_breakdown)
        print(
            f"  note: --lang {lang} filter applied — "
            f"{lang_filtered_out} catch clause(s) in another language "
            f"excluded ({breakdown})",
            file=sys.stderr,
        )
    if has_jsts:
        print(f"  note: {_CATCHES_CAVEAT}", file=sys.stderr)
    if excluded:
        print(
            f"  note: {excluded:,} of {total:,} mapped files are in a "
            f"language ({lang_list}) this query doesn't cover; results "
            "only reflect the other "
            f"{total - excluded:,} files",
            file=sys.stderr,
        )


def _run_catches(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
    lang: str | None = None,
) -> tuple[int, Meter | None]:
    """Execute the catches action: who catches an exception of type
    ``target``.

    Matches every clause across the repo by name against
    ``CatchSite.type_names`` (or a catch-all clause, which always
    matches) — a repo-wide scan, like ``uses``/``type``/``importers``,
    not a ``resolve_target`` lookup, since the common case is ``target``
    naming a stdlib/third-party type that was never extracted as a
    repo ``Symbol`` at all (see ``model.CatchSite``'s docstring).

    Args:
        index: Loaded map index.
        target: Raised type name to search for (e.g. ``ConfigError``,
            ``ValueError``).
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.
        lang: Restrict results to one language (e.g. ``"java"``) —
            cuts cross-language noise on a multi-language repo.
            ``None`` (default) applies no filter.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        an empty result.
    """
    hits = [s for s in index.catches if _catch_site_matches(s, target)]
    lang_filtered_out = 0
    lang_breakdown: dict[str, int] = {}
    if lang is not None:
        hits, lang_breakdown = _lang_filter_catches(index, hits, lang)
        lang_filtered_out = sum(lang_breakdown.values())
    # Exact type-name matches sort ahead of catch-all matches (which
    # match every query regardless of type) so the higher-signal rows
    # survive --limit/--budget truncation first; lexical path/line/
    # caller order is only the tiebreaker within each group.
    hits.sort(key=lambda s: (s.bare, s.path, s.line, s.caller))
    exact_count = sum(1 for s in hits if not s.bare)
    catch_all_count = sum(1 for s in hits if s.bare)
    coverage = _coverage_note(index)
    excluded, total, excluded_langs = _catches_excluded_file_count(index)
    lang_list = "/".join(excluded_langs) if excluded_langs else "Rust/Go/C"
    # The JS/TS caveat only applies to a repo that actually has JS/TS
    # files -- printing it unconditionally is noise on a
    # 100%-Go/C++/Python repo, where it can never be relevant.
    has_jsts = any(
        site_lang in {"javascript", "typescript", "tsx"}
        for site_lang in index.languages_by_path.values()
    )
    if as_json:
        _print_catches_json(
            target,
            hits,
            exact_count,
            catch_all_count,
            budget,
            limit,
            coverage,
            has_jsts,
            excluded,
            total,
            lang_list,
            lang,
            lang_filtered_out,
        )
        return EXIT_OK, None
    header = (
        f"{len(hits)} catch clause(s) match '{target}': "
        f"{exact_count} exact, {catch_all_count} catch-all"
        if hits
        else ""
    )
    rows = [_catch_row(index, s) for s in hits]
    _catches_text_notes(
        lang,
        lang_filtered_out,
        lang_breakdown,
        has_jsts,
        excluded,
        total,
        lang_list,
    )
    if not rows:
        print(f"(no catch clauses would handle '{target}')")
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_OK, None
    return EXIT_OK, _emit_lines(rows, budget, limit, prefix=header)


# Caveat surfaced in ``env``'s own output (not just ``--help``),
# matching ``catches``'/``throws``' precedent of disclosing scope
# limits in the command's own result, not only reference docs: disclose
# the scope boundary in the same document a user would read to learn
# the command exists.
_ENV_CAVEAT = (
    "detects statically-known getenv-shaped read call sites only — "
    "not a general string-literal search, not assignment/data-flow "
    'tracking ("where does the value end up" is out of scope), and '
    "not config-file (YAML/JSON/TOML/.env) key tracing. A dynamic key "
    "(os.getenv(some_var), an f-string/template-literal key) is "
    "correctly invisible here — no attempt is made to guess it."
)


def _env_call_display(call: str, key: str) -> str:
    """Reconstruct a readable call-expression string for one env-read
    row (``os.getenv("KEY")``, ``os.environ["KEY"]``,
    ``process.env.KEY``) from its stored ``call`` shape label and
    literal ``key``.

    A second, default-value argument the original call may have had
    (``os.getenv("PORT", "8080")``) is never reconstructed here — the
    extractor only captures the key argument (see ``model.EnvRead``'s
    docstring), so there is nothing to show for it.
    """
    if call == "process.env":
        return f"process.env.{key}"
    if call.endswith("[]"):
        return f'{call[:-2]}["{key}"]'
    return f'{call}("{key}")'


def _env_caller_label(index: MapIndex, read: EnvRead) -> str:
    """Human-readable label for an env-read's enclosing definition.

    ``caller_id`` is ``None`` for a module-level read (see
    ``model.EnvRead``'s docstring) — rendered the same "<module
    level>" way every other module-level-origin fact already is
    (``_caller_label``'s throws/catches counterpart), just without a
    ``MODULE_CALLER_SUFFIX`` pseudo-id round trip: ``EnvRead`` stores
    ``None`` directly since nothing else needs to look this fact up
    by id.
    """
    if read.caller_id is None:
        return f"{read.path} <module level>"
    sym = index.symbols_by_id.get(read.caller_id)
    return sym.qualname if sym is not None else read.caller_id


def _env_row(read: EnvRead) -> str:
    """One text row for an ``env`` hit."""
    call = _env_call_display(read.call, read.key)
    return f"{read.path}:{read.line}   {call}"


def _env_entry(index: MapIndex, read: EnvRead) -> dict:
    """One JSON entry for an ``env`` hit."""
    return {
        "path": read.path,
        "line": read.line,
        "key": read.key,
        "call": read.call,
        "caller": _env_caller_label(index, read),
    }


def _run_env_not_found(index: MapIndex, needle: str) -> int:
    """Report an ``env`` target with zero matching read sites."""
    print(f"dekko: no env-var reads found for '{needle}'", file=sys.stderr)
    close = _close_names(
        needle, sorted(index.env_reads_by_key), exclude_verbatim=True
    )
    if close:
        print("closest env vars: " + ", ".join(close), file=sys.stderr)
    coverage = _coverage_note(index)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    return EXIT_NOT_FOUND


def _run_env(
    index: MapIndex,
    needle: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the env action: every read site for one literal env-var
    name.

    Exact match only against ``index.env_reads_by_key`` — no loose/
    token matching needed, since env-var names are conventionally
    atomic ``SCREAMING_SNAKE_CASE`` tokens, not composite type-
    annotation text the way ``type``'s matching needs.
    Case-sensitive: ``DATABASE_URL`` and ``database_url`` are
    genuinely different keys (see ``model.EnvRead``'s docstring).

    Args:
        index: Loaded map index.
        needle: Literal env-var name to search for.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        a not-found result.
    """
    reads = index.env_reads_by_key.get(needle, [])
    if not reads:
        return _run_env_not_found(index, needle), None
    reads = sorted(reads, key=lambda r: (is_test_path(r.path), r.path, r.line))
    # Computed once, regardless of as_json, mirroring
    # every other query action (_run_throws/_run_heritage/etc.) --
    # `env`'s text-mode success branch used to skip this entirely
    # (never even computed), the one text path where a symlink/
    # unsupported-file coverage gap went completely undisclosed.
    coverage = _coverage_note(index)
    if as_json:
        entries = [_env_entry(index, r) for r in reads]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "action": "env",
            "key": needle,
            "results": kept,
            "note": _ENV_CAVEAT,
            "meta": meter.as_dict(),
        }
        if coverage:
            doc["coverage_warning"] = coverage
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    print(f"  note: {_ENV_CAVEAT}", file=sys.stderr)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    lines = [_env_row(r) for r in reads]
    return EXIT_OK, _emit_lines(lines, budget, limit)


def _env_list_row(key: str, count: int) -> str:
    """One text row for the ``env --list`` aggregate view."""
    return f"{count:>6}  {key}"


def _env_list_entry(key: str, count: int) -> dict:
    """One JSON entry for the ``env --list`` aggregate view."""
    return {"key": key, "read_sites": count}


def _run_env_list(
    index: MapIndex,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute ``env --list``: every distinct env-var key read
    anywhere in the repo, ranked by read-site count descending — the
    aggregate view, closer in shape to ``unused``'s flat listing than
    to a ``--by``-grouped report (no natural sub-grouping beyond
    "distinct key, sorted by count").

    Args:
        index: Loaded map index.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        an empty result.
    """
    counts = sorted(
        ((key, len(reads)) for key, reads in index.env_reads_by_key.items()),
        key=lambda kv: (-kv[1], kv[0]),
    )
    coverage = _coverage_note(index)
    if not counts:
        if as_json:
            doc = {
                "action": "env",
                "list": True,
                "distinct_keys": 0,
                "results": [],
                "note": _ENV_CAVEAT,
                "meta": {},
            }
            if coverage:
                doc["coverage_warning"] = coverage
            print(json.dumps(doc, indent=2))
            return EXIT_OK, None
        print("dekko: no statically-known env-var reads found")
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_OK, None
    files = {
        r.path for reads in index.env_reads_by_key.values() for r in reads
    }
    if as_json:
        entries = [_env_list_entry(k, c) for k, c in counts]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "action": "env",
            "list": True,
            "distinct_keys": len(counts),
            "files": len(files),
            "results": kept,
            "note": _ENV_CAVEAT,
            "meta": meter.as_dict(),
        }
        if coverage:
            doc["coverage_warning"] = coverage
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    header = (
        f"dekko: {len(counts)} distinct env vars read across "
        f"{len(files)} files"
    )
    print(f"  note: {_ENV_CAVEAT}", file=sys.stderr)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    lines_out = [_env_list_row(k, c) for k, c in counts]
    return EXIT_OK, _emit_lines(lines_out, budget, limit, prefix=header)


def _shadow_note(index: MapIndex, target: str) -> str | None:
    """Caveat when an in-repo symbol shares the queried external name.

    An in-repo declaration sharing the target's bare name can suppress
    or corrupt receiver-qualified external-call resolution for that
    name repo-wide (e.g. tensorflow's own ``np_array_ops.py::
    array`` shadowed ``np.array(...)``: ``find_usages("array")``
    returned one near-miss hit instead of the ~5,967 real ones, with
    no signal anything was off). This doesn't attempt to detect
    *whether* a given result was actually corrupted — that would need
    re-deriving each call site's receiver binding — it flags the
    precondition (a same-name in-repo symbol exists) unconditionally,
    the same way ``query_symbol`` already discloses "+N ambiguous call
    sites not counted" rather than staying silent about a resolver
    blind spot.

    Args:
        index: Loaded map index.
        target: The external-reference base name queried.

    Returns:
        A one-line caveat, or ``None`` when no in-repo symbol shares
        the name.
    """
    if not (
        index.symbols_by_name.get(target)
        or index.symbols_by_qualname.get(target)
    ):
        return None
    return (
        f"'{target}' is also an in-repo symbol name — this result may "
        "be incomplete if a same-named in-repo definition shadowed "
        f"some external call sites; cross-check with `query callers "
        f"{target}` (or `get_callers`)"
    )


# ``externals_by_name`` is keyed on the *last* callee segment, which is what
# ``find_usages``'s schema documented, and which cannot answer the most natural
# question an agent asks -- "who uses chalk?" -- because every
# ``chalk.red(..)`` is filed under ``red``. It looked like an extractor gap; it
# wasn't (283 chalk sites were in the map). ``uses`` now matches three ways.
MATCH_BASE = "base"
MATCH_BINDING = "binding"
MATCH_MODULE = "module"
MATCH_PATH = "path"
_NODE_PREFIX = "node:"
_TOP_MEMBERS = 5


def _bare_source(index: MapIndex, path: str, imp: Import) -> str:
    """``bare_import_source`` with a leading ``node:`` stripped."""
    lang = index.languages_by_path.get(path, "")
    return bare_import_source(imp, lang).removeprefix(_NODE_PREFIX)


def _uses_matches(
    index: MapIndex, target: str
) -> tuple[list[ExternalCall], dict[tuple[str, str], str]]:
    """Every external call that ``uses <target>`` should list, and how.

    Four match kinds, first one wins per row:

    - ``base``: last segment == target (``uses run`` -> ``subprocess.
      run``; the original behavior, unchanged).
    - ``binding``: first segment == target *and* target is an import
      binding in the calling file (``uses chalk`` -> ``chalk.red``).
      The import gate is what keeps ``uses path`` from returning 48
      local variables named ``path`` (42% of the ungated hits on
      claude-code): the same test ``resolver._receiver_is_external``
      applies at resolve time, re-run here against ``imports_by_path``.
    - ``path``: a Rust row written ``target::..`` (``uses serde_json``
      -> ``serde_json::from_value``). A crate is called by path with
      no ``use`` of its own name, and a ``::`` head is never a local
      variable, so no import gate is needed.
    - ``module``: the calling file imports some binding ``b`` from a
      source whose bare form == target, and the row's first segment (or
      its only segment) == ``b`` (``uses numpy`` -> ``np.array``;
      ``uses fs`` -> a bare ``existsSync(..)`` from ``import
      {existsSync} from 'fs'``).

    Args:
        index: Loaded map index.
        target: The name as typed.

    Returns:
        The matched rows (deduplicated by ``(caller, callee)``) and a
        map from that key to the match kind.
    """
    want = target.removeprefix(_NODE_PREFIX)
    kinds: dict[tuple[str, str], str] = {}
    rows: list[ExternalCall] = []

    def take(ext: ExternalCall, kind: str) -> None:
        key = (ext.caller, ext.callee)
        if key not in kinds:
            kinds[key] = kind
            rows.append(ext)

    for ext in index.externals_by_name.get(target, []):
        take(ext, MATCH_BASE)
    for ext in index.externals_by_head.get(target, []):
        path = ext.caller.split("::", 1)[0]
        if any(i.name == target for i in index.imports_by_path.get(path, [])):
            take(ext, MATCH_BINDING)
        elif _rust_path_row(ext, target):
            take(ext, MATCH_PATH)
    for ext in _module_bound_externals(index, want):
        take(ext, MATCH_MODULE)
    return rows, kinds


def _rust_path_row(ext: ExternalCall, head: str) -> bool:
    """Whether ``ext`` is a Rust call written ``head::..``."""
    path = ext.caller.split("::", 1)[0]
    return path.endswith(".rs") and ext.callee.lstrip().startswith(f"{head}::")


def _module_bindings(index: MapIndex, source: str) -> dict[str, set[str]]:
    """File path → local names imported from bare source ``source``."""
    out: dict[str, set[str]] = {}
    for path, imps in index.imports_by_path.items():
        names = {
            i.name for i in imps if _bare_source(index, path, i) == source
        }
        if names:
            out[path] = names
    return out


def _module_bound_externals(
    index: MapIndex, source: str
) -> list[ExternalCall]:
    """External calls whose head is a binding imported from ``source``."""
    bindings = _module_bindings(index, source)
    if not bindings:
        return []
    found: list[ExternalCall] = []
    for exts in index.externals_by_name.values():
        for ext in exts:
            names = bindings.get(ext.caller.split("::", 1)[0])
            if not names:
                continue
            parts = callee_segments(ext.callee)
            if parts and parts[0] in names:
                found.append(ext)
    return found


def _uses_numbers(
    index: MapIndex, target: str, exts: list[ExternalCall]
) -> tuple[int, int, int, Counter[str]]:
    """``(sites, files, importing_files, member_histogram)`` for a
    ``uses`` result -- shared by the text header and the JSON summary
    so the two can't disagree."""
    sites = sum(len(e.lines) or 1 for e in exts)
    files = {e.caller.split("::", 1)[0] for e in exts}
    members: Counter[str] = Counter()
    for e in exts:
        member = _uses_member(target, callee_segments(e.callee))
        if member:
            members[member] += len(e.lines) or 1
    importing = sum(
        1
        for path, imps in index.imports_by_path.items()
        if any(_imports_target(index, path, i, target) for i in imps)
    )
    return sites, len(files), importing, members


def _uses_member(target: str, parts: list[str]) -> str | None:
    """The member of ``target`` a ``uses`` row calls, or ``None``.

    ``path.join(..)`` calls ``join``; so does a bare ``join(..)`` from
    ``import { join } from 'path'``, which is how most of a Node
    module's calls are written. A bare call of the target itself
    (``uses run`` matching ``run(..)``) names no member.
    """
    if len(parts) >= 2:
        return parts[1].split("(", 1)[0]
    if parts and parts[0] != target:
        return parts[0].split("(", 1)[0]

    return None


def _imports_target(
    index: MapIndex, path: str, imp: Import, target: str
) -> bool:
    """Whether one import of the file at ``path`` brings in ``target``:
    as its binding, from a source whose bare form is ``target``, or, in
    Rust, a ``use`` rooted at it (``use serde_json::Value;``)."""
    if imp.name == target:
        return True
    if _bare_source(index, path, imp) == target.removeprefix(_NODE_PREFIX):
        return True

    return path.endswith(".rs") and imp.source.split("::", 1)[0] == target


def _uses_summary(
    index: MapIndex, target: str, exts: list[ExternalCall]
) -> str:
    """The header lines for a non-empty ``uses`` result.

    A module-level question deserves a module-level answer before the
    rows: site and file counts, the member histogram (usually the real
    question behind "who uses chalk": what *of* chalk), and the honest
    denominator -- 520 claude-code files import ``React`` and 212 call
    sites are recorded, because ``external`` is a *call* bucket and
    ``React.FC`` in type position or JSX never lands in it.
    """
    sites, files, importing, members = _uses_numbers(index, target, exts)
    lines = [f"{target}: {sites} call sites in {files} files"]
    if members:
        top = ", ".join(
            f"{m} {n}" for m, n in members.most_common(_TOP_MEMBERS)
        )
        rest = len(members) - _TOP_MEMBERS
        lines.append(
            f"  top members: {top}" + (f", +{rest} more" if rest > 0 else "")
        )
    if importing:
        lines.append(
            f"  imported by {importing} files; type-position, JSX, and "
            "property reads are not recorded (calls only)"
        )
    return "\n".join(lines)


_UNSUGGESTABLE = re.compile(r"[\s()\[\]{}\"'`<>…]")


def _suggestable(name: str) -> bool:
    """Whether a name is fit to print as a "closest external names" hint.

    The pool is built from external callee heads and bases plus import
    sources. A head can be a canonical marker (``expect()``, ``[]``,
    ``""``) or, on a map written before receivers were canonicalized,
    a fragment of source text (``expect(result``); neither is a name
    anyone can pass back to ``uses``. Import sources such as
    ``node:fs`` or ``@scope/pkg`` are, and pass.
    """
    return len(name) <= 40 and not _UNSUGGESTABLE.search(name)


def _run_uses_not_found(index: MapIndex, target: str) -> int:
    """Report a ``uses`` target with zero external matches."""
    internal = index.symbols_by_name.get(
        target
    ) or index.symbols_by_qualname.get(target)
    if internal:
        print(
            f"dekko: '{target}' is an internal symbol, not an "
            "external reference — 'uses'/'find_usages' only "
            "covers out-of-repo names; try `query callers "
            f"{target}` (or the `get_callers` tool), which lists its "
            "callers and its value references",
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND
    print(f"dekko: no external reference matches '{target}'", file=sys.stderr)
    # A ``ns::f`` head (a C++ namespace) is never a local variable.
    unbound = [
        e
        for e in index.externals_by_head.get(target, [])
        if not e.callee.lstrip().startswith(f"{target}::")
    ]
    if unbound:
        n = sum(len(e.lines) or 1 for e in unbound)
        print(
            f"  note: '{target}' appears as a receiver in {n} call "
            "site(s), but never as an import binding in those files; "
            "those are local variables, not a module",
            file=sys.stderr,
        )
    sources = {
        _bare_source(index, path, i)
        for path, imps in index.imports_by_path.items()
        for i in imps
    }
    pool = sorted(
        name
        for name in (
            set(index.externals_by_name)
            | set(index.externals_by_head)
            | sources
        )
        if _suggestable(name)
    )
    close = _close_names(target, pool, exclude_verbatim=True)
    if close:
        print("closest external names: " + ", ".join(close), file=sys.stderr)
    coverage = _coverage_note(index)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    return EXIT_NOT_FOUND


def _print_uses_json(
    index: MapIndex,
    target: str,
    exts: list[ExternalCall],
    kinds: dict[tuple[str, str], str],
    shadow: str | None,
    budget: int | None,
    limit: int,
) -> None:
    """JSON rendering for a non-empty ``uses`` result."""
    entries = [_uses_entry(e, kinds[(e.caller, e.callee)]) for e in exts]
    kept, meter = _fit_entries(entries, budget, limit)
    sites, files, importing, members = _uses_numbers(index, target, exts)
    doc = {
        "action": "uses",
        "name": target,
        "summary": {
            "sites": sites,
            "files": files,
            "importing_files": importing,
            "members": members.most_common(),
        },
        "results": kept,
        "meta": meter.as_dict(),
    }
    coverage = _coverage_note(index)
    if coverage:
        doc["coverage_warning"] = coverage
    if shadow:
        doc["shadow_warning"] = shadow
    print(json.dumps(doc, indent=2))


def _uses_entry(ext: ExternalCall, kind: str) -> dict:
    """One JSON entry for a ``uses`` hit.

    An external callee text is the whole receiver
    expression, arguments and nested function bodies included, so a
    fluent builder chain can run to 122,327 characters (claude-code's
    ``program.name(...)...version``). The label is clipped in the
    middle -- receiver and method survive -- and ``callee_truncated``
    says so; the full text stays in ``map.json``.
    """
    callee = clip_middle(ext.callee)
    entry = {
        "caller": ext.caller,
        "callee": callee,
        "lines": ext.lines,
        "match": kind,
    }
    if callee != ext.callee:
        entry["callee_truncated"] = True
    return entry


def _uses_rows(index: MapIndex, exts: list[ExternalCall]) -> list[str]:
    """Text rows for a non-empty ``uses`` result, one per call site."""
    rows: list[str] = []
    for ext in exts:
        path = ext.caller.split("::", 1)[0]
        if ext.caller.endswith(MODULE_CALLER_SUFFIX):
            label = "(module level)"
        else:
            s = index.symbols_by_id.get(ext.caller)
            label = signature(s) if s else ext.caller
        callee = clip_middle(ext.callee)
        for line in ext.lines or [0]:
            loc = f"{path}:{line}" if line else path
            rows.append(f"{loc}  {label}  [{callee}]")
    return rows


def _run_uses(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the uses action: who references an external name."""
    exts, kinds = _uses_matches(index, target)
    if not exts:
        return _run_uses_not_found(index, target), None
    exts = sorted(
        exts, key=lambda e: (is_test_path(e.caller), e.caller, e.callee)
    )
    shadow = _shadow_note(index, target)
    if as_json:
        _print_uses_json(index, target, exts, kinds, shadow, budget, limit)
        return EXIT_OK, None
    if shadow:
        print(f"  note: {shadow}", file=sys.stderr)
    return EXIT_OK, _emit_lines(
        _uses_rows(index, exts),
        budget,
        limit,
        prefix=_uses_summary(index, target, exts),
    )


def _source_matches(
    imp: Import, language: str, needle: str, exact: bool
) -> bool:
    """Whether an import's source text names ``needle``.

    Default (``exact=False``): a plain substring check against the raw
    stored ``Import.source``. Import source strings are already bare
    module/path text (``os.path``, ``../utils``,
    ``std::collections::HashMap``) with no generic/pointer wrapper
    syntax to see through, unlike ``type``'s identifier-token matching
    — a substring check alone correctly matches ``os.path`` against
    both ``import os.path`` and ``from os.path import join``.

    ``exact=True`` compares against ``bare_import_source(imp,
    language)`` instead of the raw ``imp.source`` — for JS/TS, the
    stored source has an arbitrary local binding name appended
    (``"react/useState"``, see ``extractor._imports_js``), which no
    developer would think to type; ``bare_import_source`` strips that
    back off so ``--exact "react"`` matches. Every other language's
    ``bare_import_source`` is a no-op (returns ``imp.source``
    unchanged), so this is a JS/TS-only behavior change. Trailing-
    slash-normalized either way so a relative source (``./utils`` vs.
    ``./utils/``) isn't a false negative.

    Args:
        imp: The matched ``Import`` entry.
        language: The importing file's language (``index.
            languages_by_path[path]``), used to pick the right
            bare-source stripping rule.
        needle: Text being searched for.
        exact: Match the literal bare source string instead of a
            substring.

    Returns:
        True when the import matches ``needle`` under the chosen mode.
    """
    if exact:
        bare = bare_import_source(imp, language)
        return bare.rstrip("/") == needle.rstrip("/")
    return needle in imp.source


def _importers_row(path: str, imp: Import, language: str) -> str:
    """One text row for an ``importers`` hit.

    Displays ``bare_import_source(imp, language)`` rather than the raw
    ``imp.source`` — for JS/TS, the stored source has an arbitrary
    local binding name appended (``"./engine/generateBones"`` for
    ``import { generateBones } from "./engine"``), which would
    otherwise print a submodule path that doesn't exist on disk.
    """
    bare = bare_import_source(imp, language)
    if not imp.name:
        return f"{path}  {bare}  (side-effect import)"
    return f"{path}  {bare}  (as {imp.name})"


def _importers_entry(path: str, imp: Import, language: str) -> dict:
    """One JSON entry for an ``importers`` hit.

    ``source`` is ``bare_import_source(imp, language)`` — see
    ``_importers_row`` for why.
    """
    return {
        "path": path,
        "local_name": imp.name or None,
        "source": bare_import_source(imp, language),
    }


def _run_importers_not_found(index: MapIndex, needle: str) -> int:
    """Report an ``importers`` target with zero matching imports."""
    print(f"dekko: no imports match '{needle}'", file=sys.stderr)
    if languages.is_supported(needle):
        print(
            "  note: this looks like a file path -- 'importers' "
            "matches an import string (e.g. 'org.foo.Bar', "
            "'./utils'), not a path; for a file's own importers, "
            f"try 'deps --file {needle}'",
            file=sys.stderr,
        )
    sources = sorted(
        {
            bare_import_source(imp, index.languages_by_path.get(path, ""))
            for path, imports in index.imports_by_path.items()
            for imp in imports
        }
    )
    close = _close_names(needle, sources, exclude_verbatim=True)
    if close:
        print("closest import sources: " + ", ".join(close), file=sys.stderr)
    coverage = _coverage_note(index)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    return EXIT_NOT_FOUND


def _run_importers(
    index: MapIndex,
    needle: str,
    exact: bool,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the importers action: files importing a matching source.

    Reconstructed at query time from ``index.imports_by_path`` rather
    than a pre-built reverse index — that dict is small (one entry per
    file, not per symbol), already fully loaded, and a full scan is
    O(files), the same "reconstruct vs. add an index field" call
    ``ambiguous.py``'s ``_raw_triples`` already made for a structurally
    identical tradeoff.

    Args:
        index: Loaded map index.
        needle: Raw import-source text (or substring) to search for.
        exact: Match the literal source string instead of a substring.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or a
        not-found result.
    """
    rows = [
        (path, imp)
        for path, imports in index.imports_by_path.items()
        for imp in imports
        if _source_matches(
            imp, index.languages_by_path.get(path, ""), needle, exact
        )
    ]
    if not rows:
        return _run_importers_not_found(index, needle), None
    rows.sort(key=lambda r: (is_test_path(r[0]), r[0], r[1].name))
    if as_json:
        entries = [
            _importers_entry(p, imp, index.languages_by_path.get(p, ""))
            for p, imp in rows
        ]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "action": "importers",
            "source": needle,
            "exact": exact,
            "results": kept,
            "meta": meter.as_dict(),
        }
        coverage = _coverage_note(index)
        if coverage:
            doc["coverage_warning"] = coverage
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    lines = [
        _importers_row(p, imp, index.languages_by_path.get(p, ""))
        for p, imp in rows
    ]
    return EXIT_OK, _emit_lines(lines, budget, limit)


def _type_matches(type_text: str | None, needle: str, exact: bool) -> bool:
    """Whether a stored ``params[].type``/``returns`` string names ``needle``.

    Types are raw, unparsed text straight from the tree-sitter type
    annotation node (``Optional[Config]``, ``Config | None``,
    ``*Config``, ``&mut Config``, ``Vec<Config>``) — there's no type AST
    to walk here, only string matching. ``exact=False`` (the default)
    tokenizes on non-identifier characters and requires ``needle`` to
    appear as a whole token, which matches every wrapper form above
    while still rejecting ``ConfigManager``/``AppConfig``. ``exact=True``
    requires the stripped type text to equal ``needle`` verbatim.

    Args:
        type_text: The stored type string, or ``None`` when the
            parameter/return has no declared type.
        needle: Type name being searched for.
        exact: Match the literal string instead of a bare token.

    Returns:
        True when ``type_text`` names ``needle`` under the chosen mode.
    """
    if not type_text:
        return False
    if exact:
        return type_text.strip() == needle
    return needle in _IDENT_RE.findall(type_text)


@dataclass
class TypeUsageRow:
    """One type-usage hit: an annotation naming the needle.

    Three sources feed the same row. A symbol's own signature
    (``Symbol.params``/``Symbol.returns``) gives ``site=None`` and the
    symbol's path/line. A type's declared field (``Symbol.fields``)
    gives ``usage="field"``, ``site="field"``, the field's line and
    ``symbol`` set to the type. A ``model.TypeUse`` record (a callback
    or returned arrow, a function-typed interface member, a method or
    overload signature, or a TS mention such as a cast) gives ``site``
    set to that node's type, its own path/line, and ``symbol`` set to
    the innermost enclosing definition, or ``None`` at module level.

    Attributes:
        symbol: The function/method whose signature matched, the type
            declaring a matched field, or the enclosing definition of
            a site row (``None`` when the site is module-level).
        usage: ``"param"``, ``"return"``, ``"field"``, or a
            ``TypeUse.usage`` (``"cast"``, ``"alias"``, ...).
        param_name: The parameter's or field's name, ``None`` for any
            other row.
        raw_type: The stored annotation text that matched.
        path: File of the hit.
        line: 1-based line of the hit.
        site: ``None`` for a symbol's own signature; otherwise
            ``"field"`` or the ``TypeUse.site`` node type
            (``"arrow_function"``, ``"as_expression"``, ...).
    """

    symbol: Symbol | None
    usage: str
    param_name: str | None
    raw_type: str
    path: str
    line: int
    site: str | None = None


def _site_label(site: str) -> str:
    """Human wording for a ``TypeUse.site`` node type."""
    return site.replace("_", " ")


def _type_usage_row(row: TypeUsageRow) -> str:
    """One text row for a type-usage hit."""
    if row.param_name is not None:
        tag = f"[{row.usage}: {row.param_name}]"
    else:
        tag = f"[{row.usage}]"
    if row.site is None and row.symbol is not None:
        return f"{_sym_line(row.symbol)}  {tag}"
    where = (
        f"in {row.symbol.qualname}"
        if row.symbol is not None
        else "(module level)"
    )
    label = _site_label(row.site or "")
    return f"{row.path}:{row.line}  {label} {where}  {tag}"


def _type_usage_entry(index: MapIndex, row: TypeUsageRow) -> dict:
    """One JSON entry for a type-usage hit.

    A symbol's own signature keeps the shape it always had (the
    symbol's fields plus ``usage``/``param_name``/``raw_type``). A
    site row is its own path/line plus ``site`` and an ``owner``
    (the enclosing symbol's rendering, or ``null``).
    """
    if row.site is None and row.symbol is not None:
        entry = _sym_json(index, row.symbol)
    else:
        entry = {
            "path": row.path,
            "line": row.line,
            "site": row.site,
            "owner": (
                _sym_json(index, row.symbol)
                if row.symbol is not None
                else None
            ),
        }
    entry["usage"] = row.usage
    if row.param_name is not None:
        entry["param_name"] = row.param_name
    entry["raw_type"] = row.raw_type
    return entry


def _type_reference_count(index: MapIndex, name: str) -> int:
    """Callers plus value references of every type named ``name``.

    ``query type`` reads signatures only, so a type built in literals
    and stored in fields has none; these edges are where it shows up.
    """
    return sum(
        len(index.calls_in.get(s.id, []))
        + len(index.referenced_in.get(s.id, []))
        for s in index.symbols_by_name.get(name, [])
        if s.kind in TYPE_KINDS
    )


def _run_type_not_found(index: MapIndex, needle: str) -> int:
    """Report a ``type`` target with zero matching functions/methods."""
    print(f"dekko: no results for type '{needle}'", file=sys.stderr)
    used = _type_reference_count(index, needle)
    if used:
        print(
            "  literals and constructions aren't recorded as type uses; "
            f"'dekko query callers {needle}' lists "
            f"{used} caller(s) and reference(s)",
            file=sys.stderr,
        )
    type_names = [
        s.name for s in index.symbols_by_id.values() if s.kind in TYPE_KINDS
    ]
    close = _close_names(needle, type_names, exclude_verbatim=True)
    if close:
        print("closest type names: " + ", ".join(close), file=sys.stderr)
    coverage = _coverage_note(index)
    if coverage:
        print(f"  note: {coverage}", file=sys.stderr)
    return EXIT_NOT_FOUND


def type_usage_rows(
    index: MapIndex, needle: str, exact: bool = False
) -> list[TypeUsageRow]:
    """Every param/return annotation naming ``needle``, repo-wide.

    The reusable core behind ``_run_type_usage`` (``dekko query type``/
    ``find_type_usages``) — factored out so a second call site
    (``workset``'s ``--type-impact``) can reuse the same matching logic
    without duplicating it. A pure read over data already on disk in
    ``map.json``, no resolver involvement, from two places: every
    ``function``/``method`` symbol's own ``returns``/``params[].type``
    (the only symbol kinds that carry them, see
    ``extractor._collect_definitions``), and every ``index.type_uses``
    record, the annotations on function-shaped nodes that are not
    symbols (a callback or returned arrow function, a function-typed
    interface member, a method/overload signature, and in TS every
    other place a type is written, see ``model.TypeUse``), and every
    type's own declared (not inferred) ``fields[].type``. Still not
    covered: JSX, and annotations outside TS that no signature or
    field holds.

    Args:
        index: Loaded map index.
        needle: Type name to search for.
        exact: Match the literal stored type text instead of a bare
            identifier token inside wrapper syntax.

    Returns:
        :class:`TypeUsageRow` rows, symbol-signature and site rows
        together, sorted by relevance of the symbol (most central/
        production code first; for a site row that is its enclosing
        definition), with module-level sites last in path/line order.
        A symbol appears once per matching param/return, so it can
        appear more than once (e.g. a function that both takes and
        returns the same type).
    """
    rows: list[TypeUsageRow] = []
    for sym in index.symbols_by_id.values():
        if sym.kind not in ("function", "method"):
            continue
        if _type_matches(sym.returns, needle, exact):
            rows.append(
                TypeUsageRow(
                    sym, "return", None, sym.returns, sym.path, sym.start_line
                )
            )
        rows.extend(
            TypeUsageRow(
                sym, "param", p.name, p.type, sym.path, sym.start_line
            )
            for p in sym.params
            if not p.receiver and _type_matches(p.type, needle, exact)
        )
    # A function-typed field whose parameters name the type is already
    # a site row; list it once.
    sites = {
        (u.path, u.line)
        for u in index.type_uses
        if _type_matches(u.type, needle, exact)
    }
    for sym in index.symbols_by_id.values():
        rows.extend(
            TypeUsageRow(
                sym, "field", f.name, f.type, sym.path, f.line, site="field"
            )
            for f in sym.fields
            if not f.inferred
            and (sym.path, f.line) not in sites
            and _type_matches(f.type, needle, exact)
        )
    for use in index.type_uses:
        if not _type_matches(use.type, needle, exact):
            continue
        owner = index.symbols_by_id.get(use.owner_id) if use.owner_id else None
        rows.append(
            TypeUsageRow(
                owner,
                use.usage,
                use.param_name,
                use.type,
                use.path,
                use.line,
                site=use.site,
            )
        )
    rows.sort(key=lambda r: _type_usage_sort_key(r, index))
    return rows


def _type_usage_sort_key(row: TypeUsageRow, index: MapIndex) -> tuple:
    """Symbol relevance first; module-level sites after, by position."""
    if row.symbol is not None:
        return (0, relevance_key(row.symbol, index))
    return (1, row.path, row.line)


def type_usage_name_index(index: MapIndex) -> frozenset[str]:
    """Every identifier token used as a param/return type, repo-wide.

    ``unused.py``'s ``--kinds types`` needs an ``exact=False``
    "is this type used as a param/return type anywhere" answer for
    *every* type symbol in the repo, not just one needle. Calling
    ``type_usage_rows`` once per type name is O(types * symbols) —
    measured at ~370s on spring-boot's ~14k type symbols against its
    ~69k total symbols, unacceptable for a single CLI invocation. This
    inverts the loop instead: one O(symbols) pass tokenizing every
    function/method's ``returns``/``params[].type`` text the same way
    ``_type_matches(..., exact=False)`` does, building the set once so
    each type symbol's membership check is O(1) after. The same
    "reconstruct once, not per-query" discipline ``ambiguous.py``'s own
    ``_raw_triples`` already established for a structurally analogous
    cost concern.

    Args:
        index: Loaded map index.

    Returns:
        Every identifier token found in any function/method's declared
        return type or parameter type text, or in any
        ``index.type_uses`` record (the same two sources
        ``type_usage_rows`` reads). A type name in this set has at
        least one ``exact=False`` type-usage match somewhere in the
        repo (per ``type_usage_rows(index, name, exact=False)``); a
        type name absent from it has none.
    """
    names: set[str] = set()
    for sym in index.symbols_by_id.values():
        # A type's own fields naming the type (a linked-list node) are
        # not a use from anywhere else.
        for f in sym.fields:
            if f.type and not f.inferred:
                names.update(_foreign_tokens(f.type, sym))
        if sym.kind not in ("function", "method"):
            continue
        if sym.returns:
            names.update(_IDENT_RE.findall(sym.returns))
        for p in sym.params:
            if p.type and not p.receiver:
                names.update(_IDENT_RE.findall(p.type))
    for use in index.type_uses:
        owner = index.symbols_by_id.get(use.owner_id) if use.owner_id else None
        names.update(_foreign_tokens(use.type, owner))
    return frozenset(names)


def _foreign_tokens(text: str, owner: Symbol | None) -> set[str]:
    """Identifier tokens of ``text``, less the owning type's own name."""
    tokens = set(_IDENT_RE.findall(text))
    if owner is not None and owner.kind in TYPE_KINDS:
        tokens.discard(owner.name)
    return tokens


def _run_type_usage(
    index: MapIndex,
    needle: str,
    exact: bool,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the type action: functions/methods taking/returning needle.

    Args:
        index: Loaded map index.
        needle: Type name to search for.
        exact: Match the literal stored type text instead of a bare
            identifier token inside wrapper syntax.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        budget: Approximate token budget for the result rows.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or a
        not-found result.
    """
    rows = type_usage_rows(index, needle, exact)
    if not rows:
        return _run_type_not_found(index, needle), None
    if as_json:
        entries = [_type_usage_entry(index, row) for row in rows]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "action": "type",
            "name": needle,
            "exact": exact,
            "results": kept,
            "meta": meter.as_dict(),
        }
        coverage = _coverage_note(index)
        if coverage:
            doc["coverage_warning"] = coverage
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    lines = [_type_usage_row(row) for row in rows]
    return EXIT_OK, _emit_lines(lines, budget, limit)


def _heritage_direction(action: str) -> str:
    """``"out"`` for ``supertypes`` (walk what a type points at),
    ``"in"`` for ``subtypes`` (walk what points at a type) — mirrors
    ``calls_out``/``calls_in``'s own directional split for
    callers/callees."""
    return "out" if action == "supertypes" else "in"


def _heritage_adjacency(
    index: MapIndex, direction: str
) -> dict[str, list[str]]:
    """The right adjacency table for a heritage walk direction."""
    return index.heritage_out if direction == "out" else index.heritage_in


def _heritage_relation_between(
    index: MapIndex, direction: str, node: str, other: str
) -> str:
    """The relation of one heritage edge, defaulting to ``"extends"``.

    ``index.heritage_relation`` is always keyed ``(subtype, supertype)``
    regardless of which direction a walk is traveling — this flips the
    lookup key for ``direction == "in"`` so callers never need to know
    that detail. The default only matters for a map written before
    doc version 6 (no ``heritage_relation`` entries at all), where
    ``"extends"`` is the least-surprising fallback (every
    Python/JS/TS/Java plain-class case).
    """
    key = (node, other) if direction == "out" else (other, node)
    return index.heritage_relation.get(key, "extends")


def _one_hop_heritage(
    index: MapIndex, start: str, direction: str, relation: str | None
) -> list[tuple[Symbol, str, int]]:
    """Direct heritage neighbors of ``start``, each tagged depth 1."""
    adjacency = _heritage_adjacency(index, direction)
    out: list[tuple[Symbol, str, int]] = []
    for nid in adjacency.get(start, []):
        rel = _heritage_relation_between(index, direction, start, nid)
        if relation and rel != relation:
            continue
        sym = index.symbols_by_id.get(nid)
        if sym is not None:
            out.append((sym, rel, 1))
    out.sort(key=lambda item: relevance_key(item[0], index))
    return out


def walk_heritage(
    index: MapIndex, start: str, direction: str, relation: str | None
) -> list[tuple[Symbol, str, int]]:
    """BFS collect every ancestor/descendant of ``start``, depth-tagged.

    Public (no leading underscore) since ``workset``'s ``--type-impact``
    reuses this directly as a second call site, not just
    ``_run_heritage`` (``dekko query supertypes``/``subtypes``).
    Collects every ancestor (``direction="out"``) or descendant
    (``direction="in"``) of ``start``, each tagged with its hop depth
    and the relation of the edge that discovered it. Cycle-safe (a
    ``seen`` set, matching ``trace.py``'s own BFS pattern) even though
    a real heritage graph should never cycle — a resolver
    misattribution is the only way one could, and this must not hang
    if it happens. Diamond inheritance (a symbol reachable through two
    different paths) is deduplicated by ``seen``: it appears once, at
    its first-discovered (shallowest) depth, never twice.

    Args:
        index: Loaded map index.
        start: Symbol id to walk from.
        direction: ``"out"`` (supertypes) or ``"in"`` (subtypes).
        relation: Restrict the walk to edges of this relation only, or
            ``None`` for every relation.

    Returns:
        ``(symbol, relation, depth)`` triples in BFS (shallowest-first)
        order — depth-grouped, the order the text renderer indents by.
    """
    adjacency = _heritage_adjacency(index, direction)
    seen = {start}
    frontier: deque[tuple[str, int]] = deque([(start, 0)])
    out: list[tuple[Symbol, str, int]] = []
    while frontier:
        node, depth = frontier.popleft()
        for nid in adjacency.get(node, []):
            rel = _heritage_relation_between(index, direction, node, nid)
            if relation and rel != relation:
                continue
            if nid in seen or nid not in index.symbols_by_id:
                continue
            seen.add(nid)
            out.append((index.symbols_by_id[nid], rel, depth + 1))
            frontier.append((nid, depth + 1))
    return out


def _heritage_row(sym: Symbol, relation: str, depth: int) -> str:
    """One text row for a heritage hit, indented by hop depth."""
    indent = "  " * (depth - 1)
    return f"{indent}{_sym_line(sym)}  [{relation}]"


def _heritage_entry(
    index: MapIndex, sym: Symbol, relation: str, depth: int
) -> dict:
    """One JSON entry for a heritage hit."""
    entry = _sym_json(index, sym)
    entry["relation"] = relation
    entry["depth"] = depth
    return entry


def _heritage_external_label(index: MapIndex, sym: Symbol, name: str) -> str:
    """``"external"`` or ``"unresolved"`` for a heritage clause dekko
    couldn't resolve to a repo symbol.

    Distinguishes two very different situations the resolver's
    ``heritage_external_out`` bucket otherwise conflates under one
    ``(external)`` label: a genuinely
    out-of-repo base type (an npm/stdlib/framework class) versus an
    in-repo name the extractor simply never captured as a
    heritage-eligible symbol — the concrete case being a TS
    ``type X = { ... }`` object-type alias used with ``implements``,
    which parses fine but isn't extracted as any kind of ``Symbol`` at
    all (``query symbol`` on it returns "no symbol matches"). Labeling
    that ``(external)`` actively misleads: an agent reading it would
    reasonably conclude the base is a framework/stdlib type, when it's
    first-party code one ``query symbol`` lookup away.

    This is a presentation-only distinction — no new resolution is
    attempted, and the edge is still not walkable either way. Two
    narrow, JS/TS-specific signals are checked (the only language
    family where this extraction gap is currently known to apply):

    1. A same-file type-alias declaration with this bare name exists
       (``index.type_aliases_by_path``, e.g.
       ``ShellCommandImpl implements ShellCommand`` where
       ``ShellCommand`` is a same-file ``type X = {...}``. The
       original fix only covered the cross-file case below,
       since a same-file alias needs no import statement and so never
       had a candidate for that loop to check).
    2. The clause's target name matches a same-named import in the
       subtype's own file, and that import's source looks like a
       relative path into the repo (starts with ``.`` or ``/``, as
       opposed to a bare package specifier like ``"react"``) — the
       original signal, for the cross-file case.

    Either signal is enough to know the name is at least local.

    Args:
        index: Loaded map index.
        sym: The subtype symbol whose heritage clause is unresolved.
        name: The heritage clause's raw target text (``ext.callee``).

    Returns:
        ``"unresolved"`` when a same-file type alias or a same-named
        relative import exists for this name, ``"external"``
        otherwise.
    """
    bare = name.split("<", 1)[0].strip().rsplit(".", 1)[-1]
    if bare in index.type_aliases_by_path.get(sym.path, frozenset()):
        return "unresolved"
    for imp in index.imports_by_path.get(sym.path, []):
        if imp.name == bare and imp.source.startswith((".", "/")):
            return "unresolved"
    return "external"


def _sole_type_candidate(
    target: str, candidates: list[Symbol]
) -> Symbol | None:
    """The one type-kind symbol among an ambiguous target's candidates.

    A heritage query can only ever be about a type, so a bare name
    shared by one class and unrelated same-named methods (a class
    plus only its own constructors already resolves in
    ``resolve_target``) is not genuinely ambiguous *for this action*
    -- every non-type
    candidate would just hit ``_run_heritage_wrong_kind``. The generic
    candidate list used to send an agent off to
    copy a ``:LINE`` qualifier to say something the action already
    implies. Two or more type candidates stay ambiguous, as before.
    The choice is disclosed on stderr, never silent.
    """
    types = [c for c in candidates if c.kind in TYPE_KINDS]
    if len(types) != 1 or len(candidates) < 2:
        return None
    only = types[0]
    others = len(candidates) - 1
    print(
        f"dekko: note: '{target}' also names {others} non-type "
        f"symbol(s); using the {only.kind} at {only.path}:"
        f"{only.start_line} (supertypes/subtypes only apply to types)",
        file=sys.stderr,
    )
    return only


def _hidden_call_rows(
    full: MapIndex, filtered: MapIndex, action: str, sym: Symbol
) -> tuple[int, int]:
    """``(entities, call sites)`` a test filter removed from callers."""
    full_syms, full_mods = _related(full, sym, action)
    _, kept_mods = _related(filtered, sym, action)
    sites = 0
    entities = 0
    for other in full_syms:
        if other.id in filtered.symbols_by_id:
            continue
        entities += 1
        key = _edge_key(action, sym, other.id)
        sites += len(full.edge_lines.get(key) or [None])
    for path in full_mods:
        if path in kept_mods:
            continue
        entities += 1
        sites += len(_module_site_lines(full, action, sym, path) or [None])

    return entities, sites


def _hidden_heritage_rows(
    full: MapIndex,
    filtered: MapIndex,
    action: str,
    sym: Symbol,
    transitive: bool,
    relation: str | None,
) -> int:
    """Heritage hits a test filter removed, under the query's own walk."""
    direction = _heritage_direction(action)
    walk = walk_heritage if transitive else _one_hop_heritage
    return len(walk(full, sym.id, direction, relation)) - len(
        walk(filtered, sym.id, direction, relation)
    )


def hidden_test_rows(
    full: MapIndex,
    filtered: MapIndex,
    action: str,
    target: str,
    *,
    transitive: bool = False,
    relation: str | None = None,
) -> tuple[int, int]:
    """How much a test filter removed from a relation query's result.

    Resolves ``target`` against ``filtered``, the index the query
    itself ran on, so an ambiguous name is never counted under a
    different resolution than the one the caller was shown.

    Args:
        full: The unfiltered index.
        filtered: ``full.without_tests()``.
        action: ``callers``, ``callees``, ``supertypes`` or
            ``subtypes``.
        target: The target string exactly as the query received it.
        transitive: Heritage only: count the full walk, not one hop.
        relation: Heritage only: the relation filter, or ``None``.

    Returns:
        ``(entities, sites)``: distinct callers/callees/types removed,
        and the call sites they account for (one per entity with no
        recorded site, and always equal to ``entities`` for heritage).
        A module-level test caller is one entity but often many
        sites. ``(0, 0)`` when ``target`` doesn't resolve to one
        symbol.
    """
    sym, _ = resolve_target(filtered, target)
    if sym is None:
        return 0, 0
    if action in ("callers", "callees"):
        return _hidden_call_rows(full, filtered, action, sym)

    hidden = _hidden_heritage_rows(
        full, filtered, action, sym, transitive, relation
    )
    return hidden, hidden


def _run_heritage_wrong_kind(sym: Symbol) -> int:
    """Report a resolved target that isn't a type-kind symbol."""
    print(
        f"dekko: '{sym.id}' is a {sym.kind}, not a type; "
        "supertypes/subtypes only apply to class/interface/enum/"
        "struct/record/trait/type_alias symbols",
        file=sys.stderr,
    )
    return EXIT_NOT_FOUND


def _print_heritage_json(
    index: MapIndex,
    action: str,
    sym: Symbol,
    hits: list[tuple[Symbol, str, int]],
    externals: list[ExternalCall],
    transitive: bool,
    relation: str | None,
    budget: int | None,
    limit: int,
    coverage: str | None,
    ambig_in: int,
    ambig_out: int,
    tiebreak_count: int,
) -> None:
    """JSON rendering for ``_run_heritage`` (supertypes/subtypes)."""
    entries = [_heritage_entry(index, s, rel, depth) for s, rel, depth in hits]
    entries.extend(
        {
            "external": True,
            "text": ext.callee,
            "lines": ext.lines,
            "relation": ext.relation,
            "unresolved_local": (
                _heritage_external_label(index, sym, ext.callee)
                == "unresolved"
            ),
        }
        for ext in externals
    )
    kept, meter = _fit_entries(entries, budget, limit)
    doc = {
        "action": action,
        "target": sym.id,
        "transitive": transitive,
        "results": kept,
        "meta": meter.as_dict(),
    }
    if relation:
        doc["relation"] = relation
    if coverage:
        doc["coverage_warning"] = coverage
    if ambig_in:
        doc["ambiguous_in"] = ambig_in
    if ambig_out:
        doc["ambiguous_out"] = ambig_out
    if tiebreak_count:
        doc["heritage_synthetic_tiebreak_count"] = tiebreak_count
    print(json.dumps(doc, indent=2))


def _run_heritage(
    index: MapIndex,
    action: str,
    sym: Symbol,
    transitive: bool,
    relation: str | None,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the supertypes/subtypes action for a resolved type symbol.

    ``supertypes`` walks ``heritage_out`` (what ``sym`` itself declares
    heritage toward); ``subtypes`` walks ``heritage_in`` (what declares
    heritage toward ``sym``) — the same inbound/outbound split
    ``callers``/``callees`` already use for the call graph.
    ``--transitive``/``relation="..."`` select a full BFS ancestor/
    descendant walk (``walk_heritage``) versus one hop
    (``_one_hop_heritage``); a relation filter applies at every hop.

    External heritage (``heritage_external_out``, ``supertypes`` only —
    a subtype relates outward to real or external supertypes, but
    nothing ever points *in* from an id-less external symbol) and
    ambiguous-heritage counts (``heritage_ambiguous_out`` for
    ``supertypes``, ``heritage_ambiguous_in`` for ``subtypes``) are
    disclosed for ``sym`` itself only — not recursively for
    intermediate nodes discovered by a transitive walk, since an
    external supertype has no symbol id to continue walking from and
    keeping the disclosure scoped to the query's own target mirrors
    how ``_run_relation`` already scopes ``ambig_in``/``ambig_out`` to
    the target alone rather than every hop of a (non-existent, for
    calls) multi-hop traversal.

    Unlike ``ambig_in``/``ambig_out``, the heritage
    crate-decoy tiebreak note (``index.
    heritage_synthetic_tiebreak_count``) is deliberately *not* scoped
    to ``sym`` — it is a repo-wide count of how many heritage edges,
    anywhere, rest on ``resolver._prefer_non_synthetic_crate_match``'s
    convention-based guess rather than a structural match.
    Per-edge attribution would require threading a flag through every
    resolved ``HeritageEdge``, a materially larger change than this
    disclosure warrants; a nonzero repo-wide count is still actionable
    signal ("this repo has at least one same-named-crate collision,
    verify low-confidence-looking results") even without pinpointing
    which specific edges in *this* query's own results it affected.
    """
    direction = _heritage_direction(action)
    hits = (
        walk_heritage(index, sym.id, direction, relation)
        if transitive
        else _one_hop_heritage(index, sym.id, direction, relation)
    )
    externals = (
        index.heritage_external_out.get(sym.id, [])
        if action == "supertypes"
        else []
    )
    ambig_out = (
        len(index.heritage_ambiguous_out.get(sym.id, []))
        if action == "supertypes"
        else 0
    )
    ambig_in = (
        len(index.heritage_ambiguous_in.get(sym.id, []))
        if action == "subtypes"
        else 0
    )
    tiebreak_count = index.heritage_synthetic_tiebreak_count
    coverage = _coverage_note(index)
    if as_json:
        _print_heritage_json(
            index,
            action,
            sym,
            hits,
            externals,
            transitive,
            relation,
            budget,
            limit,
            coverage,
            ambig_in,
            ambig_out,
            tiebreak_count,
        )
        return EXIT_OK, None
    lines: list[str] = []
    if transitive and hits:
        lines.append(f"{_sym_line(sym)}  [target]")
    lines += [_heritage_row(s, rel, depth) for s, rel, depth in hits]
    for ext in externals:
        label = _heritage_external_label(index, sym, ext.callee)
        for line in ext.lines or [sym.start_line]:
            callee = clip_middle(ext.callee)
            # A pre-0.43.77 map has no relation for external rows;
            # ``None`` prints exactly what it always did.
            rel = f"  [{ext.relation}]" if ext.relation else ""
            lines.append(f"  {sym.path}:{line}  ({label}) {callee}{rel}")
    if ambig_out:
        print(
            f"  note: {ambig_out} additional supertype name(s) "
            "resolved ambiguously — not counted here",
            file=sys.stderr,
        )
    if ambig_in:
        print(
            f"  note: {ambig_in} additional subtype(s) named this "
            "type ambiguously — not counted here",
            file=sys.stderr,
        )
    if tiebreak_count:
        print(
            f"  note: {tiebreak_count} heritage edge(s) repo-wide "
            "resolved by preferring a non-test-fixture/vendor crate "
            "root over a same-named one — verify if this repo's "
            "workspace intentionally has two crates sharing a name",
            file=sys.stderr,
        )
    if not lines:
        print(f"(no {action} of {sym.id})")
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return EXIT_OK, None
    return EXIT_OK, _emit_lines(lines, budget, limit)


_TYPE_ZERO_FAN_NOTE = (
    "call/reference edges only — a type used solely as a parameter, "
    "field, or return-type annotation reports 0/0 here even when it's "
    "heavily used; this is not evidence the type is unused"
)


def _fan_line(
    sym: Symbol,
    fan_in: int,
    fan_out: int,
    ambig_in: int,
    ambig_out: int,
    ties: OverloadTies | None = None,
) -> str:
    """Build the ``fan-in: N, fan-out: M`` line with ambiguity notes.

    Each ambiguous count is attached to the fan- value it qualifies:
    ``ambig_in`` (additional same-named call sites the resolver
    couldn't confidently attribute to this symbol) sits next to
    ``fan-in``, ``ambig_out`` (this symbol's own ambiguously-resolved
    outgoing calls) sits next to ``fan-out``.

    Args:
        sym: The symbol the card is for.
        fan_in: Resolved incoming call count.
        fan_out: Resolved outgoing call count.
        ambig_in: Additional ambiguous incoming call sites.
        ambig_out: Additional ambiguous outgoing calls.
        ties: A constructor's overload ties, split out of ``ambig_in``
            because its class counts them.

    Returns:
        The formatted fan-in/fan-out line, without a trailing newline.
    """
    line = f"  fan-in: {fan_in}"
    if ambig_in:
        line += f" ({_fan_in_ambiguity(sym, ambig_in, ties)})"
    line += f", fan-out: {fan_out}"
    if ambig_out:
        line += (
            f" (+{ambig_out} outgoing call(s) resolved ambiguously "
            "— not counted)"
        )
    return line


def _fan_in_ambiguity(
    sym: Symbol, ambig_in: int, ties: OverloadTies | None
) -> str:
    """The parenthetical after ``fan-in: N`` for ambiguous callers."""
    rest = ambig_in if ties is None else ties.collisions
    parts = []
    if ties is not None:
        parts.append(
            f"+{ties.callers} caller(s) tied with another constructor, "
            f"counted on {ties.cls.id}"
        )
    if rest:
        parts.append(
            f"+{rest} caller(s) named '{sym.name}' resolved ambiguously "
            "— not counted"
        )
    return "; ".join(parts)


def _fan_in_note(sym_id: str) -> str:
    """Build the fan-in axis-disambiguation note line.

    Disclosed once a symbol has at least one caller, at the point a
    reader might otherwise mistake fan-in for a total call-site
    count: fan-in is deduplicated by
    caller (an ``Edge`` is built once per caller/callee pair), which
    is a different axis from ``query callers --sites`` (one row per
    call site) and ``sanity`` (a grep sweep that can also pick up
    non-call textual mentions).

    Args:
        sym_id: The symbol's id, interpolated into the two pointers.

    Returns:
        The formatted note line, without a trailing newline.
    """
    return (
        "  note: fan-in counts distinct callers (a caller invoking "
        "this more than once still counts once) — use 'query "
        f"callers {sym_id} --sites' for one row per call site, or "
        f"'sanity {sym_id}' to cross-check against a grep sweep"
    )


def _sym_card_json(
    index: MapIndex,
    sym: Symbol,
    fan_in: int,
    fan_out: int,
    ambig_in: int,
    ambig_out: int,
    referenced_by: int,
    type_zero_fan: bool,
    notes: bool,
) -> dict:
    """Build the ``query symbol --json`` doc.

    Args:
        index: Loaded map index.
        sym: The symbol the card is for.
        fan_in: Resolved incoming call count.
        fan_out: Resolved outgoing call count.
        ambig_in: Additional ambiguous incoming call sites.
        ambig_out: Additional ambiguous outgoing calls.
        referenced_by: Non-call reference count.
        type_zero_fan: Whether the zero-fan type caveat applies.
        notes: Whether to include anchored notes.

    Returns:
        The JSON-serializable doc.
    """
    doc = _sym_json(index, sym)
    doc.update(
        {
            "language": sym.language,
            "end_line": sym.end_line,
            "fan_in": fan_in,
            "fan_out": fan_out,
        }
    )
    doc.update(_ambiguous_json(index, sym, ambig_in, ambig_out))
    if referenced_by:
        doc["referenced_by"] = referenced_by
    if type_zero_fan:
        doc["fan_note"] = _TYPE_ZERO_FAN_NOTE
    if notes:
        doc["notes"] = index.notes.get(sym.id, [])
    return doc


def _print_sym_card_text(
    sym: Symbol,
    fan_in: int,
    fan_out: int,
    ambig_in: int,
    ambig_out: int,
    referenced_by: int,
    type_zero_fan: bool,
    sym_notes: list[str],
    ties: OverloadTies | None = None,
) -> None:
    """Print the ``query symbol`` text-mode card.

    Args:
        sym: The symbol the card is for.
        fan_in: Resolved incoming call count.
        fan_out: Resolved outgoing call count.
        ambig_in: Additional ambiguous incoming call sites.
        ambig_out: Additional ambiguous outgoing calls.
        referenced_by: Non-call reference count.
        type_zero_fan: Whether the zero-fan type caveat applies.
        sym_notes: Anchored notes to print, if any.
        ties: A constructor's overload ties, if any.
    """
    print(signature(sym))
    print(f"  kind: {sym.kind} ({sym.language})")
    print(f"  at: {sym.path}:{sym.start_line}-{sym.end_line}")
    print(_fan_line(sym, fan_in, fan_out, ambig_in, ambig_out, ties))
    if fan_in:
        print(_fan_in_note(sym.id))
    if referenced_by:
        # fan-in alone can read as "definitely unused" for a callback
        # wired up by reference and never itself called —
        # this line is what stops that misread.
        print(f"  referenced-by: {referenced_by} (not called)")
    if type_zero_fan:
        print(f"  note: {_TYPE_ZERO_FAN_NOTE}")
    for text in sym_notes:
        print(f"  note: {text}")


def _run_symbol(
    index: MapIndex, sym: Symbol, as_json: bool, notes: bool
) -> tuple[int, Meter | None]:
    """Execute the symbol card action."""
    fan_in = len(index.calls_in.get(sym.id, []))
    fan_out = len(index.calls_out.get(sym.id, []))
    ambig_in, ambig_out = ambiguous_counts(index, sym)
    referenced_by = len(index.referenced_in.get(sym.id, []))
    sym_notes = index.notes.get(sym.id, []) if notes else []
    # A struct/class/interface/... only ever gets call/reference edges
    # from being constructed or passed by value — used purely as a
    # parameter/field/return-type annotation, it always reads 0/0,
    # which is easy to misread as "unused".
    type_zero_fan = (
        sym.kind in TYPE_KINDS
        and fan_in == 0
        and fan_out == 0
        and not referenced_by
    )
    hits, total = docs_mod.top_hits(index, [sym.id], _CARD_DOCS)
    if as_json:
        doc = _sym_card_json(
            index,
            sym,
            fan_in,
            fan_out,
            ambig_in,
            ambig_out,
            referenced_by,
            type_zero_fan,
            notes,
        )
        if hits:
            doc["docs"] = [_card_doc_json(h) for h in hits]
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    _print_sym_card_text(
        sym,
        fan_in,
        fan_out,
        ambig_in,
        ambig_out,
        referenced_by,
        type_zero_fan,
        sym_notes,
        overload_ties(index, sym) if ambig_in else None,
    )
    if hits:
        print(f"  docs: {docs_mod.docs_line(hits, total)}")
    return EXIT_OK, None


# Doc sections a symbol card lists before folding the rest into a count.
_CARD_DOCS = 3


def _card_doc_json(hit: docs_mod.SectionHit) -> dict:
    s = hit.section
    return {
        "path": s.path,
        "line": s.line,
        "heading": s.heading,
        "tier": hit.tier,
    }


def _locate_file(index: MapIndex, target: str) -> tuple[str | None, int]:
    """Resolve a ``file``/``cohesion`` target, reporting a miss.

    Symbol-bearing files are matched first, exactly as before, so an
    answer that used to resolve still resolves the same way. Only on a
    miss does the lookup widen to every mapped file: one with no
    symbols at all (a docstring-only ``__init__.py``, a
    ``package-info.java``) or one whose symbols ``--no-tests`` hid.
    Both used to be reported as not mapped.

    Args:
        index: Loaded map index (possibly a ``without_tests`` view).
        target: Repo-relative path or trailing path suffix.

    Returns:
        ``(path, EXIT_OK)`` on a unique match, else ``(None, code)``
        with the not-found/ambiguous message already printed.
    """
    target = repo_path(index.root_dir, target)
    matches = paths_matching(index, target)
    if not matches:
        wider = index.languages_by_path.keys() | index.hidden_test_symbols
        matches = paths_matching(index, target, wider)
    if not matches and docs_mod.match_doc(index, target):
        print(
            f"dekko: '{target}' is a doc, not a code file; try "
            f"`dekko outline {target}` or `dekko query refs {target}`",
            file=sys.stderr,
        )
        return None, EXIT_NOT_FOUND
    if not matches:
        reason = languages.unindexed_reason(target) or unmapped_reason(
            index.root_dir, strip_dot_slash(target), index.provenance
        )
        why = f" ({reason})" if reason else ""
        print(
            f"dekko: no mapped file matches '{target}'{why}", file=sys.stderr
        )
        coverage = _coverage_note(index)
        if coverage:
            print(f"  note: {coverage}", file=sys.stderr)
        return None, EXIT_NOT_FOUND
    if len(matches) > 1:
        print(
            f"dekko: '{target}' is ambiguous; candidates:",
            file=sys.stderr,
        )
        for p in matches:
            print(f"  {p}", file=sys.stderr)
        return None, EXIT_AMBIGUOUS

    return matches[0], EXIT_OK


def _no_symbols_note(index: MapIndex, path: str) -> str:
    """Why a mapped file shows no symbols in this view."""
    hidden = index.hidden_test_symbols.get(path)
    if hidden:
        noun = "symbol" if hidden == 1 else "symbols"
        return f"{path}: only test code ({hidden} {noun} hidden by --no-tests)"

    return f"{path}: mapped, no symbols"


def _with_hidden_count(doc: dict, index: MapIndex, path: str) -> dict:
    """Add ``hidden_test_symbols`` to a JSON doc when tests hid any."""
    hidden = index.hidden_test_symbols.get(path)
    if hidden:
        doc["hidden_test_symbols"] = hidden

    return doc


def _run_file_without_symbols(
    index: MapIndex, path: str, as_json: bool
) -> int:
    """The ``file`` action for a mapped file with no symbols to list."""
    if as_json:
        doc = {
            "path": path,
            "language": index.languages_by_path.get(path, ""),
            "symbols": [],
            "meta": fit_to_budget([], None, None)[1].as_dict(),
        }
        print(json.dumps(_with_hidden_count(doc, index, path), indent=2))
    else:
        print(_no_symbols_note(index, path), file=sys.stderr)

    return EXIT_OK


def _run_file(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the file action: list a file's symbols."""
    path, code = _locate_file(index, target)
    if path is None:
        return code, None
    if path not in index.symbols_by_path:
        return _run_file_without_symbols(index, path, as_json), None
    symbols = index.symbols_by_path[path]
    if as_json:
        entries = [_sym_json(index, s) for s in symbols]
        kept, meter = _fit_entries(entries, budget, limit)
        doc = {
            "path": path,
            "language": index.languages_by_path.get(path, ""),
            "symbols": kept,
            "meta": meter.as_dict(),
        }
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None
    return EXIT_OK, _emit_lines([_sym_line(s) for s in symbols], budget, limit)


# ``cohesion``'s weak-signal disclosure. Always printed, in both text
# and JSON output, never dropped by budget/limit capping: a file's own
# calls are a thin basis for clustering, and the reader should know.
_COHESION_NOTE = (
    "note: groups come from this file's own calls and references only; "
    "calls from other files and shared state don't count, so treat a "
    "split as a hint, not a verdict."
)


def _intra_file_edges(index: MapIndex, path: str) -> list[tuple[str, str]]:
    """Resolved call/reference edges where both endpoints are defined
    in ``path``.

    Restricts ``calls_out``/``referenced_out`` (already resolved,
    already fully loaded — the entire data cost of this feature) to
    edges wholly inside one file. Module-level pseudo-caller ids (see
    ``MODULE_CALLER_SUFFIX``) appear as keys in ``calls_out`` too, but
    are never real ``Symbol`` ids, so they're never in ``in_file`` and
    drop out of the ``src not in in_file`` check automatically — no
    special-casing needed here, unlike ``peers``'s handling of the
    same id shape.

    Args:
        index: Loaded map index.
        path: Repo-relative path of the file being analyzed.

    Returns:
        ``(src, dst)`` id pairs, one per resolved intra-file edge,
        self-references excluded. A pair appearing in both
        ``calls_out`` and ``referenced_out`` is kept twice — these are
        two distinct edge types (a call vs. a by-value reference), not
        one edge double-counted.
    """
    in_file = {s.id for s in index.symbols_by_path.get(path, [])}
    edges: list[tuple[str, str]] = []
    for table in (index.calls_out, index.referenced_out):
        for src, dsts in table.items():
            if src not in in_file:
                continue
            edges.extend(
                (src, dst) for dst in dsts if dst in in_file and dst != src
            )
    return edges


def _cohesion_groups(
    ids: list[str], edges: list[tuple[str, str]]
) -> tuple[list[list[str]], list[str]]:
    """Cluster a file's symbols, setting aside the ones with no edges.

    Louvain over the intra-file edges, one unit of weight per edge, so
    two tight groups joined by one call come out as two groups. A
    group of one is a symbol with no intra-file edges: Louvain never
    leaves a connected symbol alone.

    Args:
        ids: Every symbol id in the file, in definition order.
        edges: Intra-file ``(src, dst)`` edges, from
            ``_intra_file_edges``.

    Returns:
        ``(clusters, isolated)``. ``clusters`` is every component with
        2+ members (each a list of member ids in definition order),
        sorted largest-first, ties broken by the first member's
        definition order. ``isolated`` is every 1-member component's
        id, in definition order.
    """
    order = {sid: i for i, sid in enumerate(ids)}
    weights: dict[tuple[str, str], int] = {}
    for a, b in edges:
        key = (a, b) if a < b else (b, a)
        weights[key] = weights.get(key, 0) + 1
    components = louvain(ids, weights)
    clusters = sorted(
        (sorted(c, key=order.__getitem__) for c in components if len(c) > 1),
        key=lambda c: (-len(c), order[c[0]]),
    )
    isolated = sorted(
        (next(iter(c)) for c in components if len(c) == 1),
        key=order.__getitem__,
    )
    return clusters, isolated


def _cohesion_json(
    path: str,
    symbol_count: int,
    edge_count: int,
    clusters: list[list[str]],
    isolated: list[str],
    names_by_id: dict[str, str],
) -> dict:
    """Build the ``cohesion`` JSON document."""
    return {
        "action": "cohesion",
        "path": path,
        "symbol_count": symbol_count,
        "edge_count": edge_count,
        "weak_signal": True,
        "components": [
            {"size": len(c), "symbols": [names_by_id[i] for i in c]}
            for c in clusters
        ],
        "isolated": [names_by_id[i] for i in isolated],
        "note": _COHESION_NOTE,
    }


def _run_cohesion(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the cohesion action: cluster one file's symbols.

    Louvain over intra-file calls/references only, a weak signal (see
    ``_COHESION_NOTE``): calls from other files don't count.

    Args:
        index: Loaded map index.
        target: File path (matched like the ``file`` action — exact
            repo-relative path, or any trailing path suffix).
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows (one row per cluster, plus one
            for the isolated group).
        budget: Approximate token budget for the result rows; the
            header and the weak-signal note are never dropped.

    Returns:
        ``(exit_code, meter)`` — meter is ``None`` for JSON output or
        a not-found/ambiguous result.
    """
    path, code = _locate_file(index, target)
    if path is None:
        return code, None
    if path not in index.symbols_by_path:
        if as_json:
            doc = _cohesion_json(path, 0, 0, [], [], {})
            print(json.dumps(_with_hidden_count(doc, index, path), indent=2))
        else:
            print(_no_symbols_note(index, path), file=sys.stderr)
        return EXIT_OK, None
    symbols = index.symbols_by_path[path]
    ids = [s.id for s in symbols]
    edges = _intra_file_edges(index, path)
    clusters, isolated = _cohesion_groups(ids, edges)
    names_by_id = {s.id: s.qualname for s in symbols}

    if as_json:
        doc = _cohesion_json(
            path, len(ids), len(edges), clusters, isolated, names_by_id
        )
        print(json.dumps(doc, indent=2))
        return EXIT_OK, None

    header = (
        f"dekko: {len(ids)} symbols, {len(edges)} intra-file edges "
        "(weak signal — this file's own calls only)"
    )
    rows = [
        f"  group {n} ({len(c)} symbols): "
        + ", ".join(names_by_id[i] for i in c)
        for n, c in enumerate(clusters, start=1)
    ]
    if isolated:
        rows.append(
            f"  isolated ({len(isolated)} symbols, no intra-file "
            "edges): " + ", ".join(names_by_id[i] for i in isolated)
        )
    prefix = header + "\n" + _COHESION_NOTE
    kept, meter = fit_to_budget(rows, budget, limit, prefix=prefix)
    print(header)
    for row in kept:
        print(row)
    print(_COHESION_NOTE)
    if budget and meter.tokens > budget:
        # fit_to_budget never splits mid-row (a group is
        # reported whole or not at all -- see the module's own "never
        # split mid-row" convention), so a budget tighter than even
        # the first kept row's own cost is silently exceeded with no
        # visible sign the request was overridden, unlike ``lean
        # --budget``'s own floor-exceeded disclosure. ``meter.tokens`` is
        # exactly what got rendered, so a mismatch against the requested
        # ``budget`` is that floor having bent the request upward.
        print(
            f"  note: requested budget {budget} is below this "
            f"result's ~{meter.tokens}-token floor (rows are never "
            "split mid-row); using the floor instead",
            file=sys.stderr,
        )
    return EXIT_OK, meter


def _dispatch_scan(
    index: MapIndex,
    action: str,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
    exact: bool,
    env_list: bool,
    lang: str | None,
) -> tuple[int, Meter | None] | None:
    """Route the whole-repo-scan actions that never resolve a symbol
    target (``file``/``uses``/``type``/``importers``/``catches``/
    ``env``/``cohesion``).

    Split out of ``_dispatch`` purely to keep that function's
    cyclomatic complexity under the project's Ruff limit. Returns
    ``None`` when ``action`` is none of these, telling ``_dispatch``
    to fall through to ``resolve_target``-based routing instead.
    """
    if action == "file":
        return _run_file(index, target, as_json, limit, budget)
    if action == "uses":
        return _run_uses(index, target, as_json, limit, budget)
    if action == "type":
        return _run_type_usage(index, target, exact, as_json, limit, budget)
    if action == "importers":
        return _run_importers(index, target, exact, as_json, limit, budget)
    if action == "catches":
        return _run_catches(index, target, as_json, limit, budget, lang)
    if action == "cohesion":
        return _run_cohesion(index, target, as_json, limit, budget)
    if action in ("docs", "refs"):
        return _dispatch_docs(index, action, target, as_json, limit, budget)
    if action == "env":
        if env_list:
            return _run_env_list(index, as_json, limit, budget)
        return _run_env(index, target, as_json, limit, budget)
    return None


def _narrow_to_lang(
    target: str, lang: str, candidates: list[Symbol]
) -> list[Symbol] | None:
    """Keep the ``lang`` candidates of a target, for ``--lang``.

    Args:
        target: The target string, for the message.
        lang: The language to keep.
        candidates: Every symbol the target named.

    Returns:
        The ``lang`` candidates, possibly empty when the target named
        nothing at all; ``None``, with the reason printed, when it named
        symbols but none in ``lang``.
    """
    kept = [c for c in candidates if c.language == lang]
    if kept or not candidates:
        return kept
    others = sorted({c.language for c in candidates})
    print(
        f"dekko: no {lang} symbol matches '{target}' "
        f"({len(candidates)} in other languages: {', '.join(others)})",
        file=sys.stderr,
    )
    return None


def _resolve_symbol_target(
    index: MapIndex, action: str, target: str, lang: str | None
) -> tuple[Symbol | None, list[Symbol]] | None:
    """Resolve a symbol-target action's target, honoring ``--lang``.

    ``throws`` keeps a unique target in another language: there
    ``lang`` filters the results, and the mismatch gets its own note.

    Returns:
        ``(match, candidates)`` as ``resolve_target`` gives them, or
        ``None`` when ``lang`` ruled out every candidate (already
        reported).
    """
    sym, candidates = resolve_target(index, target)
    if lang is not None and not (action == "throws" and sym is not None):
        narrowed = _narrow_to_lang(target, lang, candidates)
        if narrowed is None:
            return None
        sym = narrowed[0] if len(narrowed) == 1 else None
        candidates = narrowed
    if sym is None and action in ("supertypes", "subtypes"):
        sym = _sole_type_candidate(target, candidates)

    return sym, candidates


def _dispatch(
    index: MapIndex,
    action: str,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
    sites: bool,
    notes: bool,
    exact: bool,
    transitive: bool,
    relation: str | None,
    min_shared: int,
    depth: int,
    env_list: bool,
    lang: str | None,
) -> tuple[int, Meter | None]:
    """Route one query action to its executor."""
    scanned = _dispatch_scan(
        index, action, target, as_json, limit, budget, exact, env_list, lang
    )
    if scanned is not None:
        return scanned

    resolved = _resolve_symbol_target(index, action, target, lang)
    if resolved is None:
        return EXIT_NOT_FOUND, None
    sym, candidates = resolved
    if sym is None:
        return report_unresolved(target, candidates, index), None
    if action == "symbol":
        return _run_symbol(index, sym, as_json, notes)
    if action in ("supertypes", "subtypes"):
        if sym.kind not in TYPE_KINDS:
            return _run_heritage_wrong_kind(sym), None
        return _run_heritage(
            index, action, sym, transitive, relation, as_json, limit, budget
        )
    if action == "peers":
        return _run_peers(index, sym, min_shared, as_json, limit, budget)
    if action == "throws":
        return _run_throws(
            index, sym, transitive, depth, as_json, limit, budget, lang
        )
    return _run_relation(index, action, sym, as_json, limit, budget, sites)


def run(
    index: MapIndex,
    action: str,
    target: str,
    as_json: bool,
    limit: int,
    sites: bool = False,
    notes: bool = True,
    budget: int | None = None,
    exact: bool = False,
    transitive: bool = False,
    relation: str | None = None,
    min_shared: int = DEFAULT_MIN_SHARED,
    depth: int = DEFAULT_THROWS_DEPTH,
    env_list: bool = False,
    lang: str | None = None,
) -> int:
    """Execute one query action against a loaded index.

    Args:
        index: Loaded map index.
        action: One of ``ACTIONS``.
        target: Symbol or file target string; for ``uses``, the base
            identifier of an external reference (``run``, ``Path``);
            for ``type``, a type/class/struct/interface name; for
            ``catches``, a raised type name (``ConfigError``,
            ``ValueError``); for ``env``, a literal env-var name
            (``DATABASE_URL``) — ignored (may be an empty string) when
            ``env_list`` is set, since ``env --list`` scans the whole
            repo rather than looking up one key; for ``cohesion``, a
            file path, matched the same way as the ``file`` action.
        as_json: Emit structured JSON instead of text.
        limit: Cap on text result rows.
        sites: For callers/callees, print one row per call site
            (``path:line`` of the call expression) instead of one per
            related definition.
        notes: Show a symbol's notes on its card (``symbol`` action).
        budget: Approximate token budget for the result rows, or
            ``None``. Lowest-relevance rows are dropped first. For
            ``callers``/``callees``/``uses``/``type``/``supertypes``/
            ``subtypes``/``throws``/``catches``/``cohesion``, ``None``
            falls back to ``DEFAULT_RELATION_BUDGET`` rather than
            going unbounded — a high-fan-in symbol's full row list is
            otherwise capped
            only by ``limit``'s row count, which can still render
            thousands of tokens (the CLI and MCP paths previously
            diverged here; both now share this one fallback).
        exact: For ``type``, match the stored type text exactly instead
            of a bare identifier token inside wrapper syntax (e.g.
            ``Optional[Config]``).
        transitive: For ``supertypes``/``subtypes``, walk the full
            ancestor/descendant DAG instead of one hop; for ``throws``,
            walk the call graph up to ``depth`` hops instead of just
            ``target``'s own body.
        relation: For ``supertypes``/``subtypes``, restrict results to
            one heritage relation (``"extends"``/``"implements"``/
            ``"impl"``/``"embeds"``) — see ``HERITAGE_RELATIONS``.
        min_shared: For ``peers``, minimum shared-callee count to
            count as a peer (default: ``DEFAULT_MIN_SHARED``).
        depth: For ``throws --transitive``, the call-graph walk's hop
            cap (default: ``DEFAULT_THROWS_DEPTH``); ignored otherwise.
        env_list: For ``env``, scan the whole repo for every distinct
            env-var key read anywhere (``env --list``) instead of
            looking up one ``target`` key. Ignored for every other
            action.
        lang: Keep only this language's symbols when the target names
            several (every symbol-target action); for ``catches``/
            ``throws``, also restrict the results to it. The actions in
            ``_LANG_IGNORED_ACTIONS`` ignore it, with a note.

    Returns:
        Process exit code.
    """
    if lang is not None and action in _LANG_IGNORED_ACTIONS:
        print(
            f"dekko: note: --lang doesn't apply to '{action}'; it narrows "
            "a symbol target, and the results of throws/catches",
            file=sys.stderr,
        )
    effective_budget = budget
    if budget is None and action in _BUDGETED_ACTIONS:
        effective_budget = DEFAULT_RELATION_BUDGET
    buf = io.StringIO()
    with redirect_stdout(buf):
        code, meter = _dispatch(
            index,
            action,
            target,
            as_json,
            limit,
            effective_budget,
            sites,
            notes,
            exact,
            transitive,
            relation,
            min_shared,
            depth,
            env_list,
            lang,
        )
    text = buf.getvalue()
    sys.stdout.write(text)
    # A relation has no header line, so ``--limit 0`` leaves the text
    # empty; the footer still has to say what was held back, or the
    # reply reads as "no callers".
    omitted = meter is not None and meter.omitted > 0
    if code == EXIT_OK and not as_json and (text.strip() or omitted):
        print(meter.footer() if meter is not None else token_footer(text))
    return code


# --- doc queries ------------------------------------------------------------

EXIT_NO_DOC_INDEX = 1


def _dispatch_docs(
    index: MapIndex,
    action: str,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Route ``docs``/``refs``, refusing a map built before docs were
    indexed (it would answer "no docs" for every target)."""
    if not index.has_doc_index:
        print(docs_mod.NO_DOC_INDEX, file=sys.stderr)
        return EXIT_NO_DOC_INDEX, None
    if action == "refs":
        return _run_refs(index, target, as_json, limit, budget)
    return _run_docs(index, target, as_json, limit, budget)


def _docs_targets(
    index: MapIndex, target: str
) -> tuple[list[str] | None, str, int]:
    """``(targets, label, code)`` for a ``docs`` target: a file's path
    and its symbols, one symbol, or a folder's code (``label`` ends in
    ``/``; empty when it holds only docs); ``None`` with the miss
    reported.

    A bare name is a symbol first, so every answer that worked as a
    symbol stays; it is read as a folder only when no symbol has it.
    """
    folder = repo_path(index.root_dir, target).rstrip("/")
    if ":" not in target and ("/" in target or languages.is_supported(target)):
        inside = _folder_targets(index, folder)
        if inside is not None:
            return inside, folder + "/", EXIT_OK
        path, code = _locate_file(index, target)
        if path is None:
            return None, target, code
        return docs_mod.file_targets(index, path), path, EXIT_OK
    sym, candidates = resolve_target(index, target)
    inside = None if ":" in target else _folder_targets(index, folder)
    if sym is None and not candidates and inside is not None:
        return inside, folder + "/", EXIT_OK
    if sym is None:
        code = report_unresolved(target, candidates, index)
        if code == EXIT_NOT_FOUND:
            _doc_name_hints(index, target)
        return None, target, code
    if inside is not None:
        print(
            f"  also a folder: {folder}/ (dekko query docs {folder}/)",
            file=sys.stderr,
        )
    return [sym.id], sym.id, EXIT_OK


def _doc_name_hints(index: MapIndex, target: str) -> None:
    """Point a missed symbol at the docs or headings it names."""
    named = docs_mod.docs_named(index, target)
    if named:
        print(f"  a doc has that name: {', '.join(named)}", file=sys.stderr)
    headed = docs_mod.headings_named(index, target)
    if headed:
        print(
            f"  a doc heading has that text: {', '.join(headed)} "
            "(a heading is DOC#HEADING)",
            file=sys.stderr,
        )


def _folder_targets(index: MapIndex, folder: str) -> list[str] | None:
    """The paths and symbols of the code under ``folder``, or ``None``
    when it holds no mapped file and no indexed doc."""
    inside = _files_under(index, folder)
    if not inside and not _docs_under(index, folder):
        return None
    return [t for p in inside for t in docs_mod.file_targets(index, p)]


def _files_under(index: MapIndex, folder: str) -> list[str]:
    """Mapped files under ``folder`` (repo-relative, as the map spells
    it) when it names a folder, else none."""
    if folder in ("", ".") or folder in index.languages_by_path:
        return []
    return sorted(
        p for p in index.languages_by_path if p.startswith(folder + "/")
    )


def _docs_under(index: MapIndex, folder: str) -> list[str]:
    """Indexed docs under ``folder``; none for the repo root."""
    if folder in ("", "."):
        return []
    return [p for p in docs_mod.doc_paths(index) if p.startswith(folder + "/")]


def _links_into(
    index: MapIndex, folder: str
) -> list[tuple[DocSection, list[str]]]:
    """Sections outside ``folder`` that link to docs under it, each with
    the docs (and ``#anchor``) it links to. Links from inside are the
    folder's own structure and stay out."""
    targets: dict[int, list[str]] = {}
    for doc in _docs_under(index, folder):
        for i in index.doc_edges_in.get(doc, []):
            edge = index.doc_edges[i]
            if index.doc_sections[edge.section].path.startswith(folder + "/"):
                continue
            anchor = edge.text.rpartition("#")[2] if "#" in edge.text else ""
            name = f"{doc}#{anchor}" if anchor else doc
            found = targets.setdefault(edge.section, [])
            if name not in found:
                found.append(name)
    order = sorted(
        targets,
        key=lambda at: (
            index.doc_sections[at].path,
            index.doc_sections[at].line,
        ),
    )
    return [(index.doc_sections[at], targets[at]) for at in order]


def _run_docs(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the docs action: the doc sections that name a target.

    A doc as the target lists the sections of other docs that link to
    it instead; a folder lists both, for the code and the docs under
    it.
    """
    doc, _, heading = target.partition("#")
    found = _linked_docs(index, doc)
    if len(found) > 1:
        print(f"dekko: '{doc}' is ambiguous; candidates:", file=sys.stderr)
        for p in found:
            print(f"  {p}", file=sys.stderr)
        return EXIT_AMBIGUOUS, None
    if found:
        return _run_doc_backlinks(
            index, found[0], heading, as_json, limit, budget
        )
    if heading:
        # Only a doc has headings, so this is a doc target that missed.
        return docs_mod.locate_doc(index, doc)[1], None
    targets, label, code = _docs_targets(index, target)
    if targets is None:
        return code, None
    hits = docs_mod.sections_naming(index, targets) if targets else []
    is_folder = label.endswith("/")
    n_docs = len(_docs_under(index, label.rstrip("/"))) if is_folder else 0
    links = _links_into(index, label.rstrip("/")) if n_docs else []
    if as_json:
        entries = [_hit_json(h) for h in hits] + [
            {"path": s.path, "line": s.line, "heading": s.heading, "links": t}
            for s, t in links
        ]
        kept, meter = _fit_entries(entries, budget, limit)
        out = {
            "action": "docs",
            "target": label,
            "sections": kept[: len(hits)],
        }
        if n_docs:
            out["linked_from"] = kept[len(hits) :]
        out["meta"] = meter.as_dict()
        print(json.dumps(out, indent=2))
        return EXIT_OK, None
    if not hits and not links:
        print(_no_docs_text(label, bool(targets), n_docs), file=sys.stderr)
        return EXIT_OK, None
    rows = [_hit_row(h) for h in hits] + [
        f"{s.path}:{s.line}  {s.heading}  → {_shown(t)}" for s, t in links
    ]
    prefix = (
        _links_header(label, len(links), n_docs, bool(hits)) if links else ""
    )
    return EXIT_OK, _emit_lines(rows, budget, limit, prefix=prefix)


def _shown(names: list[str]) -> str:
    """The first few link targets of a row, then a count; ``--json``
    has them all, so a nav page's row stays one short line."""
    more = len(names) - _REFS_CANDIDATES
    head = ", ".join(names[:_REFS_CANDIDATES])
    return f"{head}, +{more} more" if more > 0 else head


def _links_header(label: str, n_links: int, n_docs: int, mixed: bool) -> str:
    """The line that says what a folder's link rows are."""
    one = n_links == 1
    rows = "section outside it links" if one else "sections outside it link"
    docs = "doc" if n_docs == 1 else "docs"
    text = f"{label}: {n_links} {rows} into its {n_docs} {docs}"
    return text + (" (the rows with →)" if mixed else "")


def _no_docs_text(label: str, has_code: bool, n_docs: int) -> str:
    """The reply when nothing names a target, saying what was looked at."""
    if not n_docs:
        return f"dekko: no doc section names '{label}'"
    docs = "doc" if n_docs == 1 else "docs"
    text = f"dekko: no doc outside '{label}' links into its {n_docs} {docs}"
    return text + (", and no doc section names its code" if has_code else "")


def _linked_docs(index: MapIndex, target: str) -> list[str]:
    """The indexed docs ``target`` names, unless it is code."""
    target = target.removeprefix("./")
    if target in index.languages_by_path:
        return []
    return docs_mod.match_doc(index, target)


def _run_doc_backlinks(
    index: MapIndex,
    doc: str,
    heading: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """The sections of other docs that link to ``doc``, or to its
    ``heading`` when one is given."""
    wanted = set(docs_mod.sections_of(index, doc, heading or None))
    if heading and not wanted:
        docs_mod.heading_hint(index, doc, heading)
        return EXIT_NOT_FOUND, None
    label = f"{doc}#{heading}" if heading else doc
    anchors: dict[int, list[str]] = {}
    for i in index.doc_edges_in.get(doc, []):
        edge = index.doc_edges[i]
        if heading and edge.target_section not in wanted:
            continue
        found = anchors.setdefault(edge.section, [])
        anchor = edge.text.rpartition("#")[2] if "#" in edge.text else ""
        if anchor and anchor not in found:
            found.append(anchor)
    order = sorted(
        anchors,
        key=lambda at: (
            index.doc_sections[at].path,
            index.doc_sections[at].line,
        ),
    )
    rows = [(index.doc_sections[at], anchors[at]) for at in order]
    if as_json:
        entries = [
            {
                "path": s.path,
                "line": s.line,
                "heading": s.heading,
                "anchors": a,
            }
            for s, a in rows
        ]
        kept, meter = _fit_entries(entries, budget, limit)
        out = {"action": "docs", "target": label, "linked_from": kept}
        out["meta"] = meter.as_dict()
        print(json.dumps(out, indent=2))
        return EXIT_OK, None
    if not rows:
        print(f"dekko: no doc links to '{label}'", file=sys.stderr)
        return EXIT_OK, None
    lines = [
        f"{s.path}:{s.line}  {s.heading}"
        + (f"  → {', '.join('#' + x for x in a)}" if a else "")
        for s, a in rows
    ]
    return EXIT_OK, _emit_lines(lines, budget, limit)


def _hit_row(hit: docs_mod.SectionHit) -> str:
    s = hit.section
    row = (
        f"{s.path}:{s.line}  {s.heading}  [{hit.tier}]  {', '.join(hit.refs)}"
    )
    if hit.candidates:
        row += f"  (1 of {hit.candidates} candidates)"
    return row


def _hit_json(hit: docs_mod.SectionHit) -> dict:
    s = hit.section
    entry = {
        "path": s.path,
        "line": s.line,
        "heading": s.heading,
        "tier": hit.tier,
        "refs": list(hit.refs),
    }
    if hit.candidates:
        entry["candidates"] = hit.candidates
    return entry


def _run_refs(
    index: MapIndex,
    target: str,
    as_json: bool,
    limit: int,
    budget: int | None,
) -> tuple[int, Meter | None]:
    """Execute the refs action: the code a doc (or one section) names."""
    doc, _, heading = target.partition("#")
    path, code = docs_mod.locate_doc(index, doc)
    if path is None:
        return code, None
    sections = docs_mod.sections_of(index, path, heading or None)
    if heading and not sections:
        docs_mod.heading_hint(index, path, heading)
        return EXIT_NOT_FOUND, None
    blocks = [_refs_block(index, at) for at in sections]
    blocks = [b for b in blocks if b["links"] or b["stale"]]
    if as_json:
        kept, meter = _fit_entries(blocks, budget, limit)
        doc_json = {"action": "refs", "doc": path, "sections": kept}
        doc_json["meta"] = meter.as_dict()
        print(json.dumps(doc_json, indent=2))
        return EXIT_OK, None
    if not blocks:
        print(
            f"dekko: no code references in {target}"
            + _doc_links_note(index, path, sections),
            file=sys.stderr,
        )
        return EXIT_OK, None
    lines = [row for block in blocks for row in _refs_rows(path, block)]
    return EXIT_OK, _emit_lines(lines, budget, limit)


def _doc_links_note(index: MapIndex, path: str, sections: list[int]) -> str:
    """A pointer to the doc's links to other docs, which ``refs`` leaves
    out, so "no code references" doesn't read as "links to nothing"."""
    wanted = set(sections)
    n = sum(
        index.doc_edges[i].section in wanted
        for i in index.doc_edges_out.get(path, [])
    )
    if not n:
        return ""
    noun = "link" if n == 1 else "links"
    return f" ({n} {noun} to other docs: dekko outline {path})"


def _refs_block(index: MapIndex, at: int) -> dict:
    """One section's links and stale references, as JSON-ready dicts."""
    section = index.doc_sections[at]
    links = [
        {
            "line": link.line,
            "text": link.text,
            "tier": link.tier,
            "target": link.target,
            "target_line": link.target_line,
            "candidates": list(link.candidates),
        }
        for i in index.doc_links_by_doc.get(section.path, [])
        if (link := index.doc_links[i]).section == at
    ]
    stale = [
        {"line": d.line, "text": d.text, "why": d.why, "now": d.now}
        for d in index.doc_dangling
        if d.section == at
    ]
    return {
        "heading": section.heading,
        "line": section.line,
        "links": links,
        "stale": stale,
    }


def _candidates_text(candidates: list[str]) -> str:
    """An unresolved link's homes, the first two then a count; the full
    list is in ``--json``, so a row stays one short line."""
    shown = " | ".join(candidates[:_REFS_CANDIDATES])
    more = len(candidates) - _REFS_CANDIDATES
    return f"? ({shown} | +{more} more)" if more > 0 else f"? ({shown})"


# Candidates a ``refs`` row names for an ``AMBIGUOUS`` link.
_REFS_CANDIDATES = 2


def _refs_rows(path: str, block: dict) -> list[str]:
    rows = [f"{block['heading']} ({path}:{block['line']})"]
    for link in block["links"]:
        target = link["target"] or _candidates_text(link["candidates"])
        rows.append(
            f"  {link['line']}  {link['text']} -> {target}  [{link['tier']}]"
        )
    for d in block["stale"]:
        why = docs_mod.why_text(d["why"], d["now"])
        rows.append(f"  {d['line']}  stale: {d['text']} ({why})")
    return rows
