"""Best-effort static call resolution: raw calls → graph edges.

Resolution order for each call: same class/container → explicit type
receiver → typed parameter → same file → imported names → unique
repo-wide name match → class/own-constructor pair collapse → lone
non-method candidate for a bare call. Anything still unclear is
reported as ambiguous rather than guessed; names with no in-repo
candidates are external. Ambiguous calls contribute to no
candidate's ``calls_in``/fan-in — they are never guessed into an edge
— so a symbol's fan-in can undercount actual usage when its name
collides with another definition; see ``mapfile.MapIndex.ambiguous_in``
(who tried to call a given candidate ambiguously) and
``mapfile.MapIndex.ambiguous_out`` (what a given caller called
ambiguously) for how many call sites were dropped on each side.

An explicit ``Type::method()``/``Type.staticMethod()`` receiver (the
type's own bare name, not a variable of that type) is stronger
evidence than either the self/this or typed-parameter steps, but
neither of those fires for it — a call like ``BufferDiff::new(...)``
written inside ``BufferDiff``'s own file (so there's no import to key
off) used to fall through to the generic same-file/fast-path ladder
and land ambiguous whenever the repo defined more than one same-named
method elsewhere, silently dropping the edge (zed's ``BufferDiff.new``
read zero callers despite 13 real call sites).
``_receiver_type_match`` closes this by checking, before the typed-
parameter step, whether the receiver's first segment is itself the
bare name of an in-repo type (``model.TYPE_KINDS``) and, if so,
whether it uniquely narrows the same-named candidates by qualname.

A call through one of the *calling function's own declared
parameters* (``controller.initTask(...)`` where the caller declares
``controller: Controller``) is resolved against that parameter's
declared type before falling back to the (purely coincidental)
same-file step — see ``_typed_param_match``. A call/construction that
resolves to a class-shaped symbol also credits that class's own
explicit constructor method (JS/TS ``constructor``, Python
``__init__``, Java's and C++'s same-named constructors, which for C++
may be defined out of line in another file) when one was extracted,
via ``constructors_of`` — without this, ``new ClassName(...)``
construction was invisible to the constructor method's fan-in even
though it resolved fine to the class itself (or, for Java and C++,
fell into ``ambiguous`` entirely, since such a constructor's own bare
name is the class name — see ``_without_own_constructors``). These
three gaps undercounted callers
(cline's ``get_callers("Controller.initTask")`` finding 2 of 9 real
callers; cline/spring-boot's ``Controller.constructor``/
``AutoConfigurations.of`` reading fan-in 0 despite real call sites).
When the class declares several constructors, the construction's
argument count picks one (``_pick_constructor``); overloads it can't
separate are recorded as ambiguous under the class's name, and credit
no constructor, while the class edge itself is still recorded, since
the class was resolved.

Bare-identifier *references* (a callback passed by value rather than
invoked — see ``model.RawRef``) go through the same candidate ladder
via ``resolve_refs()``, but land in a wholly separate ``referenced``/
``referenced_in``/``referenced_out`` table, never merged with
``edges``/``calls_in``/``calls_out``. Unlike calls, an unresolved
reference is simply dropped rather than recorded as ambiguous — there
is no "ambiguous references" concept, mirroring how an unresolved call
already falls through to ``external`` with nothing further tracked.

The "unique repo-wide name match" step (``_pick_candidate``'s
``len(candidates) == 1`` fast path) is skipped in favor of ambiguous
when the call looks like a built-in/global rather than a genuine
repo-symbol reference — see ``_is_noise_call``. Without this guard, a
repo that happens to define exactly one symbol sharing a name with a
language built-in or ambient global (``trim``, ``expect``,
``describe``, a TS ``declare global`` augmentation of ``String``, ...)
had every unrelated built-in/global call site silently credited to
that one symbol's fan-in, since nothing else in the ladder ever
disambiguates a bare-name call with no receiver or an untyped
receiver. Confirmed live against cline: a same-file-only helper
literally named ``trim`` (true fan-in 8) was reported at fan-in 1,404,
almost entirely misattributed ``String.prototype.trim()`` calls.

The "imported names" step (``_import_match``) ordinarily keys on a
*local binding* name (``from x import y`` / ``import {y} from 'x'``),
which C/C++'s whole-file ``#include`` has no equivalent of — so for
those languages it falls back to checking every ``#include`` in the
caller's file against every candidate's file instead (see
``_WHOLE_FILE_IMPORT_LANGUAGES``), the same ``_module_matches`` check
``affected.py``'s ``_import_hits`` already uses for its diff-import
evidence tier. Without this, a same-named free function defined in two
different files was unresolvable for C/C++ regardless of which header
the caller actually included.

The final fallback, ``_bare_call_non_method_match``, uses ``Symbol.kind``
itself as a disambiguator: a syntactically bare (receiverless) call
can never invoke a *method* in any language dekko parses — reaching
one always requires some receiver/qualifier at the call site
(``recv.Method()``, ``obj.method()``, ``Type::method()``). Dropping
method-kind candidates from an otherwise-ambiguous set and checking
whether exactly one non-method candidate remains turns a real
same-name collision into a correct resolution without guessing.
For example, awesome-go's bare, same-package
``Generate(tt.input)`` (``pkg/slug``'s free function) misresolved as
ambiguous against an unrelated method with a completely different
receiver/arity, ``(g *IDGenerator) Generate(...)`` in ``pkg/markdown``
— causing ``dekko affected``/``workset`` to report zero impacted
tests for a change a same-package unit test directly covered.
"""

import fnmatch
import functools
import gc
import hashlib
import itertools
import json
import multiprocessing
import os
import posixpath
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures import TimeoutError as PoolTimeoutError
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field, fields, replace
from multiprocessing.context import BaseContext
from pathlib import Path, PurePosixPath
from typing import NamedTuple, TypeVar

from dekko.classify import is_test_path
from dekko.core import languages, walker
from dekko.core.model import (
    TYPE_KINDS,
    CallGraph,
    CatchSite,
    Edge,
    ExternalCall,
    Field,
    FileMap,
    HeritageEdge,
    Import,
    ModuleEdge,
    ModuleGraph,
    Param,
    RawCall,
    RawHeritage,
    RawRef,
    ReadSite,
    Reexport,
    Symbol,
    ThrowEdge,
    go_embedded_name,
)

_SELF_RECEIVERS = {"self", "this", "Self", "cls"}
_PY_SELF_RECEIVERS = ("self", "cls")
_PATH_SPLIT = re.compile(r"::|\.|/")
_INDEX_STEMS = {"__init__", "mod", "lib", "index"}
# Languages whose imports are whole-*file* (``#include``), not
# per-symbol bindings (``from x import y`` / ``import {y} from 'x'``)
# — ``_import_match``'s ordinary name-keyed hint lookups can never
# fire for these, since neither the call's own name nor its receiver
# is ever the local name of an import (there is no such thing). See
# ``_import_match``'s whole-file fallback.
_WHOLE_FILE_IMPORT_LANGUAGES = frozenset({"c", "cpp"})
# Language groupings that genuinely interoperate within one codebase --
# a C header routinely declares something only a C++ ``.cc``/``.cpp``
# implements or calls, and a JS/TS/TSX toolchain routinely shares
# same-named exports across those three extensions. Mirrors the exact
# same pairing/triple ``_WHOLE_FILE_IMPORT_LANGUAGES`` and
# ``_IMPORT_RESOLVERS`` (below) already encode for import resolution --
# see ``_language_filtered``'s docstring for why this is the boundary
# a same-bare-name candidate is allowed to cross. Java and Kotlin
# share one JVM: a Kotlin file imports and calls Java classes directly
# (most of spring-boot's in-repo Kotlin imports name a ``.java`` file),
# and Java can call Kotlin. Swift (Tier-2) calls C functions directly
# (tensorflow's Swift API is written over the TfLite C API); C and C++
# can't call Swift back, so the pairing is one-way. Every language
# with no declared family here (python, rust, go, bash, ruby, ...)
# has no such precedent anywhere in the resolver and defaults to a
# same-language-only singleton family in ``_language_filtered``.
_LANGUAGE_FAMILIES: dict[str, frozenset[str]] = {
    "c": frozenset({"c", "cpp"}),
    "cpp": frozenset({"c", "cpp"}),
    "java": frozenset({"java", "kotlin"}),
    "kotlin": frozenset({"java", "kotlin"}),
    "javascript": frozenset({"javascript", "typescript", "tsx"}),
    "typescript": frozenset({"javascript", "typescript", "tsx"}),
    "tsx": frozenset({"javascript", "typescript", "tsx"}),
    "swift": frozenset({"swift", "c", "cpp"}),
}
# The symbol kinds a family's *other* languages can supply, where that
# is narrower than everything, and then only to a bare call. Swift
# imports C functions as globals, not C++ classes or methods:
# tensorflow's Swift API reaches 63 TfLite C API functions with bare
# calls, and every other Swift edge that crossed into C/C++ was a
# namesake (``Bundle.path(..)`` landing on a C++ test fixture's
# ``path``, ``Int(..)`` on a header's ``Type.Int``, a pointer's
# ``buffer.deallocate()`` on a C++ ``deallocate`` function).
_FAMILY_FOREIGN_KINDS: dict[str, frozenset[str]] = {
    "swift": frozenset({"function"}),
}
# The JS family's dialects are one language for candidate narrowing,
# not just one family: a ``.tsx`` file calls into ``.ts`` files as
# freely as into other ``.tsx`` files, so the extension says nothing
# about which same-named symbol a call reaches. Every other language
# is its own resolution language.
_RESOLUTION_LANGUAGE: dict[str, str] = {
    "javascript": "javascript",
    "typescript": "javascript",
    "tsx": "javascript",
}
# Every raw-usage shape the shared candidate ladder resolves — a call,
# a bare-value reference, and a heritage clause all expose the same
# ``name``/``receiver`` fields and only differ in what table the
# result lands in. ``RawHeritage`` has no ``caller_id`` (it has
# ``subtype_id`` instead — a heritage clause never has an enclosing
# function the way a call/ref can), so every ladder step that reads
# ``caller_id`` is a caller-side concern (``_resolve_call``/
# ``_resolve_ref``/``_resolve_one_heritage``), never something
# ``_pick_candidate`` itself touches.
_Referable = RawCall | RawRef | RawHeritage

MODULE_CALLER_SUFFIX = "::<module>"

# Below this many raw calls/refs across the whole repo, resolution is
# fast enough single-threaded that a process pool's own startup +
# index-pickling overhead isn't worth paying — parallelization only
# pays off once the per-file/per-call loop itself is the bottleneck.
# On tensorflow (~857K raw calls), single-threaded
# resolve()/resolve_refs() dominated wall-clock even on an 11-core
# machine: this threshold is deliberately well below that scale so
# medium repos see a win too, while trivial ones (most test fixtures)
# stay sequential.
#
# This alone is not a sufficient gate. It answers "is there enough work
# to parallelize at all" but says nothing about how many workers that
# work justifies, and each worker costs a private, unpickled copy of the
# whole repo index under ``spawn``. spring-boot (285,609 calls, far past
# this threshold) measured a *net loss* at 11 workers: 6.82s pooled vs.
# 4.91s sequential. ``_pool_workers`` below applies the two additional
# limits that fix that; this constant survives as the floor below which
# no pool is ever built.
_RESOLVE_PARALLEL_MIN_ITEMS = 5_000

# Minimum items (raw calls/refs/throws/catches) a resolve worker must
# have to be worth its own copy of the repo index.
#
# Calibrated by measured sweep on spring-boot (11-core/18 GB;
# `_resolve_all`, same work, varying worker count):
#
#     workers   wall    speedup   items/worker
#           1   4.91s     1.00x        285,609
#           2   4.59s     1.07x        142,804
#           3   3.99s     1.23x         95,203   <- optimum
#           4   4.29s     1.14x         71,402
#           6   6.04s     0.81x         47,601   <- net loss
#           8   6.45s     0.76x         35,701
#          11   6.82s     0.72x         25,964
#
# The curve peaks near 95K items/worker and goes net-negative below
# ~50K. 75_000 puts spring-boot at its measured optimum (3 workers) and
# leaves tensorflow (1,395,061 calls) unconstrained by this limit — its
# worker count is governed by the memory cap instead, which is the
# intended division of labor between the two.
_RESOLVE_MIN_ITEMS_PER_WORKER = 75_000

# NOTE: a RAM-based worker cap was built here and then
# REMOVED after measurement refuted it. The theory was sound-looking --
# each worker holds a private ~2.5 GB copy of the indices under
# ``spawn``, so tensorflow at 11 workers attempts ~27.5 GB of live
# objects on an 18 GB machine and measured only 35% parallel efficiency.
# The predicted fix (fewer workers to stay out of swap) does not
# materialize. Sweeping tensorflow in both orders, to control for host
# drift:
#
#     workers   order 11->6->4   order 4->6->11
#           4          240.04s          268.45s
#           6          199.59s          252.48s
#          11          152.93s          250.66s
#
# Fewer workers never won. macOS's memory compression evidently absorbs
# ~1.5x oversubscription far better than a swap model predicts, so
# capping only gave up real parallelism. Do not reintroduce a proactive
# memory cap without measurement on a genuinely RAM-starved machine
# (untested here: an 18 GB host cannot simulate an 8 GB one). The
# pathological case already has a reactive guard --
# ``run_pooled_with_retry`` retries a ``BrokenProcessPool`` at
# ``_POOL_RETRY_WORKERS``.

# How many chunks to build per worker when parallelizing a resolution
# pass. Static one-chunk-per-worker partitioning left workers that
# finished early with nothing else to pick up -- measured at 2.2x-3.9x
# speedup on 8 workers instead of the ~8-10x a compute-bound,
# evenly-splittable workload should get close to. Building ``workers *
# _RESOLVE_CHUNK_OVERSUBSCRIPTION`` chunks and submitting them all to
# the pool's own task queue (instead of exactly ``workers`` chunks, one
# per worker) lets an idle worker pull the next chunk as soon as it
# finishes, the same dynamic-rebalancing pattern
# ``repo_ops._extract_misses``'s ``pool.map(..., chunksize=1)`` already
# gets ~10x from. 4 was chosen as a middle point between finer-grained
# balancing (higher multiplier) and per-task dispatch overhead (lower
# multiplier) without a full empirical sweep on this repo's own CI
# hardware; an empirical sweep of the multiplier would refine this.
_RESOLVE_CHUNK_OVERSUBSCRIPTION = 4

# Worker count for the one bounded retry a broken process pool gets
# (an MCP server's auto-regen requesting os.cpu_count()
# workers while a sibling `dekko map --jobs 0` does the same on the
# same machine can starve worker-process startup enough to raise
# BrokenProcessPool). Reduced-but-nonzero, not straight to sequential
# -- see ``run_pooled_with_retry``'s docstring for why.
_POOL_RETRY_WORKERS = 2

# Delay before the one bounded retry fires (a
# ``BrokenProcessPool`` right after `uv tool install --reinstall`
# resolving `/…/bin/dekko`'s `FileNotFoundError` -- the reinstall's
# shim delete-then-relink is a brief filesystem race, not just CPU
# contention; firing the retry immediately gives it a real chance of
# landing in the same still-unsettled window and failing identically,
# which is consistent with the retry itself visibly failing there
# despite this function's existing bounded-retry mechanism).
# Cheap and harmless regardless of the exact transient cause -- CPU
# contention (the original motivating case) also benefits from
# not immediately retrying into the same conditions. 1.5s is an
# estimate (the observed "30s later, worked cleanly" data point
# suggests the window closes well under 30s), not empirically tuned;
# revisit if a tighter repro becomes available.
_POOL_RETRY_DELAY_S = 1.5

# Per-future result-retrieval bound (cline's
# ``dekko map --jobs 0`` hung 6+ minutes at 0% CPU across every
# worker, later revealed via a manual kill to be a worker that
# resolved a completely different Python interpreter than its parent
# process and never came up at all). A single chunk/file's real
# extraction or resolution work is seconds at most even on a
# tensorflow-scale repo -- this is deliberately generous (an order of
# magnitude beyond that) so it only ever fires on a genuinely wedged
# worker, never a merely slow one, while still turning an indefinite
# silent hang into a bounded, actionable error. Applied per future
# (each call/chunk gets its own fresh budget), never as a shared
# deadline across a whole batch -- see each call site's own
# ``.result(timeout=POOL_RESULT_TIMEOUT_S)`` usage.
POOL_RESULT_TIMEOUT_S = 600

# How long ``close_pool`` waits for a finished pool's manager thread
# (which itself joins every worker) before killing the workers, and
# how long it then waits for the manager to notice. A healthy pool has
# already handed back every result, so its workers only have to exit;
# the first bound is only ever reached by a wedged worker.
POOL_CLOSE_TIMEOUT_S = 30
POOL_CLOSE_KILL_GRACE_S = 5

_PoolResultT = TypeVar("_PoolResultT")

# Symbol fields the resolution ladder can never read, so a change to one
# of them cannot change any other file's resolution. Everything else is
# compared when deciding whether cached resolution is still valid (see
# ``symbol_projection``) -- the comparison is driven off
# ``dataclasses.fields(Symbol)`` minus this set, never a hand-kept
# inclusion list, so a field added to ``Symbol`` later is compared by
# default. The failure direction is then "invalidate more than strictly
# necessary", never "reuse something stale".
#
# ``start_line``/``end_line`` are the load-bearing exclusions: editing a
# function body shifts the line numbers of every symbol below it, and if
# those counted as changes the cache would never hit on the exact edit
# shape it exists to serve. They are safe to exclude because symbol ids
# are line-independent (``extractor.py`` builds ``relpath::Qualname``),
# so no cached edge can be invalidated by a line shift alone.
_RESOLUTION_BLIND_SYMBOL_FIELDS = frozenset({"start_line", "end_line", "doc"})

_PROJECTED_SYMBOL_FIELDS: tuple[str, ...] = ()


def _projected_symbol_fields() -> tuple[str, ...]:
    """Symbol field names compared by ``symbol_projection``, cached."""
    global _PROJECTED_SYMBOL_FIELDS
    if not _PROJECTED_SYMBOL_FIELDS:
        _PROJECTED_SYMBOL_FIELDS = tuple(
            f.name
            for f in fields(Symbol)
            if f.name not in _RESOLUTION_BLIND_SYMBOL_FIELDS
        )
    return _PROJECTED_SYMBOL_FIELDS


def cpp_scope_names(symbols: list[Symbol] | list[dict]) -> frozenset[str]:
    """Every scope name the C/C++ qualnames in ``symbols`` carry.

    ``_namespace_head_match`` reads this repo-wide set (through
    ``_CPP_SCOPE_KEY``) to decide whether ``ns::Name`` names a
    namespace, so a file that adds or drops one changes how calls in
    *other* files resolve, even calls to names it never defines.

    Args:
        symbols: One file's symbols, as ``Symbol`` objects or the plain
            dicts the extraction cache stores.

    Returns:
        The scope names, empty for a file with no C/C++ symbols.
    """
    out: set[str] = set()
    for sym in symbols:
        if isinstance(sym, dict):
            language, qualname = sym["language"], sym["qualname"]
        else:
            language, qualname = sym.language, sym.qualname
        if language in _CPP_FAMILY:
            scopes = _PATH_SPLIT.split(qualname)[:-1]
            out.update(s for s in scopes if s)
    return frozenset(out)


def symbol_projection(symbols: list[Symbol] | list[dict]) -> str:
    """Canonical form of the parts of ``symbols`` resolution can read.

    Two symbol lists with the same projection are interchangeable as far
    as every *other* file's resolution is concerned, so cached
    resolution for unchanged files stays valid across an edit that leaves
    the projection intact.

    Accepts ``Symbol`` objects (the freshly extracted side) or the plain
    dicts the extraction cache stores (the previous side), and normalizes
    both through JSON so a ``Param`` dataclass and its cached dict form
    compare equal.

    Args:
        symbols: Symbols of one file, in extraction order. Order is
            significant and preserved: the ``#N`` suffix the extractor
            appends to same-qualname collisions is assigned in
            extraction order, so reordering two colliding symbols swaps
            which id means which symbol while leaving the *set* of ids
            identical.

    Returns:
        A stable string; compare with ``==``.
    """
    names = _projected_symbol_fields()
    rows = []
    for sym in symbols:
        d = asdict(sym) if isinstance(sym, Symbol) else sym
        rows.append({name: d.get(name) for name in names})
    return json.dumps(rows, sort_keys=True, separators=(",", ":"))


_RESOLVE_FINGERPRINT = ""


def resolve_fingerprint() -> str:
    """Hash of this module's source, for invalidating cached resolution.

    The extraction cache's existing ``spec_hash``
    (``languages.spec_fingerprint``) covers what the *extractor* pulls
    out of a file, and says nothing about the resolution ladder. Without
    a separate key, editing ``_pick_candidate`` and re-running would
    silently reuse edges resolved by the old ladder -- a footgun aimed
    squarely at whoever is working on the resolver.

    Hashing the whole module over-invalidates (a comment edit costs one
    full resolve) and that is the right trade: the alternative, a
    hand-bumped constant, relies on every future contributor remembering.

    Returns:
        A stable hex digest, or ``""`` when the source can't be read (a
        frozen/zipped install, where the released version string in the
        cache document is the operative key anyway).
    """
    global _RESOLVE_FINGERPRINT
    if not _RESOLVE_FINGERPRINT:
        try:
            source = Path(__file__).read_bytes()
        except OSError:
            return ""
        _RESOLVE_FINGERPRINT = hashlib.sha256(source).hexdigest()
    return _RESOLVE_FINGERPRINT


@dataclass(frozen=True)
class _NameGroup:
    """One bare symbol name's resolution-relevant state in one file.

    Built by ``_group_by_name`` and compared by ``name_delta`` -- see
    that function's docstring for why grouping (rather than comparing
    the file's symbol list as a whole) is what makes a *name-scoped*
    reuse gate provable.

    Attributes:
        rows: One canonical JSON row per symbol sharing this name
            (``symbol_projection``'s per-symbol form, not the whole
            file's). Compared by ``==``/``!=`` only -- a **set**, not a
            sequence, because within one name unordered comparison is
            correct here even though whole-file ``symbol_projection``
            must stay order-sensitive: two entries
            that swap their ``#N`` collision suffix produce two
            genuinely different row strings (the suffix lives in
            ``id``), so the set still changes when a swap changes what
            the ids mean, and stays equal when it doesn't.
        kinds: Every ``Symbol.kind`` seen under this name.
        containers: For ``kind == "method"`` entries, the bare name of
            the qualname's enclosing type (``Cls.method`` -> ``Cls``).
            Feeds the constructor-collapse rule in ``name_delta``.
    """

    rows: frozenset[str]
    kinds: frozenset[str]
    containers: frozenset[str]


_EMPTY_NAME_GROUP = _NameGroup(
    rows=frozenset(), kinds=frozenset(), containers=frozenset()
)


def _group_by_name(
    symbols: list[Symbol] | list[dict],
) -> dict[str, _NameGroup]:
    """Bucket a file's resolution-relevant symbol projections by name.

    Args:
        symbols: A file's symbols, in either form ``symbol_projection``
            accepts.

    Returns:
        Bare name -> ``_NameGroup``. A name absent from the input has
        no entry (callers use ``dict.get(name, _EMPTY_NAME_GROUP)``).
    """
    field_names = _projected_symbol_fields()
    rows: dict[str, set[str]] = {}
    kinds: dict[str, set[str]] = {}
    containers: dict[str, set[str]] = {}
    for sym in symbols:
        d = asdict(sym) if isinstance(sym, Symbol) else sym
        name = str(d.get("name", ""))
        row = {f: d.get(f) for f in field_names}
        rows.setdefault(name, set()).add(
            json.dumps(row, sort_keys=True, separators=(",", ":"))
        )
        kind = str(d.get("kind", ""))
        kinds.setdefault(name, set()).add(kind)
        qualname = str(d.get("qualname", ""))
        if kind == "method" and "." in qualname:
            container = qualname.rsplit(".", 1)[0].rsplit(".", 1)[-1]
            containers.setdefault(name, set()).add(container)
    return {
        name: _NameGroup(
            rows=frozenset(rows.get(name, ())),
            kinds=frozenset(kinds.get(name, ())),
            containers=frozenset(containers.get(name, ())),
        )
        for name in rows.keys() | kinds.keys()
    }


@dataclass(frozen=True)
class NameDelta:
    """A dirty file's symbol-name delta, for the incremental resolve gate.

    ``storage.resolvecache.build_reuse``'s v1 gate falls back to a full
    repo-wide resolve whenever a dirty file's symbol set changed at
    all. This is v2: identify exactly which bare *names* changed
    meaning, so an unchanged file's cached resolution can be trusted
    unless it actually depends on one of them.

    Attributes:
        blocks_reuse: True when a type-kind symbol (``model.TYPE_KINDS``)
            is among the changed names. Every one of ``_pick_candidate``'s
            type-aware steps (``_receiver_type_match``,
            ``_rust_type_path_receiver``, ``_owned_by_receiver_type``'s
            trait check, ``_typed_param_match``) reads the *whole*
            repo-wide index for a type-kind name, not just this file's
            own calls -- so a type addition/removal/change can affect
            resolution anywhere a same-named receiver or parameter type
            is written, which no per-file name scan can bound. When
            this is set, ``changed``/``newly_defined`` are incomplete
            and must not be used; the caller falls back to a full
            resolve instead.
        changed: Bare names whose grouped entries (``_NameGroup.rows``)
            differ between the old and new symbol list -- added,
            removed, or substantively changed (candidate count, kind,
            qualname, params, ...; never a pure line-number shift, see
            ``_projected_symbol_fields``). Includes the constructor-
            collapse extension: when a changed name is constructor-
            shaped (``_CONSTRUCTOR_NAMES``, e.g. Python's ``__init__``
            or JS/TS's ``constructor``), its enclosing type's own bare
            name is added too. Without this, adding an ``__init__`` to
            an existing class would go undetected by any cached
            caller's *own* name-scan: ``constructors_of`` looks up the
            new method by a name (``__init__``) that never appears in
            an already-cached ``MyClass()`` edge, whose callee id ends
            in ``MyClass``, not ``__init__``. Adding the class's own
            name closes that gap without needing to know which files
            call the class directly -- the ordinary name-scan finds
            them once the class's name is itself in the delta.
        newly_defined: The subset of ``changed`` with *no* entries in
            the old projection at all -- names the repo did not define
            before this edit. Only a genuinely new name can flip an
            import-alias miss (``_alias_candidates``, which recovers a
            name via ``alias_original_name`` and retries the index
            lookup under it) from empty to non-empty; a name that
            already existed already had whatever candidates it was
            going to have, so it can't newly enable that recovery.
    """

    blocks_reuse: bool
    changed: frozenset[str]
    newly_defined: frozenset[str]


def reexport_delta_names(
    fm: FileMap,
    old_reexports: list[dict] | None,
    old_imports: list[dict] | None,
) -> set[str] | None:
    """Names one edited JS/TS or Rust file's exports and imports can
    re-point.

    A name is followed from an import through every file that
    re-exports it (``_OriginLookup``, and ``_RustPaths`` through a
    Rust ``pub use``), and neither a re-export record nor an import
    binding is part of any symbol. So an edit to either changes what a
    call in an *unchanged* file resolves to, and the symbol delta
    cannot see it.

    Args:
        fm: The file as extracted now.
        old_reexports: Its cached re-export records, as dicts.
        old_imports: Its cached import bindings, as dicts.

    Returns:
        Both names of every re-export record gained or lost, and the
        local and original name of every import binding gained, lost
        or re-pointed (a file's own import is a hop when it exports
        the name again). An import of a bare package name leads
        nowhere in the repo and is skipped. ``None`` when a star
        re-export (or a Rust glob) was gained or lost: what a star
        exposes is no bounded set of names. Empty for any other file.
    """
    if fm.path.endswith(".rs"):
        return _rust_use_delta_names(fm, old_imports)
    if not fm.path.endswith(_JS_TS_EXTENSIONS):
        return set()
    before = {
        (d["name"], d["original"], d["source"]) for d in old_reexports or ()
    }
    now = {(r.name, r.original, r.source) for r in fm.reexports}
    delta = before ^ now
    if any(name == "*" for name, _, _ in delta):
        return None
    names = {n for name, original, _ in delta for n in (name, original)}
    bound_before = {(d["name"], d["source"]) for d in old_imports or ()}
    bound_now = {(i.name, i.source) for i in fm.imports}
    for local, source in bound_before ^ bound_now:
        probe = Import(path=fm.path, name=local, source=source)
        if local and not _bare_package_import(probe):
            names.update((local, alias_original_name(source)))
    names.discard("*")

    return names


def _rust_use_delta_names(
    fm: FileMap, old_imports: list[dict] | None
) -> set[str] | None:
    """``reexport_delta_names`` for a Rust file: the local and original
    name of every ``use`` binding gained, lost or re-pointed, or
    ``None`` when a glob was gained or lost."""
    before = {(d["name"], d["source"]) for d in old_imports or ()}
    now = {(i.name, i.source) for i in fm.imports}
    names: set[str] = set()
    for local, source in before ^ now:
        if local == "*":
            return None
        names.update((local, source.rsplit("::", 1)[-1]))
    names.discard("")

    return names


def reexport_closure(files: list[FileMap], names: set[str]) -> set[str]:
    """``names``, plus every name a JS/TS file passes one of them on as.

    ``export { helper as assist } from "./base"`` makes ``assist``
    depend on ``helper``, and ``import { helper as h }`` does the same
    for ``h``. A call resolved through such a hop is written under the
    far name, so a change to ``helper`` has to reach the files that
    say ``assist`` or ``h``; so does a Rust ``pub use point::Point as
    P``. Which file each record sits in is ignored: this
    over-approximates, and is only ever used to widen a re-resolve.

    Args:
        files: Every mapped file.
        names: The bare names that changed.

    Returns:
        The closure of ``names`` under renaming re-exports and import
        aliases.
    """
    renames: list[tuple[str, str]] = [
        (original, name) for name, original in rust_renames(files)
    ]
    for fm in files:
        if not fm.path.endswith(_JS_TS_EXTENSIONS):
            continue
        renames.extend(
            (rec.original, rec.name)
            for rec in fm.reexports
            if rec.name not in ("*", rec.original)
        )
        for imp in fm.imports:
            original = alias_original_name(imp.source)
            if imp.name and imp.name != original:
                renames.append((original, imp.name))
    out = set(names)
    grew = bool(renames)
    while grew:
        grew = False
        for original, name in renames:
            if original in out and name not in out:
                out.add(name)
                grew = True

    return out


def name_delta(
    old_symbols: list[Symbol] | list[dict],
    new_symbols: list[Symbol] | list[dict],
) -> NameDelta:
    """Compute which symbol names changed meaning between two versions.

    Args:
        old_symbols: The file's previously cached symbols.
        new_symbols: The file's freshly extracted symbols.

    Returns:
        A ``NameDelta``. See its docstring for what each field means
        and why the constructor-collapse extension is folded into
        ``changed`` here rather than left to the caller.
    """
    old = _group_by_name(old_symbols)
    new = _group_by_name(new_symbols)
    changed = {
        name
        for name in old.keys() | new.keys()
        if old.get(name, _EMPTY_NAME_GROUP).rows
        != new.get(name, _EMPTY_NAME_GROUP).rows
    }
    blocks_reuse = any(
        old.get(name, _EMPTY_NAME_GROUP).kinds & TYPE_KINDS
        or new.get(name, _EMPTY_NAME_GROUP).kinds & TYPE_KINDS
        for name in changed
    )
    newly_defined = {
        name for name in changed if not old.get(name, _EMPTY_NAME_GROUP).rows
    }
    ctor_containers: set[str] = set()
    for name in changed & _CONSTRUCTOR_NAME_SET:
        ctor_containers |= old.get(name, _EMPTY_NAME_GROUP).containers
        ctor_containers |= new.get(name, _EMPTY_NAME_GROUP).containers

    return NameDelta(
        blocks_reuse=blocks_reuse,
        changed=frozenset(changed | ctor_containers),
        newly_defined=frozenset(newly_defined),
    )


# A same-qualname collision suffix on an id (``C.of#2``).
_OVERLOAD_SUFFIX = re.compile(r"#\d+$")


def resolved_id_name(symbol_id: str) -> str:
    """Bare ``Symbol.name`` a resolved symbol id's qualname ends in.

    Ids are ``relpath::Qualname`` (``extractor._make_symbol``), with an
    optional ``#N`` collision suffix appended to the *whole* id, never
    to the qualname itself. Splitting on the first ``"::"`` therefore
    isolates the qualname cleanly -- a relpath can contain ``.`` and
    ``/`` but never ``::``, and a qualname (dot-joined containers) never
    contains ``::`` either (``_make_symbol`` converts any ``::`` in a
    captured name into dot-joined containers before building the id).

    Used by ``storage.resolvecache``'s name-delta gate to ask "does
    this cached edge/ambiguous candidate depend on name N" without
    storing the name redundantly alongside every id.

    Args:
        symbol_id: A real, resolved ``Symbol.id`` -- never a module
            pseudo-caller id (``MODULE_CALLER_SUFFIX``), which this
            function never receives in practice since only genuine
            *callees*/*candidates* are ever looked up this way.

    Returns:
        The bare name, with any ``#N`` suffix stripped. Only a numeric
        suffix goes: an ES private method's name keeps its own ``#``
        (``C.#m`` is ``#m``).
    """
    _, _, qualname = symbol_id.partition("::")
    tail = qualname.rsplit(".", 1)[-1]
    return _OVERLOAD_SUFFIX.sub("", tail)


def alias_original_name(source: str) -> str:
    """The pre-alias bare name ``_alias_candidates`` recovers from an
    import's ``source``.

    Factored out of ``_alias_candidates`` so
    ``storage.resolvecache``'s name-delta gate can replicate exactly
    what that function would look up for a given import, rather than
    risking the two derivations drifting apart -- see
    ``NameDelta.newly_defined``.

    Args:
        source: An ``Import.source`` string.

    Returns:
        Its last path-like segment, or ``""`` for an empty source.
    """
    return _PATH_SPLIT.split(source)[-1] if source else ""


@dataclass(frozen=True)
class ResolveReuse:
    """Per-file ``_resolve_all`` output that may be reused verbatim.

    Built by ``storage.resolvecache.build_reuse`` only when the global
    resolution inputs are provably identical to the cached run, so that
    an unchanged file's resolution is identical by construction rather
    than by heuristic.

    Attributes:
        cached: ``path -> {"edges": [...], "ambiguous": [...],
            "external": [...]}``, as written by
            ``partition_resolution``.
        dirty: Paths whose cached entry must *not* be used, because the
            file changed (or was never resolved). Every path in the
            repo is either in ``dirty`` or has a usable ``cached``
            entry; nothing may fall between the two, or its edges would
            silently vanish from the map.
    """

    cached: dict[str, dict]
    dirty: frozenset[str]


def _caller_path(caller_id: str) -> str:
    """Repo-relative path owning ``caller_id``.

    Symbol ids are ``relpath::Qualname`` (``extractor.py``), and module
    pseudo-ids are ``relpath::<module>``, so the path is everything
    before the first separator.
    """
    return caller_id.split("::", 1)[0]


def partition_resolution(
    files: list[FileMap], graph: "CallGraph"
) -> dict[str, dict]:
    """Split a resolved call graph into per-owning-file entries.

    Sound because a call's ``caller_id`` always belongs to the file the
    call was extracted from -- the same invariant ``_resolve_all``'s
    chunking already relies on, so no two files can produce a colliding
    edge/ambiguous/external key.

    Args:
        files: Every mapped file, so a file that resolved to nothing
            still gets an (empty) entry. Without that, such a file would
            look "never resolved" to ``build_reuse`` and be re-resolved
            on every run forever.
        graph: The resolved graph to split.

    Returns:
        ``path -> {"edges", "ambiguous", "external"}``, JSON-ready.
    """
    out: dict[str, dict] = {
        fm.path: {"edges": [], "ambiguous": [], "external": []} for fm in files
    }
    for edge in graph.edges:
        entry = out.get(_caller_path(edge.caller))
        if entry is not None:
            entry["edges"].append([edge.caller, edge.callee, edge.lines])
    for caller, name, cands in graph.ambiguous:
        entry = out.get(_caller_path(caller))
        if entry is not None:
            entry["ambiguous"].append([caller, name, cands])
    for ext in graph.external:
        entry = out.get(_caller_path(ext.caller))
        if entry is not None:
            entry["external"].append([ext.caller, ext.callee, ext.lines])
    return out


def _merge_reused(
    reuse: ResolveReuse,
    edges: dict[tuple[str, str], set[int]],
    ambiguous: dict[tuple[str, str], list[str]],
    external: dict[tuple[str, str], set[int]],
) -> None:
    """Fold every non-dirty cached entry into the fresh accumulators."""
    for path, entry in reuse.cached.items():
        if path in reuse.dirty:
            continue
        for caller, callee, lines in entry.get("edges", ()):
            edges.setdefault((caller, callee), set()).update(lines)
        for caller, name, cands in entry.get("ambiguous", ()):
            ambiguous.setdefault((caller, name), list(cands))
        for caller, target, lines in entry.get("external", ()):
            external.setdefault((caller, target), set()).update(lines)


def _pool_workers(workers: int, items: int) -> int:
    """How many resolve workers this workload justifies.

    Takes the strictest of two limits: the caller's own request, and the
    work available (``_RESOLVE_MIN_ITEMS_PER_WORKER`` per worker, since
    each worker costs a private copy of the whole repo index under
    ``spawn``). Returns 1 to mean "run sequentially, build no pool at
    all" -- a pool of one worker is strictly worse than the in-process
    path, since it pays the full index transfer for zero parallelism.

    A third limit, a RAM-based cap, was implemented here and removed
    after measurement refuted it -- see the note above
    ``_RESOLVE_CHUNK_OVERSUBSCRIPTION`` for the sweep data and why not to
    reintroduce it blind.

    Before this existed, each pass gated only on
    ``workers > 1 and items >= _RESOLVE_PARALLEL_MIN_ITEMS``, which let
    spring-boot run 11 workers on work that justified 3 and measured a
    net loss against sequential.

    Args:
        workers: Worker count the caller asked for.
        items: Units of work in this pass (raw calls, refs, throws, or
            catch clauses, depending on the pass).

    Returns:
        Worker count to build the pool with, or 1 for sequential.
    """
    if workers <= 1 or items < _RESOLVE_PARALLEL_MIN_ITEMS:
        return 1
    justified = items // _RESOLVE_MIN_ITEMS_PER_WORKER
    chosen = min(workers, justified)
    return chosen if chosen >= 2 else 1


def _pool_mp_context() -> BaseContext:
    """Start method for dekko's process pools: ``fork`` when provably safe.

    ``fork`` gives workers copy-on-write access to the parent's memory:
    the resolution indices are not pickled, transferred, or duplicated
    per worker the way they are under ``spawn`` (measured at ~205 MB
    pickled per worker expanding to ~2.5 GB live on a tensorflow-scale
    repo). Linux got this for free as
    the platform default through Python 3.13; choosing the context
    explicitly both extends it to macOS and pins it on Linux before
    3.14's ``forkserver`` default flip silently takes it away
    (``forkserver`` re-pickles initargs per worker, so it has
    ``spawn``'s transfer cost -- it buys nothing here).

    ``fork`` is only safe from a single-threaded parent: a child
    inherits every lock another thread held at the fork, held, with
    no thread left to release it. So the gate is a thread-count check
    at every pool build. It is not cached: ``close_pool`` joins each
    pool's threads before the next build, so the CLI/MCP parent is
    single-threaded at every build and keeps ``fork``, while a pool
    whose teardown timed out leaves a thread behind and sends the next
    build to ``spawn`` instead of into an inherited lock. The daemon
    (its status thread runs for the whole request) never passes the
    gate. Windows has no ``fork`` at all. ``DEKKO_POOL_START_METHOD``
    is the escape hatch, consulted only when the safety gates would
    allow ``fork``: ``spawn`` opts a problem host back out, ``fork`` is
    an explicit default. A first-attempt failure under ``fork`` is
    retried under ``spawn`` by ``run_pooled_with_retry``, so a host
    where ``fork`` misbehaves degrades to exactly the spawn-only
    behavior at the cost of one wasted attempt.

    Returns:
        The multiprocessing context the next pool build should pass as
        ``mp_context=``.
    """
    if sys.platform == "win32":
        return multiprocessing.get_context("spawn")
    if threading.active_count() > 1:
        return multiprocessing.get_context("spawn")
    forced = os.environ.get("DEKKO_POOL_START_METHOD")
    if forced in ("spawn", "fork"):
        return multiprocessing.get_context(forced)

    return multiprocessing.get_context("fork")


class PoolStalledError(RuntimeError):
    """A process-pool future made no progress within its timeout.

    Raised by ``run_pooled_with_retry`` when a worker never returns a
    result within ``POOL_RESULT_TIMEOUT_S`` -- almost always a wedged
    worker spawn, not a legitimately slow
    computation. Deliberately distinct from ``BrokenProcessPool``
    (which the pool itself raises on an outright crash): a stalled
    worker that never starts or never finishes doesn't necessarily
    crash the pool at all, so nothing else would ever surface this.
    """


def _pool_retry_note(what: str, retry_workers: int, forked: bool) -> None:
    """Print the process-pool-retry disclosure note to stderr.

    Mirrors ``diff._maybe_warn_sequential``'s pattern (a one-line
    ``note:`` on stderr before a slower fallback path runs) so a
    caller that ends up waiting longer for a reduced-parallelism retry
    isn't left in the dark about why. When the first attempt ran under
    ``fork``, the retry also switches start method to ``spawn`` (see
    ``run_pooled_with_retry``), and the note says so -- the disclosure
    should name the actual mechanism change, not just the worker count.

    The note states what happened, not a guessed cause. It used to
    blame "another concurrent dekko process", but on macOS the common
    failure is the Objective-C runtime aborting a ``fork()``ed worker
    (``+[NSString initialize] may have been in progress in another
    thread when fork() was called``), seen with no other dekko running.
    """
    plural = "" if retry_workers == 1 else "s"
    switched = ", switching fork -> spawn" if forked else ""
    cause = (
        "; on macOS that is usually the Objective-C runtime's fork-safety "
        "check"
        if forked and sys.platform == "darwin"
        else ""
    )
    print(
        f"note: process pool failed during {what} (a worker process "
        f"crashed{cause}) -- retrying with reduced parallelism "
        f"({retry_workers} worker{plural}{switched})",
        file=sys.stderr,
    )


def run_pooled_with_retry(
    run: Callable[[int, BaseContext], _PoolResultT],
    workers: int,
    what: str,
) -> _PoolResultT:
    """Run a process-pool step, retrying once at reduced parallelism if
    the pool itself breaks.

    Also chooses the pool's start method. The first
    attempt runs under ``_pool_mp_context()`` (``fork`` from a provably
    single-threaded POSIX parent, ``spawn`` otherwise); the retry
    always runs under ``spawn``. A first-attempt failure under ``fork``
    is at least as likely to be fork-specific (a macOS Objective-C
    ``+initialize`` abort in a worker is delivered as exactly
    ``BrokenProcessPool``) as it is the host-contention case, and
    retrying under ``spawn`` covers both causes at once -- ``fork`` is
    strictly opportunistic, and its worst case is one wasted attempt
    followed by the previously-shipped behavior.

    ``BrokenProcessPool`` most often means sibling multiprocessing
    contention on the host machine starved worker-process startup
    not that process pools are fundamentally broken here
    -- a bounded retry at a small but nonzero worker count is far more
    likely to survive the same transient contention than either
    repeating at full parallelism (same risk) or falling straight to
    fully-sequential (measured at 5+ minutes cold on a
    tensorflow-scale repo; silently downgrading an in-flight MCP call
    to that is its own trap).

    Not a retry loop: exactly one bounded second attempt at
    ``_POOL_RETRY_WORKERS`` (or fewer, if ``workers`` was already
    smaller), after a fixed ``_POOL_RETRY_DELAY_S`` backoff. If that
    attempt also raises ``BrokenProcessPool``, it propagates unchanged
    -- a genuinely wedged or resource-exhausted machine should surface
    a clear error, not hang retrying indefinitely. The delay exists
    because an immediate retry can land in the exact same transient
    window that caused the first failure (observed right
    after ``uv tool install --reinstall``, where the retry itself also
    failed -- see ``_POOL_RETRY_DELAY_S``'s comment).

    Before every attempt, pins ``multiprocessing``'s spawn executable
    to this process's own ``sys.executable`` (cline
    reproduced a spawned worker resolving a completely different
    Python interpreter -- the system Anaconda install -- than its own
    parent's ``uv tool``-managed venv, under host CPU contention,
    producing a 6+ minute silent hang). Explicit pinning is cheap,
    always correct (a worker should always run under the exact
    interpreter its own parent is running under), and closes off that
    failure mode regardless of whichever PATH/resolution mechanism
    let it happen. Each call site's own ``run`` closure is separately
    responsible for bounding its own ``future.result()``/``.result()``
    retrieval with ``POOL_RESULT_TIMEOUT_S`` -- a
    :class:`PoolTimeoutError` escaping ``run`` is re-raised here as
    :class:`PoolStalledError` with an actionable message, turning what
    would otherwise be an indefinite silent hang into a bounded,
    diagnosable error.

    Args:
        run: Builds a fresh pool at the given worker count and
            multiprocessing context (pass it as ``mp_context=``) and
            returns the merged result. Called once, or twice on a
            first-attempt ``BrokenProcessPool``; must be safe to call
            again with no partial state left visible to the caller
            (every call site in this module is a closure over locals
            only, so this holds here).
        workers: The worker count to attempt first.
        what: Short label for the disclosure note (e.g. ``"call
            resolution"``).

    Returns:
        Whatever ``run`` returns.

    Raises:
        BrokenProcessPool: If the retry attempt also fails.
        PoolStalledError: If a worker made no progress within
            ``POOL_RESULT_TIMEOUT_S``.
    """
    multiprocessing.set_executable(sys.executable)
    ctx = _pool_mp_context()
    try:
        try:
            return run(workers, ctx)
        except BrokenProcessPool:
            retry_workers = min(workers, _POOL_RETRY_WORKERS)
            forked = ctx.get_start_method() == "fork"
            _pool_retry_note(what, retry_workers, forked)
            time.sleep(_POOL_RETRY_DELAY_S)
            multiprocessing.set_executable(sys.executable)
            return run(retry_workers, multiprocessing.get_context("spawn"))
    except PoolTimeoutError as exc:
        raise PoolStalledError(
            f"process pool made no progress during {what} within "
            f"{POOL_RESULT_TIMEOUT_S}s -- a worker likely failed to "
            "start or stalled (e.g. under heavy CPU contention on this "
            "machine). "
            "Retry with --jobs 1, or after system load has "
            "subsided."
        ) from exc


def _run_pool_bounded(
    pool: ProcessPoolExecutor, futures: list["Future[_PoolResultT]"]
) -> list[_PoolResultT]:
    """Collect every future's result, each bounded by
    ``POOL_RESULT_TIMEOUT_S`` -- and, on a timeout, tear the pool down
    without waiting on wedged workers, instead of letting the call
    site's ``with ProcessPoolExecutor(...) as pool:`` block on
    ``ProcessPoolExecutor.__exit__``'s default ``shutdown(wait=True)``.

    Every pool call site used to be a
    bare ``with ProcessPoolExecutor(...) as pool:`` around a
    ``future.result(timeout=POOL_RESULT_TIMEOUT_S)`` loop. When that
    ``.result()`` call raised ``PoolTimeoutError``, the exception
    unwound out through ``__exit__``, which unconditionally calls
    ``shutdown(wait=True)`` -- and ``wait=True`` blocks until every
    worker process the pool ever launched actually terminates and is
    joined. A genuinely wedged worker (spawned but never running --
    exactly the failure ``POOL_RESULT_TIMEOUT_S`` exists to bound)
    never self-terminates, so the pool hung indefinitely *after* the
    600s bound was already hit, silently, with zero output -- the
    documented timeout never actually protected anyone. This function
    is called with the pool built and owned by the caller (no ``with``
    statement involved), so a timeout here can shut the pool down
    without waiting and forcibly kill any still-wedged worker before
    re-raising, rather than blocking on them.

    Args:
        pool: An already-constructed, not-yet-``with``-entered pool
            (the caller owns its lifecycle via ``try``/``finally``).
        futures: Futures already submitted to ``pool``.

    Returns:
        Each future's result, in submission order.

    Raises:
        PoolTimeoutError: If any future doesn't resolve within
            ``POOL_RESULT_TIMEOUT_S`` -- after tearing the pool down.
    """
    try:
        return [f.result(timeout=POOL_RESULT_TIMEOUT_S) for f in futures]
    except PoolTimeoutError:
        # ``_processes`` is a private ``concurrent.futures.process``
        # attribute (dict of pid -> multiprocessing.Process) -- there
        # is no public API to force-kill an already-launched-but-
        # wedged worker; ``shutdown()`` alone only stops the pool from
        # accepting new work, it doesn't touch a worker that never
        # started running. A future CPython release could rename this
        # attribute, in which case this becomes a no-op (the
        # ``AttributeError`` is deliberately not caught here so that
        # shows up loudly rather than silently reverting to the old
        # hang) -- see the accompanying test that exercises this exact
        # branch against a real ``ProcessPoolExecutor``. Snapshotted
        # *before* ``shutdown()`` -- ``shutdown()`` clears
        # ``self._processes`` to ``None`` as part of its own teardown
        # regardless of ``wait``, so reading it after would always see
        # ``None``.
        procs = list(pool._processes.values())
        pool.shutdown(wait=False, cancel_futures=True)
        for proc in procs:
            if proc.is_alive():
                proc.kill()
        raise


def close_pool(pool: ProcessPoolExecutor) -> None:
    """Shut a pool down and wait, bounded, for its threads and workers.

    Every pool call site's ``finally``. A bare ``shutdown(wait=False)``
    returns while the pool's manager thread is still joining workers
    and closing its wakeup pipe under ``_ThreadWakeup._lock``; if the
    next pool forks inside that window, each child inherits the lock
    held and blocks on it forever at its own exit (``_python_exit``
    wakes every manager it inherited). The new manager then waits on
    that child, and the parent hangs at interpreter exit, after its
    work is done. Joining the manager here leaves the parent
    single-threaded before the next fork, and leaves nothing for
    interpreter exit to wait on.

    Not ``shutdown(wait=True)``: that is unbounded, and a wedged worker
    would trade the exit hang for a mid-run one. Past
    ``POOL_CLOSE_TIMEOUT_S`` the workers are killed, which ends the
    manager's ``waitpid``; if the manager still lives after
    ``POOL_CLOSE_KILL_GRACE_S``, it is left behind and
    ``_pool_mp_context``'s thread gate sends the next pool to
    ``spawn``. Never raises, since it runs in a ``finally`` that must
    not mask the pass's own exception.

    The manager thread and worker handles are read before
    ``shutdown()``, which sets both attributes to ``None`` whatever
    ``wait`` is. They are private ``concurrent.futures.process``
    attributes, read without a fallback so a rename fails the real-pool
    tests loudly instead of silently restoring the hang.

    Args:
        pool: The pool to close; it may have run nothing at all.
    """
    manager = pool._executor_manager_thread
    procs = list((pool._processes or {}).values())
    pool.shutdown(wait=False, cancel_futures=True)
    if manager is None:
        return
    manager.join(timeout=POOL_CLOSE_TIMEOUT_S)
    if not manager.is_alive():
        return
    for proc in procs:
        if proc.is_alive():
            proc.kill()
    manager.join(timeout=POOL_CLOSE_KILL_GRACE_S)


# Worker-process-local copies of the shared, read-only indices every
# resolution pass needs. Populated once per worker process (not once
# per submitted chunk) by ``_init_resolve_worker``, so that
# oversubscribing a pool to many more chunks than workers (see
# ``_RESOLVE_CHUNK_OVERSUBSCRIPTION``) doesn't also multiply how
# many times these (potentially large -- tens of MB on a big repo)
# structures get pickled across process boundaries. ``None`` outside a
# pool worker process; every pass that reads these asserts non-``None``
# first as a guard against a worker function accidentally being called
# without the initializer having run.
_worker_index: dict[str, list[Symbol]] | None = None
_worker_by_name_path: dict[tuple[str, str], list[Symbol]] | None = None
_worker_imports_by_file: dict[str, dict[str, Import]] | None = None
_worker_repo_stems: set[str] | None = None
_worker_symbols_by_id: dict[str, Symbol] | None = None


def _init_resolve_worker(
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
    repo_stems: set[str] | None,
    symbols_by_id: dict[str, Symbol] | None,
) -> None:
    """Stash the shared read-only indices in this worker process once.

    Passed as ``ProcessPoolExecutor(initializer=...)``: runs exactly
    once per worker process, before that worker picks up its first
    submitted chunk -- not once per chunk, the way passing these same
    arguments through every ``submit()`` call (today's one-chunk-per-
    worker shape) does. A plain module-level function (not a closure)
    so it stays picklable as an ``initializer=`` target under
    ``spawn``.

    ``repo_stems``/``symbols_by_id`` are ``None`` for pools that don't
    need them (``resolve_refs``/``resolve_throws``/``resolve_catches``
    all resolve against a subset of the five indices ``_resolve_all``
    needs) -- each pass's own worker wrapper only reads the globals it
    actually uses.

    Args:
        index: Name -> candidate symbols, repo-wide.
        by_name_path: ``(name, path)`` -> candidate symbols.
        imports_by_file: Per-file import bindings.
        repo_stems: Every file's repo-relative stem, or ``None`` if
            this pool's task doesn't need it.
        symbols_by_id: Symbol id -> ``Symbol``, or ``None`` if this
            pool's task doesn't need it.
    """
    global _worker_index, _worker_by_name_path, _worker_imports_by_file
    global _worker_repo_stems, _worker_symbols_by_id
    _worker_index = index
    _worker_by_name_path = by_name_path
    _worker_imports_by_file = imports_by_file
    _worker_repo_stems = repo_stems
    _worker_symbols_by_id = symbols_by_id
    _reset_walk_memo()


def resolve(
    files: list[FileMap],
    workers: int = 1,
    root: Path | None = None,
    reuse: ResolveReuse | None = None,
) -> CallGraph:
    """Resolve every raw call across the repo into a call graph.

    Args:
        files: Per-file extraction results.
        workers: Worker count for parallel call-graph resolution
            (1 = sequential, the default — every caller except
            ``cli.py``'s ``run_map`` leaves this at 1, matching prior
            behavior exactly). See ``_resolve_all`` for how chunking
            and the parallelization threshold work.
        root: Repository root, used only to discover and parse
            JS/TS project config: ``tsconfig.json``/``jsconfig.json``
            path aliases for import resolution (see
            ``resolve_imports``) and the workspace package table (see
            ``load_workspace_packages``) the call, reference and
            heritage passes use to recognize a workspace-package
            import as in-repo. ``None``
            (the default) skips that discovery entirely — every caller
            that doesn't pass a real root sees byte-identical behavior
            to before this parameter existed.
        reuse: Cached per-file call resolution to reuse for unchanged
            files, from ``storage.resolvecache.build_reuse``. ``None``
            (the default, and every caller except ``run_map``) resolves
            the whole repo exactly as before. Only the *call* pass is
            reusable; refs/heritage/imports/throws/catches are always
            recomputed in full — they are a small share of the cost and
            caching them would drag in path-set and tsconfig
            invalidation questions the call pass doesn't have.

    Returns:
        The resolved ``CallGraph`` with bidirectional adjacency.
    """
    _reset_walk_memo()
    index = _build_index(files)
    by_name_path = _build_name_path_index(files)
    # One discovery pass feeds both the symbol-level passes (name ->
    # directory) and the module graph (entry-point fields).
    manifests = _load_workspace_manifests(root) if root is not None else {}
    workspace_pkgs = {n: m.package_dir for n, m in manifests.items()}
    # One context serves the symbol-level passes (which file a JS/TS
    # import names) and the module graph alike.
    import_ctx = _import_resolve_context(files, root, manifests)
    crates = load_cargo_crates(root) if root is not None else {}
    _index_rust_crates(crates, index)
    _index_rust_reach(
        load_cargo_reach(root) if root is not None else {}, index
    )
    imports_by_file = _imports_by_file(
        files,
        workspace_pkgs,
        _OriginLookup(import_ctx, by_name_path, files),
        _rust_crates(files, crates),
        _python_modules(files),
        _RustPaths(
            files, load_cargo_lib_roots(root) if root is not None else {}
        ),
    )
    symbols_by_id = {sym.id: sym for fm in files for sym in fm.symbols}
    repo_stems = _repo_stems(files)

    # Under fork-context pools, CPython refcounting
    # dirties copy-on-write pages on mere *reads*, so each worker
    # progressively re-privatizes index pages as it touches them.
    # gc.freeze() moves everything currently alive (the FileMaps and
    # the five indices built above) into the permanent generation so
    # at least the GC's own per-object header writes stop forcing
    # copies. Refcount writes have no stdlib mitigation; this is the
    # cheap half. Skipped entirely unless a fork pool is actually
    # possible, so spawn-context behavior is byte-for-byte unchanged.
    fork_pools = (
        workers > 1 and _pool_mp_context().get_start_method() == "fork"
    )
    if fork_pools:
        gc.freeze()
    try:
        # Only the changed files need re-resolving, but they resolve
        # against the *whole* repo's indices built above -- narrowing
        # the file list without narrowing the indices is what makes
        # this sound.
        to_resolve = (
            files
            if reuse is None
            else [fm for fm in files if fm.path in reuse.dirty]
        )
        if reuse is not None and not to_resolve:
            edges, ambiguous, external = {}, {}, {}
        else:
            edges, ambiguous, external = _resolve_all(
                to_resolve,
                index,
                by_name_path,
                imports_by_file,
                repo_stems,
                symbols_by_id,
                workers,
            )
        if reuse is not None:
            _merge_reused(reuse, edges, ambiguous, external)

        graph = CallGraph(
            edges=[
                Edge(caller=c, callee=e, lines=sorted(lines))
                for (c, e), lines in sorted(edges.items())
            ],
            ambiguous=[
                (caller, name, cands)
                for (caller, name), cands in sorted(ambiguous.items())
            ],
            external=[
                ExternalCall(caller=c, callee=t, lines=sorted(lines))
                for (c, t), lines in sorted(external.items())
            ],
        )
        _build_adjacency(graph)
        graph.referenced, graph.referenced_in, graph.referenced_out = (
            resolve_refs(files, workers, workspace_pkgs, imports_by_file)
        )
        (
            graph.heritage,
            graph.heritage_out,
            graph.heritage_in,
            graph.heritage_ambiguous,
            graph.heritage_external,
            graph.heritage_synthetic_tiebreak_count,
            graph.heritage_unplaced_subtype_count,
        ) = resolve_heritage(files, workspace_pkgs, imports_by_file, crates)
        graph.modules = resolve_imports(
            files, root=root, workspace_manifests=manifests, ctx=import_ctx
        )
        (
            graph.throws,
            graph.throws_out,
            graph.throws_ambiguous,
            graph.throws_external,
            graph.throws_bare,
        ) = resolve_throws(files, workers)
        graph.catches = resolve_catches(files, workers)
        # No resolution pass needed — a literal env-var key is already
        # the fully-resolved fact (see model.EnvRead's docstring), so
        # this is a plain flatten across files, not a call into a
        # dedicated resolve_env_reads() the way every other section
        # above is.
        graph.env_reads = [r for fm in files for r in fm.env_reads]
        graph.reads = collect_reads(files)
    finally:
        if fork_pools:
            gc.unfreeze()

    return graph


def collect_reads(files: list[FileMap]) -> list[ReadSite]:
    """Group property reads per ``(reader, name)`` for repo-defined names.

    Not a resolution pass (see ``model.RawRead`` for why a read never
    becomes an edge): a read is kept when some repo callable or
    variable defines its name, so ``unused`` can weigh it, and dropped
    otherwise (``.length``, ``.push``: nothing in the repo to weigh it
    against). A module-level read is attributed to the file's
    ``::<module>`` pseudo-caller like a module-level external call.

    Args:
        files: Every extracted file.

    Returns:
        Read sites sorted by reader then name, lines sorted and
        deduplicated.
    """
    names = {
        sym.name
        for fm in files
        for sym in fm.symbols
        if sym.kind not in TYPE_KINDS
    }
    grouped: dict[tuple[str, str], set[int]] = {}
    for fm in files:
        for read in fm.reads:
            if read.name not in names:
                continue
            reader = read.caller_id or f"{read.path}{MODULE_CALLER_SUFFIX}"
            grouped.setdefault((reader, read.name), set()).add(read.line)

    return [
        ReadSite(reader=reader, name=name, lines=sorted(lines))
        for (reader, name), lines in sorted(grouped.items())
    ]


def _resolve_files_chunk(
    files: list[FileMap],
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
    repo_stems: set[str],
    symbols_by_id: dict[str, Symbol],
) -> tuple[
    dict[tuple[str, str], set[int]],
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], set[int]],
]:
    """Resolve every call in ``files`` into fresh, local accumulators.

    A pure function of its arguments — reads the shared, already-built
    indices but never mutates anything outside its own local
    ``edges``/``ambiguous``/``external`` dicts — so it can run
    standalone inside a worker process with no cross-worker locking.
    Module-level (not a closure) so ``ProcessPoolExecutor`` can pickle
    it; also the sequential (``workers <= 1``) code path, called
    directly with the full file list.
    """
    edges: dict[tuple[str, str], set[int]] = {}
    ambiguous: dict[tuple[str, str], list[str]] = {}
    external: dict[tuple[str, str], set[int]] = {}
    for fm in files:
        # An ``#include`` binds no name: its header stem in the name
        # table made a local called ``map`` "the import map" (external)
        # and hinted ``status.ok()`` to any ``status.*`` file. The
        # whole-file rung over ``raw_imports`` is C/C++'s only import
        # evidence.
        whole_file = fm.language in _WHOLE_FILE_IMPORT_LANGUAGES
        file_imports = {} if whole_file else imports_by_file.get(fm.path, {})
        raw_imports = fm.imports if whole_file else None
        stars = [i for i in fm.imports if i.name == "*"]
        for call in fm.calls:
            _resolve_call(
                call,
                index=index,
                by_name_path=by_name_path,
                file_imports=file_imports,
                repo_stems=repo_stems,
                symbols_by_id=symbols_by_id,
                edges=edges,
                ambiguous=ambiguous,
                external=external,
                raw_imports=raw_imports,
                stars=stars,
                imports_by_file=imports_by_file,
            )
    return edges, ambiguous, external


def _resolve_files_chunk_worker(
    files: list[FileMap],
) -> tuple[
    dict[tuple[str, str], set[int]],
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], set[int]],
]:
    """Per-task pool entry point for oversubscribed call resolution.

    Thin wrapper around ``_resolve_files_chunk``: reads the shared
    indices ``_init_resolve_worker`` already stashed in this worker
    process's globals instead of receiving them as arguments, so each
    ``submit()``'s pickled payload is just this chunk's own ``files``
    slice -- keeping per-task dispatch cost small even with many more
    chunks than workers (``_RESOLVE_CHUNK_OVERSUBSCRIPTION``).
    """
    assert _worker_index is not None  # initializer always runs first
    assert _worker_repo_stems is not None
    assert _worker_symbols_by_id is not None
    return _resolve_files_chunk(
        files,
        _worker_index,
        _worker_by_name_path,
        _worker_imports_by_file,
        _worker_repo_stems,
        _worker_symbols_by_id,
    )


def _chunk_files(files: list[FileMap], n: int) -> list[list[FileMap]]:
    """Split ``files`` into up to ``n`` contiguous, roughly-even chunks."""
    if n <= 1 or len(files) < 2:
        return [files]
    n = min(n, len(files))
    chunk_size = -(-len(files) // n)  # ceil division
    return [
        files[i : i + chunk_size] for i in range(0, len(files), chunk_size)
    ]


def _resolve_all(
    files: list[FileMap],
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
    repo_stems: set[str],
    symbols_by_id: dict[str, Symbol],
    workers: int,
) -> tuple[
    dict[tuple[str, str], set[int]],
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], set[int]],
]:
    """Resolve every file's calls, across a process pool when it pays off.

    ``_pool_workers`` decides how many workers this run justifies, from
    the caller's request, the raw-call count, and available RAM. When it
    returns 1, this is exactly the old single-process loop (via
    ``_resolve_files_chunk`` called once on the full file list) — same
    result, same cost, no pool startup overhead paid for nothing. That
    now happens on repos well above ``_RESOLVE_PARALLEL_MIN_ITEMS``
    whose work doesn't justify a second worker's private index copy,
    which is deliberate: spring-boot (285,609 calls) measured
    losing to sequential at 11 workers. Otherwise ``files`` is split
    into up to ``_pool_workers``-many x oversubscription
    chunks; each chunk resolves independently against the same
    shared, read-only indices (safe: a call's ``caller_id`` always
    belongs to the file it was extracted from, so no two chunks ever
    produce a colliding edge/ambiguous/external key), and results are
    merged. The final ``edges``/``ambiguous``/``external`` dicts are
    then sorted in ``resolve()`` exactly as before, so output order
    (and therefore ``map.json``) is independent of how many workers
    ran or which one finished first — a parallel run must be
    byte-identical to a sequential one.

    A ``BrokenProcessPool`` on the parallel path (sibling
    multiprocessing contention on the host machine) gets one bounded
    retry at reduced parallelism via ``run_pooled_with_retry`` before
    propagating — see that function's docstring.
    """
    total_calls = sum(len(fm.calls) for fm in files)
    pool_workers = _pool_workers(workers, total_calls)
    if pool_workers <= 1:
        return _resolve_files_chunk(
            files,
            index,
            by_name_path,
            imports_by_file,
            repo_stems,
            symbols_by_id,
        )

    def _run(
        w: int,
        ctx: BaseContext,
    ) -> tuple[
        dict[tuple[str, str], set[int]],
        dict[tuple[str, str], list[str]],
        dict[tuple[str, str], set[int]],
    ]:
        chunks = _chunk_files(files, w * _RESOLVE_CHUNK_OVERSUBSCRIPTION)
        if len(chunks) < 2:
            return _resolve_files_chunk(
                files,
                index,
                by_name_path,
                imports_by_file,
                repo_stems,
                symbols_by_id,
            )

        edges: dict[tuple[str, str], set[int]] = {}
        ambiguous: dict[tuple[str, str], list[str]] = {}
        external: dict[tuple[str, str], set[int]] = {}
        pool = ProcessPoolExecutor(
            max_workers=w,
            mp_context=ctx,
            initializer=_init_resolve_worker,
            initargs=(
                index,
                by_name_path,
                imports_by_file,
                repo_stems,
                symbols_by_id,
            ),
        )
        try:
            futures = [
                pool.submit(_resolve_files_chunk_worker, chunk)
                for chunk in chunks
            ]
            for (
                chunk_edges,
                chunk_ambiguous,
                chunk_external,
            ) in _run_pool_bounded(pool, futures):
                for key, lines in chunk_edges.items():
                    edges.setdefault(key, set()).update(lines)
                for key, cands in chunk_ambiguous.items():
                    ambiguous.setdefault(key, cands)
                for key, lines in chunk_external.items():
                    external.setdefault(key, set()).update(lines)
        finally:
            close_pool(pool)
        return edges, ambiguous, external

    return run_pooled_with_retry(_run, pool_workers, "call resolution")


def _resolve_refs_chunk(
    files: list[FileMap],
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
    symbols_by_id: dict[str, Symbol],
    repo_stems: set[str],
) -> dict[tuple[str, str], set[int]]:
    """Resolve every reference in ``files`` into a fresh, local ``edges``
    dict — the reference-resolution analog of ``_resolve_files_chunk``,
    same pure-function/worker-safety shape."""
    edges: dict[tuple[str, str], set[int]] = {}
    ctx = _WalkCtx(index, by_name_path, imports_by_file, repo_stems)
    for fm in files:
        file_imports = imports_by_file.get(fm.path, {})
        file_exports = any(sym.exported for sym in fm.symbols)
        for ref in fm.refs:
            _resolve_ref(
                ref,
                index=index,
                by_name_path=by_name_path,
                file_imports=file_imports,
                symbols_by_id=symbols_by_id,
                edges=edges,
                repo_stems=repo_stems,
                file_exports=file_exports,
                ctx=ctx,
            )
    return edges


def _resolve_refs_chunk_worker(
    files: list[FileMap],
) -> dict[tuple[str, str], set[int]]:
    """Per-task pool entry point for oversubscribed reference
    resolution -- reads the shared indices ``_init_resolve_worker``
    stashed in this worker process's globals, the reference-resolution
    analog of ``_resolve_files_chunk_worker``."""
    assert _worker_index is not None  # initializer always runs first
    assert _worker_symbols_by_id is not None
    assert _worker_repo_stems is not None
    return _resolve_refs_chunk(
        files,
        _worker_index,
        _worker_by_name_path,
        _worker_imports_by_file,
        _worker_symbols_by_id,
        _worker_repo_stems,
    )


def resolve_refs(
    files: list[FileMap],
    workers: int = 1,
    workspace_pkgs: dict[str, str] | None = None,
    imports_by_file: dict[str, dict[str, Import]] | None = None,
) -> tuple[list[Edge], dict[str, list[str]], dict[str, list[str]]]:
    """Resolve every raw value reference across the repo.

    Mirrors ``resolve()``'s resolution ladder, but for ``RawRef``s
    (bare identifiers used as values — see ``model.RawRef``) instead
    of ``RawCall``s. Kept as a distinct pass with its own return
    shape/tables rather than folding into ``edges``/``calls_in``/
    ``calls_out`` — see the module docstring for why. A
    ``BrokenProcessPool`` on the parallel path gets one bounded retry
    at reduced parallelism via ``run_pooled_with_retry`` before
    propagating.

    Args:
        files: Per-file extraction results.
        workers: Worker count for parallel resolution (1 = sequential,
            the default). See ``resolve``'s own ``workers`` parameter
            and ``_resolve_all``'s docstring for the parallelization
            shape this mirrors.
        workspace_pkgs: JS/TS workspace package name → directory (see
            ``load_workspace_packages``), or ``None``. Lets a
            workspace-package import narrow a colliding name to the
            package it was imported from.
        imports_by_file: The per-file import table ``resolve()``
            already built, so both passes read the same resolved
            bindings. ``None`` builds one from ``workspace_pkgs``.

    Returns:
        ``(edges, referenced_in, referenced_out)``, the same shape
        ``resolve()`` builds for calls, but for references.
    """
    index = _build_index(files)
    by_name_path = _build_name_path_index(files)
    if imports_by_file is None:
        imports_by_file = _imports_by_file(files, workspace_pkgs)
    symbols_by_id = {sym.id: sym for fm in files for sym in fm.symbols}
    repo_stems = _repo_stems(files)

    total_refs = sum(len(fm.refs) for fm in files)
    pool_workers = _pool_workers(workers, total_refs)
    use_pool = pool_workers > 1

    def _run(w: int, ctx: BaseContext) -> dict[tuple[str, str], set[int]]:
        chunks = (
            _chunk_files(files, w * _RESOLVE_CHUNK_OVERSUBSCRIPTION)
            if use_pool
            else [files]
        )
        if len(chunks) < 2:
            return _resolve_refs_chunk(
                files,
                index,
                by_name_path,
                imports_by_file,
                symbols_by_id,
                repo_stems,
            )

        edges: dict[tuple[str, str], set[int]] = {}
        pool = ProcessPoolExecutor(
            max_workers=w,
            mp_context=ctx,
            initializer=_init_resolve_worker,
            initargs=(
                index,
                by_name_path,
                imports_by_file,
                repo_stems,
                symbols_by_id,
            ),
        )
        try:
            futures = [
                pool.submit(_resolve_refs_chunk_worker, chunk)
                for chunk in chunks
            ]
            for result in _run_pool_bounded(pool, futures):
                for key, lines in result.items():
                    edges.setdefault(key, set()).update(lines)
        finally:
            close_pool(pool)
        return edges

    edges = run_pooled_with_retry(_run, pool_workers, "reference resolution")

    edge_list = [
        Edge(caller=c, callee=e, lines=sorted(lines))
        for (c, e), lines in sorted(edges.items())
    ]
    referenced_in: dict[str, list[str]] = {}
    referenced_out: dict[str, list[str]] = {}
    for edge in edge_list:
        referenced_out.setdefault(edge.caller, []).append(edge.callee)
        referenced_in.setdefault(edge.callee, []).append(edge.caller)
    for table in (referenced_in, referenced_out):
        for key in table:
            table[key] = sorted(set(table[key]))
    return edge_list, referenced_in, referenced_out


def _resolve_ref(
    ref: RawRef,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    file_imports: dict[str, Import],
    symbols_by_id: dict[str, Symbol],
    edges: dict[tuple[str, str], set[int]],
    repo_stems: set[str],
    file_exports: bool = False,
    ctx: "_WalkCtx | None" = None,
) -> None:
    """Resolve one reference; ambiguous/unmatched refs are dropped.

    Unlike ``_resolve_call``, there is no ``ambiguous``/``external``
    bucket for references — an unresolved reference (no candidates,
    or more than one with no disambiguating signal) simply contributes
    no edge, mirroring how a call with no in-repo candidates already
    falls through to ``external`` with nothing further tracked.
    ``ctx`` (the walk's tables) lets a Java ``X::new`` name a member
    type of its enclosing classes (``_java_member_type``).
    """
    caller_id = ref.caller_id or f"{ref.path}{MODULE_CALLER_SUFFIX}"
    candidates = _language_filtered(ref, index.get(ref.name, []))
    if ref.bound is not None:
        # The identifier names a parameter or a local. Not the candidate
        # pre-filter ``_pick_candidate`` warns about: nothing is being
        # narrowed, the reference itself is impossible, so dropping it
        # can only ever remove an edge.
        fixture = _fixture_param_target(ref, candidates)
        if fixture is not None and fixture.id != caller_id:
            edges.setdefault((caller_id, fixture.id), set()).add(ref.line)
        return
    if not candidates:
        alias = _language_filtered(
            ref, _alias_candidates(ref, file_imports, index)
        )
        if len(alias) == 1 and alias[0].id != caller_id:
            edges.setdefault((caller_id, alias[0].id), set()).add(ref.line)
        return
    lexical = _js_lexical_target(ref, by_name_path)
    if lexical is not None:
        if lexical.id != caller_id:
            edges.setdefault((caller_id, lexical.id), set()).add(ref.line)
        return
    same_file = by_name_path.get((ref.name, ref.path), [])
    caller = symbols_by_id.get(ref.caller_id or "")
    member = _java_member_type(ref, caller, ctx) if ctx is not None else None
    target = member or _pick_candidate(
        ref,
        candidates,
        same_file,
        file_imports,
        caller,
        index,
    )
    if (
        target is not None
        and target.id != caller_id
        and _ref_target_visible(
            ref, target, file_imports, repo_stems, file_exports
        )
    ):
        edges.setdefault((caller_id, target.id), set()).add(ref.line)
        ctor = _sole_referenced_constructor(ref, target, index, by_name_path)
        if ctor is not None and ctor.id != caller_id:
            edges.setdefault((caller_id, ctor.id), set()).add(ref.line)


def _sole_referenced_constructor(
    ref: RawRef,
    target: Symbol,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
) -> Symbol | None:
    """The one constructor a Java ``X::new`` reference can mean.

    A Java reference lands on a type only from ``X::new`` (``Foo::bar``
    names a method). When ``X`` has exactly one constructor the site
    can reach (an explicit one, or a record's canonical one), that is
    the constructor the reference runs; with several, the functional
    interface it is passed to picks, so only the type is referenced.

    Args:
        ref: The reference.
        target: The symbol it resolved to.
        index: Bare name → every symbol with it.
        by_name_path: ``(bare name, file path)`` → same-file symbols.

    Returns:
        The constructor, or ``None``.
    """
    if target.language != "java" or not ref.path.endswith(".java"):
        return None
    ctors = [
        c
        for c in constructors_of(target, index, by_name_path)
        if not jvm_unreachable(ref.path, c)
    ]

    return ctors[0] if len(ctors) == 1 else None


_CONFTEST = "conftest.py"


def _fixture_param_target(
    ref: _Referable, candidates: list[Symbol]
) -> Symbol | None:
    """The pytest fixture a bound parameter stands for, if any.

    The one bound reference that still earns an edge. ``def
    test_x(short_root): run(short_root)`` shadows the ``short_root``
    fixture function lexically, and *is* that fixture semantically:
    pytest injects by parameter name. 102 of the 119 shadowed
    reference sites in dekko's own repo are this shape, and without
    the edge a fixture that is passed along but never called in the
    test is invisible to ``affected`` and ``query uses``.

    Same file first, then the ``conftest.py`` in the nearest ancestor
    directory, which is the only cross-file name Python sees without
    an import (so this path deliberately skips
    ``_ref_target_visible``, whose Python rule cut 47 such edges in
    0.43.69). ``decorated`` means *any* decorator, not
    ``@pytest.fixture`` specifically; inside a test file, against a
    parameter of the same name, that is close enough. Two candidates
    at the same distance: no edge.
    """
    if ref.bound != "param" or not is_test_path(ref.path):
        return None
    fixtures = [
        c
        for c in candidates
        if c.language == "python" and c.kind == "function" and c.decorated
    ]
    same_file = [c for c in fixtures if c.path == ref.path]
    if same_file:
        return same_file[0] if len(same_file) == 1 else None
    here = PurePosixPath(ref.path).parent
    for directory in (here, *here.parents):
        found = [c for c in fixtures if c.path == str(directory / _CONFTEST)]
        if found:
            return found[0] if len(found) == 1 else None

    return None


# Languages whose references are bare *value* identifiers, the only
# kind a local binding can shadow. Java's references are syntactic
# ``Type::method`` and Go's are type identifiers: a wrong edge there is
# an ordinary name collision, not this bug, and is left to the ladder.
_REF_VISIBILITY_LANGUAGES = languages.VALUE_NAMESPACE_LANGUAGES
_JS_FAMILY = _LANGUAGE_FAMILIES["javascript"]
_CPP_FAMILY = _LANGUAGE_FAMILIES["cpp"]


def _ref_target_visible(
    ref: RawRef | RawCall,
    target: Symbol,
    file_imports: dict[str, Import],
    repo_stems: set[str],
    file_exports: bool = False,
    stars: list[Import] | None = None,
) -> bool:
    """Whether the file holding ``ref`` could name ``target`` at all.

    The ladder ``_resolve_ref`` shares with calls
    ends in name-only rungs (sole candidate, last resort). For a call
    that is a fair guess: ``count(x)`` on a local is rare. For a bare
    value identifier it is not: ``const count = ...; if (count >= 3)``
    is every other line, and each one became a reference edge to
    whichever unrelated ``count`` the repo happened to define once.
    Measured: 35% of claude-code's reference edges and 57% of cline's
    joined files that cannot see each other (``error``, ``c``,
    ``value``, ``sessionId``). ``unused`` spared dead code because of
    them and ``query uses`` listed them.

    In these languages a cross-file name has to be brought into scope,
    so an edge to another file needs an import binding that name, and
    that import has to point into this repo. A *veto on the result*,
    not a pre-filter on the candidates, for the reason
    ``_pick_candidate`` gives: narrowing a list can turn
    "honestly ambiguous" into "confidently guessed"; a veto can only
    ever remove an edge.

    Errs toward keeping the edge wherever the import table can't be
    trusted to be complete:

    - A JS-family file with no recorded import **and no exported
      symbol** (``file_exports``). That is a script: it shares one
      global scope with every other script, which is also exactly how
      TypeScript treats a file with neither ``import`` nor ``export``.
      A file that exports something is a module and shares nothing, so
      a free ``process`` or ``performance`` in it is the runtime
      global, not ``cronScheduler.ts::process`` (33 such
      sites on claude-code, 49 on cline).
    - A target declared in a ``.d.ts``: ambient types are global.

    ``stars``, when given, is the file's Python star imports
    (``from m import *``), which bind no name of their own: a target in
    a file one of them names is in scope. ``_call_target_visible``
    passes them; references don't, and keep the stricter rule.

    Not this function's job: a local that shadows a *same-file* or
    an *imported* symbol (claude-code ``utils/ide.ts`` imports
    ``errorMessage`` and rebinds it in a catch block), or any local in
    a zero-import file. Those never get here: the
    extractor tags them (``RawRef.bound``) and ``_resolve_ref`` drops
    them before the ladder runs.
    """
    if target.path == ref.path or target.language not in (
        _REF_VISIBILITY_LANGUAGES
    ):
        return True
    imp = file_imports.get(ref.name)
    if imp is not None:
        # Imported, but from where? ``import fs from "node:fs"`` then
        # ``fs.mkdtempSync(..)`` is the external ``fs``, whatever some
        # test file's ``const fs = ...`` happens to be called. Calls
        # have had this guard since ``_shadowed_by_external_import``;
        # references never did, and capturing ``x.prop`` reads made it
        # matter (cline: ``fs``, ``os``, vitest's ``expect``).
        return _import_is_in_repo(imp, repo_stems)
    if target.language in _JS_FAMILY:
        is_script = not file_imports and not file_exports
        return is_script or target.path.endswith(".d.ts")

    return any(_module_matches(s.source, target.path) for s in stars or ())


def _bare_call_is_param(call: RawCall) -> bool:
    """Whether a bare call names one of its function's parameters.

    ``makeC(requestCapability)`` returning ``() =>
    requestCapability(..)`` calls whatever was passed in, never the
    repo's own ``requestCapability``, so the call is external. Only
    where a function's name is a value a parameter can shadow; Java's
    ``run()`` beside a ``Runnable run`` parameter is still the method.
    A called local is left alone: it usually holds the very function
    it is named after (``const { run } = helpers; run()``), so the
    ladder's by-name answer is often the right one.
    """
    return (
        call.receiver is None
        and call.bound == "param"
        and _site_language(call.path) in _REF_VISIBILITY_LANGUAGES
    )


def _resolve_param_call(
    call: RawCall,
    caller_id: str,
    index: dict[str, list[Symbol]],
    edges: dict[tuple[str, str], set[int]],
    external: dict[tuple[str, str], set[int]],
) -> None:
    """Record a bare call to a parameter: the pytest fixture the
    parameter stands for, else external.

    ``def test_b(make_repo): make_repo()`` calls what the
    ``make_repo`` fixture returned; the edge to the fixture is how
    ``affected`` reaches a test through it.
    """
    candidates = _language_filtered(call, index.get(call.name, []))
    fixture = _fixture_param_target(call, candidates)
    if fixture is not None and fixture.id != caller_id:
        edges.setdefault((caller_id, fixture.id), set()).add(call.line)
        return
    external.setdefault((caller_id, call.text), set()).add(call.line)


def _call_target_visible(
    call: RawCall,
    target: Symbol,
    file_imports: dict[str, Import],
    repo_stems: set[str],
    stars: list[Import] | None,
) -> bool:
    """Whether a bare Python call could name ``target`` at all.

    ``_ref_target_visible``'s Python rule, applied to calls. The
    ladder's name-only rungs took ``tuple(x)`` to tensorflow's one
    top-level ``control_flow_ops.py::tuple`` from files that never
    import it: 1,405 bare cross-file picks, 846 of them builtins
    (``tuple``, ``complex``, ``exit``, ``eval``) and most of the rest
    parameters and locals. A Python name from another file is in scope
    only through an import of it (a module-level rebind such as
    ``floatx = backend_config.floatx`` is recorded as one) or a star
    import of its file. A veto on the result with no second guess:
    the same-file and import rungs already tried every visible
    candidate.

    JS/TS calls are left alone: object-literal members and functions a
    factory returns are extracted as flat top-level functions, so a
    bare cross-file call to one is often right.

    Args:
        call: The call the ladder resolved.
        target: The symbol it picked.
        file_imports: The calling file's import bindings by local name.
        repo_stems: Every repo file's matching key (``_repo_stems``).
        stars: The calling file's Python star imports.

    Returns:
        False for a bare call in a Python file to a Python symbol in
        another file the call can't see, else True.
    """
    if (
        target.language != "python"
        or not call.path.endswith(_PY_EXTENSIONS)
        or not _written_bare(call)
        or _is_ancestor_conftest_fixture(call.path, target)
    ):
        return True

    return _ref_target_visible(
        call, target, file_imports, repo_stems, stars=stars
    )


def _is_ancestor_conftest_fixture(path: str, target: Symbol) -> bool:
    """Whether ``target`` is a fixture pytest hands the file at ``path``.

    A test calls the fixture it takes as a parameter
    (``def test_x(make_repo): make_repo(..)``) with no import: pytest
    injects it by name from a ``conftest.py`` in the test's directory
    or an ancestor. The visibility veto cut 1,017 such edges from
    dekko's own tests, and ``affected`` needs them to find the tests a
    fixture change touches. Same evidence as ``_fixture_param_target``:
    a decorated function in such a ``conftest.py``.

    Args:
        path: The calling file.
        target: The symbol the ladder picked.

    Returns:
        True for a decorated function in a ``conftest.py`` whose
        directory holds ``path``.
    """
    target_path = PurePosixPath(target.path)
    if (
        target_path.name != _CONFTEST
        or target.kind != "function"
        or not target.decorated
    ):
        return False

    return target_path.parent in PurePosixPath(path).parents


def resolve_heritage(
    files: list[FileMap],
    workspace_pkgs: dict[str, str] | None = None,
    imports_by_file: dict[str, dict[str, Import]] | None = None,
    crates: dict[str, frozenset[str]] | None = None,
) -> tuple[
    list[HeritageEdge],
    dict[str, list[str]],
    dict[str, list[str]],
    list[tuple[str, str, list[str]]],
    list[ExternalCall],
    int,
    int,
]:
    """Resolve every heritage clause across the repo into a heritage graph.

    Reuses the exact same candidate ladder ``resolve()`` runs for
    calls (``_pick_candidate``, via ``_resolve_one_heritage``) after
    pre-filtering candidates to ``TYPE_KINDS`` — a base-class name
    resolving to a same-named function would be a bug, not an edge.
    Lands each clause in one of the same three buckets ``resolve()``
    uses for calls (resolved/ambiguous/external), the shape
    ``CallGraph.heritage``/``heritage_ambiguous``/``heritage_external``
    need — unlike ``resolve_refs()``, which only ever produces resolved
    edges (a heritage clause naming an out-of-repo framework base class,
    e.g. Python's ``class MyModel(BaseModel):`` from pydantic, is a
    common, expected case worth surfacing, not one to silently drop).

    ``caller=None`` is passed to ``_pick_candidate`` throughout: a
    heritage clause has no enclosing function body the way a call or
    reference does, so the self/this-container and typed-parameter
    ladder steps (which both require a non-``None`` caller) are inert
    here and simply no-op, letting the remaining steps (receiver-type,
    same-file, import hints, the noise guard, and the fallbacks) run
    unmodified.

    Also builds ``crate_roots`` (``_rust_crate_roots_index_all``) once,
    repo-wide, and threads it through every ``_resolve_one_heritage``
    call so ``_import_match``'s Rust crate-aware fallback step (see
    ``_rust_crate_hint_matches``) can resolve a heritage clause naming
    a crate-root re-exported trait/type against a same-named
    repo-wide collision (``impl Render for
    Editor`` previously fell through to ``heritage_ambiguous`` because
    ``Render``'s own declaring file, ``element.rs``, is never a
    segment of its ``use gpui::Render;`` import source). Two later
    additions: a ``call.receiver``-as-crate-hint step in ``_import_match`` for
    the fully-qualified ``impl gpui::Render for X`` spelling, which has
    no ``use`` binding for either ``Render`` or ``gpui`` to build a
    hint from otherwise (see ``_rust_receiver_crate_match``); and
    switching this from the single-root ``_rust_crate_roots_index``
    to the collision-aware ``_rust_crate_roots_index_all`` (one crate
    name can map to multiple root directories, e.g. a real crate plus
    a same-named test-fixture directory) after live measurement
    against zed showed the single-root version was a genuine 50/50
    coin flip between "every affected clause resolves correctly" and
    "every affected clause silently resolves to the wrong crate's
    same-named symbol" -- see ``_rust_crate_hint_matches``'s
    docstring.

    Args:
        files: Per-file extraction results.
        workspace_pkgs: JS/TS workspace package name → directory (see
            ``load_workspace_packages``), or ``None``. Without it, a
            clause whose base is imported by package name (``import
            type { ApiHandler } from "@cline/llms"``) is misfiled as
            external.
        imports_by_file: The per-file import table ``resolve()``
            already built. ``None`` builds one from ``workspace_pkgs``.
        crates: ``load_cargo_crates``'s table, so ``impl
            some_crate::Trait for X`` keeps that crate's ``Trait``
            (``_rust_crate_path_narrowed``). ``None`` skips that.

    Returns:
        ``(heritage_edges, heritage_out, heritage_in,
        heritage_ambiguous, heritage_external,
        synthetic_tiebreak_count, unplaced_subtype_count)`` — the
        first five are the same shapes ``resolve()`` assigns onto
        ``CallGraph.heritage``/``heritage_out``/``heritage_in``/
        ``heritage_ambiguous``/``heritage_external``. Built as a plain
        tuple return (mirroring ``resolve_refs()``'s own return shape)
        rather than a ``CallGraph`` method, since ``resolve()`` just
        assigns the pieces onto the graph it already built, exactly as
        it already does for ``resolve_refs()``'s result.
        ``synthetic_tiebreak_count`` is how many of
        the resolved edges above were resolved via
        ``_prefer_non_synthetic_crate_match`` rather than an
        unambiguous structural match — a convention-based guess about
        which of two same-named crates is "the real one," surfaced to
        ``CallGraph.heritage_synthetic_tiebreak_count`` so ``query
        subtypes``/``supertypes`` can disclose it rather than blending
        it silently into every other, more certain resolution.
        ``unplaced_subtype_count`` is how many clauses
        with an empty ``subtype_id`` (see ``RawHeritage.subtype_name``)
        were dropped because ``_resolve_heritage_subtype_id`` found
        zero or 2+ same-crate candidates for the written type name —
        surfaced the same way, so a later round can see how many were
        genuinely unplaceable rather than the count silently vanishing
        into "clause never happened."
    """
    index = _build_index(files)
    _index_rust_crates(crates or {}, index)
    by_name_path = _build_name_path_index(files)
    if imports_by_file is None:
        imports_by_file = _imports_by_file(files, workspace_pkgs)
    repo_stems = _repo_stems(files)
    crate_roots = _rust_crate_roots_index_all(
        frozenset(fm.path for fm in files)
    )
    tiebreak_hits = [0]
    unplaced_subtype_count = 0

    edges: dict[tuple[str, str], set[int]] = {}
    relations: dict[tuple[str, str], str] = {}
    ambiguous: dict[tuple[str, str], list[str]] = {}
    external: dict[tuple[str, str], set[int]] = {}
    for fm in files:
        file_imports = imports_by_file.get(fm.path, {})
        raw_imports = (
            fm.imports if fm.language in _WHOLE_FILE_IMPORT_LANGUAGES else None
        )
        for h in fm.heritage:
            if not h.subtype_id:
                subtype_id = _resolve_heritage_subtype_id(h, index)
                if subtype_id is None:
                    unplaced_subtype_count += 1
                    continue
                h = replace(h, subtype_id=subtype_id)
            _resolve_one_heritage(
                h,
                index,
                by_name_path,
                file_imports,
                repo_stems,
                edges,
                relations,
                ambiguous,
                external,
                raw_imports=raw_imports,
                crate_roots=crate_roots,
                tiebreak_hits=tiebreak_hits,
            )

    heritage_edges = [
        HeritageEdge(
            subtype=s,
            supertype=t,
            relation=relations[(s, t)],
            lines=sorted(lns),
        )
        for (s, t), lns in sorted(edges.items())
    ]
    heritage_out: dict[str, list[str]] = {}
    heritage_in: dict[str, list[str]] = {}
    for edge in heritage_edges:
        heritage_out.setdefault(edge.subtype, []).append(edge.supertype)
        heritage_in.setdefault(edge.supertype, []).append(edge.subtype)
    for table in (heritage_out, heritage_in):
        for key in table:
            table[key] = sorted(set(table[key]))
    heritage_ambiguous = [
        (subtype, name, cands)
        for (subtype, name), cands in sorted(ambiguous.items())
    ]
    heritage_external = [
        ExternalCall(
            caller=s,
            callee=t,
            lines=sorted(lns),
            relation=relations.get((s, t)),
        )
        for (s, t), lns in sorted(external.items())
    ]
    return (
        heritage_edges,
        heritage_out,
        heritage_in,
        heritage_ambiguous,
        heritage_external,
        tiebreak_hits[0],
        unplaced_subtype_count,
    )


def _record_external_heritage(
    h: RawHeritage,
    external: dict[tuple[str, str], set[int]],
    relations: dict[tuple[str, str], str],
) -> None:
    """File an unresolvable heritage clause under ``external``.

    Mirrors ``_add_heritage_edge``: the ``relations`` table is keyed
    on ``(subtype_id, target)`` for resolved edges (target = supertype
    id) and for external ones (target = the clause text), which never
    collide since a symbol id always contains ``::``/``:`` and a bare
    clause text of that shape would have resolved.
    """
    key = (h.subtype_id, h.text)
    external.setdefault(key, set()).add(h.line)
    relations.setdefault(key, h.relation)


def _resolve_heritage_subtype_id(
    h: RawHeritage, index: dict[str, list[Symbol]]
) -> str | None:
    """Resolve a cross-file Rust ``impl`` clause's own subject symbol.

    ``extractor._heritage_rust_impl``
    emits a clause with ``subtype_id=""`` and ``subtype_name`` set
    when the implementing type isn't defined in the same file as the
    ``impl`` block — an ordinary Rust layout
    (``crates/search/src/text_finder/render.rs: impl Render for
    TextFinder``, the ``struct TextFinder`` itself living in
    ``text_finder.rs``), not a rare one.

    Narrowed to the clause's own crate (``_rust_crate_dir``), matching
    this resolver's existing Rust crate-scoping convention elsewhere
    in this module (``_owned_by_receiver_type``, the crate-decoy
    tiebreaks): an unqualified struct name repeats across zed's own
    crates often enough (several same-named ``Editor``, ``View``, ...)
    that ignoring crate boundaries here would trade one guess for
    another, not remove the guess.

    Args:
        h: A heritage clause with an empty ``subtype_id`` and a
            non-empty ``subtype_name``.
        index: Bare symbol name to every symbol sharing it.

    Returns:
        The unique matching symbol's id, or ``None`` when zero or 2+
        same-crate ``TYPE_KINDS`` symbols share ``h.subtype_name`` —
        the caller counts this rather than guessing (see
        ``resolve_heritage``'s ``unplaced_subtype_count``).
    """
    own_crate = _rust_crate_dir(h.path)
    # A ``type`` alias is never the placement (they are indexed as
    # symbols). ``subtype_name`` is the bare last segment, so
    # zed's ``impl<T> TideResultExt for tide::Result<T>`` would land on
    # collab's own unrelated ``pub type Result<T, E = Error>``, the
    # crate's only ``Result``. An alias names someone else's type by
    # definition; the impl belongs to that type, not to the alias.
    matches = [
        sym
        for sym in index.get(h.subtype_name, [])
        if sym.kind in TYPE_KINDS
        and sym.kind != "type_alias"
        and _rust_crate_dir(sym.path) == own_crate
    ]
    return matches[0].id if len(matches) == 1 else None


def _narrow_impl_candidates_to_traits(
    candidates: list[Symbol],
) -> list[Symbol]:
    """Narrow ``impl Trait for Type`` candidates to trait-kind only.

    Heritage candidates used to be filtered
    only to ``TYPE_KINDS`` (every type kind), but a Rust ``impl X for
    Y`` clause's ``X`` can only ever name a *trait* — a same-named
    struct/enum/other type is never a legal candidate (``impl
    <struct> for Y`` doesn't compile). 66 of zed's 86
    ``heritage_ambiguous`` entries had exactly one trait candidate
    alongside an unrelated same-named struct (``Component`` the trait
    vs. ``extension_api::Component`` the struct, line 364) — the
    struct half of every one of those pairs was pure noise dragging a
    resolvable clause into "ambiguous."

    Same shape as ``query._sole_type_candidate``,
    applied here at resolve time instead of at query time: only
    narrows when doing so leaves at least one candidate ("no evidence
    is not negative evidence").
    A clause whose name matches *no* trait at all keeps its full,
    unnarrowed candidate list — it may still resolve some other way
    (same-file, import hint) that this kind filter alone can't rule
    out with certainty, and an empty result here is not the "no
    candidate can possibly be the target" proof the ``Type::name``
    owner rule gets to make.

    Args:
        candidates: Already ``TYPE_KINDS``-filtered same-named
            symbols (either the repo-wide index lookup or the
            same-file lookup — both call sites need this identically).

    Returns:
        Only the ``trait``-kind entries of ``candidates``, or, when
        none are traits, ``candidates`` minus any Rust ``type_alias``.
    """
    traits = [c for c in candidates if c.kind == "trait"]
    if traits:
        return traits

    # No trait by that name. The "keep everything" allowance above is
    # for kinds that *might* be the target; a Rust ``type`` alias never
    # is (``impl Alias for Y`` doesn't compile, trait aliases being
    # unstable). Those aliases are indexed as symbols, and
    # without this veto zed's ``impl ActionHandler for
    # A11yActionHandler`` (accesskit's trait) resolved to ``ui``'s
    # unrelated ``type ActionHandler = Box<dyn Fn(..)>``, its only
    # same-named in-repo symbol. Path-gated since TS reuses the
    # ``impl`` relation, and ``implements`` of a type alias is legal.
    return [
        c
        for c in candidates
        if not (c.kind == "type_alias" and c.path.endswith(".rs"))
    ]


def _resolve_one_heritage(
    h: RawHeritage,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    file_imports: dict[str, Import],
    repo_stems: set[str],
    edges: dict[tuple[str, str], set[int]],
    relations: dict[tuple[str, str], str],
    ambiguous: dict[tuple[str, str], list[str]],
    external: dict[tuple[str, str], set[int]],
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
) -> None:
    """Resolve one heritage clause; mirrors ``_resolve_call``'s shape.

    Candidates are pre-filtered to ``TYPE_KINDS`` at every step (the
    bare-name index lookup, the same-file lookup, and the alias-import
    recovery) before ``_pick_candidate``'s ladder runs.

    ``raw_imports``, when given, is the declaring file's full
    (undeduped) import list for whole-file-include languages (C/C++)
    -- mirrors ``_resolve_files_chunk``'s call-resolution path. Without
    it, ``_pick_candidate``'s ``_import_match`` step has no way to
    disambiguate a same-named C/C++ heritage base via "which one does
    this file's own ``#include`` list actually pull in," which is the
    *only* signal available for that language pair
    (``resolve_heritage`` once never built or threaded this
    at all, unlike ``_resolve_files_chunk``, losing 828 of ~829 real
    ``OpKernel`` subtype edges to ``ambiguous``).

    ``crate_roots``, when given, is the repo-wide Rust crate-name to
    every matching crate-root-directory index
    (``_rust_crate_roots_index_all``, built once by
    ``resolve_heritage()``), passed straight through to
    ``_pick_candidate``'s own ``crate_roots`` parameter -- see that
    docstring and ``_rust_crate_hint_matches`` for what it fixes
    (a crate-root re-exported Rust trait
    colliding with a same-named type elsewhere in the repo).

    ``tiebreak_hits``, when given, is passed straight through to
    ``_pick_candidate``'s own parameter of the same name (the heritage
    crate-decoy tiebreak) so ``resolve_heritage()`` can count
    how many resolved edges in this repo rest on that convention-based
    guess.
    """
    if _receiver_is_external(h, file_imports, repo_stems):
        _record_external_heritage(h, external, relations)
        return

    candidates = _heritage_candidates(h, index)
    if not candidates:
        alias = [
            c
            for c in _language_filtered(
                h, _alias_candidates(h, file_imports, index)
            )
            if c.kind in TYPE_KINDS
        ]
        if len(alias) == 1:
            _add_heritage_edge(h, alias[0].id, edges, relations)
            return
        if len(alias) > 1:
            _record_ambiguous(h.subtype_id, h.name, alias, ambiguous)
            return
        _record_external_heritage(h, external, relations)
        return

    # Same-file types only count when the repo-wide list kept them. For
    # ``impl ws::Provider for Provider`` the repo-wide list narrows to
    # the trait, but a same-file list with no trait in it keeps its
    # struct (see _narrow_impl_candidates_to_traits), and the same-file
    # rung used to pick it. A fully written C++ path narrows the same
    # way (_heritage_candidates).
    candidate_ids = {c.id for c in candidates}
    same_file = [
        c
        for c in by_name_path.get((h.name, h.path), [])
        if c.kind in TYPE_KINDS and c.id in candidate_ids
    ]
    if h.relation == "impl":
        same_file = _narrow_impl_candidates_to_traits(same_file)
    target = _pick_candidate(
        h,
        candidates,
        same_file,
        file_imports,
        None,
        index,
        repo_stems,
        raw_imports,
        crate_roots,
        tiebreak_hits,
    )
    if target is _NOISE:
        _record_external_heritage(h, external, relations)
        return
    if target is not None:
        _add_heritage_edge(h, target.id, edges, relations)
        return
    decoy_free = _hintless_decoy_tiebreak(h, candidates, tiebreak_hits)
    if decoy_free is not None:
        _add_heritage_edge(h, decoy_free.id, edges, relations)
        return
    if len(candidates) < 2:
        _record_external_heritage(h, external, relations)
        return

    _record_ambiguous(h.subtype_id, h.name, candidates, ambiguous)


def _heritage_candidates(
    h: RawHeritage, index: dict[str, list[Symbol]]
) -> list[Symbol]:
    """The types a heritage clause's name can reach from its language."""
    candidates = [c for c in index.get(h.name, []) if c.kind in TYPE_KINDS]
    if h.relation == "impl":
        candidates = _narrow_impl_candidates_to_traits(candidates)
    candidates = _language_filtered(h, candidates)
    on_path = _qualified_path_match(h, candidates)

    return candidates if on_path is None else on_path


def _hintless_decoy_tiebreak(
    h: RawHeritage,
    candidates: list[Symbol],
    tiebreak_hits: list[int] | None,
) -> Symbol | None:
    """Last-resort Rust fixture-decoy tiebreak for a clause with no hint.

    ``_prefer_non_synthetic_crate_match`` originally only ran inside the
    crate-hint steps, i.e. when the file names the crate (``use
    gpui::Render;`` / ``impl gpui::Render for X``). On zed, its own
    motivating example, that left: 174 of 358 ``impl Render for``
    clauses resolved, 184 ambiguous -- and **every one of the 184 had
    the identical two candidates**, the real
    ``crates/gpui/src/element.rs::Render`` and the
    ``tooling/lints/test_fixture/gpui`` stand-in. Those files reach
    ``Render`` through a glob (``use ui::prelude::*;``, 165 of them) or
    a re-exporting crate (``use ui::Render;``, 19), so there is no crate
    name to build a hint from, and there never will be short of tracing
    glob re-exports.

    The same convention answers it without a hint: real code does not
    implement a test fixture's stand-in trait. Reuses that function
    whole, so its guarantees carry over unchanged -- a clause
    written *inside* the fixture crate resolves to the fixture's own
    trait (the structural self-crate check, tried first), exactly one
    non-synthetic survivor is required, and every edge resolved this
    way is counted in ``tiebreak_hits`` and disclosed by ``query
    subtypes``/``supertypes`` as resting on a convention rather than a
    structural match. Two real crates defining the same trait name
    stay ambiguous.

    Rust only: the crate-directory notion the tiebreak reasons about
    (``_rust_crate_dir``) is Rust-shaped.
    """
    if not h.path.endswith(".rs"):
        return None
    if _looks_like_synthetic_crate_root(_rust_crate_dir(h.path)):
        # The clause itself lives in a fixture/vendor tree. "Real code
        # doesn't implement a fixture's trait" says nothing about
        # *fixture* code: zed's ``test_fixture/render_consumer`` crate
        # depends on the sibling ``test_fixture/gpui`` stand-in, not on
        # the real gpui, and a different crate is not something the
        # self-crate check can see. Live-testing caught 8 such edges
        # pointed at the real trait. Stay ambiguous.
        return None
    same_language = _language_filtered(h, candidates)
    if len(same_language) < 2:
        return None
    if _nearer_to_a_decoy(h.path, same_language):
        return None
    return _prefer_non_synthetic_crate_match(
        same_language, h.path, tiebreak_hits
    )


def _nearer_to_a_decoy(path: str, candidates: list[Symbol]) -> bool:
    """Whether ``path`` sits closer to a fixture candidate than a real one.

    The hintless tiebreak's premise is "real code doesn't implement a
    fixture's trait". Code that lives *beside* a fixture is the
    exception, and a path marker can't see it: zed's dylint UI tests
    (``tooling/lints/ui/*.rs``) carry no ``test_fixture`` segment, yet
    ``tooling/lints/src/lib.rs`` compiles them with
    ``--extern=gpui=<fixture rlib>``, so their ``use gpui::*;`` is the
    stand-in. On zed, 7 such edges were caught that this
    tiebreak had newly pointed at the real trait (they were honestly
    ambiguous before it existed). The build flag is unknowable
    statically; shared directory depth is a usable proxy.
    ``tooling/lints/ui/x.rs`` shares ``tooling/lints`` with the decoy
    and nothing with ``crates/gpui``, while a real consumer
    (``crates/editor/...``) shares ``crates`` with the real crate and
    nothing with the decoy. Ties go to resolving.
    """

    def shared(other: str) -> int:
        depth = 0
        for a, b in zip(path.split("/")[:-1], other.split("/")[:-1]):
            if a != b:
                break
            depth += 1
        return depth

    decoys = [
        shared(c.path)
        for c in candidates
        if _looks_like_synthetic_crate_root(_rust_crate_dir(c.path))
    ]
    real = [
        shared(c.path)
        for c in candidates
        if not _looks_like_synthetic_crate_root(_rust_crate_dir(c.path))
    ]
    if not decoys or not real:
        return False
    return max(decoys) > max(real)


def _add_heritage_edge(
    h: RawHeritage,
    target_id: str,
    edges: dict[tuple[str, str], set[int]],
    relations: dict[tuple[str, str], str],
) -> None:
    """Record one resolved heritage edge, skipping a self-loop.

    A type can never be its own supertype (the extractor never emits
    that shape), but this mirrors ``_add_edge``'s self-recursion guard
    for defense in depth.
    """
    if target_id == h.subtype_id:
        return
    key = (h.subtype_id, target_id)
    edges.setdefault(key, set()).add(h.line)
    relations.setdefault(key, h.relation)


# ---------------------------------------------------------------------
# Throws/catches (exception/error-flow tracing)
#
# A deliberately lighter-weight resolution than ``resolve_heritage()``'s
# full ``_pick_candidate`` ladder: the overwhelmingly common case is a
# raised/caught type that was never extracted as a repo ``Symbol`` at
# all (``ValueError``, ``IOException``, ``std::runtime_error``), so
# ``_resolve_type_name`` only tries the cheap, high-confidence steps
# (unique repo-wide name, same-file, import hint) before giving up as
# "external" — a design choice, not a shortcut.


def _resolve_type_name(
    name: str,
    path: str,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    file_imports: dict[str, Import],
) -> tuple[Symbol | None, list[Symbol]]:
    """Resolve a raised/caught type name to a repo ``TYPE_KINDS`` symbol.

    Args:
        name: Bare raised/caught type name, as written.
        path: File the raise/throw or catch clause appears in.
        index: Bare name → symbols (see ``_build_index``).
        by_name_path: ``(name, path)`` → same-file symbols (see
            ``_build_name_path_index``).
        file_imports: This file's local name → import record.

    Returns:
        ``(resolved, candidates)`` — ``resolved`` is the unique
        ``TYPE_KINDS``-filtered match, or ``None`` when the name is
        external (``candidates`` empty — the common case) or
        genuinely ambiguous (``candidates`` has 2+ entries, a real
        same-name-in-two-files collision).
    """
    candidates = _language_filtered_at(
        path, [c for c in index.get(name, []) if c.kind in TYPE_KINDS]
    )
    if not candidates:
        return None, []
    if len(candidates) == 1:
        return candidates[0], candidates
    same_file = [
        c for c in by_name_path.get((name, path), []) if c.kind in TYPE_KINDS
    ]
    if len(same_file) == 1:
        return same_file[0], candidates
    imp = file_imports.get(name)
    if imp is not None:
        hinted = [c for c in candidates if _module_matches(imp.source, c.path)]
        if len(hinted) == 1:
            return hinted[0], candidates
    return None, candidates


def _resolve_throws_chunk(
    files: list[FileMap],
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
) -> tuple[
    dict[tuple[str, str], set[int]],
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], set[int]],
    list[tuple[str, str, int]],
]:
    """Resolve every raise/throw site in ``files`` into fresh, local
    accumulators — the throw-resolution analog of
    ``_resolve_files_chunk``, same pure-function/worker-safety shape.
    """
    edges: dict[tuple[str, str], set[int]] = {}
    ambiguous: dict[tuple[str, str], list[str]] = {}
    external: dict[tuple[str, str], set[int]] = {}
    bare: list[tuple[str, str, int]] = []

    for fm in files:
        file_imports = imports_by_file.get(fm.path, {})
        for t in fm.throws:
            caller_id = t.caller_id or f"{t.path}{MODULE_CALLER_SUFFIX}"
            if t.name is None:
                bare.append((caller_id, t.path, t.line))
                continue
            target, candidates = _resolve_type_name(
                t.name, t.path, index, by_name_path, file_imports
            )
            if target is not None:
                if target.id != caller_id:
                    edges.setdefault((caller_id, target.id), set()).add(t.line)
                continue
            if len(candidates) >= 2:
                _record_ambiguous(caller_id, t.name, candidates, ambiguous)
                continue
            external.setdefault((caller_id, t.text or t.name), set()).add(
                t.line
            )

    return edges, ambiguous, external, bare


def _resolve_throws_chunk_worker(
    files: list[FileMap],
) -> tuple[
    dict[tuple[str, str], set[int]],
    dict[tuple[str, str], list[str]],
    dict[tuple[str, str], set[int]],
    list[tuple[str, str, int]],
]:
    """Per-task pool entry point for oversubscribed throw resolution --
    reads the shared indices ``_init_resolve_worker`` stashed in this
    worker process's globals, the throw-resolution analog of
    ``_resolve_files_chunk_worker``."""
    assert _worker_index is not None  # initializer always runs first
    return _resolve_throws_chunk(
        files, _worker_index, _worker_by_name_path, _worker_imports_by_file
    )


def resolve_throws(
    files: list[FileMap], workers: int = 1
) -> tuple[
    list[ThrowEdge],
    dict[str, list[str]],
    list[tuple[str, str, list[str]]],
    list[ExternalCall],
    list[tuple[str, str, int]],
]:
    """Resolve every raise/throw site across the repo.

    Args:
        files: Per-file extraction results.
        workers: Worker count for parallel resolution (1 = sequential,
            the default). Mirrors ``resolve_refs``'s own ``workers``
            parameter and ``_resolve_all``'s chunking/threshold shape.
            A ``BrokenProcessPool`` on the parallel path gets one
            bounded retry at reduced parallelism via
            ``run_pooled_with_retry`` before propagating.

    Returns:
        ``(throws, throws_out, throws_ambiguous, throws_external,
        throws_bare)`` — the shapes ``resolve()`` assigns onto
        ``CallGraph.throws``/``throws_out``/``throws_ambiguous``/
        ``throws_external``/``throws_bare``.
    """
    index = _build_index(files)
    by_name_path = _build_name_path_index(files)
    imports_by_file = _imports_by_file(files)

    total_throws = sum(len(fm.throws) for fm in files)
    pool_workers = _pool_workers(workers, total_throws)
    use_pool = pool_workers > 1

    def _run(
        w: int,
        ctx: BaseContext,
    ) -> tuple[
        dict[tuple[str, str], set[int]],
        dict[tuple[str, str], list[str]],
        dict[tuple[str, str], set[int]],
        list[tuple[str, str, int]],
    ]:
        chunks = (
            _chunk_files(files, w * _RESOLVE_CHUNK_OVERSUBSCRIPTION)
            if use_pool
            else [files]
        )
        if len(chunks) < 2:
            return _resolve_throws_chunk(
                files, index, by_name_path, imports_by_file
            )

        edges: dict[tuple[str, str], set[int]] = {}
        ambiguous: dict[tuple[str, str], list[str]] = {}
        external: dict[tuple[str, str], set[int]] = {}
        bare: list[tuple[str, str, int]] = []
        pool = ProcessPoolExecutor(
            max_workers=w,
            mp_context=ctx,
            initializer=_init_resolve_worker,
            initargs=(index, by_name_path, imports_by_file, None, None),
        )
        try:
            futures = [
                pool.submit(_resolve_throws_chunk_worker, chunk)
                for chunk in chunks
            ]
            for c_edges, c_ambiguous, c_external, c_bare in _run_pool_bounded(
                pool, futures
            ):
                for key, lines in c_edges.items():
                    edges.setdefault(key, set()).update(lines)
                for key, cands in c_ambiguous.items():
                    ambiguous.setdefault(key, cands)
                for key, lines in c_external.items():
                    external.setdefault(key, set()).update(lines)
                bare.extend(c_bare)
        finally:
            close_pool(pool)
        return edges, ambiguous, external, bare

    edges, ambiguous, external, bare = run_pooled_with_retry(
        _run, pool_workers, "throw resolution"
    )

    throw_edges = [
        ThrowEdge(caller=c, type=ty, lines=sorted(lns))
        for (c, ty), lns in sorted(edges.items())
    ]
    throws_out: dict[str, list[str]] = {}
    for edge in throw_edges:
        throws_out.setdefault(edge.caller, []).append(edge.type)
    for key in throws_out:
        throws_out[key] = sorted(set(throws_out[key]))
    throws_ambiguous = [
        (caller, name, cands)
        for (caller, name), cands in sorted(ambiguous.items())
    ]
    throws_external = [
        ExternalCall(caller=c, callee=t, lines=sorted(lns))
        for (c, t), lns in sorted(external.items())
    ]
    return (
        throw_edges,
        throws_out,
        throws_ambiguous,
        throws_external,
        sorted(bare),
    )


def _resolve_catches_chunk(
    files: list[FileMap],
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    imports_by_file: dict[str, dict[str, Import]],
) -> list[CatchSite]:
    """Resolve every except/catch clause in ``files`` into a fresh,
    local list — the catch-resolution analog of ``_resolve_refs_chunk``,
    same pure-function/worker-safety shape."""
    sites: list[CatchSite] = []
    for fm in files:
        file_imports = imports_by_file.get(fm.path, {})
        for c in fm.catches:
            caller_id = c.caller_id or f"{c.path}{MODULE_CALLER_SUFFIX}"
            repo_types: dict[str, str] = {}
            for name in c.types:
                target, _candidates = _resolve_type_name(
                    name, c.path, index, by_name_path, file_imports
                )
                if target is not None:
                    repo_types[name] = target.id
            sites.append(
                CatchSite(
                    caller=caller_id,
                    path=c.path,
                    type_names=list(c.types),
                    repo_types=repo_types,
                    bare=c.bare,
                    line=c.line,
                )
            )
    return sites


def _resolve_catches_chunk_worker(files: list[FileMap]) -> list[CatchSite]:
    """Per-task pool entry point for oversubscribed catch resolution --
    reads the shared indices ``_init_resolve_worker`` stashed in this
    worker process's globals, the catch-resolution analog of
    ``_resolve_files_chunk_worker``."""
    assert _worker_index is not None  # initializer always runs first
    return _resolve_catches_chunk(
        files, _worker_index, _worker_by_name_path, _worker_imports_by_file
    )


def resolve_catches(files: list[FileMap], workers: int = 1) -> list[CatchSite]:
    """Resolve every except/catch clause across the repo.

    Unlike ``resolve_throws()``, this produces no separate ambiguous/
    external bucket — a ``dekko query catches Y`` request matches by
    name against ``CatchSite.type_names`` directly (see the design
    doc's "mostly a name-index lookup" note and ``CatchSite``'s own
    docstring), so per-clause resolution only matters for
    ``repo_types``' summary-disclosure role, not for query
    correctness.

    Args:
        files: Per-file extraction results.
        workers: Worker count for parallel resolution (1 = sequential,
            the default). Mirrors ``resolve_throws``'s own ``workers``
            parameter and ``_resolve_all``'s chunking/threshold shape.
            A ``BrokenProcessPool`` on the parallel path gets one
            bounded retry at reduced parallelism via
            ``run_pooled_with_retry`` before propagating.

    Returns:
        Every clause across the repo as a ``CatchSite``, sorted by
        ``(path, line, caller)``.
    """
    index = _build_index(files)
    by_name_path = _build_name_path_index(files)
    imports_by_file = _imports_by_file(files)

    total_catches = sum(len(fm.catches) for fm in files)
    pool_workers = _pool_workers(workers, total_catches)
    use_pool = pool_workers > 1

    def _run(w: int, ctx: BaseContext) -> list[CatchSite]:
        chunks = (
            _chunk_files(files, w * _RESOLVE_CHUNK_OVERSUBSCRIPTION)
            if use_pool
            else [files]
        )
        if len(chunks) < 2:
            return _resolve_catches_chunk(
                files, index, by_name_path, imports_by_file
            )

        sites: list[CatchSite] = []
        pool = ProcessPoolExecutor(
            max_workers=w,
            mp_context=ctx,
            initializer=_init_resolve_worker,
            initargs=(index, by_name_path, imports_by_file, None, None),
        )
        try:
            futures = [
                pool.submit(_resolve_catches_chunk_worker, chunk)
                for chunk in chunks
            ]
            for chunk_sites in _run_pool_bounded(pool, futures):
                sites.extend(chunk_sites)
        finally:
            close_pool(pool)
        return sites

    sites = run_pooled_with_retry(_run, pool_workers, "catch resolution")
    sites.sort(key=lambda s: (s.path, s.line, s.caller))
    return sites


def _resolve_call(
    call: RawCall,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]],
    file_imports: dict[str, Import],
    repo_stems: set[str],
    symbols_by_id: dict[str, Symbol],
    edges: dict[tuple[str, str], set[int]],
    ambiguous: dict[tuple[str, str], list[str]],
    external: dict[tuple[str, str], set[int]],
    raw_imports: list[Import] | None = None,
    stars: list[Import] | None = None,
    imports_by_file: dict[str, dict[str, Import]] | None = None,
) -> None:
    """Resolve one call and record it in the right bucket.

    ``stars`` is the calling file's Python star imports, for
    ``_call_target_visible``. ``imports_by_file`` is every file's
    import table, read by the receiver walk (``_call_walk``) to type a
    field declared in another file.
    """
    caller_id = call.caller_id or f"{call.path}{MODULE_CALLER_SUFFIX}"
    call = _rust_call_rewritten(call, symbols_by_id)
    caller = symbols_by_id.get(call.caller_id or "")
    ctx = _WalkCtx(index, by_name_path, imports_by_file or {}, repo_stems)
    walk = _call_walk(call, caller, ctx)
    if (
        _settled_before_lookup(
            call, caller_id, walk, ctx, file_imports, edges, external
        )
        or _settled_by_scope(
            call, caller_id, by_name_path, index, edges, ambiguous
        )
        or _settled_by_reach(call, caller, file_imports, index, external)
    ):
        return

    candidates = _cpp_nameable(
        call,
        _bare_js_reachable(
            call, _language_filtered(call, index.get(call.name, []))
        ),
        index,
    )
    if not candidates:
        alias = _language_filtered(
            call, _alias_candidates(call, file_imports, index)
        )
        if len(alias) == 1:
            _add_call_and_constructor(
                caller_id,
                alias[0],
                call,
                by_name_path,
                index,
                edges,
                ambiguous,
            )
            return
        if len(alias) > 1:
            _record_ambiguous(caller_id, call.name, alias, ambiguous)
            return
        external.setdefault((caller_id, call.text), set()).add(call.line)
        return

    same_file = _bare_js_reachable(
        call, by_name_path.get((call.name, call.path), [])
    )
    scoped = _written_scope_match(call, candidates, index, same_file)
    if scoped is not None:
        if scoped.trusted and len(scoped.candidates) == 1:
            # The written path names the target's scopes outright; see
            # _qualified_path_match. No denylist second-guesses it.
            _add_call_and_constructor(
                caller_id,
                scoped.candidates[0],
                call,
                by_name_path,
                index,
                edges,
                ambiguous,
            )
            return
        candidates = scoped.candidates
        same_file = [s for s in same_file if s in candidates]
    unwalked = candidates
    walked, candidates, same_file, via_implementors = _walk_verdict(
        walk, call, caller, candidates, same_file, ctx
    )
    target = walked or _within_scope(
        scoped,
        _java_member_type(call, caller, ctx)
        or _ladder_pick_kept(
            call,
            _pick_candidate(
                call,
                candidates,
                same_file,
                file_imports,
                caller,
                index,
                repo_stems,
                raw_imports,
                noise_guard=not _walk_skips_noise_guard(
                    walk, call, unwalked, candidates
                ),
            ),
            candidates,
            via_implementors,
            ctx,
        ),
    )
    if target is _NOISE or (
        isinstance(target, Symbol)
        and (
            not _call_target_visible(
                call, target, file_imports, repo_stems, stars
            )
            or _java_out_of_scope(call, caller, target, file_imports, ctx)
            # A base-typed receiver can still dispatch to an implementor
            # no other file can name.
            or (
                not via_implementors
                and _cpp_source_local_elsewhere(call, target, ctx)
            )
            or _python_self_unrelated(call, target, caller, walk, ctx)
        )
    ):
        external.setdefault((caller_id, call.text), set()).add(call.line)
        return
    if target is not None:
        _add_call_and_constructor(
            caller_id, target, call, by_name_path, index, edges, ambiguous
        )
        return
    if len(candidates) < 2 or _rust_none_reachable(call, candidates, index):
        # Nothing live to be ambiguous among; see _sole_candidate_match.
        external.setdefault((caller_id, call.text), set()).add(call.line)
        return

    disclosed = _ambiguous_candidates(
        call, candidates, index, file_imports, repo_stems
    )
    _record_ambiguous(caller_id, call.name, disclosed, ambiguous)


def _ladder_pick_kept(
    call: RawCall,
    target: "Symbol | _Noise | None",
    candidates: list[Symbol],
    via_implementors: bool,
    ctx: "_WalkCtx",
) -> "Symbol | _Noise | None":
    """The ladder's ``target``, or ``None`` (the ambiguous row) when it
    settled a tie on something that isn't evidence: the caller's own
    file among implementors (``_implementor_tie_settled_by_file``), or
    a nested type C++ lookup can't see (``_cpp_hidden_nested_pick``).
    """
    if _implementor_tie_settled_by_file(
        call, target, via_implementors
    ) or _cpp_hidden_nested_pick(call, target, candidates, ctx):
        return None

    return target


def _implementor_tie_settled_by_file(
    call: RawCall,
    target: "Symbol | _Noise | None",
    via_implementors: bool,
) -> bool:
    """Whether the ladder settled a tie among implementors on the one in
    the caller's own file.

    A base-typed receiver says the object is some implementor; the
    caller's file defining one of them says nothing about which (a
    dataset kernel's ``input->output_dtypes()`` is usually another
    dataset's). A test file keeps the pick: a test builds its own fake
    implementor and calls it through the base.
    """
    return (
        via_implementors
        and isinstance(target, Symbol)
        and target.path == call.path
        and not is_test_path(call.path)
    )


def _cpp_hidden_nested_pick(
    call: RawCall,
    target: "Symbol | _Noise | None",
    candidates: list[Symbol],
    ctx: "_WalkCtx",
) -> bool:
    """Whether a bare C/C++ call picked a nested type the caller's file
    can't see (``_cpp_hidden_nested``) over a candidate it can.

    ``Shard(..)`` in a kernel can't mean ``RecordYielder::Shard``, but
    with that one out a lone rival would be picked on the name alone,
    so the call stays ambiguous rather than gaining an edge. With no
    visible rival the pick stands. Candidates are read only once the
    pick itself is hidden, which few calls reach.
    """
    if (
        call.receiver
        or not isinstance(target, Symbol)
        or _site_language(call.path) not in _CPP_FAMILY
        or not _cpp_hidden_nested(target, call.path, ctx)
    ):
        return False

    return any(not _cpp_hidden_nested(c, call.path, ctx) for c in candidates)


def _cpp_hidden_nested(sym: Symbol, path: str, ctx: "_WalkCtx") -> bool:
    """Whether ``sym`` is a C/C++ type nested in a class that lookup from
    ``path`` can't see by bare name (``_cpp_nested_visible``), or such a
    type's constructor (a method named for the type holding it)."""
    if sym.kind in TYPE_KINDS:
        return not _cpp_nested_visible(sym, path, ctx)
    segs = [s for s in _PATH_SPLIT.split(sym.qualname) if s]
    if sym.kind != "method" or len(segs) < 2 or segs[-2] != sym.name:
        return False
    holder = _cpp_enclosing_type(sym, ctx)

    return holder is not None and not _cpp_nested_visible(holder, path, ctx)


def _python_self_unrelated(
    call: RawCall,
    target: Symbol,
    caller: Symbol | None,
    walk: "WalkResult",
    ctx: "_WalkCtx",
) -> bool:
    """Whether a Python ``self``/``cls`` call picked a method ``self``
    can't be.

    When the class walk gives up (a supertype clause up the chain is
    unread, or ``self`` is a parameter outside any class), the ladder
    still picks by name. In a class, ``self`` is that class or a
    relative, so a method of a class no read heritage connects to it
    is not the target. Outside a class (a decorator's wrapper, a
    generated test function), only a class in the caller's own file
    is close enough to trust.
    """
    if (
        walk.kind == "typed"
        or call.receiver not in _PY_SELF_RECEIVERS
        or not call.path.endswith(_PY_EXTENSIONS)
        or target.language != "python"
    ):
        return False
    owner = _python_owner_class(target, ctx)
    if owner is None:
        return False
    container = _walk_container(caller, ctx)
    if container.kind != "typed":
        return target.path != call.path

    return not any(
        _python_classes_related(c, owner, ctx) for c in container.layers[0]
    )


def _python_owner_class(member: Symbol, ctx: "_WalkCtx") -> Symbol | None:
    """The class in ``member``'s file that holds it, if any."""
    owner, _, _ = member.qualname.rpartition(".")
    if not owner:
        return None
    name = owner.rsplit(".", 1)[-1]
    for sym in ctx.by_name_path.get((name, member.path), ()):
        if sym.kind in TYPE_KINDS and sym.qualname == owner:
            return sym

    return None


def _python_classes_related(
    cls: Symbol, other: Symbol, ctx: "_WalkCtx"
) -> bool:
    """Whether ``other`` is ``cls`` or a supertype or subtype of it the
    map reads, within ``_WALK_SUPER_DEPTH + 2`` levels (memoized)."""
    key = (cls.id, other.id)
    hit = _PY_RELATED.get(key)
    if hit is None:
        hit = cls.id == other.id or any(
            _walk_levels_reach(cls, other.id, step, ctx)
            for step in (_walk_supertypes, _walk_direct_subtypes)
        )
        _PY_RELATED[key] = hit

    return hit


def _walk_levels_reach(
    start: Symbol,
    goal: str,
    step: Callable[[Symbol, "_WalkCtx"], list[Symbol]],
    ctx: "_WalkCtx",
) -> bool:
    """Whether ``step`` (up or down the heritage) reaches the type id
    ``goal`` from ``start`` within ``_WALK_SUPER_DEPTH + 2`` levels."""
    seen = {start.id}
    level = [start]
    for _ in range(_WALK_SUPER_DEPTH + 2):
        level = [s for t in level for s in step(t, ctx) if s.id not in seen]
        if not level:
            return False
        if any(s.id == goal for s in level):
            return True
        seen.update(s.id for s in level)

    return False


def _settled_by_scope(
    call: RawCall,
    caller_id: str,
    by_name_path: dict[tuple[str, str], list[Symbol]],
    index: dict[str, list[Symbol]],
    edges: dict[tuple[str, str], set[int]],
    ambiguous: dict[tuple[str, str], list[str]],
) -> bool:
    """Add the edge a bare JS/TS call's lexical scope names, if it
    names one (``_js_lexical_target``). Returns whether it did."""
    lexical = _js_lexical_target(call, by_name_path)
    if lexical is None:
        return False
    _add_call_and_constructor(
        caller_id, lexical, call, by_name_path, index, edges, ambiguous
    )
    return True


def _js_lexical_target(
    usage: RawCall | RawRef,
    by_name_path: dict[tuple[str, str], list[Symbol]],
) -> Symbol | None:
    """The function a bare JS/TS name binds through its lexical scope.

    Nested functions are flattened to file-level ids (``poll``,
    ``poll#2``), so two sibling closures each declaring ``poll`` made
    the call ambiguous, and a nested recursive ``walk`` fell through to
    every other file's ``walk``. The innermost same-file function whose
    declaring block (``Symbol.scope``) holds the usage's line is the
    one the name means; with none, the file's single top-level function
    of the name. ``None`` for anything else, which the ladder reads.
    """
    if (
        usage.bound is not None
        or not _written_bare(usage)
        or _site_language(usage.path) not in _JS_FAMILY
    ):
        return None
    same_file = by_name_path.get((usage.name, usage.path), ())
    scoped = [
        s
        for s in same_file
        if s.scope is not None and s.scope[0] <= usage.line <= s.scope[1]
    ]
    if scoped:
        return min(scoped, key=lambda s: s.scope[1] - s.scope[0])
    top = [
        s
        for s in same_file
        if s.kind == "function"
        and s.scope is None
        and not s.in_literal
        and "." not in s.qualname
    ]

    return top[0] if len(top) == 1 else None


def _bare_js_call(call: RawCall) -> bool:
    """Whether ``call`` is a JS/TS call written with no receiver.

    A JS or TS method (a class member, an object-literal method, an
    interface member) is only reachable through a receiver. A bare
    ``f()`` names a binding in lexical scope (a local, a parameter, an
    import or a module-level function), never a member, so its
    candidates are read without methods: a ``useState`` setter called
    ``setError`` isn't the repo's one ``Mgr.setError``, and
    ``getSessionId()`` inside a class with its own ``getSessionId``
    method is the imported function. Java and Kotlin bare calls do name
    the enclosing class's members, so they are left alone.
    """
    return _written_bare(call) and _site_language(call.path) in _JS_FAMILY


def _cpp_nameable(
    call: RawCall, symbols: list[Symbol], index: dict[str, list[Symbol]]
) -> list[Symbol]:
    """``symbols`` without the C++ functions only another source file
    can name (``_CPP_LOCAL_FUNCTIONS_KEY``), when ``call`` is a C/C++
    call.

    Left in, a test file's ``static`` or unnamed-namespace helper is a
    candidate for every same-named call in the repo: one ``success()``
    helper tied 1,500 ``mlir::success()`` calls.
    """
    elsewhere = {
        s.id
        for s in index.get(_CPP_LOCAL_FUNCTIONS_KEY + call.name, [])
        if s.path != call.path
    }
    if not elsewhere or _site_language(call.path) not in _CPP_FAMILY:
        return symbols

    nameable = [s for s in symbols if s.id not in elsewhere]
    if len(nameable) == len(symbols):
        return symbols
    # A lone function or method left standing would be picked on its
    # name alone, and those picks were mostly wrong (a bare call in a
    # fixture meaning its own method). Keep the rivals so the call
    # stays as it was; a pick of one is still vetoed in
    # ``_resolve_call``. A lone class is a construction, and stands.
    functions = sum(1 for s in nameable if s.kind == "function")
    lone_method = len(nameable) == 1 and nameable[0].kind == "method"
    return symbols if functions == 1 or lone_method else nameable


def _bare_js_reachable(call: RawCall, symbols: list[Symbol]) -> list[Symbol]:
    """``symbols`` without methods when ``call`` is a bare JS/TS call."""
    if not _bare_js_call(call):
        return symbols

    return [s for s in symbols if s.kind != "method"]


def _settled_by_reach(
    call: RawCall,
    caller: Symbol | None,
    file_imports: dict[str, Import],
    index: dict[str, list[Symbol]],
    external: dict[tuple[str, str], set[int]],
) -> bool:
    """Record a JS/TS member call none of whose candidates it can reach
    as external (``_js_member_reaches_none``); returns whether it was
    one. Its name bound by an import elsewhere in the file says nothing
    about what the receiver holds, so the alias rung never sees it."""
    if not _js_member_reaches_none(call, caller, file_imports, index):
        return False
    caller_id = call.caller_id or f"{call.path}{MODULE_CALLER_SUFFIX}"
    external.setdefault((caller_id, call.text), set()).add(call.line)

    return True


def _js_member_reaches_none(
    call: RawCall,
    caller: Symbol | None,
    file_imports: dict[str, Import],
    index: dict[str, list[Symbol]],
) -> bool:
    """Whether a JS/TS call on a local or a parameter (``x.f()``) has
    only plain functions it can't reach as candidates.

    ``entry.isDirectory()`` on a loop variable names a property of
    ``entry``. A function declared on its own becomes some object's
    property only through its module (``import * as fs``, ``require``,
    ``import()``: the receiver's head is then an import binding) or by
    being handed on as a value (``{ isDirectory }``, ``obj.f = f``,
    ``g(f)``), which ``_JS_UNWIRED_KEY`` already rules out. With
    neither, the call is external. A callback's parameter (``.then(m =>
    m.f())`` on an ``import()``) may hold a module, so only the caller's
    own parameters count, and so may a property
    (``context.modeApi.f()``), so the receiver is one name.
    """
    head = (call.receiver or "").rstrip("!")
    return bool(
        call.bound in ("param", "local")
        and _site_language(call.path) in _JS_FAMILY
        and _JS_UNWIRED_KEY + call.name in index
        and _WALK_PLAIN_NAME.match(head)
        and head not in file_imports
        and (call.bound == "local" or _walk_param(caller, head) is not None)
    )


def _ambiguous_candidates(
    call: RawCall,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import],
    repo_stems: set[str],
) -> list[Symbol]:
    """The candidates an ambiguous call is disclosed among.

    The ladder narrows a Rust ``Type::name(..)`` path to ``Type``'s own
    members before it picks (``_rust_shape_narrowed_candidates``), but
    when the pick fails, ``_resolve_call`` only has the list it passed
    in: every same-named symbol in the language. Recording that list
    named all 1,386 ``new`` functions in zed on every one of its 1,520
    ambiguous ``new`` rows, when ``Editor::new(..)`` could only mean
    the two ``Editor`` types' constructors. So the shape narrowing is
    run again here, on the ambiguous path only, and its result is what
    the row records whenever it applied and left two or more
    (``_rust_row_narrowed`` adds the two shapes the ladder doesn't
    narrow). A Java row keeps the candidates the call can reach and
    call with its count (``_java_row_narrowed``). Nothing about the
    ladder's verdict changes: the call is ambiguous either way.

    Args:
        call: The raw call the ladder could not resolve.
        candidates: The 2+ language-filtered candidates it ran over.
        index: Bare symbol name to every symbol sharing it.
        file_imports: The calling file's import bindings by local name.
        repo_stems: Every repo file's matching stem.

    Returns:
        The narrowed list when a Rust shape applied and left at least
        two candidates, else ``candidates`` unchanged.
    """
    live = _without_own_constructors(_language_filtered(call, candidates))
    narrowed, _, applied = _rust_shape_narrowed_candidates(
        call, live, [], index, file_imports, repo_stems
    )
    if not applied or len(narrowed) < 2:
        narrowed = candidates

    return _java_row_narrowed(
        call, _rust_row_narrowed(call, candidates, narrowed, index)
    )


def _rust_row_narrowed(
    call: RawCall,
    candidates: list[Symbol],
    narrowed: list[Symbol],
    index: dict[str, list[Symbol]],
) -> list[Symbol]:
    """An ambiguous Rust row's candidates, down to what the call could
    mean.

    - A dot-call: the functions it can call with the count it wrote
      (``_rust_call_excludes``). ``cx.new(|cx| ..)`` listed every
      ``new`` in zed, free functions and associated ones included.
    - A ``Type::name`` path on a type with no symbol, unnarrowed so
      far: ``Type``'s members (``String::from`` with the repo's ``impl
      From<X> for String``: 664 candidates each, on 185 calls).

    Either applies only when it leaves two or more: one candidate left
    is not a pick, and the ladder already declined to make it.

    Args:
        call: The raw call the ladder could not resolve.
        candidates: The candidates it ran over.
        narrowed: ``candidates`` after the shape narrowing.
        index: Bare symbol name to every symbol sharing it.

    Returns:
        The narrower list, else ``narrowed``.
    """
    if not call.path.endswith(".rs"):
        return narrowed
    last = _rust_type_path_last_segment(call)
    if last is not None:
        if len(narrowed) != len(candidates) or index.get(last):
            return narrowed
        kept = [c for c in candidates if _container_name(c) == last]
    elif _rust_is_dot_call(call):
        kept = [
            c
            for c in candidates
            if c.kind in ("function", "method")
            and not _rust_call_excludes(call, c, index)
        ]
    else:
        return narrowed

    return kept if len(kept) >= 2 else narrowed


def _add_edge(
    caller_id: str,
    target_id: str,
    line: int,
    edges: dict[tuple[str, str], set[int]],
) -> None:
    """Record one resolved call-site line, skipping self-recursion noise."""
    if target_id != caller_id:
        edges.setdefault((caller_id, target_id), set()).add(line)


def _add_call_and_constructor(
    caller_id: str,
    target: Symbol,
    call: RawCall,
    by_name_path: dict[tuple[str, str], list[Symbol]],
    index: dict[str, list[Symbol]],
    edges: dict[tuple[str, str], set[int]],
    ambiguous: dict[tuple[str, str], list[str]],
) -> None:
    """Record the resolved call edge, plus a constructor edge if any.

    See ``constructors_of`` (module docstring): a call or
    construction that resolves to a class-shaped symbol also counts
    toward that class's own explicit constructor method's fan-in, when
    the language extracted one as its own symbol. The class edge is
    recorded whatever happens next, so "who constructs this class"
    never depends on the overload pick. When the class has several
    constructors, ``_pick_constructor`` chooses by argument count; a
    call it can't narrow to one is recorded as ambiguous among the
    overloads it couldn't tell apart, under the class's name.

    Args:
        caller_id: Id of the calling symbol (or a module pseudo-id).
        target: The symbol the call resolved to.
        call: The raw call, for its line and written argument count.
        by_name_path: ``(bare name, file path)`` → same-file symbols.
        index: Bare name → every symbol with it, for C++ constructors
            defined outside the class's own file.
        edges: The graph's edge accumulator, mutated in place.
        ambiguous: The graph's ambiguous-call accumulator, mutated in
            place.
    """
    _add_edge(caller_id, target.id, call.line, edges)
    ctors = constructors_of(target, index, by_name_path)
    if not ctors:
        return

    ctor, overloads = _pick_constructor(target, ctors, call, index)
    if ctor is not None:
        _add_edge(caller_id, ctor.id, call.line, edges)
    elif overloads:
        _record_ambiguous(caller_id, call.name, overloads, ambiguous)


def _record_ambiguous(
    caller_id: str,
    name: str,
    candidates: list[Symbol],
    ambiguous: dict[tuple[str, str], list[str]],
) -> None:
    """Record a call/alias name with 2+ same-name candidates.

    A second record for the same ``(caller_id, name)`` merges into the
    first rather than being dropped: one caller can construct a class
    through two different sets of undecidable overloads (a 2-arg and
    a 3-arg ``new Foo(...)``), and both sets belong in the disclosure.
    A repeated identical record leaves the list unchanged.

    Args:
        caller_id: Id of the calling symbol (or a module pseudo-id).
        name: The bare callee name (as written at the call site).
        candidates: The 2+ same-name symbols that could not be
            disambiguated.
        ambiguous: The graph's ambiguous-call accumulator, keyed on
            ``(caller_id, name)``, mutated in place.
    """
    # Candidate lists are presentation data: production code first,
    # test/fixture symbols last. A symbol id is ``<path>::<qualname>``,
    # so ids already on record rank by their own path prefix.
    ids = set(ambiguous.get((caller_id, name), []))
    ids.update(c.id for c in candidates)
    ambiguous[(caller_id, name)] = sorted(
        ids,
        key=lambda i: (is_test_path(i.partition("::")[0]), i),
    )


def _resolution_language(language: str) -> str:
    """The language ``_language_filtered``'s first stage compares."""
    return _RESOLUTION_LANGUAGE.get(language, language)


def can_link_across(
    line_language: str, target_language: str, target_kind: str
) -> bool:
    """Whether a call written in ``line_language`` may resolve to a
    ``target_kind`` symbol in ``target_language``.

    The same boundary ``_language_filtered`` applies to candidates,
    for a caller that has to say why a line *can't* reach a symbol:
    the language's family (``_LANGUAGE_FAMILIES``), narrowed to the
    kinds a family's other languages may supply
    (``_FAMILY_FOREIGN_KINDS``, Swift reaching only C functions).

    Args:
        line_language: The calling line's language.
        target_language: The symbol's language.
        target_kind: The symbol's kind.

    Returns:
        ``True`` when the resolver could link the two.
    """
    if line_language == target_language:
        return True

    family = _LANGUAGE_FAMILIES.get(line_language, frozenset({line_language}))
    if target_language not in family:
        return False

    kinds = _FAMILY_FOREIGN_KINDS.get(line_language)
    return kinds is None or target_kind in kinds


def _language_filtered(
    call: _Referable, candidates: list[Symbol]
) -> list[Symbol]:
    """Drop candidates whose language can never be the real target.

    A Python class is never the target of a C++ call site, and vice
    versa — no step later in ``_pick_candidate``'s ladder ever compares
    a candidate's language against the call/heritage site's own, so a
    same-bare-name symbol in a completely unrelated language could
    otherwise win a later, weaker heuristic (tensorflow's
    ``errors::InvalidArgumentError`` calls resolving to a same-
    named, unrelated Python class purely because it was the sole
    non-method candidate left once ``_bare_call_non_method_match``
    ran). ``call.path``'s registry language is the source of truth for
    the call site's own language: the Tier-1 spec name, or for a Tier-2
    file its grammar name, which is also the ``language`` its symbols
    carry. A shell script's ``exit`` is not a Python ``exit``, and a
    Ruby script's ``puts`` is not a Java ``puts()`` method.
    Only a path no registry recognizes keeps every candidate.

    Two-stage narrowing, not a single same-language check: same-
    language candidates win outright when any exist. Otherwise, the
    result narrows to ``_LANGUAGE_FAMILIES``' same-*family* candidates
    — the legitimate cross-language case (a C header declaring
    something only a C++ ``.cc`` implements/calls; a JS/TS/TSX
    toolchain sharing exports across those three extensions) that
    dekko already treats as one interoperating unit elsewhere in this
    module (``_WHOLE_FILE_IMPORT_LANGUAGES``, ``_IMPORT_RESOLVERS``).

    This **can legitimately return an empty list** (seen on
    tensorflow): when the real C++ target is itself
    excluded from the index (e.g. it lives under a vendored/excluded
    directory like ``third_party/``) and the only remaining bare-name
    candidate is a same-named symbol in a wholly unrelated language
    family (e.g. Python), that candidate must never win by default —
    there is no legitimate precedent anywhere in the resolver for
    Python answering a C++ call the way C headers answer C++ calls.
    Removing candidates that can never legitimately be the right
    answer must never turn a resolvable call into an unresolvable one
    *when a same-family candidate exists*; a call that can only
    "resolve" via a definitively unrelated language family is counted
    external rather than answered wrong. It is not ambiguous either:
    ``_resolve_call`` and its heritage/throws siblings filter at entry
    and record an ambiguous row only among the 2+ candidates that
    survive here, so a disclosure never names a symbol the call could
    not have reached (a C++ ``errors::InvalidArgumentError(..)`` once
    showed as an ambiguous call to tensorflow's Python class). A
    language with no declared family (python, rust, go, ...) is
    same-language-or-nothing, since its family is itself alone.

    "Same language" means same *resolution* language
    (``_RESOLUTION_LANGUAGE``): ``.js``, ``.ts`` and ``.tsx`` count as
    one. Ranking them apart made the first stage a pre-filter on file
    extension: a ``.tsx`` call site with one ``.tsx`` candidate and a
    ``.ts`` one never let the import rung see the ``.ts`` file, so a
    function the caller imports from ``lib/errors.ts`` lost to an
    unrelated ``errorMessage`` in some other ``.tsx`` file.
    """
    return _language_filtered_at(
        call.path, candidates, bare=_written_bare(call)
    )


def _written_bare(call: _Referable) -> bool:
    """Whether a usage is written with no receiver at all.

    Checks the text too: the Tier-2 extractor leaves ``receiver`` unset
    for a receiver it can't name, so Swift's
    ``UnsafeMutablePointer<CChar>.allocate(..)`` arrives as text
    ``.allocate`` with no receiver.
    """
    if getattr(call, "receiver", None):
        return False

    return "." not in (getattr(call, "text", None) or "")


def _site_language(path: str) -> str | None:
    """A usage site's language: its Tier-1 spec, else its Tier-2 grammar."""
    spec = languages.spec_for_path(path)
    if spec is not None:
        return spec.name

    return languages.tier2_grammar_for_path(path)


def _language_filtered_at(
    path: str, candidates: list[Symbol], bare: bool = True
) -> list[Symbol]:
    """``_language_filtered`` for a usage site known by its path.

    ``bare`` is whether the site is written without a receiver; see
    ``_FAMILY_FOREIGN_KINDS``.
    """
    language = _site_language(path)
    if language is None:
        return candidates

    own = _resolution_language(language)
    same_language = [
        c for c in candidates if _resolution_language(c.language) == own
    ]
    if same_language:
        return same_language

    family = _LANGUAGE_FAMILIES.get(language, frozenset({language}))
    kinds = _FAMILY_FOREIGN_KINDS.get(language)
    if kinds is not None and not bare:
        return []

    return [
        c
        for c in candidates
        if c.language in family and (kinds is None or c.kind in kinds)
    ]


# Structural layer 2: the single-candidate
# rung's "nothing else worked, but there's only one name in the whole
# repo, guess it" fast path is itself only as trustworthy as its one
# remaining piece of evidence -- the name. This adds a second,
# structural check next to that name-based guess: does the call
# site's own written argument count even fit the sole candidate's
# declared parameters? A mismatch (spring-boot's `isTrue()` -- 0
# written args -- against a repo-defined 1-required-arg `isTrue`)
# means the "only same name in the repo" candidate can't actually be
# the real target, regardless of how the name-based layer-1 denylist
# (`_is_noise_call`, above) does or doesn't already cover that name.

# The only two Tier-1 languages whose parser puts an implicit receiver
# (Python `self`/`cls`, Rust `self_parameter`) inside a symbol's own
# declared `params` list at all -- every other language either has no
# receiver concept in its param list (Go's receiver is a separate
# definition-query field, never part of `params`) or never implicitly
# supplies one at the call site. A receiver-qualified call's written
# argument count never includes the receiver itself (`obj.method(a)`
# writes one argument, not two), so this leading param must be
# stripped before comparing against `call.arg_count` -- see
# `_candidate_arity`.
_IMPLICIT_RECEIVER_LANGUAGES = frozenset({"python", "rust"})
_PYTHON_RECEIVER_PARAM_NAMES = frozenset({"self", "cls"})

# Python's bare `*`/`/` keyword-only/positional-only separators
# (`def f(a, *, b): ...` / `def f(a, /, b): ...`) surface as ordinary
# `Param` entries from `extractor._params_python` (kept for signature-
# display fidelity), but name no actual parameter and must not count
# toward a candidate's arity range -- excluded by name, since neither
# is a syntactically valid Python parameter name a real parameter
# could collide with.
_ARITY_SYNTAX_MARKER_NAMES = frozenset({"*", "/"})


def _is_receiver_param(param: Param, language: str) -> bool:
    """Whether a candidate's leading declared param is an implicit
    self/cls-shaped receiver for ``language``, not a real argument.

    Args:
        param: The candidate's first declared parameter.
        language: The candidate symbol's ``Symbol.language``.

    Returns:
        True when this param is the language's own implicit-receiver
        shape (Python ``self``/``cls``, Rust ``self_parameter`` in any
        of its ``self``/``&self``/``&mut self``/``mut self`` textual
        forms) and should be excluded from an arity computation for a
        receiver-qualified call.
    """
    if language == "python":
        return param.name in _PYTHON_RECEIVER_PARAM_NAMES
    if language == "rust":
        # The last word, not a strip-the-prefix: a lifetimed receiver
        # (``&'a self``, ``&'a mut self``) used to fall through as an
        # ordinary parameter, which put the method's arity one too
        # high and made ``_sole_candidate_match`` reject a correct
        # lone target (on zed:
        # ``syntax_map.layers(&buffer)`` against ``fn layers<'a>(&'a
        # self, buffer: ..)``). Rust reserves ``self`` for the
        # receiver, so a parameter whose name ends in it is one.
        return param.name.lstrip("&").split()[-1:] == ["self"]
    return False


def _param_arity(params: list[Param]) -> tuple[int, int | None]:
    """A declared parameter list's (min, max) plausible argument count.

    Args:
        params: A candidate's declared parameters (already stripped of
            any implicit receiver -- see ``_candidate_arity``).

    Returns:
        ``(min_count, max_count)``. ``max_count`` is ``None`` when any
        parameter is variadic (no upper bound on written arguments).
        A parameter with ``has_default=True`` lowers the minimum
        without affecting the maximum; a plain required parameter
        raises both. Python's bare ``*``/``/`` syntax-marker params
        are excluded entirely (see ``_ARITY_SYNTAX_MARKER_NAMES``), and so
        is a Go receiver (``Param.receiver``): it is never written as an
        argument.
    """
    relevant = [
        p
        for p in params
        if p.name not in _ARITY_SYNTAX_MARKER_NAMES and not p.receiver
    ]
    min_count = sum(
        1 for p in relevant if not p.has_default and not p.variadic
    )
    if any(p.variadic for p in relevant):
        return min_count, None
    return min_count, len(relevant)


def _candidate_arity(
    candidate: Symbol, call: _Referable
) -> tuple[int, int | None]:
    """``candidate``'s (min, max) arity range for ``call``.

    Strips the candidate's own leading receiver-shaped param (Python
    ``self``/``cls``, Rust ``self_parameter``) first whenever ``call``
    is receiver-qualified and the candidate's language is one of the
    two whose parser puts an implicit receiver in the declared param
    list at all -- see ``_IMPLICIT_RECEIVER_LANGUAGES``.

    Args:
        candidate: The sole remaining candidate symbol.
        call: The raw call/reference being resolved.

    Returns:
        The same ``(min_count, max_count)`` shape as ``_param_arity``.
    """
    params = candidate.params
    if (
        getattr(call, "receiver", None)
        and candidate.language in _IMPLICIT_RECEIVER_LANGUAGES
        and params
        and _is_receiver_param(params[0], candidate.language)
    ):
        params = params[1:]
    return _param_arity(params)


def _arity_plausible(
    candidate: Symbol,
    call: _Referable,
    index: dict[str, list[Symbol]],
) -> bool:
    """Whether ``call``'s written argument count fits ``candidate``.

    The safe default is ``True`` (never suppress) whenever
    ``call.arg_count`` carries no signal -- either because ``call`` is
    a ``RawHeritage`` (no such attribute at all, via ``getattr``'s
    default), a Tier-2/generic-grammar call (``arg_count`` stays
    ``None`` by construction -- see ``RawCall.arg_count``), or a
    Tier-1 args-capture miss. This mirrors this module's "report
    ambiguous rather than guess" philosophy: an uncomputable or
    missing arity signal must never itself become a new false-positive
    suppression.

    A C/C++ definition is read with the defaults its prototypes
    declare (``_declared``).

    Args:
        candidate: The sole remaining candidate symbol.
        call: The raw call/reference/heritage clause being resolved.
        index: The bare-name index, with the ``_CPP_DECLARED_KEY``
            entries.

    Returns:
        True when ``call.arg_count`` is unavailable, or falls within
        ``candidate``'s computed ``(min, max)`` arity range; False on
        a confirmed mismatch.
    """
    arg_count = getattr(call, "arg_count", None)
    if arg_count is None:
        return True
    min_count, max_count = _candidate_arity(_declared(candidate, index), call)
    if arg_count < min_count:
        return False
    return max_count is None or arg_count <= max_count


def _rust_ufcs_arity_fits(candidate: Symbol, call: _Referable) -> bool:
    """Whether a Rust path call's argument count fits ``candidate`` with
    its ``self`` passed as the first argument.

    ``_candidate_arity`` reads ``Type::name(..)`` as an associated
    function, dropping a method's ``self``. That is the common case and
    the reading that tells ``Store::update_global(cx, f)`` (an
    associated fn) from a same-named ``&self`` method. A sole candidate
    has no rival to tell apart, and a trait path passes ``self``
    explicitly: ``text::ToOffset::to_offset(&anchor, snapshot)`` is two
    arguments for ``to_offset(&self, snapshot)``.

    Args:
        candidate: The one remaining candidate.
        call: The raw call being resolved.

    Returns:
        True for a Rust ``::`` path call whose count fits the
        candidate's parameters, ``self`` included.
    """
    arg_count = getattr(call, "arg_count", None)
    params = candidate.params
    if (
        arg_count is None
        or candidate.language != "rust"
        or not getattr(call, "receiver", None)
        or _rust_is_dot_call(call)
        or not params
        or not _is_receiver_param(params[0], "rust")
    ):
        return False
    min_count, max_count = _param_arity(params)

    return min_count <= arg_count and (
        max_count is None or arg_count <= max_count
    )


class _Noise:
    """Sentinel: ``_pick_candidate`` determined this call is noise
    (``_is_noise_call`` fired), not a genuine multi-candidate collision
    -- distinguishes the two ``None``-shaped outcomes so the caller can
    bucket correctly (a noise-suppressed call
    with exactly one real candidate used to be recorded as ambiguous,
    identically to a real 2+-candidate collision, since both paths
    returned bare ``None``)."""


_NOISE = _Noise()


def _pick_candidate_ladder(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    file_imports: dict[str, Import],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    repo_stems: set[str] | None = None,
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
    *,
    noise_guard: bool = True,
) -> Symbol | _Noise | None:
    """Apply the resolution ladder; ``None`` means ambiguous.

    Shared by ``_resolve_call`` and ``_resolve_ref`` — ``call`` is
    either a ``RawCall`` or a ``RawRef``; both expose the same
    ``name``/``receiver`` fields this ladder reads.

    ``same_file`` is the pre-bucketed list of like-named symbols in the
    calling file, so the same-file and container steps avoid rescanning
    every repo-wide candidate for a common name.

    ``index`` is the full bare-name → symbols index, used only by
    ``_receiver_type_match`` to check whether a call's receiver names
    an in-repo type rather than a variable.

    ``repo_stems`` gates the built-in/global-name noise check (see
    ``_is_noise_call``) — ``_resolve_call`` and ``_resolve_one_heritage``
    both pass it (the latter's own candidates are pre-filtered to
    ``TYPE_KINDS``, so the check rarely fires there in practice, but it
    is reachable); ``_resolve_ref`` never does, so ``_resolve_ref``'s
    reference resolution (a separate table from ``calls_in``/fan-in,
    not affected by the bug this check targets) is left byte-for-byte
    unchanged.

    When the noise guard fires, this returns the ``_NOISE`` sentinel
    rather than ``None`` — distinct from "genuinely ambiguous, 2+ real
    candidates with no disambiguating signal" (a noise-suppressed call
    with exactly *one* real candidate was previously indistinguishable
    from a real ambiguous collision, since both returned bare ``None``,
    so every noise-suppressed call got recorded via
    ``_record_ambiguous`` — contradicting that function's own "2+
    candidates" docstring and inflating the ambiguous count on common
    built-in method names like ``trim``). Callers that pass a
    non-``None`` ``repo_stems`` must check for ``_NOISE`` before
    treating a non-``None`` return as a resolved ``Symbol``.

    ``noise_guard=False`` skips that check: the caller already narrowed
    the candidates to a typed receiver's own members, so the name is
    evidence enough (``_walk_skips_noise_guard``). It also lifts
    ``_java_overloads_by_count``'s JDK-name guard, for the same reason.

    ``raw_imports``, when given, is the calling file's full (undeduped)
    import list — passed only for whole-file-include languages
    (C/C++), and used by ``_import_match``'s fallback step. See
    ``_WHOLE_FILE_IMPORT_LANGUAGES``.

    ``crate_roots``, when given, is the repo-wide Rust crate-name to
    every matching crate-root-directory index
    (``_rust_crate_roots_index_all``), used by ``_import_match``'s
    crate-aware fallback step (see ``_rust_crate_hint_matches``) to
    resolve a crate-root re-exported Rust trait/type against a
    same-named repo-wide collision that its own file-stem can't reach.
    Currently only threaded in by ``resolve_heritage()`` (the
    ``query subtypes``/heritage-resolution path);
    ``resolve()``'s call/ref resolution path leaves this ``None``.

    ``tiebreak_hits``, when given, is a mutable single-element counter
    passed straight through to ``_import_match`` -- incremented
    whenever a crate-root collision is broken by preferring the one
    candidate whose crate root doesn't look like a test-fixture/vendor
    stand-in. Same threading scope as ``crate_roots``: only
    ``resolve_heritage()`` ever passes a live counter.

    Before any of the above runs, ``candidates`` is narrowed to those
    matching the call site's own language, or failing that its
    language *family* (see ``_language_filtered`` and
    ``_LANGUAGE_FAMILIES``) — a same-bare-name candidate in a language
    that can never legitimately be the target is removed before it
    gets a chance to win one of the later, weaker heuristics. The
    callers (``_resolve_call``/``_resolve_ref``/
    ``_resolve_one_heritage``) already pass a filtered list and count
    an empty one external before getting here; filtering again is a
    no-op for them and keeps the ladder safe for any other caller.
    ``same_file`` needs no equivalent filtering: every symbol in it is
    already, by construction, in the same file (and therefore the
    same language) as the call site.
    """
    candidates = _without_own_constructors(
        _language_filtered(call, candidates)
    )
    same_file = _without_own_constructors(same_file)
    candidates, same_file, shape_narrowed = _rust_shape_narrowed_candidates(
        call, candidates, same_file, index, file_imports, repo_stems, caller
    )
    if shape_narrowed and not candidates:
        return _NOISE if repo_stems is not None else None

    structural = _structural_match(
        call, candidates, same_file, caller, index, file_imports
    )
    if structural is not None:
        return structural

    if len(same_file) == 1:
        only = same_file[0]
        if caller is None or only.id != caller.id:
            return _name_only_pick(call, only, index, file_imports, repo_stems)
        # same_file's sole match is the caller's own symbol -- a
        # coincidental bare-name collision between the call and its
        # own enclosing symbol, not a genuine same-file target (a
        # real self/this-qualified recursive call is already handled
        # earlier, by _container_match). Fall through instead of
        # "resolving" a call to itself and having _add_edge's self-
        # recursion filter silently discard it -- give the later
        # ladder steps (import hints, in particular) a chance to find
        # the real target.

    hinted = _import_match(
        call,
        candidates,
        file_imports,
        raw_imports,
        crate_roots,
        tiebreak_hits,
        repo_stems,
    )
    if hinted is not None:
        return hinted

    if (
        noise_guard
        and repo_stems is not None
        and _is_noise_call(call, file_imports, repo_stems)
    ):
        return _NOISE

    candidates = _java_overloads_by_count(
        call, candidates, index, repo_stems, typed_receiver=not noise_guard
    )
    if not isinstance(candidates, list):
        return candidates

    if len(candidates) == 1:
        sole = _sole_candidate_match(
            call, candidates[0], repo_stems is not None, index, file_imports
        )
        return _name_only_pick(call, sole, index, file_imports, repo_stems)

    return _name_only_pick(
        call,
        _last_resort_match(call, candidates),
        index,
        file_imports,
        repo_stems,
    )


def _pick_candidate(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    file_imports: dict[str, Import],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    repo_stems: set[str] | None = None,
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
    *,
    noise_guard: bool = True,
) -> Symbol | _Noise | None:
    """Pick a candidate, then let Java's package scope settle a tie.

    ``_pick_candidate_retried`` runs the ladder. When it can't decide,
    a Java construction or reference may still name its own package's
    type (``_java_same_package_type``). See ``_pick_candidate_vetoed``
    for every parameter.
    """
    picked = _pick_candidate_retried(
        call,
        candidates,
        same_file,
        file_imports,
        caller,
        index,
        repo_stems,
        raw_imports,
        crate_roots,
        tiebreak_hits,
        noise_guard=noise_guard,
    )
    if picked is not None:
        return picked

    return _java_same_package_type(call, candidates, file_imports)


def _java_same_package_type(
    call: _Referable,
    candidates: list[Symbol],
    file_imports: dict[str, Import],
) -> Symbol | None:
    """The one top-level type a Java ``new X(..)`` or reference names
    through its own package, when the ladder left it undecided.

    A simple type name in Java is, in order, a type in scope from the
    enclosing classes, a single-type import, a type in the file's own
    package, then an on-demand import (JLS 6.4.1, 7.5). No rung read
    the third, so spring-boot's duplicated module copies (the ``jdbc``
    and ``r2dbc`` ``MySqlEnvironment``, two ``JSONException``) left
    785 constructions ambiguous between a type in the caller's package
    and one elsewhere. Only a tie is settled: no pick the ladder makes
    contradicts the rule, so a rung would decide nothing more. An
    import of the name means the import rung already had its say.

    Args:
        call: The raw call or reference.
        candidates: The candidates the ladder was given.
        file_imports: The file's bound import names.

    Returns:
        The type, or ``None`` when the call isn't a Java construction
        or reference, its file has no package dekko can read, or not
        exactly one top-level Java type of the name is in its package.
    """
    if not call.path.endswith(".java") or call.name in file_imports:
        return None
    construction = (
        isinstance(call, RawCall)
        and call.receiver is None
        and call.text.startswith("new ")
    )
    if not (construction or isinstance(call, RawRef)):
        return None
    package = jvm_package_dir(call.path)
    if package is None:
        return None
    types = [
        c
        for c in candidates
        if c.kind in TYPE_KINDS
        and c.language == "java"
        and "." not in c.qualname
        and jvm_package_dir(c.path) == package
    ]

    return types[0] if len(types) == 1 else None


def _java_member_type(
    call: RawCall | RawRef, caller: Symbol | None, ctx: "_WalkCtx"
) -> Symbol | None:
    """The type a Java ``new X(..)`` or ``X::new`` names through its
    enclosing classes, when one of them settles it.

    Java looks a simple type name up in the enclosing classes first,
    innermost out, before any import or the package (JLS 6.4.1,
    8.5). At each level ``T`` (``_java_scope_levels``): a member type
    ``X`` that ``T`` declares is the type; else one that exactly one
    in-repo supertype declares (an interface's nested record,
    inherited); else, when ``T`` has a supertype outside the repo
    (which may declare an ``X`` dekko can't see), the search stops;
    else ``T`` itself when it is called ``X`` (a record's own name in
    its field initializer); else the next level out. ``new
    Outer.Inner(..)`` is written through its scope and left to the
    written-path rung.

    Args:
        call: The raw call or reference.
        caller: Its enclosing symbol.
        ctx: The repo-wide tables.

    Returns:
        The type, or ``None`` when the call isn't a Java simple-name
        construction or constructor reference, sits in an anonymous
        class body, or no level settles it (the ladder decides).
    """
    if (
        caller is None
        or call.anonymous
        or not call.path.endswith(".java")
        or not _java_names_simple_type(call)
    ):
        return None
    found, _ = _java_scope_type(call.name, caller, ctx, stop_at_open=True)

    return found


def _java_scope_type(
    name: str, caller: Symbol, ctx: "_WalkCtx", *, stop_at_open: bool
) -> tuple[Symbol | None, bool]:
    """The type a Java simple name means through ``caller``'s enclosing
    classes, and whether the search stopped unsettled.

    At each level, innermost out (``_java_scope_levels``): a member type
    ``name`` the level declares; else one exactly one in-repo supertype
    declares; else the level itself when it is called ``name``. Two or
    more at a level stop the search, and so does a supertype outside
    the repo when ``stop_at_open`` is set (it may declare a ``name``
    dekko can't see).

    Returns:
        ``(type, False)`` when a level settles it, ``(None, True)`` when
        the search stopped, ``(None, False)`` when no level names it.
    """
    for level in _java_scope_levels(caller, ctx) or ():
        own = _java_member_types(level, name, ctx)
        if len(own) == 1:
            return own[0], False
        supers, is_open = _java_scope_supertypes(level, ctx)
        inherited = [
            m for s in supers for m in _java_member_types(s, name, ctx)
        ]
        if len(inherited) == 1:
            return inherited[0], False
        if own or inherited or (is_open and stop_at_open):
            return None, True
        if level.name == name:
            return level, False

    return None, False


def _java_names_simple_type(call: RawCall | RawRef) -> bool:
    """A ``new X(..)`` with no ``.`` before its type arguments, or an
    ``X::new`` reference (its name is the type's)."""
    if isinstance(call, RawRef):
        return call.name[:1].isupper()
    if call.receiver is not None or not call.text.startswith("new "):
        return False

    return "." not in call.text[4:].split("<", 1)[0]


def _java_scope_levels(
    caller: Symbol, ctx: "_WalkCtx"
) -> tuple[Symbol, ...] | None:
    """The Java types enclosing ``caller``, innermost first (memoized).

    The caller itself when it is a type (a field initializer or an
    initializer block), else the type its qualname sits in, then each
    type further out. ``None`` when a level isn't a type symbol in the
    caller's file, which leaves every call there to the ladder.
    """
    if caller.id not in _SCOPE_LEVELS:
        _SCOPE_LEVELS[caller.id] = _java_scope_levels_uncached(caller, ctx)
    return _SCOPE_LEVELS[caller.id]


def _java_scope_levels_uncached(
    caller: Symbol, ctx: "_WalkCtx"
) -> tuple[Symbol, ...] | None:
    """``_java_scope_levels`` without the memo."""
    if caller.kind in TYPE_KINDS:
        inner: Symbol | None = caller
    else:
        inner = _java_type_at(
            caller.path, caller.qualname.rpartition(".")[0], ctx
        )
    if inner is None:
        return None
    chain = [inner]
    parts = inner.qualname.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        outer = _java_type_at(inner.path, ".".join(parts[:cut]), ctx)
        if outer is None:
            return None
        chain.append(outer)

    return tuple(chain)


def _java_type_at(path: str, qualname: str, ctx: "_WalkCtx") -> Symbol | None:
    """The type symbol ``qualname`` names in ``path``, if any."""
    name = qualname.rpartition(".")[2]
    return next(
        (
            s
            for s in ctx.by_name_path.get((name, path), ())
            if s.kind in TYPE_KINDS and s.qualname == qualname
        ),
        None,
    )


def _java_member_types(
    owner: Symbol, name: str, ctx: "_WalkCtx"
) -> list[Symbol]:
    """The types ``owner`` declares as its member called ``name``."""
    qualname = f"{owner.qualname}.{name}"
    return [
        s
        for s in ctx.by_name_path.get((name, owner.path), ())
        if s.kind in TYPE_KINDS and s.qualname == qualname
    ]


def _java_scope_supertypes(
    owner: Symbol, ctx: "_WalkCtx"
) -> tuple[tuple[Symbol, ...], bool]:
    """``owner``'s in-repo Java supertypes, nearest first, and whether
    any supertype is outside the repo (memoized).

    Followed ``_WALK_SUPER_DEPTH`` levels up, each clause read as the
    receiver walk reads it (``_walk_supertype``). A clause that names no
    in-repo Java type makes ``owner`` open: what it inherits from there
    can't be seen.
    """
    hit = _SCOPE_SUPERS.get(owner.id)
    if hit is None:
        hit = _java_scope_supertypes_uncached(owner, ctx)
        _SCOPE_SUPERS[owner.id] = hit
    return hit


def _java_scope_supertypes_uncached(
    owner: Symbol, ctx: "_WalkCtx"
) -> tuple[tuple[Symbol, ...], bool]:
    """``_java_scope_supertypes`` without the memo."""
    found: list[Symbol] = []
    is_open = False
    seen = {owner.id}
    level = [owner]
    for _ in range(_WALK_SUPER_DEPTH):
        nxt: list[Symbol] = []
        for sub in level:
            for stand_in in ctx.index.get(_SUPERS_KEY + sub.id, []):
                read = [
                    s
                    for s in _walk_supertype(stand_in, sub, ctx)
                    if s.language == "java"
                ]
                is_open = is_open or not read
                for s in read:
                    if s.id not in seen:
                        seen.add(s.id)
                        nxt.append(s)
        if not nxt:
            break
        found.extend(nxt)
        level = nxt

    return tuple(found), is_open


# Methods every Java class has, and every enum, without declaring them.
_JAVA_OBJECT_METHODS = frozenset(
    {
        "equals",
        "hashCode",
        "toString",
        "getClass",
        "notify",
        "notifyAll",
        "wait",
        "clone",
        "finalize",
    }
)
_JAVA_ENUM_METHODS = frozenset(
    {
        "name",
        "ordinal",
        "compareTo",
        "getDeclaringClass",
        "valueOf",
        "values",
        "describeConstable",
    }
)


def _java_scope_verdict(
    call: RawCall,
    caller: Symbol | None,
    candidates: list[Symbol],
    same_file: list[Symbol],
    ctx: "_WalkCtx",
) -> tuple[Symbol | None, list[Symbol], list[Symbol]]:
    """The method a bare Java call ``m(..)`` names through its
    enclosing classes, when one of them settles it.

    Java searches the enclosing classes innermost out and stops at the
    first one with a member method called ``m``, declared or inherited
    (JLS 15.12.1); overload resolution then runs among that class's
    methods only. No rung read this: a bare call was settled only when
    its file held one symbol of the name, so ``test(value)`` in a class
    whose nested class also declares ``test`` went to the noise guard
    (a JS test global), and a test's call to a helper its base class
    declares tied with every same-named method in the repo. On
    spring-boot, 3,247 sites. At each level (``_java_scope_levels``)
    the methods called ``m`` it declares or its in-repo supertypes do
    (``_java_scope_methods``) are counted (``_java_call_excludes``):
    one fit is the target, several go to the ladder as the only
    candidates, none leaves the call to the ladder. A level with no
    such method moves the search out, unless it may have one dekko
    can't see (``_java_scope_may_hide``).

    One exception: on a level with a supertype outside the repo, a
    lone fit that is the caller itself is not taken. ``write(buf)``
    inside ``write(int b)`` of a class extending ``OutputStream``
    means ``OutputStream.write(byte[])``.

    Args:
        call: The raw call.
        caller: Its enclosing symbol.
        candidates: The ladder's candidates so far.
        same_file: Those in the call's file.
        ctx: The repo-wide tables.

    Returns:
        ``(target, candidates, same_file)``: the target, or ``None``
        with the candidates narrowed to the level's fits (or unchanged)
        for the ladder to decide.
    """
    unchanged = None, candidates, same_file
    if (
        caller is None
        or call.anonymous
        or call.receiver is not None
        or call.text.startswith("new ")
        or not call.path.endswith(".java")
    ):
        return unchanged
    for level in _java_scope_levels(caller, ctx) or ():
        members, is_open = _java_scope_methods(level, call, ctx)
        if not members:
            if _java_scope_may_hide(level, call, is_open):
                return unchanged
            continue
        fits = [m for m in members if not _java_call_excludes(call, m)]
        if len(fits) == 1 and not (is_open and fits[0].id == caller.id):
            return fits[0], candidates, same_file
        if len(fits) < 2:
            return unchanged
        ids = {m.id for m in fits}
        return None, fits, [s for s in same_file if s.id in ids]

    return unchanged


def _java_scope_methods(
    level: Symbol, call: RawCall, ctx: "_WalkCtx"
) -> tuple[list[Symbol], bool]:
    """The methods called ``call.name`` that ``level`` declares or
    inherits from an in-repo supertype the call's file can reach, and
    whether ``level`` has a supertype outside the repo."""
    supers, is_open = _java_scope_supertypes(level, ctx)
    inherited = [
        m
        for s in supers
        for m in _walk_own_members(s, call.name, ctx)
        if not jvm_unreachable(call.path, m)
    ]

    return _walk_own_members(level, call.name, ctx) + inherited, is_open


def _java_out_of_scope(
    call: RawCall,
    caller: Symbol | None,
    target: Symbol,
    file_imports: dict[str, Import],
    ctx: "_WalkCtx",
) -> bool:
    """Whether a bare Java call's pick is a method it can't name.

    A bare ``m(..)`` reaches a method two ways: a member of an
    enclosing class, declared or inherited, or a static import. The
    name-only rungs needed neither, so one same-named method anywhere
    was enough: ``getProject()`` in a Gradle task (``DefaultTask``'s)
    landed on an unrelated build class's ``getProject``, and a record's
    own accessor ``minor()`` on another type's ``minor``. A pick that no
    level has (``_java_scope_methods``, every level, past an open one)
    and no import binds is outside the repo. The import test is loose:
    the target's name, or the simple name of any type its qualname runs
    through (``import static a.B.*`` is recorded as an import of
    ``B``).

    Not judged: a call in an anonymous class body, a caller whose
    levels can't be read, and one where some level's supertype clause
    names an in-repo JVM type but read to no Java one
    (``_java_scope_unread``), since the method may be inherited through
    it.

    Args:
        call: The raw call.
        caller: Its enclosing symbol.
        target: The ladder's pick.
        file_imports: The call's file's bound import names.
        ctx: The repo-wide tables.

    Returns:
        True when the call should be counted external.
    """
    if (
        caller is None
        or call.anonymous
        or call.receiver is not None
        or call.text.startswith("new ")
        or not call.path.endswith(".java")
        or target.language != "java"
    ):
        return False
    levels = _java_scope_levels(caller, ctx)
    if not levels or any(_java_scope_unread(t, ctx) for t in levels):
        return False
    if any(
        m.id == target.id
        for level in levels
        for m in _java_scope_methods(level, call, ctx)[0]
    ):
        return False
    owners = target.qualname.split(".")[:-1]

    return target.name not in file_imports and not any(
        owner in file_imports for owner in owners
    )


def _java_scope_unread(owner: Symbol, ctx: "_WalkCtx") -> bool:
    """Whether a supertype clause of ``owner`` or of one of its in-repo
    supertypes names an in-repo JVM type but read to no Java one
    (memoized).

    The scope walk reads Java supertypes only, so a Java class
    extending the repo's Kotlin class inherits methods it can't see;
    and an import naming an outside package, or a nested path that
    didn't resolve, may still mean a type in the repo.
    """
    hit = _SCOPE_UNREAD.get(owner.id)
    if hit is None:
        hit = any(
            not _java_supertype_read(stand_in, sub, ctx)
            and _jvm_type_named(stand_in.name, ctx)
            for sub in (owner, *_java_scope_supertypes(owner, ctx)[0])
            for stand_in in ctx.index.get(_SUPERS_KEY + sub.id, [])
        )
        _SCOPE_UNREAD[owner.id] = hit
    return hit


def _java_supertype_read(
    stand_in: Symbol, sub: Symbol, ctx: "_WalkCtx"
) -> bool:
    """Whether one supertype clause reads to an in-repo Java type."""
    return any(
        s.language == "java" for s in _walk_supertype(stand_in, sub, ctx)
    )


def _jvm_type_named(name: str, ctx: "_WalkCtx") -> bool:
    """Whether some in-repo Java or Kotlin type is called ``name``."""
    return any(
        s.kind in TYPE_KINDS and s.language in _JVM_TYPE_LANGUAGES
        for s in ctx.index.get(name, ())
    )


def _java_scope_may_hide(level: Symbol, call: RawCall, is_open: bool) -> bool:
    """Whether ``level`` may have a method ``call`` names that dekko
    has no symbol for: one inherited from outside the repo, one of
    ``Object``'s or an enum's, or a record component's accessor."""
    if is_open or call.name in _JAVA_OBJECT_METHODS:
        return True
    if level.kind == "enum" and call.name in _JAVA_ENUM_METHODS:
        return True

    return level.kind == "record" and call.arg_count == 0


def _pick_candidate_retried(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    file_imports: dict[str, Import],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    repo_stems: set[str] | None = None,
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
    *,
    noise_guard: bool = True,
) -> Symbol | _Noise | None:
    """Pick a candidate, skipping a pick the call can't mean.

    See ``_pick_candidate_vetoed`` for the ladder's own vetoes and
    every parameter. A pick ``_rust_call_excludes`` or
    ``_python_call_excludes`` rules out (a shape or an argument count
    the language has no syntax for), or one the site can't reach under
    JVM access rules (``jvm_unreachable``), is taken out of
    ``candidates`` and ``same_file`` and the ladder runs again, so a
    wrapper's ``self.inner.set(a)`` reaches the wrapped type's
    one-argument ``set`` instead of stopping at the wrapper's own
    two-argument one. A Java pick whose count it can't take
    (``_java_call_excludes``) is retried the same way. Only a candidate
    the ladder actually picked is removed: a call that is ambiguous
    among possible candidates stays ambiguous, and each new pick is
    held to the same rule. A call with nothing left is noise, and so is
    a Rust path to a known type whose own member was ruled out
    (``_rust_own_member_ruled_out``) and an ambiguous Java call no
    candidate can answer (``_java_unanswerable``).
    """
    excluded: set[str] = set()
    while True:
        picked = _pick_candidate_vetoed(
            call,
            candidates,
            same_file,
            file_imports,
            caller,
            index,
            repo_stems,
            raw_imports,
            crate_roots,
            tiebreak_hits,
            noise_guard=noise_guard,
        )
        if picked is None and _java_unanswerable(call, candidates):
            return _NOISE if repo_stems is not None else None
        if not isinstance(picked, Symbol) or not (
            _rust_call_excludes(call, picked, index)
            or _python_call_excludes(call, picked, file_imports)
            or jvm_unreachable(call.path, picked)
            or _ts_private_unreachable(call, picked)
            or _java_call_excludes(call, picked)
        ):
            return picked
        if picked.id in excluded or _rust_own_member_ruled_out(
            call, picked, index, file_imports
        ):
            # A path to a known type had its own member ruled out:
            # Rust takes an inherent member over a trait's, so a rerun
            # could only guess, and there is no second guess. And the
            # ladder can answer with a symbol from outside both lists;
            # dropping it again would never end.
            return _NOISE if repo_stems is not None else None
        excluded.add(picked.id)
        candidates = [c for c in candidates if c.id != picked.id]
        same_file = [c for c in same_file if c.id != picked.id]
        if not candidates:
            return _NOISE if repo_stems is not None else None


def _rust_call_excludes(
    call: _Referable, candidate: Symbol, index: dict[str, list[Symbol]]
) -> bool:
    """Whether a Rust call can't mean ``candidate``: its shape or
    argument count rules it out (``_rust_call_shape_excludes``), or it
    is a dot-call into a crate the caller's crate doesn't depend on
    (``_rust_crate_unreachable``).

    Args:
        call: The raw call or reference being resolved.
        candidate: The symbol the ladder picked, or one an ambiguous
            row keeps.
        index: Bare symbol name to every symbol sharing it, with the
            crate tables under ``_RUST_REACH_KEY``.

    Returns:
        True for a ``RawCall`` in a ``.rs`` file and a Rust symbol it
        can't mean.
    """
    if (
        not isinstance(call, RawCall)
        or not call.path.endswith(".rs")
        or candidate.language != "rust"
    ):
        return False

    return _rust_call_shape_excludes(
        call, candidate
    ) or _rust_crate_unreachable(call, candidate, index)


def _rust_none_reachable(
    call: RawCall, candidates: list[Symbol], index: dict[str, list[Symbol]]
) -> bool:
    """Whether a Rust dot-call the ladder left ambiguous can reach none
    of its candidates (``_rust_crate_unreachable``).

    The ladder's veto drops a pick into an unreachable crate, but a tie
    among such candidates never becomes a pick. On rust-book, where
    every listing is its own package, ``stream.write_all(..)`` on a
    ``TcpStream`` was disclosed among two other listings'
    ``Write.write_all``; on zed, ``.context(..)`` on an ``anyhow``
    result among crates the caller doesn't depend on. Such a call is
    outside the repo. A row with one reachable candidate is left as it
    is: the ladder already declined that one. Runs on the ambiguous
    path only, and stops at the first reachable candidate.
    """
    if not (call.path.endswith(".rs") and _rust_is_dot_call(call)):
        return False

    return all(
        c.language == "rust" and _rust_crate_unreachable(call, c, index)
        for c in candidates
    )


def _rust_call_shape_excludes(call: RawCall, candidate: Symbol) -> bool:
    """Whether a Rust call's shape or argument count rules out
    ``candidate``.

    Rust has no overloads, default arguments or optional parameters,
    and writes ``self`` exactly when a method is called as a path
    (``Type::method(obj, x)``), so a count that doesn't fit is code
    that doesn't compile, not a guess. On zed, 6,039 sites picked such
    a target: zero-argument ``x.clone()`` on ``Editor.clone(&self,
    window, cx)``, ``a.min(b)`` on an associated ``fn min(a, b)``,
    ``drop(x)`` on ``Terminal.drop(&mut self)``, ``zlog::init_test()``
    on the same file's ``init_test(cx)``.

    - A dot-call ``recv.name(..)`` needs a ``self`` parameter, and
      writes every other parameter.
    - A bare call ``name(..)`` can't reach a ``method`` (anything in an
      ``impl`` or trait, with or without ``self``) or anything taking
      ``self``, and writes every parameter.
    - A path call ``a::name(..)`` writes every parameter, ``self``
      included.

    ``_candidate_arity`` strips ``self`` for any receiver, which is
    wrong for a path call, but it is left alone: counting ``self``
    there let the sole-candidate rung's trait-default allowance take
    ``AppContext.new(&mut self, build)`` for an outside type's
    ``Foo::new(a, b)``. The path count is read here only.

    Args:
        call: The Rust call being resolved.
        candidate: A Rust symbol it might mean.

    Returns:
        True for a function or method the call can't mean. A call
        whose arguments the extractor couldn't count (``arg_count is
        None``) is judged by shape only.
    """
    if candidate.kind not in ("function", "method"):
        return False
    params = candidate.params
    has_self = _rust_has_self(candidate)
    if _rust_is_dot_call(call):
        if not has_self:
            return True
        params = params[1:]
    elif not call.receiver and (candidate.kind == "method" or has_self):
        # ``has_self`` too: an ``impl`` inside a function body is
        # extracted as plain functions.
        return True

    if call.arg_count is None:
        return False

    min_count, max_count = _param_arity(params)
    if call.arg_count < min_count:
        return True

    return max_count is not None and call.arg_count > max_count


class _RustReachMemo:
    """Per-index lookups for ``_rust_crate_unreachable``: each path's
    crate directory and each crate's reach as a set. Tied to the
    ``_RUST_MANIFEST_KEY`` list it was filled from, so an index built
    later starts it over.

    Attributes:
        manifests: The stand-in list the lookups were read against.
        crate_of: File path to its crate directory, ``None`` for a path
            under no crate.
        reach: Crate directory to the crate directories it reaches.
    """

    def __init__(self) -> None:
        self.manifests: list[Symbol] | None = None
        self.crate_of: dict[str, str | None] = {}
        self.reach: dict[str, frozenset[str] | None] = {}

    def bind(self, manifests: list[Symbol]) -> None:
        """Start over unless the lookups were read against
        ``manifests``."""
        if self.manifests is not manifests:
            self.manifests = manifests
            self.crate_of = {}
            self.reach = {}


_RUST_REACH_MEMO = _RustReachMemo()


def _rust_crate_of(path: str, manifests: list[Symbol]) -> str | None:
    """The directory of the nearest crate manifest above ``path``
    (``manifests`` is deepest first), ``None`` under no crate."""
    memo = _RUST_REACH_MEMO.crate_of
    if path not in memo:
        memo[path] = next(
            (m.path for m in manifests if path.startswith(m.path + "/")),
            None,
        )

    return memo[path]


def _rust_crate_reach(
    where: str, index: dict[str, list[Symbol]]
) -> frozenset[str] | None:
    """The crate directories the crate at ``where`` reaches, ``None``
    when the index has no entry for it."""
    memo = _RUST_REACH_MEMO.reach
    if where not in memo:
        stand_ins = index.get(_RUST_REACH_KEY + where)
        memo[where] = (
            frozenset(s.path for s in stand_ins) if stand_ins else None
        )

    return memo[where]


def _rust_crate_unreachable(
    call: RawCall, candidate: Symbol, index: dict[str, list[Symbol]]
) -> bool:
    """Whether a Rust dot-call's candidate lives in a crate the
    caller's crate doesn't depend on, directly or not.

    A value of a type can only exist in a crate whose dependency graph
    contains the type's crate, so such a pick is never right. On zed,
    the ``http`` crate's ``Request::builder().header(..)`` chains landed
    on ``extension_api``'s ``HttpRequestBuilder.header`` from crates
    that don't depend on it, and ``ExitStatus::code()`` on
    ``anthropic``'s ``ApiError.code``. A file's crate is its nearest
    manifest (a crate's ``tests/`` and ``benches/`` belong to it). A
    path or bare call isn't judged (``use`` and crate paths already
    narrow those), nor is a file under no crate.

    Args:
        call: The Rust call being resolved.
        candidate: A Rust symbol it might mean.
        index: The symbol index, with the crate tables.

    Returns:
        True when both files belong to crates and the caller's can't
        reach the candidate's.
    """
    if not _rust_is_dot_call(call):
        return False
    manifests = index.get(_RUST_MANIFEST_KEY)
    if not manifests:
        return False
    _RUST_REACH_MEMO.bind(manifests)
    here = _rust_crate_of(call.path, manifests)
    there = _rust_crate_of(candidate.path, manifests)
    if here is None or there is None or here == there:
        return False
    reach = _rust_crate_reach(here, index)

    return reach is not None and there not in reach


def _rust_own_member_ruled_out(
    call: _Referable,
    picked: Symbol,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import],
) -> bool:
    """Whether ``_rust_call_excludes`` just ruled out the own member of
    the in-repo type a Rust ``Type::name`` call names as written.

    Rust takes an inherent member over a trait's, so when the type's
    own ``new`` can't take the call, the count is what's off
    (``AnyEntity::new(.., #[cfg(..)] x, ..)``), not the choice of
    ``new``; retrying hands the call to a trait's same-named method.
    A ruled-out pick of some other type's member is still retried: on
    zed, ``lsp::LanguageServerId::from_proto(id)`` first took the
    calling file's ``LspCommand.from_proto`` and reached its own
    ``from_proto`` on the rerun. An alias or a renaming ``use`` is
    left to the retry too.

    Args:
        call: The raw call or reference being resolved.
        picked: The pick ``_rust_call_excludes`` ruled out.
        index: Bare symbol name to every symbol sharing it.
        file_imports: The calling file's import bindings by local name.

    Returns:
        True for a ``RawCall`` path to an in-repo type and a pick that
        is that type's member.
    """
    if not isinstance(call, RawCall):
        return False
    owner = _rust_type_path_receiver(call, index)

    return (
        owner is not None
        and _container_name(picked) == owner
        and _rust_alias_target(call, index) is None
        and _rust_rename_target(call, index, file_imports) is None
    )


def _rust_foreign_member(
    call: _Referable,
    picked: Symbol,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import],
) -> bool:
    """Whether a Rust ``Type::name`` call took another type's member.

    A ``Type::name`` path reaches a member of ``Type`` (read through an
    alias or a renaming ``use``: ``TextBuffer::new`` is ``Buffer.new``)
    or a default method of a trait it implements. A name-only rung
    knows none of that: on zed it took ``String::from("..")`` to the
    calling file's ``impl From<anyhow::Error> for ThreadError`` (an
    in-repo ``impl From<X> for String`` keeps ``String`` from counting
    as an unknown type) and ``T::enabled_for_staff()`` to a test's
    ``DemoFlag``. An associated-type path (``T::Output::new``) is left
    to the ladder, see ``_rust_unknown_type_path``.

    Args:
        call: The raw call being resolved.
        picked: What a name-only rung picked.
        index: Bare symbol name to every symbol sharing it.
        file_imports: The calling file's import bindings by local name.

    Returns:
        True for a Rust ``RawCall`` path whose pick is a Rust symbol
        owned by neither the path's type nor a trait.
    """
    if (
        not isinstance(call, RawCall)
        or picked.language != "rust"
        or _rust_is_associated_type_path(call)
    ):
        return False
    written = _rust_type_path_last_segment(call)
    if written is None:
        return False
    owner = (
        _rust_alias_target(call, index)
        or _rust_rename_target(call, index, file_imports)
        or written
    )
    container = _container_name(picked)
    if container == owner:
        return False

    return container is None or not any(
        sym.kind == "trait" for sym in index.get(container, ())
    )


def _name_only_pick(
    call: _Referable,
    picked: Symbol | _Noise | None,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import],
    repo_stems: set[str] | None,
) -> Symbol | _Noise | None:
    """``picked`` from a name-only rung, unless the call rules it out.

    The same-file, sole-candidate and last-resort rungs pick by name
    alone, so a pick there gets ``_rust_foreign_member``'s test: a
    member of another type is noise, not a retry, since any second
    guess is just as blind.
    """
    if isinstance(picked, Symbol) and _rust_foreign_member(
        call, picked, index, file_imports
    ):
        return _NOISE if repo_stems is not None else None

    return picked


def _python_call_excludes(
    call: _Referable, candidate: Symbol, file_imports: dict[str, Import]
) -> bool:
    """Whether a Python call's shape rules out ``candidate``.

    - A bare call ``name(..)`` can't reach anything taking ``self`` or
      ``cls``: that needs an instance or a class in front of it. On
      tensorflow, 2,818 bare calls landed on one, ``list(x)`` on
      ``Registry.list(self)`` and ``enumerate(..)`` on
      ``DatasetV2.enumerate`` among them, because ``_candidate_arity``
      strips ``self`` only for a receiver call and a one-argument bare
      call then fits. The first parameter is the test, not the kind: a
      function nested in a method is extracted as a method of the class
      with no ``self``, and a bare call reaches it.
    - A receiver call ``x.name(..)`` reaches a top-level function only
      when ``x`` is a module, which in Python means an import binding of
      the file (a rebind of one included), and an import never binds the
      file's own function. On tensorflow, 518 calls such as
      ``constant_op.constant(..)`` took the calling file's own
      ``constant`` at the same-file rung, and ``layer.count_params()``
      took a top-level ``count_params`` through a local. Dropping the
      pick lets the import rung answer for the first kind.

    Args:
        call: The raw call or reference being resolved.
        candidate: The symbol the ladder picked.
        file_imports: The calling file's import bindings by local name.

    Returns:
        True for a ``RawCall`` in a Python file and a Python function
        or method its shape can't mean.
    """
    if (
        not isinstance(call, RawCall)
        or not call.path.endswith(_PY_EXTENSIONS)
        or candidate.language != "python"
        or candidate.kind not in ("function", "method")
    ):
        return False
    if _written_bare(call):
        # A method only: a plain function may name its first parameter
        # ``cls`` for a class it is handed.
        params = candidate.params
        return (
            candidate.kind == "method"
            and bool(params)
            and _is_receiver_param(params[0], "python")
        )
    if candidate.kind != "function" or not call.receiver:
        return False
    head = _PATH_SPLIT.split(call.receiver)[0]
    if head in _SELF_RECEIVERS:
        return False

    return head not in file_imports or candidate.path == call.path


def _ts_private_unreachable(call: _Referable, candidate: Symbol) -> bool:
    """Whether a TS ``private`` method is out of a call's reach.

    TypeScript rejects a call to a ``private`` member from outside its
    class, yet the sole-candidate rung handed ``request.reject(..)`` on
    an untyped local to the repo's one ``private reject``. Only a call
    from another non-test file through a local receiver is cut: a test
    reaches privates through ``as any``, and a callback bag's property
    (``ctx.publish``) is often wired to the private method it calls.
    """
    return (
        candidate.visibility == "private"
        and candidate.language in ("typescript", "tsx")
        and getattr(call, "bound", None) == "local"
        and call.path != candidate.path
        and not is_test_path(call.path)
    )


def jvm_unreachable(site_path: str, candidate: Symbol) -> bool:
    """Whether JVM access rules keep a site from naming ``candidate``.

    A private method or constructor (``Symbol.visibility``, already
    narrowed by its enclosing types) is reachable from its own file
    only, a package-private Java one from its own package only. The
    name-only rungs took them from anywhere: on spring-boot, AssertJ's
    ``assertThat(x).extracting("a")`` landed on the one in-repo
    ``extracting``, a private test helper, from 494 callers. Counting access
    took 1,541 such pairs off spring-boot, and every one read was an
    external API's method. A file with no JVM source root has no
    package dekko can read, so the package rule leaves it alone.

    Args:
        site_path: The file the call or reference is written in.
        candidate: The symbol a pick would land on.

    Returns:
        True for a JVM site that can't reach ``candidate``.
    """
    visibility = candidate.visibility
    if visibility is None or not site_path.endswith(_JVM_EXTENSIONS):
        return False
    if visibility == "private":
        return site_path != candidate.path
    if visibility != "package" or candidate.language != "java":
        return False
    site_package = jvm_package_dir(site_path)
    own_package = jvm_package_dir(candidate.path)
    return (
        site_package is not None
        and own_package is not None
        and site_package != own_package
    )


def _java_counted_call(call: _Referable) -> bool:
    """Whether ``call`` is a Java method call with a known count.

    Only Java: Kotlin has default and named arguments, trailing lambdas
    and extension receivers, and ``Param`` records none of them. A
    ``new X(..)`` lands on a class, whose constructors
    ``_pick_constructor`` already counts; a method called on one
    (``new File(p).toURI()``, receiver ``new File()``) is counted here.
    """
    return (
        isinstance(call, RawCall)
        and call.path.endswith(".java")
        and call.arg_count is not None
        and not (call.receiver is None and call.text.startswith("new "))
    )


def _java_method(candidate: Symbol) -> bool:
    """Whether ``candidate`` is a Java method (or function)."""
    return candidate.language == "java" and candidate.kind in (
        "method",
        "function",
    )


def _java_call_excludes(call: _Referable, candidate: Symbol) -> bool:
    """Whether a Java call's argument count rules out ``candidate``.

    Java has no default arguments, so a method takes exactly its
    parameter count, or at least its fixed ones with varargs. The
    same-file and container rungs picked by name and file alone: on
    spring-boot, ``this.repositories.get(0)`` landed on a test's own
    ``get()`` and ``processRunner.run(a, b, c, d)`` on a one-parameter
    ``DockerCli.run``. 878 sites took a pick their count can't call;
    every one read was wrong.

    Args:
        call: The raw call or reference being resolved.
        candidate: The symbol the ladder picked.

    Returns:
        True for a counted Java call (``_java_counted_call``) and a Java
        method whose parameters can't take that count.
    """
    if not _java_counted_call(call) or not _java_method(candidate):
        return False
    count = getattr(call, "arg_count", 0)
    min_count, max_count = _param_arity(candidate.params)
    if count < min_count:
        return True

    return max_count is not None and count > max_count


def _java_answers(call: _Referable, candidate: Symbol) -> bool:
    """Whether a Java call could mean ``candidate``: it can reach it
    and call it with the count it wrote."""
    return not jvm_unreachable(
        call.path, candidate
    ) and not _java_call_excludes(call, candidate)


def _java_overloads_by_count(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    repo_stems: set[str] | None,
    *,
    typed_receiver: bool = False,
) -> list[Symbol] | _Noise | None:
    """Narrow one class's overload set to the overload a count fits.

    The sole-candidate rung needs exactly one candidate, so a call
    whose candidates are all overloads of one class gave up:
    ``assertThat(ctx).hasSingleBean(X.class)`` had two, both
    ``ApplicationContextAssert``'s, and spring-boot's 1,594 calls to it
    were ambiguous. An overload set is one candidate as far as the
    name goes, and the count picks within it:

    - one fits: that one, for the sole-candidate rung (``jvm_unreachable``
      still vetoes it, and the retry then finds nothing that fits);
    - none fits: no in-repo method of that name takes the count, so
      the call is external;
    - two or more fit: a literal argument (or a name's declared type)
      rules out the overloads it can't be passed to
      (``_literal_viable``), so ``has(X.class)`` picks ``has(Class<?>)``
      over ``has(String)``; ambiguous among those left.

    A receiver call by a JDK core-type method name
    (``_JAVA_STD_METHOD_NAMES``) is left as it was: a class owning
    every in-repo ``add`` is no reason ``list.add(x)`` means it. A
    receiver the walk typed as an in-repo class is that evidence:
    ``source.put("a.b", "1")`` on a ``MockConfigurationPropertySource``
    local picks among that class's ``put`` overloads.

    Args:
        call: The raw call or reference being resolved.
        candidates: The ladder's live candidates.
        index: The bare-name index, for ``_arity_plausible``.
        repo_stems: Non-``None`` when the caller handles ``_NOISE``.
        typed_receiver: The receiver walk narrowed ``candidates`` to a
            typed receiver's members (``_walk_skips_noise_guard``).

    Returns:
        ``candidates`` unchanged when the rule doesn't apply, a list of
        the one fitting overload, ``_NOISE`` (``None`` when
        ``repo_stems`` is ``None``) when none fits, and ``None`` when
        several do.
    """
    if (
        len(candidates) < 2
        or not _java_counted_call(call)
        or not all(_java_method(c) for c in candidates)
        or len({(c.path, c.qualname.rpartition(".")[0]) for c in candidates})
        != 1
        or (
            call.receiver
            and call.receiver not in ("this", "super")
            and call.name in _JAVA_STD_METHOD_NAMES
            and not typed_receiver
        )
    ):
        return candidates
    fits = [c for c in candidates if _arity_plausible(c, call, index)]
    if not fits:
        return _NOISE if repo_stems is not None else None
    fits = _literal_viable(fits, getattr(call, "arg_kinds", None))
    if len(fits) > 1:
        return None

    return fits


def _java_unanswerable(call: _Referable, candidates: list[Symbol]) -> bool:
    """Whether an ambiguous Java call has no candidate it could mean.

    Every candidate is a Java method, and none is both reachable from
    the site and callable with its count (``_java_answers``). On
    spring-boot, 5,539 ambiguous sites were this shape and every one
    read was an external API: ``context.getBeansOfType(X.class)`` on
    Spring's ``ApplicationContext``, Mockito's ``given``,
    ``System.setProperty``. They are external, not ambiguous.

    Args:
        call: The raw call the ladder left ambiguous.
        candidates: The candidates it ran over.

    Returns:
        True for a counted Java call (``_java_counted_call``) none of
        whose Java-method candidates it could mean.
    """
    if not _java_counted_call(call):
        return False
    live = _without_own_constructors(_language_filtered(call, candidates))

    return (
        bool(live)
        and all(_java_method(c) for c in live)
        and not any(_java_answers(call, c) for c in live)
    )


def _java_row_narrowed(call: RawCall, disclosed: list[Symbol]) -> list[Symbol]:
    """An ambiguous Java row's candidates, down to what the call could
    mean (``_java_answers``), when two or more are left.

    One left is not a pick: the ladder already declined to make it.
    spring-boot's rows listed 2,869,879 candidates; most were methods
    the site can't reach or call with its count.
    """
    if not call.path.endswith(".java"):
        return disclosed
    kept = [c for c in disclosed if _java_answers(call, c)]

    return kept if len(kept) >= 2 else disclosed


def _pick_candidate_vetoed(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    file_imports: dict[str, Import],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    repo_stems: set[str] | None = None,
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
    *,
    noise_guard: bool = True,
) -> Symbol | _Noise | None:
    """Run the candidate ladder, then veto a structurally impossible pick.

    See ``_pick_candidate_ladder`` for the ladder itself and every
    parameter. The one rule applied here: a Rust dot-call
    (``recv.name(..)``) can never reach a free function (zed's
    ``.px(..)`` landing on ``fn px``, ``x.clone()``
    on a test module's ``fn clone``).

    It is a *veto on the result*, deliberately not a filter on the
    candidates going in. The first implementation pre-filtered, and
    measuring that on zed showed: removing a free
    ``fn or`` left ``EnvVar.or`` as the lone survivor, so 137
    ``Option::or`` calls (``stdout.or(stderr)``) newly resolved to it;
    removing a same-file free ``fn focus_handle`` left one same-file
    method, so ``cx.focus_handle()`` newly took it. Narrowing a
    candidate list turns "honestly ambiguous" into "confidently
    guessed" whenever it happens to leave one. A veto can only ever
    remove an edge.
    """
    picked = _pick_candidate_ladder(
        call,
        candidates,
        same_file,
        file_imports,
        caller,
        index,
        repo_stems,
        raw_imports,
        crate_roots,
        tiebreak_hits,
        noise_guard=noise_guard,
    )
    if (
        isinstance(picked, Symbol)
        and _rust_is_dot_call(call)
        and (not _drop_free_functions([picked]) or picked.kind in TYPE_KINDS)
    ):
        # The dot-call rule, plus its type sibling: ``recv.Name(..)``
        # can no
        # more construct a type than reach a free function
        # (``handler.Update()``, Windows COM, landing on
        # ``struct Update``).
        return _NOISE if repo_stems is not None else None
    if isinstance(picked, Symbol) and _cpp_qualifier_contradicts(call, picked):
        return _NOISE if repo_stems is not None else None

    return picked


# A template argument list on one qualifier (``Foo<int>::Bar``).
_TEMPLATE_ARGS = re.compile(r"<.*>")


def _cpp_qualifier_contradicts(call: _Referable, target: Symbol) -> bool:
    """Whether a C++ ``ns::Name`` usage names a scope ``target`` lacks.

    ``absl::Status()`` can't construct ``tensorflow::experimental::cc
    ::Status``, and ``xla::Parameter(..)`` can't reach
    ``tensorflow::data::model::Parameter``: the written qualifier is
    no enclosing namespace or class of the target. Neither is in the
    repo, so without this their one same-named in-repo type won the
    ``#include`` stem match or the sole-candidate rung. Only types are
    checked, the targets constructions reach. A scope reached through
    a ``using``/``typedef`` alias (``ops::NodeOut`` for
    ``NodeBuilder::NodeOut``) is invisible here and is vetoed too; a
    veto only removes an edge.

    Args:
        call: The raw call or heritage clause being resolved.
        target: The symbol the ladder picked.

    Returns:
        True when ``call`` is written ``q::Name`` and ``q`` is not one
        of ``target``'s enclosing scopes.
    """
    receiver = getattr(call, "receiver", None)
    if (
        not receiver
        or target.kind not in TYPE_KINDS
        or target.language not in _CPP_FAMILY
        or not getattr(call, "text", "").endswith(f"::{call.name}")
    ):
        return False
    scopes = set(_PATH_SPLIT.split(target.qualname)[:-1])
    written = (_TEMPLATE_ARGS.sub("", q) for q in receiver.split("::"))
    return any(q and q not in scopes for q in written)


def _strip_template_args(text: str) -> str:
    """``A<x<y>>::B<z>`` → ``A::B``: every balanced ``<…>`` removed."""
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">" and depth:
            depth -= 1
        elif not depth:
            out.append(ch)
    return "".join(out)


# Characters a canonical receiver only has when it isn't bare scopes:
# a call ``f()``, a subscript ``x[]``, member access ``.``/``->``, a
# literal or an opaque ``(…)``.
_NOT_A_SCOPE = frozenset('()[].->"{}…')


def _cpp_scope_parts(call: _Referable) -> tuple[list[str], bool] | None:
    """The scopes a C/C++ usage is written through, and whether the
    path starts at the root.

    ``a::b::Name`` gives ``(["a", "b"], False)``, ``::ns::Name`` gives
    ``(["ns"], True)``, ``ns::Name`` gives ``(["ns"], False)``. An
    unqualified name gives ``None``, and so does a member call on a
    chain that merely contains a path
    (``ns::Registry::Global()->LookUp``, ``std::move(x).status``): the
    name has to follow a ``::``, and the receiver has to be scopes
    only, with no call, subscript or member access in it. Template
    arguments come off every scope, since qualnames carry none.

    Args:
        call: The raw call or heritage clause being resolved.

    Returns:
        ``(scopes, anchored)``, or ``None`` when the usage isn't
        written through bare scopes from a C/C++ file.
    """
    receiver = _strip_template_args(getattr(call, "receiver", None) or "")
    text = _strip_template_args(getattr(call, "text", "")).strip()
    name = _strip_template_args(call.name).strip()
    if (
        not receiver
        or not text.endswith(name)
        or not text[: len(text) - len(name)].rstrip().endswith("::")
        or any(ch in _NOT_A_SCOPE for ch in receiver)
        or _site_language(call.path) not in _CPP_FAMILY
    ):
        return None
    scopes = [q.strip() for q in receiver.split("::") if q.strip()]

    return scopes, text.startswith("::")


def _cpp_written_path(call: _Referable) -> tuple[list[str], bool] | None:
    """The whole path of a C/C++ usage written with 2+ scopes or a
    leading ``::``, and whether it's anchored at the root.

    ``a::b::Name`` gives ``(["a", "b", "Name"], False)``, ``::ns::Name``
    gives ``(["ns", "Name"], True)``. A one-scope ``a::Name`` (see
    ``_namespace_head_match``), a root-only ``::Name`` and an
    unqualified name give ``None``, as does anything
    ``_cpp_scope_parts`` rejects. The name is kept as written, the way
    the index keys it.

    Args:
        call: The raw call or heritage clause being resolved.

    Returns:
        ``(path, anchored)``, or ``None`` when the rule doesn't apply.
    """
    parts = _cpp_scope_parts(call)
    if parts is None:
        return None
    scopes, anchored = parts
    if not scopes or (not anchored and len(scopes) < 2):
        return None

    return [*scopes, call.name], anchored


def _on_written_path(qualname: str, path: list[str], anchored: bool) -> bool:
    """Whether ``qualname`` ends with ``path``, segment by segment.

    Anchored, it has to be all of it. Qualnames join with ``.`` but an
    out-of-class definition can carry ``::`` too
    (``tensorflow.data.DatasetOp::Dataset.Iterator``), so both split.
    """
    segs = [s for s in _PATH_SPLIT.split(qualname) if s]
    n = len(path)
    if segs[-n:] != path:
        return False

    return not anchored or len(segs) == n


def _qualified_path_match(
    call: _Referable, candidates: list[Symbol]
) -> list[Symbol] | None:
    """Narrow a fully written C/C++ path's candidates to that path.

    ``test::function::GDef()`` and ``::tensorflow::OpRegistry::Global()``
    name their target's scopes outright, and C++ qualnames spell them
    (``tensorflow.test.function.GDef``), so a candidate counts only
    when its qualname ends with the written path. A path written
    relative to the enclosing namespace (``grappler::X`` inside
    ``tensorflow``) is still a suffix. A path from the root has to be
    the whole qualname: ``::absl::OkStatus()`` is not the repo's
    ``tensorflow.OkStatus`` wrapper. A ``std``-rooted path matches
    nothing: the standard reserves ``std``, and the only repo symbols
    that can live there are template specializations whose qualnames
    lost their arguments (``std.numeric_limits.max``), which every
    ``std::numeric_limits<int>::max()`` would otherwise reach. A path
    no candidate is on reaches something dekko can't see (a
    ``using``-declaration, a namespace alias, another library) and is
    never guessed at. A class's constructors (``a.b.Graph.Graph``) are
    off the path ``a::b::Graph``, so a construction narrows to the
    class, and its constructor is picked from there; only a
    constructor whose class isn't a symbol here matches by its own
    name.

    Args:
        call: The raw call or heritage clause being resolved.
        candidates: Its language-filtered same-name candidates.

    Returns:
        ``None`` when the call isn't a fully written C/C++ path (the
        ordinary ladder applies). Otherwise the candidates on the
        path, possibly empty.
    """
    written = _cpp_written_path(call)
    if written is None:
        return None
    path, anchored = written
    if path[0] == "std":
        return []
    hits = [
        c for c in candidates if _on_written_path(c.qualname, path, anchored)
    ]
    if hits:
        return hits
    ctor_path = [*path, path[-1]]

    return [
        c
        for c in candidates
        if _on_written_path(c.qualname, ctor_path, anchored)
    ]


@dataclass(frozen=True)
class _Scoped:
    """What the scopes a C/C++ call is written through leave it.

    Attributes:
        candidates: What the ladder picks among.
        allowed: The only symbols the pick may be, or ``None`` when any
            pick stands.
        trusted: Whether a lone candidate is the target outright.
    """

    candidates: list[Symbol]
    allowed: list[Symbol] | None
    trusted: bool


def _rust_inline_scope(caller_id: str | None) -> str:
    """The inline modules a caller sits in, ``.``-joined: ``tests``
    for ``app.rs::tests.t`` and ``app.rs::tests.Stub.make``; empty at
    file level."""
    qualname = (caller_id or "").split("::", 1)[-1] if caller_id else ""
    scope: list[str] = []
    for seg in qualname.split(".")[:-1]:
        if not (seg.isidentifier() and seg[:1].islower()):
            break
        scope.append(seg)

    return ".".join(scope)


def _rust_written_path(call: _Referable) -> list[str] | None:
    """The segments of a Rust ``a::B::name(..)`` call's written path
    (``["a", "B"]``), or ``None`` for any other shape, or one rooted
    at ``crate``/``self``/``super``/``Self``."""
    receiver = getattr(call, "receiver", None)
    if not receiver or not call.path.endswith(".rs"):
        return None
    if getattr(call, "text", None) != f"{receiver}::{call.name}":
        return None
    segs = receiver.split("::")
    if segs[0] in ("crate", "self", "super", "Self"):
        return None
    if not all(_RUST_IDENT.fullmatch(seg) for seg in segs):
        return None

    return segs


def _qualname_rest(qualname: str, tail: str) -> str | None:
    """What precedes ``tail`` in ``qualname`` (``tests`` of
    ``tests.Stub.make`` for ``Stub.make``), ``""`` when they are equal,
    ``None`` when ``qualname`` doesn't end in ``tail``."""
    if qualname == tail:
        return ""
    if qualname.endswith("." + tail):
        return qualname[: -len(tail) - 1]

    return None


def _rust_same_file_path_match(
    call: _Referable,
    same_file: list[Symbol],
    index: dict[str, list[Symbol]],
) -> Symbol | None:
    """The symbol of the caller's own file a Rust ``a::B::name`` path
    names, among ``same_file`` (its same-named symbols).

    A written path whose segments, plus the name, end a qualname in
    the calling file names that symbol when the rest of the qualname
    is an inline module the caller sits in (or nothing):
    ``sys::DisplayLink::new`` is ``sys.DisplayLink.new`` though a macro
    made ``DisplayLink`` and no type symbol carries it, and inside
    ``mod tests`` a ``StubAgentServer::new`` is the test module's own
    ``tests.StubAgentServer.new``. The innermost such symbol wins, as
    an item shadows a glob import of its name. A one-segment type path
    counts only when the file declares the type: ``String::from(..)``
    next to the file's own ``impl From<X> for String`` is std's.

    Returns:
        The one symbol, or ``None``.
    """
    segs = _rust_written_path(call)
    if segs is None:
        return None
    tail = ".".join([*segs, call.name])
    scope = _rust_inline_scope(getattr(call, "caller_id", None))
    found: dict[int, list[Symbol]] = {}
    for cand in same_file:
        rest = _qualname_rest(cand.qualname, tail)
        if rest is None:
            continue
        if rest and scope != rest and not scope.startswith(rest + "."):
            continue
        one_type = len(segs) == 1 and segs[0][:1].isupper()
        if one_type and not _rust_file_declares(
            call.path, rest, segs[0], index
        ):
            continue
        found.setdefault(len(rest), []).append(cand)
    innermost = found[max(found)] if found else []

    return innermost[0] if len(innermost) == 1 else None


def _rust_file_declares(
    path: str, scope: str, name: str, index: dict[str, list[Symbol]]
) -> bool:
    """Whether the file at ``path`` declares a type ``name`` in the
    inline module ``scope`` (``""`` for file level)."""
    qualname = f"{scope}.{name}" if scope else name

    return any(
        s.path == path and s.qualname == qualname and s.kind in TYPE_KINDS
        for s in index.get(name, [])
    )


def _written_scope_match(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    same_file: list[Symbol] | None = None,
) -> _Scoped | None:
    """Narrow a C/C++ call by the scopes it's written through.

    A full path (``_qualified_path_match``) is trusted: a unique match
    is the target. One namespace scope (``_namespace_head_match``)
    narrows, the ladder still picks, and the pick has to be one the
    namespace allows.

    A Java or Kotlin call through a written type path
    (``_jvm_written_type_match``) narrows the same way: a package path
    is trusted, an outer-type path is not, and either rules out a pick
    off the path.

    A Rust path that names a symbol of the caller's own file
    (``_rust_same_file_path_match``, over ``same_file``: the
    candidates in the calling file) is trusted too.

    Returns:
        ``None`` when no rule applies.
    """
    local = _rust_same_file_path_match(call, same_file or [], index)
    if local is not None:
        return _Scoped([local], None, True)
    jvm = _jvm_written_type_match(call, candidates)
    if jvm is not None:
        return jvm
    on_path = _qualified_path_match(call, candidates)
    if on_path is not None:
        return _Scoped(on_path, None, True)
    in_namespace = _namespace_head_match(call, candidates, index)
    if in_namespace is None:
        return None
    allowed, confident = in_namespace

    return _Scoped(allowed if confident else candidates, allowed, False)


@dataclass(frozen=True)
class _JvmTypePath:
    """The type path a JVM call writes.

    Attributes:
        package: The package directory (``org/apache/catalina``), or
            ``None`` for an outer-type path (``new Outer.Inner()``).
        types: The type path, from the top-level type down when a
            package is written, else just the written segments.
        member: Whether the call names a member of the last type
            (``a.b.C.m()``) rather than constructing it.
    """

    package: str | None
    types: list[str]
    member: bool


# First segments that make a one-segment lowercase qualifier a package
# (``java.util.Collections.emptyList()``, ``org.Foo``); two or more
# lowercase segments count without one. ``foo.Bar.m()`` on a local
# ``foo`` stays the ladder's.
_JVM_PACKAGE_ROOTS = frozenset(
    {
        "java", "javax", "jakarta", "org", "com", "io", "net", "kotlin",
        "kotlinx", "reactor", "sun", "jdk", "oracle", "ch", "de",
        "liquibase", "graphql", "okhttp3", "brave", "zipkin2",
        "freemarker", "groovy",
    }
)  # fmt: skip
_JVM_PACKAGE_SEGMENT = re.compile(r"[a-z_][a-z0-9_]*")
_JVM_TYPE_SEGMENT = re.compile(r"[A-Z]\w*")
_JVM_CONSTANT_SEGMENT = re.compile(r"[A-Z][A-Z0-9_]*")
_JVM_DOTTED_RECEIVER = re.compile(r"[\w.]+")


def _jvm_written_qualifier(call: _Referable) -> list[str] | None:
    """The segments a JVM call writes before its name.

    A ``new`` keeps its written type (``new a.b.C`` is ``[a, b]``); a
    member call reads a receiver made of names only (``a.b.C.m()`` is
    ``[a, b, C]``).
    """
    if not isinstance(call, RawCall) or not call.path.endswith(
        _JVM_EXTENSIONS
    ):
        return None
    if call.receiver is None and call.text.startswith("new "):
        segments = call.text[len("new ") :].split(".")[:-1]
    elif call.receiver and _JVM_DOTTED_RECEIVER.fullmatch(call.receiver):
        segments = call.receiver.split(".")
    else:
        return None
    if not segments or segments[0] in ("this", "super"):
        return None

    return segments


def _jvm_package_type_path(
    call: RawCall, segments: list[str], package_len: int
) -> _JvmTypePath | None:
    """The path a qualifier starting with ``package_len`` lowercase
    segments names, when they are a package (see
    ``_jvm_written_type_path``)."""
    construction = call.receiver is None
    if package_len == len(segments):
        # ``new a.b.C()``, or Kotlin ``a.b.C()``, constructs ``C``;
        # ``a.b.f()`` is a top-level function or a field chain.
        if not construction and not (
            call.path.endswith(".kt")
            and _JVM_TYPE_SEGMENT.fullmatch(call.name)
        ):
            return None
        types: list[str] = []
    else:
        types = segments[package_len:]
        if not all(
            _JVM_TYPE_SEGMENT.fullmatch(t)
            and not _JVM_CONSTANT_SEGMENT.fullmatch(t)
            for t in types
        ):
            return None
    if package_len < 2 and segments[0] not in _JVM_PACKAGE_ROOTS:
        return None
    member = not construction and package_len < len(segments)
    if not member:
        types = [*types, call.name]

    return _JvmTypePath("/".join(segments[:package_len]), types, member)


def _jvm_written_type_path(call: _Referable) -> _JvmTypePath | None:
    """The package and type path a JVM call is written through.

    - ``new a.b.C.D()`` and ``a.b.C.m()``: the leading lowercase
      segments are the package and the capitalized ones (not ALL_CAPS,
      which are constants) the type path from the top-level type;
    - Kotlin ``a.b.C()``: a lowercase receiver and a capitalized name
      construct ``C``;
    - ``new Outer.Inner()``: an outer-type path, no package.

    A package needs two segments or a known first one
    (``_JVM_PACKAGE_ROOTS``).

    Args:
        call: The raw call being resolved.

    Returns:
        The written path, or ``None`` when the call writes none of
        these.
    """
    segments = _jvm_written_qualifier(call)
    if segments is None or not isinstance(call, RawCall):
        return None
    package_len = 0
    while package_len < len(segments) and _JVM_PACKAGE_SEGMENT.fullmatch(
        segments[package_len]
    ):
        package_len += 1
    if package_len:
        return _jvm_package_type_path(call, segments, package_len)
    if call.receiver is None and all(
        _JVM_TYPE_SEGMENT.fullmatch(s) for s in segments
    ):
        return _JvmTypePath(None, [*segments, call.name], False)

    return None


def _on_jvm_type_path(candidate: Symbol, path: _JvmTypePath) -> bool:
    """Whether ``candidate`` sits where ``path`` points.

    A constructor (``C.C``) stands for its class. With a package, the
    candidate's file is in it and its qualname is the whole type path
    (a package path names a top-level type); without one, its
    qualname ends with the written path.
    """
    qual = candidate.qualname.split(".")
    if path.member:
        qual = qual[:-1]
    elif (
        candidate.kind in ("method", "function")
        and len(qual) >= 2
        and qual[-1] == qual[-2]
    ):
        qual = qual[:-1]
    if path.package is None:
        return qual[-len(path.types) :] == path.types

    return (
        candidate.language in ("java", "kotlin")
        and jvm_package_dir(candidate.path) == path.package
        and qual == path.types
    )


def _jvm_written_type_match(
    call: _Referable, candidates: list[Symbol]
) -> _Scoped | None:
    """Narrow a JVM call to the type path it is written through.

    The extractor kept only a ``new``'s last segment, so ``new org.
    apache.tomcat.util.descriptor.web.ErrorPage()`` landed on the
    repo's own ``ErrorPage``, ``java.util.Collections.emptyList()`` on
    a test's ``emptyList``, and ``new DataRedisProperties.Sentinel()``
    on ``DataRedisConnectionDetails.Sentinel``. A package path names
    its target outright, so one candidate on it is trusted, like a full
    C++ path; an outer-type path only narrows. Either way a pick off
    the path is no pick, and a path with no candidate on it is
    external.

    Returns:
        ``None`` when the call writes no type path
        (``_jvm_written_type_path``).
    """
    path = _jvm_written_type_path(call)
    if path is None:
        return None
    on_path = [c for c in candidates if _on_jvm_type_path(c, path)]

    return _Scoped(on_path, on_path, path.package is not None)


def jvm_off_written_path(call: RawCall, candidate: Symbol) -> bool:
    """Whether a JVM call's written type path rules ``candidate`` out.

    ``sanity`` reads a grep line back into a call this way, so its
    verdict on ``new a.b.ErrorPage()`` is the resolver's own.

    Args:
        call: A call in a Java or Kotlin file.
        candidate: A symbol of the call's name.

    Returns:
        True when the call writes a package or outer-type path
        (``_jvm_written_type_path``) that ``candidate`` isn't on.
    """
    path = _jvm_written_type_path(call)

    return path is not None and not _on_jvm_type_path(candidate, path)


def _within_scope(
    scoped: _Scoped | None, target: Symbol | _Noise | None
) -> Symbol | _Noise | None:
    """``target``, unless the ladder picked a symbol the call's written
    namespace rules out (a rung that reads the index itself can, and
    so can one run over the unnarrowed list); then noise, so the call
    goes external. See ``_namespace_head_match``."""
    if (
        scoped is None
        or scoped.allowed is None
        or not isinstance(target, Symbol)
    ):
        return target

    return target if target in scoped.allowed else _NOISE


def _namespace_head_match(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
) -> tuple[list[Symbol], bool] | None:
    """What a C/C++ ``ns::Name`` call can reach in the namespace it names.

    ``absl::OkStatus()`` can't reach ``tensorflow::OkStatus``, and
    ``reference_ops::F(..)`` means the ``reference_ops`` one even when
    the ladder would favor ``optimized_ops::F``. When the one written
    scope is a namespace, a candidate counts only when its qualname
    ends with ``ns.Name`` or ``ns.Name.Name`` (a constructor: the
    ladder has always been free to pick a same-file out-of-line one),
    or when a namespace-scope
    ``using``-declaration in a namespace named ``ns`` re-exports it
    (``namespace tensorflow { using tsl::StatusFromTF_Status; }``).
    ``std`` is always a namespace, and nothing in the repo answers it:
    the standard reserves it, and the only repo symbols there are
    specializations whose qualnames lost their template arguments
    (``std.numeric_limits.max`` for every ``std::max``).

    Any other scope name that some C/C++ qualname carries, and that no
    C/C++ type is named, counts as a namespace, which also covers a
    class whose own declaration wasn't extracted but whose out-of-line
    methods carry its name. A type head (``TensorShape::IsValid``,
    reachable through a base class), a head written with template
    arguments, which no namespace takes, and a head the map never saw
    (a namespace alias, an external class) are left to the ladder.

    One written scope is weaker evidence than a full path, so the
    ladder still picks. A lone survivor whose parameters don't fit the
    call's argument count may be an unrelated namesake on the same
    path: the four-parameter ``tensorflow::ops::Identity`` in
    ``c/experimental`` for the generated two-argument
    ``ops::Identity`` that isn't in the repo. When a prototype
    declares its arity (``_arity_known``), the mismatch is real and
    nothing on the path is the target. When none does, it may also be
    the real target with defaults dekko never saw, and narrowing to it
    would hand it to the ``#include`` rung, which runs before any
    arity check, and turn ambiguous rows into guesses. So that case
    doesn't narrow: the ladder runs over every candidate, as it would
    without this rule, and only its pick is held to the namespace.

    Args:
        call: The raw call being resolved.
        candidates: Its language-filtered same-name candidates.
        index: The bare-name index, with the ``_CPP_SCOPE_KEY``,
            ``_CPP_USING_KEY`` and ``_CPP_DECLARED_KEY`` entries.

    Returns:
        ``None`` when the call isn't a one-scope namespace-head call
        (the ordinary ladder applies). Otherwise the candidates it can
        reach, possibly empty, and whether the ladder may be narrowed
        to them.
    """
    parts = _cpp_scope_parts(call)
    if parts is None or parts[1] or len(parts[0]) != 1:
        return None
    head = parts[0][0]
    if head == "std":
        return [], True
    if "<" in (getattr(call, "receiver", None) or "") or not (
        _names_a_namespace(head, index)
    ):
        # Template arguments (``View<Attr>::Next``) make the head a
        # class even when, as a specialization, it isn't a symbol.
        return None
    reexported = {
        s.id for s in index.get(f"{_CPP_USING_KEY}{head}::{call.name}", [])
    }
    ctor_path = [head, call.name, call.name]
    hits = [
        c
        for c in candidates
        if c.id in reexported
        or _on_written_path(c.qualname, [head, call.name], False)
        or _on_written_path(c.qualname, ctor_path, False)
    ]
    confident = (
        len(hits) != 1
        or hits[0].kind in TYPE_KINDS
        or _arity_plausible(hits[0], call, index)
    )
    if not confident and _arity_known(hits[0], index):
        # Its declared arity doesn't fit either: nothing on the path
        # is the target.
        return [], True

    return hits, confident


def _names_a_namespace(head: str, index: dict[str, list[Symbol]]) -> bool:
    """Whether ``head`` is a C/C++ qualname scope that no type is named."""
    if not index.get(_CPP_SCOPE_KEY + head):
        return False

    return not any(
        s.kind in TYPE_KINDS and s.language in _CPP_FAMILY
        for s in index.get(head, [])
    )


def _sole_candidate_match(
    call: _Referable,
    only: Symbol,
    noise_aware: bool,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
) -> "Symbol | _Noise | None":
    """Resolve, or reject, the single remaining candidate for a call.

    Structural layer 2: when the sole candidate's declared arity
    doesn't fit the call site's written argument count, it is dropped
    rather than returned anyway. ``_last_resort_match`` is then run
    over an *empty* list, not skipped: ``_bare_call_non_method_match``
    would otherwise re-derive this same single candidate for a bare,
    non-method call (its own "exactly one non-method candidate left"
    check is a no-op when there was only ever one), silently undoing
    this guard for exactly the bare-call shape it exists to cover.

    A rejected sole candidate is **not** ambiguous: a collision needs
    two live candidates, and this call has none. 542 of cline's 6,271
    "ambiguous" call entries had exactly one candidate, all of this
    shape -- ``arr.at(-1)`` (1 arg) against the repo's only ``at``, a
    local ``at(r, c)``; ``Buffer.byteLength(s, "utf8")`` against a
    one-parameter ``byteLength(value)``. Filing them as ambiguous made
    ``query symbol at`` print "+86 additional call site(s) resolved
    ambiguously" about calls that provably cannot be its own, and showed
    up in ``dekko ambiguous --by name`` as the self-contradictory "avg
    1.0 candidates". Same defect class and same remedy as the ``_NOISE``
    split: no plausible repo target means external.

    A class is not judged by its own symbol's parameters, which are
    empty: it stands for its constructors. Java and C++ name them
    after the class (``_class_named_constructors``); JS/TS and Python
    don't, and are read by ``_constructed_by_count``.

    Args:
        call: The raw call/reference/heritage clause being resolved.
        only: The single language-filtered candidate.
        noise_aware: Whether the caller handles ``_NOISE`` (it passed
            a non-``None`` ``repo_stems`` to ``_pick_candidate``).
            ``_resolve_ref`` doesn't, and has no external bucket to
            feed, so it keeps the plain ``None``.
        index: The bare-name index, with its reserved entries.
        file_imports: Local name to import record for the calling
            file.
    """
    if (
        (only.kind in TYPE_KINDS and _class_named_constructors(only, index))
        or _constructed_by_count(only, call, index, file_imports or {})
        or (
            (
                _arity_plausible(only, call, index)
                or _rust_ufcs_arity_fits(only, call)
            )
            and not _rust_name_is_also_a_variant(call, only, index)
        )
    ):
        # A class with named constructors stands for them after
        # ``_without_own_constructors``; its own symbol has no
        # parameters, and ``_pick_constructor`` checks the overloads.
        return only
    if noise_aware:
        return _NOISE
    return _last_resort_match(call, [])


def _constructed_by_count(
    only: Symbol,
    call: _Referable,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import],
) -> bool:
    """Whether ``call``'s argument count can construct the class ``only``.

    For JS/TS and Python, where a class's parameters are on a method
    not named after it. ``new AgentRuntime(config)`` read against the
    class symbol is one argument for zero parameters, and the sole-
    candidate rung threw out every construction with an argument that
    no import tied to the class's file: an import through a barrel
    (``./index``, a package ``__init__.py``), through an alias, a
    receiver-qualified one, or none at all. cline kept 2 of 46
    ``new AgentRuntime(..)`` sites; tensorflow lost 1,174 Python
    construction sites.

    Three cases:

    - The class has constructors of its own: the count must fit one.
    - It has none and its arity is knowable (a JS/TS class with no
      ``extends`` clause takes no arguments): not decided here, the
      class symbol's own empty parameter list is the right reading.
    - It has none and its arity is unknowable (any Python class:
      dataclass, ``NamedTuple``, metaclass, inherited ``__init__``; a
      JS/TS class with an ``extends`` clause): there is no count to
      check, so the call needs other evidence. Its receiver's head
      is an import of the class's own file, or it is bare and a bare
      name can mean this class (``_bare_name_reaches``). Without the
      receiver test tensorflow gained 648 such sites and about half
      were wrong: ``config_pb2.RunOptions(..)``, a generated protobuf
      class, landed on the repo's one hand-written ``RunOptions``.

    Args:
        only: The sole remaining candidate.
        call: The raw call being resolved. A reference or heritage
            clause has no argument count and is never decided here.
        index: The bare-name index, with the ``_OWN_CTOR_KEY`` and
            ``_EXTENDS_KEY`` entries.
        file_imports: Local name to import record for the calling
            file.

    Returns:
        True when the construction is plausible by its constructor.
        False leaves the decision to the class symbol's own arity.
    """
    arg_count = getattr(call, "arg_count", None)
    if (
        arg_count is None
        or only.kind != "class"
        or only.language not in _UNNAMED_CTOR_LANGUAGES
    ):
        return False
    ctors = index.get(f"{_OWN_CTOR_KEY}{only.path}::{only.qualname}")
    if ctors:
        return any(_arity_fits(only, c, arg_count, index) for c in ctors)
    if only.language != "python" and _EXTENDS_KEY + only.id not in index:
        return False

    receiver = getattr(call, "receiver", None)
    if not receiver:
        return _bare_name_reaches(only, call)

    imp = file_imports.get(_PATH_SPLIT.split(receiver)[0])
    return imp is not None and _module_matches(imp.source, only.path)


def _bare_name_reaches(only: Symbol, call: _Referable) -> bool:
    """Whether a bare ``Name(..)`` in another file can mean ``only``.

    The call's own file binds the name to something the map has no
    symbol for, or the same-file rung would have answered. That is an
    alias of the class (``DoNotConvert = config_lib.DoNotConvert``) or
    an unrelated local (``Car = collections.namedtuple("Car", ..)``),
    and two things rule the class out: a class nested in another scope
    has no bare name outside it, and code outside the tests does not
    construct a class that lives in them.

    Args:
        only: The sole candidate, a class in another file.
        call: The bare call being resolved.

    Returns:
        False when the bare name cannot be this class.
    """
    if "." in only.qualname:
        return False

    return not only.test or is_test_path(call.path)


def _last_resort_match(
    call: _Referable, candidates: list[Symbol]
) -> Symbol | None:
    """The final ``_pick_candidate`` ladder step for 2+ candidates.

    The bare-call/non-method fallback
    (``_bare_call_non_method_match``). A class and its own
    constructors never reach here as rivals: the ladder collapses them
    first (``_without_own_constructors``).
    """
    return _bare_call_non_method_match(call, candidates)


def _bare_call_non_method_match(
    call: _Referable, candidates: list[Symbol]
) -> Symbol | None:
    """Prefer a lone non-method candidate for a receiverless call.

    A syntactically bare call/reference (``call.receiver`` falsy) can
    never invoke a *method* — every language dekko parses requires some
    receiver/qualifier at the call site to reach a symbol with a
    receiver (Go's ``recv.Method()``, Python/JS/TS's ``obj.method()``,
    Rust/C++'s ``Type::method()``). When a bare name collides with an
    unrelated method elsewhere in the repo, narrowing to non-method
    candidates can turn a real name collision into a correct
    single-candidate resolution. For example, awesome-go's bare,
    same-package ``Generate(tt.input)`` (a call to ``pkg/slug``'s free
    function ``Generate``) misresolved as ambiguous against an unrelated
    method with a completely different receiver/arity, ``(g
    *IDGenerator) Generate(...)`` in ``pkg/markdown`` — this is
    trivially distinguishable, since a bare call can never mean the
    method.

    Only used as a last resort, after every earlier ladder step
    (receiver-aware matches, same-file, import hints, the noise
    guard, and the single-/pair-candidate fast paths) has already had
    its shot — a candidate list that already resolved via one of
    those never reaches this check. Returns ``None`` (deferring to
    the ambiguous fallback) unless dropping method-kind candidates
    narrows the list to exactly one; 2+ remaining non-method
    candidates are still a genuine, unresolved collision.
    """
    if call.receiver:
        return None
    non_methods = [c for c in candidates if c.kind != "method"]
    if len(non_methods) == 1:
        return non_methods[0]
    return None


# Well-known JS/TS global constructor/type/cast names (``String(x)``,
# ``Array.isArray``-shaped bare calls) and ambient test-framework
# globals (vitest/jest/mocha, commonly injected without an explicit
# import via ``globals: true``) — a same-named free function/shim a
# repo happens to define is essentially never what a *bare* call to
# one of these names means. On cline,
# ``interface String`` (a TS ``declare global`` augmentation, not a
# real definition) was credited with 548 calls that were actually
# ``String(...)`` casts; its ``expect``/``describe`` hotspots were an
# unrelated local shim/helper credited with calls actually aimed at
# vitest's globals.
AMBIENT_GLOBAL_NAMES = frozenset(
    {
        "String", "Number", "Boolean", "Array", "Object", "Symbol",
        "Promise", "Map", "Set", "Date", "RegExp", "Error", "JSON",
        "Math",
        "expect", "describe", "it", "test", "beforeEach", "afterEach",
        "beforeAll", "afterAll",
    }
)  # fmt: skip

# Well-known String/Array/Object prototype method names. When a
# *receiver-qualified* call reaches this point in the ladder, every
# receiver-aware disambiguation step (self/this, typed parameter,
# same-file, import hint) has already had its shot and failed — the only
# remaining "evidence" for the single-candidate fast path is "this name
# happens to be otherwise unique in the repo," which is false for these
# names precisely because they are called constantly on ordinary local
# variables (``opts.config.trim()``) that are never provably typed as
# the repo's own like-named class. Cline's ``trim`` (fan-in 1,404, true
# fan-in 8) was almost entirely misattributed
# ``String.prototype.trim()`` calls. ``get``/``resolve``/``create``:
# confirmed leaking through with inflated ``avg_candidates`` on cline
# (``get`` averaged 32.0 candidates -- almost certainly
# ``Map.get()``/``Promise.resolve()``/``Object.create()`` noise, not
# real repo-symbol collisions). ``has``/``now``: a closure-local ``const
# now = () => Date.now()`` was credited with every
# ``Date.now()``/``performance.now()`` call in the repo (404
# misattributed sites), and ``Map.prototype.has``/
# ``Set.prototype.has``/``Reflect.has`` calls through untyped receivers
# inflated an unrelated repo-defined ``has`` to 436 misattributed sites
# vs. 0 credible. ``on``/``once``/``off``/
# ``emit``/``addListener``/``removeListener``: a debug-harness
# ``CdpClient.on`` (fan-in 95 reported, resolver "fully confident")
# silently absorbed an unrelated plain Node.js ``EventEmitter``/stream
# ``.on("data", handler)`` call elsewhere in the repo -- the same
# false-positive shape as ``has``/``now`` above, just for Node's core
# ``EventEmitter`` idiom instead of ``Map``/``Date``.
# ``addEventListener``/``removeEventListener``/``dispatchEvent``
# added alongside for the browser/DOM ``EventTarget`` interface, the same
# idiom family, common in VS Code extension code (both cline and
# claude-code are).
BUILTIN_METHOD_NAMES = frozenset(
    {
        "trim", "trimStart", "trimEnd", "toString", "valueOf",
        "toLowerCase", "toUpperCase", "includes", "indexOf", "slice",
        "splice", "concat", "join", "push", "pop", "shift", "unshift",
        "forEach", "map", "filter", "reduce", "startsWith", "endsWith",
        "padStart", "padEnd", "repeat", "charAt", "substring",
        "replace", "replaceAll", "split", "flat", "hasOwnProperty",
        "get", "resolve", "create", "has", "now",
        "on", "once", "off", "emit", "addListener", "removeListener",
        "addEventListener", "removeEventListener", "dispatchEvent",
    }
)  # fmt: skip

# Chain-call method names from popular fluent/builder-pattern libraries
# (Zod's schema builder, Commander.js's CLI builder, and the like) —
# ``z.string().describe("...")``, ``program.description("...")``. Same
# shape of false-positive as ``BUILTIN_METHOD_NAMES``: a
# receiver-qualified call whose receiver isn't provably typed as an
# in-repo class, so the only "evidence" for the single-candidate fast
# path is name uniqueness — which fails whenever a repo also happens to
# define its own like-named method/function. Confirmed live against
# cline twice: ``describe`` (a Zod ``.describe()`` schema call) still
# read fan-in 60 after ``BUILTIN_METHOD_NAMES`` alone, because
# ``describe`` isn't a String/Array/Object prototype method; and
# ``description`` (a Commander.js ``.description()`` builder call on a
# local ``Command``/``program`` instance) read fan-in 14, all credited
# to an unrelated top-level ``const description = ...`` binding in a
# separate script. Originally named ``_SCHEMA_BUILDER_METHOD_NAMES`` for
# the Zod-only case; renamed once a second, unrelated fluent-builder
# library hit the exact same false-positive shape, since "schema
# builder" no longer describes the whole set. Extend here whenever
# another fluent/chain-builder collision turns up — this is the third
# occurrence of the same pattern class, not a new one.
_CHAIN_BUILDER_METHOD_NAMES = frozenset(
    {
        # Zod (and similar schema/validation builders).
        "describe",
        # Commander.js's fluent CLI-builder API.
        "description", "option", "action", "version", "alias",
        "arguments", "usage", "command", "parse", "hook", "addCommand",
        "helpOption", "allowUnknownOption", "showHelpAfterError",
    }
)  # fmt: skip

# Well-known Rust std/prelude trait method names (``Iterator``,
# ``Option``, ``Result``, ``Clone``, ``ToString``, ...). Same
# false-positive shape as ``BUILTIN_METHOD_NAMES``, just for Rust
# instead of JS/TS: a receiver-qualified call whose receiver isn't
# provably typed as an in-repo class reaches this guard, and these
# names are called constantly on ordinary local values/std types
# rather than an in-repo type sharing the name. Confirmed live against
# zed: ``Editor.new_internal``'s bare ``.then()`` attributed to an
# unrelated ``PathContextCondition.then`` (a CI-tool crate) and
# ``.iter_mut()`` to ``AtlasTextureList.iter_mut`` (``gpui``). Not
# gated by language, matching how
# ``BUILTIN_METHOD_NAMES`` (JS/TS-flavored) already isn't — these
# names are unlikely method names to collide with in other languages.
# The iterator/Option/Result adaptor
# vocabulary was missing from this set entirely -- ``.flatten()``
# (zed's *only* ``fn flatten``, in ``text.rs``) absorbed 454 unrelated
# std-iterator callers (``x.iter().flatten()``-shaped, per
# ``query callers``/grep cross-check; 566 total ``.flatten()`` call
# sites repo-wide). Each addition below was checked against the
# current zed index first, per the design's own instruction: 12 of
# the 22 candidate names (``flat_map``, ``filter_map``, ``skip``,
# ``zip``, ``rev``, ``enumerate``, ``peekable``, ``nth``, ``copied``,
# ``ok_or``, ``ok_or_else``, ``as_deref``) have *zero* repo-defined
# methods with that name, so adding them is a pure no-op risk-wise
# (this guard only ever suppresses a call from reaching a real
# in-repo candidate, and there is none to suppress). ``flatten`` and
# ``chain`` each have exactly one repo-defined method; ``chain``'s
# (``gpui_wgpu/src/cosmic_text_system.rs``) takes no ``self``, so a
# dot-call could never legitimately reach it anyway. The rest
# (``any``, ``all``, ``find``, ``position``, ``last``, ``count``,
# ``sum``, ``cloned``) have 3-27 repo-defined candidates each — this
# guard only ever suppresses the *no-structural-evidence* single-/
# pair-candidate fast path (see this function's own docstring), which
# never applies past 2 candidates, so for these the guard only
# reclassifies an already-unresolvable call from ambiguous to
# external, never turns a real resolution into a miss.
_RUST_STD_METHOD_NAMES = frozenset(
    {
        "then", "then_some", "iter", "iter_mut", "into_iter", "map",
        "map_err", "and_then", "or_else", "unwrap", "unwrap_or",
        "unwrap_or_else", "unwrap_or_default", "expect", "clone",
        "into", "as_ref", "as_mut", "as_str", "as_slice", "to_string",
        "to_owned", "to_vec", "borrow", "borrow_mut", "lock", "read",
        "write", "collect", "filter", "for_each", "fold", "is_some",
        "is_none", "is_ok", "is_err", "ok", "err", "take", "replace",
        "flatten", "flat_map", "filter_map", "skip", "zip", "chain",
        "rev", "enumerate", "peekable", "any", "all", "find",
        "position", "last", "nth", "count", "sum", "cloned", "copied",
        "ok_or", "ok_or_else", "as_deref",
        # Channel receivers (std mpsc, smol, futures, flume, tokio all
        # spell it the same). Zed defines exactly one
        # ``try_recv`` (gpui's ``PriorityQueueState``), and once the
        # lifetimed-``self`` arity fix stopped rejecting it by
        # accident, 66 ``rx.try_recv()`` calls on ordinary channels
        # took it as their sole candidate. Its one real caller is in
        # the same file and resolves on that rung, before this guard.
        # ``try_send`` has no repo definition: a no-op today.
        "try_recv", "try_send",
    }
)  # fmt: skip

# Rust std method names that are ordinary method names elsewhere, so
# consulted only for a call in a ``.rs`` file. zed defines each exactly
# once, and with no type for the receiver the lone in-repo method took
# every call by that name; a sample of each name's remaining calls was
# wrong every time:
#
# - ``get_mut`` (``WatchPaths``) and ``contains_key`` (sum_tree's
#   ``TreeMap``): ``HashMap``/``BTreeMap``/``HashSet`` and
#   ``serde_json`` map values built by untyped ``let``s.
# - ``to_path_buf`` (``SanitizedPath``): ``Path``/``PathBuf`` values
#   from call results (``dir.path().to_path_buf()``).
# - ``len_utf8`` (gpui's ``WrapBoundaryCandidate``): ``char`` values.
# - ``random_range``/``random_bool`` (the scheduler's ``SharedRng``):
#   ``rand`` RNGs; the right calls sit in the defining file and resolve
#   on the same-file rung before this guard.
# - ``saturating_add`` (settings_ui's ``NumberFieldType``, a trait the
#   integer types implement): integer arithmetic; its one right call is
#   in the same file.
# - ``try_into`` (gpui's ``ElementId``, through ``impl
#   TryInto<SharedString>``): std's ``TryInto`` on byte slices,
#   integers, struct literals and generic ``C: TryInto<X>`` values.
#
# ``abs``, ``len_utf16``, ``signum`` and ``pow`` stay out: their lone
# owners (gpui's ``Pixels``, ``ChunkSlice``) have real callers through
# untyped values too, and the guard would drop those with the rest.
_RUST_STD_ONLY_METHOD_NAMES = frozenset(
    {
        "get_mut", "contains_key", "to_path_buf", "len_utf8",
        "random_range", "random_bool", "saturating_add", "try_into",
    }
)  # fmt: skip

# C++ standard-container, ``std::optional``/``std::pair`` and
# ``absl::Status`` members. Consulted only for a call in a C/C++ file
# (``size``/``status``/``message`` are everyday method names in every
# other language). A sample of tensorflow's resolved calls under these
# names was wrong every time: ``scope.status()`` on ``Input.status``,
# ``vec.size()`` on ``AttrSlice.size``, ``s.ok()`` on the experimental
# C API's ``Status.ok``. ``data``, ``get``, ``value``, ``at``,
# ``reset``, ``release``, ``DebugString`` and ``ToString`` stay out:
# ``Tensor.data()`` and the ``DebugString()`` family are real in-repo
# API with real callers.
_CPP_STD_METHOD_NAMES = frozenset(
    {
        "size", "begin", "end", "empty", "push_back", "emplace_back",
        "insert", "erase", "clear", "front", "back", "swap", "reserve",
        "resize", "c_str", "substr", "length", "first", "second",
        "has_value", "value_or", "ok", "status", "message", "code",
    }
)  # fmt: skip

# JS/TS iterator, string and body built-ins: ``keys``/``entries``/
# ``values`` on every ``Map``, ``Set``, array and ``Object`` iterator,
# ``String.prototype.normalize``, and the ``Response``/``Blob`` body
# readers. An untyped receiver calling one of these took the repo's one
# ``FileStateCache.keys`` or was ambiguous among every repo
# ``normalize``, and ``res.text()`` on what an injected ``fetchFn``
# returned took the repo's one ``Cursor.text``. Gated to JS/TS paths,
# so Java's enum ``values()`` and Python's ``dict.keys()`` are
# untouched.
_JS_BUILTIN_METHOD_NAMES = frozenset(
    {
        "keys", "entries", "values", "normalize",
        "text", "json", "arrayBuffer", "blob",
    }
)  # fmt: skip

# AssertJ/JUnit/Hamcrest fluent-assertion chain terminals
# (``assertThat(x).isTrue()``, ``assertThat(list).hasSize(3)``). Same
# false-positive shape as the three sets above, just for Java's
# dominant assertion-library idiom: a receiver-qualified call whose
# receiver is an untyped ``assertThat(...)`` chain result reaches this
# guard, and these names are called constantly across test suites
# rather than naming an in-repo type sharing the name. Confirmed live
# against spring-boot: a single real
# ``ResolvedDockerHost.isTrue`` caller had its fan-in inflated to 1,103
# by unrelated AssertJ ``.isTrue()`` chain calls (~1,100x inflation).
_JAVA_ASSERTION_METHOD_NAMES = frozenset(
    {
        "isTrue", "isFalse", "isEqualTo", "isNotEqualTo", "isNotNull",
        "isNull", "isEmpty", "isNotEmpty", "isPresent", "isAbsent",
        "hasSize", "contains", "containsExactly", "doesNotContain",
        "isInstanceOf", "isSameAs", "isNotSameAs",
    }
)  # fmt: skip

# Methods of the JDK's core types: ``Object``, the collections and
# ``Map.Entry``, ``Iterator``, ``Stream``, ``Optional``, ``String``/
# ``StringBuilder``, the boxed numbers, threads and executors, IO
# streams, ``Class`` and ``java.util.function``. Consulted by the Java
# overload rung only (``_java_overloads_by_count``), and only for a
# receiver the walk didn't type, never by the noise guard: these repos
# define the names for real, and on spring-boot and tensorflow a
# sole-rung guard lost more right edges (``docker.container().wait(..)``,
# ``Shape.size(0)``) than wrong ones. The overload rung is different:
# tensorflow's one class owning every in-repo ``add`` turned 125
# ``list.add(x)`` calls into edges.
_JAVA_STD_METHOD_NAMES = frozenset(
    {
        # Object
        "equals", "hashCode", "getClass", "wait", "notify", "notifyAll",
        # Collection, List, Set, Queue, Deque
        "add", "addAll", "remove", "removeAll", "removeIf", "retainAll",
        "containsAll", "size", "clear", "iterator", "toArray", "stream",
        "parallelStream", "set", "subList", "listIterator", "sort",
        "offer", "poll", "peek", "addFirst", "addLast", "removeFirst",
        "removeLast", "getFirst", "getLast",
        # Map, Map.Entry
        "put", "putAll", "putIfAbsent", "getOrDefault", "containsKey",
        "containsValue", "keySet", "values", "entrySet",
        "computeIfAbsent", "computeIfPresent", "compute", "merge",
        "getKey", "getValue", "setValue",
        # Iterator
        "hasNext", "next",
        # Stream
        "flatMap", "collect", "findFirst", "findAny", "anyMatch",
        "allMatch", "noneMatch", "sorted", "distinct", "limit", "skip",
        "toList", "mapToInt", "mapToObj", "mapToLong", "boxed", "min",
        "max",
        # Optional
        "ifPresent", "orElse", "orElseGet", "orElseThrow",
        # String, StringBuilder, CharSequence, Comparable
        "length", "append", "isBlank", "strip", "matches",
        "equalsIgnoreCase", "toCharArray", "getBytes", "chars",
        "compareTo",
        # boxed numbers
        "intValue", "longValue", "doubleValue", "floatValue",
        "booleanValue",
        # Thread, Executor, Future, CountDownLatch
        "interrupt", "sleep", "submit", "shutdown", "shutdownNow",
        "awaitTermination", "isDone", "countDown", "await",
        # IO streams
        "flush", "readLine", "readAllBytes", "transferTo", "available",
        # Class
        "getSimpleName", "isInstance", "isAssignableFrom", "cast",
        "getResourceAsStream", "getResource", "getClassLoader",
        "getDeclaredMethod", "getMethod", "newInstance",
        # java.util.function
        "apply", "accept", "andThen", "compose",
    }
)  # fmt: skip

# Generic builder-pattern terminal method name, shared across
# Java/Kotlin/Go/Rust builder idioms alike (``SomeBuilder.build()``)
# -- not JS-flavored like ``_CHAIN_BUILDER_METHOD_NAMES`` above, which
# only covers Zod/Commander's specific fluent APIs. Same false-positive
# shape: a receiver-qualified call whose receiver isn't provably typed
# as the repo's own like-named builder reaches this guard purely on
# "otherwise unique repo-wide" name evidence. Confirmed live against
# spring-boot: a repo-defined ``Builder.build`` read 43
# real callers plus 1,131 additional ambiguous-but-uncounted sites from
# unrelated builder types across the codebase.
#
# Deliberately narrower than an earlier proposal, which also
# suggested ``of``/``from``/``with``: dropped after finding real
# collisions during implementation, not merely speculative risk --
# this repo's own resolver test fixtures already use a same-file
# ``build`` method as an incidental placeholder name in two unrelated
# ladder-step tests, and ``from`` in particular is Rust's own trait
# convention name (``impl From<X> for Y { fn from(x: X) -> Y }`) --
# virtually every Rust repo defines many legitimate, resolvable
# same-named ``from`` methods, so denylisting it repo-wide (this guard
# is not language-gated) would trade a modest inflation fix for a much
# larger true-resolution loss on a language dekko already invests
# heavily in getting right. ``of``/``with`` were dropped alongside ``from`` for
# consistency (no repro evidence backs them individually either) with
# nothing lost, since the confirmed spring-boot repro is specifically
# ``Builder.build()``.
_BUILDER_METHOD_NAMES = frozenset({"build"})

# Node's core module names -- a bare (non-relative) JS/TS import source
# exactly matching one of these is never a same-named local file,
# regardless of stem collision (claude-buddy: `import
# { join } from "path"` was matching a repo's own `server/path.ts`
# purely on stem equality, inflating `affected`/`workset`'s impacted-
# test count with false positives).
# Deliberately short: only names common enough to plausibly collide
# with a real repo module name are worth hard-coding here; extend as
# new collisions turn up, same maintenance model as
# ``BUILTIN_METHOD_NAMES``.
_NODE_BUILTIN_MODULE_NAMES = frozenset(
    {
        "path", "fs", "os", "util", "events", "stream", "crypto",
        "http", "https", "net", "url", "querystring", "buffer",
        "child_process", "assert", "zlib", "readline", "dns", "tls",
        "cluster", "timers", "string_decoder", "vm", "module",
        "constants", "worker_threads", "perf_hooks",
    }
)  # fmt: skip

_JS_TS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

# Well-known ambient/global receiver objects -- the receiver-side
# counterpart to ``AMBIENT_GLOBAL_NAMES`` above, which only covers
# *receiverless* bare calls. None of the five method-name denylists
# above check the call's *receiver*, only its method name, so a
# receiver-qualified call to a well-known global object (``console``,
# ``process``, ``window``, ...) whose method name isn't itself in one
# of those sets still reaches the bare-name ambiguous/single-candidate
# fallback. Confirmed live against claude-buddy:
# ``console.warn("...")`` in ``cli/validate-species.ts`` was reported
# ambiguous against 7 unrelated same-named free-function ``warn()``
# definitions, since ``warn`` is in none of the five method-name sets.
# A receiver-object match is a stronger, name-independent signal than
# any single method name -- every method on ``console`` is noise, not
# just ``warn`` -- so this is checked before the method-name sets, not
# folded into them.
_AMBIENT_GLOBAL_RECEIVERS = frozenset(
    {
        "console", "process", "window", "document", "global",
        "globalThis", "localStorage", "sessionStorage", "navigator",
    }
)  # fmt: skip

# The JS/TS objects a receiver can name without the file binding them:
# the ECMAScript built-ins, the common host statics, and the ambient
# receivers above. A call on one is the language's or the host's, never
# a repo method, unless the file binds the name or the repo declares a
# type called that (``_js_global_receiver``).
_JS_GLOBAL_RECEIVERS = _AMBIENT_GLOBAL_RECEIVERS | frozenset(
    {
        "Math", "JSON", "Object", "Array", "Promise", "Date", "Number",
        "String", "Boolean", "Symbol", "BigInt", "Reflect", "Proxy",
        "Intl", "Atomics", "RegExp", "Error", "Map", "Set", "WeakMap",
        "WeakSet", "ArrayBuffer", "DataView", "Uint8Array", "Buffer",
        "URL", "URLSearchParams", "AbortSignal", "Response", "Headers",
        "performance", "WebAssembly", "location", "history",
    }
)  # fmt: skip

# The built-in type a literal receiver head stands for, as the extractor
# writes the head: a string or template literal is ``""``, an array
# ``[]``, a regex ``/…/``.
_JS_LITERAL_HEADS = {'""': "String", "[]": "Array"}
_JS_NUMBER_HEAD = re.compile(r"^\(?-?\d[\d_.eExXn]*\)?$")


def is_guarded_method_name(name: str, path: str = "") -> bool:
    """Whether a receiver call with this method name is never resolved.

    The five method-name denylists that ``_is_noise_call`` applies to a
    receiver call (``x.name(...)``, receiver not exactly ``self``/
    ``this``) in any language: built-in methods, chain-builder methods,
    Rust std methods, Java assertions and ``build``; plus, when
    ``path`` is a C/C++ file, the C++ standard-library members, when
    it is a Rust file, the Rust std names that are everyday method
    names elsewhere, and when it is a JS/TS file, the iterator and
    string built-ins. Such a
    call goes external however many same-named repo symbols exist, so
    it never shows up as ambiguous either. ``unused``'s dispatch check
    reads this, the one copy of the lists, to see those calls as
    possible dispatch sites.

    Args:
        name: A call's bare method name.
        path: The call's (or the candidate symbol's) file; only a
            C/C++ path adds the C++ list, only a ``.rs`` path the
            Rust-only list, and only a JS/TS path the JS/TS list.

    Returns:
        True when the noise guard sends a receiver call with this name
        external.
    """
    return (
        name in BUILTIN_METHOD_NAMES
        or name in _CHAIN_BUILDER_METHOD_NAMES
        or name in _RUST_STD_METHOD_NAMES
        or name in _JAVA_ASSERTION_METHOD_NAMES
        or name in _BUILDER_METHOD_NAMES
        or (name in _CPP_STD_METHOD_NAMES and path.endswith(_CPP_EXTENSIONS))
        or (name in _RUST_STD_ONLY_METHOD_NAMES and path.endswith(".rs"))
        or (
            name in _JS_BUILTIN_METHOD_NAMES
            and path.endswith(_JS_TS_EXTENSIONS)
        )
    )


def _is_noise_call(
    call: _Referable,
    file_imports: dict[str, Import],
    repo_stems: set[str],
) -> bool:
    """Whether this call is likely a built-in/global, not a repo symbol.

    Checked right before the single-/pair-candidate fast paths in
    ``_pick_candidate`` — after every receiver-aware disambiguation
    step has already failed to find real evidence, this rejects the
    "it happens to be the only same-named repo symbol" guess for
    names strongly associated with language built-ins or ambient
    globals, in favor of leaving the call ambiguous/unresolved rather
    than silently inflating an unrelated symbol's fan-in.

    Args:
        call: The raw call or reference being resolved.
        file_imports: Local name to import record for the calling
            file.
        repo_stems: Every repo file's matching stem (see
            ``_repo_stem``), used to tell an external import from a
            same-repo one.

    Returns:
        True when the call should be treated as noise rather than
        resolved via the single-candidate fast path.
    """
    if _shadowed_by_external_import(call, file_imports, repo_stems):
        return True
    if not call.receiver:
        return call.name in AMBIENT_GLOBAL_NAMES
    # An *exact* self/this receiver (no further chain) is the shape
    # ``_self_container`` already resolves when the class defines a
    # like-named method; a multi-segment chain rooted at self/this
    # (``this.options.authToken.trim()``) is a property/value access,
    # not a sibling-method call, and must not be exempted here — the
    # `receiver` text is the raw expression before the final call, so
    # only an exact match is the single-token shape `_self_container`
    # itself checks.
    if _language_self_receiver(call):
        return False
    first = _PATH_SPLIT.split(call.receiver)[0]
    if first in _AMBIENT_GLOBAL_RECEIVERS:
        return True
    return is_guarded_method_name(call.name, call.path)


def _language_self_receiver(call: _Referable) -> bool:
    """Whether ``call``'s receiver is exactly a self name its language
    has. In Rust ``this`` is an ordinary binding (a gpui closure
    parameter, a ``match`` arm), and Python's are only ``self`` and
    ``cls``, so neither gets ``this`` (nor Python ``Self``)."""
    if call.receiver not in _SELF_RECEIVERS:
        return False
    if call.path.endswith(_PY_EXTENSIONS):
        return call.receiver in _PY_SELF_RECEIVERS

    return not (call.receiver == "this" and call.path.endswith(".rs"))


def _shadowed_by_external_import(
    call: _Referable,
    file_imports: dict[str, Import],
    repo_stems: set[str],
) -> bool:
    """Whether a bare (no-receiver) call's own name is a local import.

    ``expect(...)`` in a file that does ``import { expect } from
    "vitest"`` always means the imported ``expect`` — JS/TS lexical
    scoping means an import binding shadows every other same-named
    thing in that file, including an unrelated repo symbol the
    bare-name index happens to find. Restricted to receiver-less calls
    since an import only binds the identifier itself, not an arbitrary
    method name reached through some other receiver.

    Args:
        call: The raw call or reference being resolved.
        file_imports: Local name to import record for the calling
            file.
        repo_stems: Every repo file's matching stem, used to tell an
            external import from a same-repo one.

    Returns:
        True when ``call.name`` is imported in this file from a
        source matching no file in the repo.
    """
    if call.receiver:
        return False
    imp = file_imports.get(call.name)
    if imp is None:
        return False
    return not _import_is_in_repo(imp, repo_stems)


# Wrapper type names whose own instance methods pass straight through
# to their inner type ``T`` (Rust ``Box<T>``/``Rc<T>``/``Arc<T>``/
# ``Ref<T>``/``RefMut<T>``, Python ``Optional[T]``). Every entry here
# is *tried itself first* (see ``_typed_param_token_candidates``), then
# the search continues one layer in if that doesn't match — it isn't
# a claim that the wrapper is *never* the real receiver, only that
# dekko can't always see when a call is written against the wrapper's
# *contents* instead (a closure/rebind/destructure local dekko has no
# way to attribute a declared type to). A genuine collection type
# (``Vec``, ``List``, ``Array``, ``Promise``, ``HashMap``,
# ``BTreeMap``, ...) stays *opaque*: the method belongs to the
# collection itself, and there's no equivalent "same-name rebind to
# the element type" idiom to protect. On zed,
# ``active_rows: &BTreeMap<DisplayRow, u8>`` then
# ``active_rows.get(..)`` used to try *every* remaining identifier —
# including ``DisplayRow``, a generic argument, never the receiver's
# own type — and land on an unrelated crate's ``DisplayRow.get``.
# ``_typed_param_token_candidates`` stops descending as soon as it
# hits the first opaque wrapper, so a collection's own generic
# arguments are never tried; a reference/mutability qualifier token
# (``&mut Foo``, ``mut Foo``) is skipped outright, never itself tried
# or counted as a wrapper.
#
# Every entry past ``Optional`` here is a deliberate choice against
# the obvious reading, which treats ``Entity<T>`` (and, by the same
# shape, ``Option``/``Result``/``Mutex``/etc.) as *opaque*.
# Live-measuring that literal choice against zed first showed
# -3888/+156 edges, two orders of magnitude past the ~9 zed edges
# expected, with ``ambiguous`` jumping +3207 --
# treating ``Entity`` as fully opaque broke it. Each addition below is
# read against source, not guessed:
#
# - ``Entity``/``WeakEntity``: gpui's shared-mutable-cell handle
#   (semantically ``Rc<RefCell<T>>``). Dominant real shape:
#   ``entity.update(cx, |inner, cx| inner.method())`` -- the closure
#   parameter is named the same as the outer ``Entity<Buffer>``
#   parameter, and the method call inside is real, on ``Buffer``
#   (verified: ``crates/action_log/src/action_log.rs::
#   ActionLog.reject_edits_in_ranges``).
# - ``Mutex``: the identical shape via ``let x = x.lock();`` instead
#   of a closure (verified:
#   ``crates/agent/src/db.rs::ThreadsDatabase.save_thread_sync``,
#   ``connection: &Arc<Mutex<Connection>>`` then
#   ``let connection = connection.lock(); connection.exec_bound(..)``).
# - ``Option``/``Result``: Rust's own irrefutable-destructure idiom,
#   ``let Some(x) = x else { .. };``/``let Ok(x) = x else { .. };``,
#   rebinds the *same name* to the unwrapped inner value -- as
#   pervasive in real Rust as the ``Entity``/``Mutex`` shapes above
#   (verified: ``crates/language/src/language_settings.rs::
#   LanguageSettings.resolve``, ``buffer: Option<&'a Buffer>`` then
#   ``let Some(buffer) = buffer else { .. }; buffer.file()``). Unlike
#   a plain collection, there is no way to call a method through an
#   un-destructured ``Option``/``Result`` at all, so this doesn't
#   weaken the collection-argument guard the way it might first
#   appear to.
#
# All of the above still have real methods of their own
# (``Entity::clone``/``downgrade``, ``Mutex::lock``/``try_lock``), so
# none of them are purely transparent either -- confirmed by
# re-measuring after the Entity-only fix (still -3708/+158, newly-LOST
# dominated by ``Entity.clone`` targets). Every entry is tried, outer
# type first (see ``_typed_param_token_candidates``), and whichever
# one actually has a matching candidate wins. ``Option``/``Result``
# themselves never do (no in-repo ``TYPE_KINDS`` symbol names them,
# since they're foreign) -- ``_typed_param_match``'s own in-repo-type
# gate for a parameterized token is what keeps a coincidental foreign-
# type-local-impl match (zed's own ``impl Into<SelectionEffects> for
# Option<Autoscroll>``) from absorbing an unrelated ``Option<X>``'s
# ``.into()`` call; that gate is unaffected by adding them here.
# ``RwLock`` and ``RefCell`` hand out their contents the way ``Mutex``
# does (``.read()``, ``.borrow_mut()`` are transparent calls).
_TRANSPARENT_TYPE_WRAPPERS = frozenset(
    {
        "Box", "Rc", "Arc", "Ref", "RefMut", "Optional",
        "Entity", "WeakEntity", "Mutex", "RwLock", "RefCell",
        "Option", "Result",
    }
)  # fmt: skip
_TYPE_QUALIFIER_WORDS = frozenset({"mut", "const", "ref", "readonly"})
_TYPE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


_OBJECT_TYPE_FIELD = re.compile(r"([A-Za-z_$][\w$]*)\??\s*:\s*([A-Z][\w$]*)")


def _object_type_field_tokens(
    type_text: str, receiver: str
) -> list[tuple[str, bool]] | None:
    """Receiver-type tokens for a TS/JS inline object-type parameter.

    ``input: { bot: Chat; client: HubSessionClient; ... }`` is not a
    wrapper around one type: each field carries its own, and the call
    site says which one it means (``input.client.getSchedule(..)``).
    The outermost-token rule in ``_typed_param_token_candidates`` was
    written for ``Wrapper<T>`` shapes; applied here it stopped at
    ``Chat``, the first field's type, and measurement found it had
    dropped 9 correct ``HubSessionClient.*`` edges on cline.

    Args:
        type_text: The parameter's declared type, as written.
        receiver: The call's receiver text (``input.client``).

    Returns:
        ``None`` when ``type_text`` isn't an inline object type, so the
        caller falls back to the ordinary token chain. Otherwise the
        single field type the receiver's second segment names, or an
        empty list when it names none (a call made directly on the
        object literal, or on a field this type doesn't declare).
    """
    if not type_text.lstrip().startswith("{"):
        return None
    segments = _PATH_SPLIT.split(receiver)
    if len(segments) < 2:
        return []
    fields = dict(_OBJECT_TYPE_FIELD.findall(type_text))
    field_type = fields.get(segments[1])
    return [(field_type, False)] if field_type else []


def _typed_param_token_candidates(
    type_text: str,
) -> list[tuple[str, bool]]:
    """Ordered type-name tokens to try as the declared type's own
    receiver type, outermost first.

    Every transparent wrapper (``_TRANSPARENT_TYPE_WRAPPERS``) is
    itself tried — it can have real methods of its own — and then the
    search continues one layer in, since it *also* commonly wraps a
    type whose methods are reached some other way dekko can't see
    (Rust's ``Box``/``Rc``/``Arc``/``Ref``/``RefMut`` deref coercion;
    gpui's ``Entity<T>``/``Mutex<T>``-family shadowing idioms, see
    ``_TRANSPARENT_TYPE_WRAPPERS``'s own comment). The chain stops
    the moment it reaches an *opaque* wrapper or a plain type name —
    that token is tried, but the search never descends into ITS own
    generic arguments (a collection's key/value type parameters are
    never the receiver).

    A lowercase-leading token is skipped outright — never tried, never
    counted as a stop — rather than treated as the type itself. Every
    language dekko indexes names a defined type (class/struct/
    interface/...) in PascalCase by convention, so a lowercase segment
    is always a module/namespace qualifier (Rust ``watch::Receiver``,
    ``std::collections::BTreeMap``), never the type. Without this, a
    scoped path's own leading module segment (``watch`` in
    ``watch::Receiver<()>``) would itself become the one token tried
    — the real type, ``Receiver``, right behind it, never reached
    (live-testing on zed: ``needs_refresh: watch::Receiver<()>`` then
    ``needs_refresh.changed()`` regressed exactly this way while this
    fix was in progress).

    A JVM nested path (``Health.Builder``) yields its outer type first;
    a parameter typed that way is walked by its path instead
    (``_walk_nested_param``) and never reaches these tokens.

    Args:
        type_text: A declared parameter's type, as written.

    Returns:
        ``(token, is_parameterized)`` pairs to try, in order — empty
        when ``type_text`` has no identifier tokens at all.
        ``is_parameterized`` is True when the token is immediately
        followed by ``<`` (it takes its own type arguments) — read by
        ``_typed_param_match`` to decide whether the token needs an
        in-repo-type check before being tried (see that function's own
        docstring for why a parameterized token needs it and a bare
        one doesn't).
    """
    tokens: list[tuple[str, bool]] = []
    for match in _TYPE_TOKEN_RE.finditer(type_text):
        token = match.group()
        if token in _TYPE_QUALIFIER_WORDS:
            continue
        if not token[:1].isupper():
            continue
        is_parameterized = type_text[match.end() : match.end() + 1] == "<"
        tokens.append((token, is_parameterized))
        if token not in _TRANSPARENT_TYPE_WRAPPERS:
            break
    return tokens


# ---------------------------------------------------------------------
# The receiver walk
#
# The structural rungs type a receiver at depth zero only: ``self`` is
# the caller's container, a typed parameter is its annotation, a
# written ``Type`` is that type. A chained receiver (``self.hub.call()``,
# ``ctl.hub.call()``, ``Type.field.call()``) is typed here by walking
# its segments: hop zero is that same evidence, and each later segment
# is a field (``Symbol.fields``) of the type reached so far. The walk
# says ``typed`` (the types the receiver can be, outermost wrapper
# first), ``foreign`` (a type outside the repo: the call is external)
# or ``unknown`` (the ladder decides, as it did before).


@dataclass(frozen=True)
class WalkResult:
    """What walking a chained receiver found.

    Attributes:
        kind: ``"typed"``, ``"foreign"`` or ``"unknown"``.
        layers: For ``typed``, the in-repo types the receiver can be,
            one tuple per layer of a wrapper chain (``Entity<View>`` is
            ``Entity`` then ``View``), outermost first; each tuple holds
            the same-named types the name could mean.
        open: Whether a deeper layer is a type the walk can't read (a
            type parameter), so a member missing from ``layers`` may
            still be there.
        type_args: For ``foreign``, whether the type text carried type
            arguments (``std::vector<Foo>``), so a call on it can hand
            one of them back.
        type_name: For ``typed``, whether the receiver is a type's name
            (``Ids.of(..)``): static dispatch, so the type's own and
            inherited members count, never its implementors'.
    """

    kind: str
    layers: tuple[tuple[Symbol, ...], ...] = ()
    open: bool = False
    type_args: bool = False
    type_name: bool = False


_WALK_UNKNOWN = WalkResult("unknown")
_WALK_FOREIGN = WalkResult("foreign")
_WALK_FOREIGN_WITH_ARGS = WalkResult("foreign", type_args=True)

_WALK_SEGMENT_SPLIT = re.compile(r"->|::|\.")
# Languages whose methods use a field without ``this``; C has no
# methods.
_BARE_FIELD_LANGUAGES = frozenset({"java", "kotlin", "cpp"})
_WALK_PLAIN_NAME = re.compile(r"[A-Za-z_$][\w$]*\Z")
# A JS/TS private name (`this.#disk`) keeps its `#`, as its field does.
_WALK_SEGMENT = re.compile(r"#?[A-Za-z_$][\w$]*(?:\(\))?\Z|\d+\Z")
# Calls that hand back what they're called on (a lock guard, a cell
# borrow, an unwrap, an awaited future), so the type walks through.
_WALK_TRANSPARENT_CALLS = frozenset(
    {
        "lock",
        "read",
        "write",
        "borrow",
        "borrow_mut",
        "unwrap",
        "expect",
        "as_ref",
        "as_mut",
        "clone",
        "deref",
        "deref_mut",
        "get_mut",
        "unwrap_or_default",
        "as_deref",
    }
)
# A declared return type meaning "the type it's called on": Rust
# ``Self``, TS ``this``, and the conventional self-bound type
# parameter of a Java fluent builder.
_WALK_SELF_RETURN = re.compile(r"\b(?:Self|this|SELF)\b")
# A field type named by a nested-type path, ``ZipContent.Entry``.
_WALK_DOTTED_TYPE = re.compile(r"[A-Z]\w*(?:\.[A-Z]\w*)+\Z")
# The same nested path written with type arguments, ``Outer.Inner<T>``.
_WALK_JVM_NESTED_GENERIC = re.compile(r"([A-Z]\w*(?:\.[A-Z]\w*)+)\s*<.*>\Z")
# A type-use annotation inside a declared JVM type text:
# ``Outer.@Nullable Inner``, ``@Size(max = 3)``, Kotlin's
# ``@field:Valid``.
_DECLARED_TYPE_ANNOTATION = re.compile(r"@[\w.:]+(?:\([^)]*\))?\s*")
# Languages whose declared types can carry type-use annotations, and
# whose nested types are written ``Outer.Inner``.
_JVM_TYPE_LANGUAGES = frozenset({"java", "kotlin"})
# The first generic or indexed head in a type text: ``list[`` /
# ``std::vector<`` / ``map[``.
_WALK_GENERIC_HEAD = re.compile(r"([A-Za-z_]\w*)\s*[<\[]")
# A TS/JS/Python/Go type under a module binding, ``vscode.Uri``.
_WALK_MODULE_HEAD = re.compile(r"([a-z_]\w*)\.([A-Z]\w*)")
# A Rust type under a path, ``serde_json::Value``.
_WALK_RUST_HEAD = re.compile(r"([a-z_]\w*)::(?:[a-z_]\w*::)*([A-Z]\w*)")
_WALK_RUST_LOCAL_HEADS = frozenset({"crate", "self", "super"})
_WALK_MODULE_HEAD_LANGUAGES = frozenset(
    {"python", "go", "javascript", "typescript", "tsx"}
)
# A C/C++ cast receiver, ``llvm::cast<T>()`` or ``static_cast<const
# T*>()`` with its argument dropped: the value is a ``T``.
_JAVA_NEW_RECEIVER = re.compile(
    r"new\s+([A-Za-z_][\w.]*)\s*(?:<[^()]*>)?\s*\("
)
_PAREN_DEPTH = {"(": 1, ")": -1}
_WALK_CPP_CAST = re.compile(
    r"(?:[A-Za-z_]\w*\s*::\s*)*(?:static_cast|dynamic_cast|"
    r"reinterpret_cast|const_cast|cast|dyn_cast|cast_or_null|"
    r"dyn_cast_or_null|down_cast|cast_if_present|dyn_cast_if_present)"
    r"\s*<(.+)>\s*\(\)\Z",
    re.S,
)
# A type name inside a Java type's arguments (``Repo`` in
# ``Optional<Repo>``, ``Entry`` in ``Map<String, Entry>``).
_JAVA_TYPE_ARG_TOKEN = re.compile(r"\b[A-Z]\w*")
# Lowercase smart pointers whose methods are reached through ``->``.
_WALK_LOWER_WRAPPERS = frozenset(
    {"unique_ptr", "shared_ptr", "optional", "reference_wrapper"}
)
# Type texts that say nothing: the receiver could be anything.
_WALK_OPEN_TEXTS = frozenset({"any", "unknown", "object", "Any", "dyn"})
_WALK_SUPER_DEPTH = 4
# The names a method's own receiver goes by, per language. ``this`` is
# an ordinary identifier in Rust and Python (zed names closure
# parameters ``this``), and Go names its receiver like a parameter.
_WALK_SELF_NAMES: dict[str, frozenset[str]] = {
    "python": frozenset({"self", "cls"}),
    "rust": frozenset({"self", "Self"}),
    "go": frozenset(),
}
_WALK_DEFAULT_SELF_NAMES = frozenset({"this"})
# Members can live outside their type's file in these languages: a
# Rust ``impl`` or Go method anywhere in the crate or package, a C++
# out-of-line definition, a Kotlin extension.
_WALK_SPREAD_MEMBER_LANGUAGES = frozenset({"c", "cpp", "kotlin"})

# Reserved ``index`` namespace: ``_SUPERS_KEY + type id`` holds one
# stand-in per supertype name the type declares, and ``_SUPERS_KEY +
# "@" + name`` the same for a Rust ``impl Trait for Name`` the extractor
# couldn't attach to a symbol (``RawHeritage.subtype_name``). A
# stand-in's ``name`` is the clause's last segment and its ``qualname``
# the clause as written, without type arguments (``Api.Options``).
_SUPERS_KEY = "::supers::"
# A written type's arguments, ``<T>`` in ``Foo.Bar<T>``.
_TYPE_ARGUMENTS_TAIL = re.compile(r"<.*", re.S)
# Reserved ``index`` namespace: ``_SUBS_KEY + name`` holds every type
# that declares a supertype called ``name`` (its implementors).
_SUBS_KEY = "::subs::"

# Per-process memos for the walk's lookups. Cleared at the start of
# every ``resolve()`` and in each pool worker (``_reset_walk_memo``), so
# none outlives the index it read.
_WALK_FIELDS: dict[tuple[str, str], list[tuple[Field, Symbol]]] = {}
_WALK_SUPERS: dict[str, list[Symbol]] = {}
_WALK_TEXTS: dict[tuple[str, str], WalkResult] = {}
_WALK_TOKENS: dict[tuple[str, str], tuple[Symbol, ...] | None] = {}
_WALK_MEMBERS: dict[tuple[str, str, bool], list[Symbol]] = {}
# The Java enclosing-scope chain per caller id, and each type's in-repo
# supertypes with whether any is outside the repo, per type id.
_SCOPE_LEVELS: dict[str, tuple[Symbol, ...] | None] = {}
_SCOPE_SUPERS: dict[str, tuple[tuple[Symbol, ...], bool]] = {}
# Whether a type's supertype clauses (its own or an in-repo
# supertype's) name an in-repo Java type that didn't resolve, per id.
_SCOPE_UNREAD: dict[str, bool] = {}
# Python module (dotted, from the repo root) -> its file, and whether a
# Python class layer has a supertype clause up its chain the map can't
# place, per layer's ids.
_PY_MODULE_FILES: dict[str, str] = {}
_PY_SUPERS_UNREAD: dict[tuple[str, ...], bool] = {}
# Whether two Python classes are one, or one inherits from the other,
# per (class id, other class id).
_PY_RELATED: dict[tuple[str, str], bool] = {}


def _reset_walk_memo() -> None:
    """Forget every walk lookup; the index they read is being replaced."""
    for memo in (
        _WALK_FIELDS,
        _WALK_SUPERS,
        _WALK_TEXTS,
        _WALK_TOKENS,
        _WALK_MEMBERS,
        _SCOPE_LEVELS,
        _SCOPE_SUPERS,
        _SCOPE_UNREAD,
        _PY_MODULE_FILES,
        _PY_SUPERS_UNREAD,
        _PY_RELATED,
    ):
        memo.clear()
    _RUST_REACH_MEMO.bind([])


class _WalkCtx(NamedTuple):
    """The repo-wide tables the walk reads."""

    index: dict[str, list[Symbol]]
    by_name_path: dict[tuple[str, str], list[Symbol]]
    imports_by_file: dict[str, dict[str, Import]]
    repo_stems: set[str]


def _index_supertypes(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """Record each type's declared supertype names and each name's
    implementors (see ``_SUPERS_KEY``, ``_SUBS_KEY``)."""
    for fm in files:
        by_id = {sym.id: sym for sym in fm.symbols}
        for clause in fm.heritage:
            owner = clause.subtype_id or (
                "@" + clause.subtype_name if clause.subtype_name else ""
            )
            if owner:
                written = _TYPE_ARGUMENTS_TAIL.sub("", clause.text or "")
                index.setdefault(_SUPERS_KEY + owner, []).append(
                    _stand_in(clause.name, fm.path, written or clause.name)
                )
            sub = by_id.get(clause.subtype_id)
            if sub is not None:
                index.setdefault(_SUBS_KEY + clause.name, []).append(sub)


def _call_walk(
    call: RawCall,
    caller: Symbol | None,
    ctx: _WalkCtx,
) -> WalkResult:
    """Type a call's chained receiver by walking its segments.

    A receiver of one segment (``self``, ``w``, ``Type``) is left to
    the structural rungs, which already read it, unless its declaration
    types it, it is a bare field, or it is a JVM parameter typed by a
    nested path (``_walk_one_segment``): the typed-parameter rung reads
    only a type's outer token, which for ``Health.Builder`` lands on
    ``Health``'s same-named method. A C/C++ cast receiver
    (``llvm::cast<T>(v)``) is typed by its template argument.

    A Java call on an inline construction (``new Runner().run()``) is
    walked from the constructed type (``_java_constructed_type``).

    A foreign hop with more segments after it is ``unknown``: what it
    hands back may be in-repo. A C/C++ chain of calls on an outside type
    without type arguments stays foreign (``_foreign_holds_through``),
    and so does a Java chain of bare calls whose head is declared with
    an outside type (``_java_chain_stays_outside``).

    Args:
        call: The raw call being resolved.
        caller: Its enclosing symbol, or ``None`` at module level.
        ctx: The repo-wide tables.

    Returns:
        The walk's verdict on the whole receiver; ``unknown`` when the
        call has no chained receiver or its language has no fields.
    """
    spec = languages.spec_for_path(call.path)
    if spec is None or spec.field_query is None:
        return _WALK_UNKNOWN
    written = _walk_written_receiver(call, ctx)
    if written is not None:
        return written
    segments = _walk_segments(call.receiver)
    if segments is None:
        return _walk_one_segment(call, caller, ctx)
    nxt = segments[1] if len(segments) > 1 else None
    result, at = _walk_hop_zero(segments[0], nxt, call, caller, ctx)
    while at < len(segments) and result.kind == "typed":
        nxt = segments[at + 1] if at + 1 < len(segments) else None
        result, used = _walk_step(result, segments[at], nxt, ctx)
        at += used
    if result.kind == "foreign" and not _walk_only_transparent(segments[at:]):
        if _foreign_holds_through(result, segments[at:], call.path):
            return result
        # ``this.tasks.get(id).abort()`` on a ``Map``: the foreign hop
        # hands back something the walk can't name, not something
        # foreign.
        result = _WALK_UNKNOWN
    if result.kind == "unknown" and _java_chain_stays_outside(
        call, segments, ctx
    ):
        return _WALK_FOREIGN

    return result


def _walk_written_receiver(call: RawCall, ctx: _WalkCtx) -> WalkResult | None:
    """A receiver whose type is written in it: a C/C++ cast's template
    argument, the type of a Java ``new X(..)``, or a Rust number
    (``_walk_rust_number``). ``None`` when the receiver isn't one, or
    (Java) its type can't be read."""
    if _site_language(call.path) in _CPP_FAMILY:
        cast = _WALK_CPP_CAST.match((call.receiver or "").strip())
        if cast is not None:
            return _walk_type_text(cast.group(1), call.path, ctx)
    if call.receiver_type and call.path.endswith(".rs"):
        return _walk_rust_number(call, ctx)
    if (
        call.receiver_type
        and call.receiver == _OPAQUE_RECEIVER
        and _site_language(call.path) in _JS_FAMILY
    ):
        # ``(proc.stdout as unknown as Blob).text()``: the cast's type.
        return _walk_js_local_type(call, ctx)
    built = _java_constructed_type(call)
    if built is None:
        return None
    result = _walk_type_text(built, call.path, ctx)

    return None if result.kind == "unknown" else result


# The receiver text the extractor writes for an expression it can't
# name (``(x as T)``, ``f()[0]``).
_OPAQUE_RECEIVER = "(\u2026)"


def _walk_rust_number(call: RawCall, ctx: _WalkCtx) -> WalkResult | None:
    """A Rust receiver the extractor saw is a primitive number
    (``(x - 1.0).abs()``, ``4.try_into()``): the call is std's.

    It abstains when a repo trait can bring the name to an outside type
    (``impl Lerp for f32`` makes ``(x - 1.0).lerp(..)`` the repo's).
    """
    if _rust_trait_brings(call, ctx):
        return None

    return _WALK_FOREIGN


def _java_constructed_type(call: RawCall) -> str | None:
    """The type ``X`` when a Java call's whole receiver is ``new X(..)``.

    ``None`` for any other receiver, including a chain on the
    construction (``new X().a().b()``) and an anonymous class body
    (``new X() { .. }.m()``), whose type isn't ``X``'s.
    """
    if _site_language(call.path) != "java":
        return None
    text = (call.receiver or "").strip()
    head = _JAVA_NEW_RECEIVER.match(text)
    if head is None:
        return None
    depth = 0
    for at in range(head.end() - 1, len(text)):
        depth += _PAREN_DEPTH.get(text[at], 0)
        if depth == 0:
            return head.group(1) if at == len(text) - 1 else None

    return None


def _foreign_holds_through(
    result: WalkResult, rest: list[str], path: str
) -> bool:
    """Whether a foreign hop stays foreign through the segments after it.

    C and C++: when every later segment is a call and the outside type
    had no type arguments. ``v.getType().getElementType()`` on an
    ``mlir::Value`` asks MLIR's ``getType()`` for another MLIR value; a
    ``std::vector<Foo>`` can hand back its ``Foo`` (``front()``), and a
    field of an outside value can be anything.

    JS/TS: when no later segment is a call and the outside type had no
    type arguments. ``c.signal.throwIfAborted()`` on an
    ``AbortController`` reads a property the outside type declares,
    so it stays outside; a call after the hop
    (``this.tasks.get(id).abort()`` on a ``Map``) can hand back
    anything.
    """
    language = _site_language(path)
    if language in _CPP_FAMILY:
        return not result.type_args and all(s.endswith("()") for s in rest)
    if language in _JS_FAMILY:
        return not result.type_args and not any(s.endswith("()") for s in rest)

    return False


def _java_chain_stays_outside(
    call: RawCall, segments: list[str], ctx: _WalkCtx
) -> bool:
    """Whether a Java chain's head keeps every hop outside the repo.

    ``ds.getConnection().getMetaData().getURL()`` on a ``DataSource
    ds``: a method declared outside the repo returns a type declared
    outside it, so the last call can't land on the repo's one
    ``getURL``. Java's types are nominal, so this holds unless a hop
    is generic in something the repo declares: a type argument of the
    head's type (``Optional<Repo>.get()``), or a call's own argument,
    which the extractor rules out by recording the head's type
    (``RawCall.receiver_type``) only for a chain of bare calls.
    """
    text = call.receiver_type
    if not text or len(segments) < 2 or _site_language(call.path) != "java":
        return False
    if _walk_type_text(text, call.path, ctx).kind != "foreign":
        return False
    _, _, args = text.partition("<")

    return not any(
        _walk_type_token(token, call.path, ctx)
        for token in _JAVA_TYPE_ARG_TOKEN.findall(args)
    )


def _js_global_receiver(
    call: RawCall, ctx: _WalkCtx, file_imports: dict[str, Import]
) -> bool:
    """Whether a JS/TS call's receiver is a literal or a standard global.

    ``Math.max(..)``, ``Date.now()``, ``console.log(..)``,
    ``'a'.split('b')`` and ``/re/.exec(s)`` call the language's or the
    host's own objects. The noise guard catches some of them, but only
    after the same-file rung, so ``Date.now()`` in a file that defines
    ``now`` landed on it. A head the file binds (a parameter, a local,
    an import, a same-file symbol) is the file's own, and a repo JS/TS
    type of the head's name (a ``declare global`` augmentation of
    ``String``) may be what the call means, so neither is read as the
    global.
    """
    if not call.receiver or _site_language(call.path) not in _JS_FAMILY:
        return False
    first = _PATH_SPLIT.split(call.receiver)[0]
    if first in _JS_LITERAL_HEADS:
        head = _JS_LITERAL_HEADS[first]
    elif _JS_NUMBER_HEAD.match(first):
        head = "Number"
    elif call.receiver.startswith("/") and call.receiver.count("/") >= 2:
        head = "RegExp"
    elif (
        first in _JS_GLOBAL_RECEIVERS
        and call.bound is None
        and first not in file_imports
        and not ctx.by_name_path.get((first, call.path))
    ):
        head = first
    else:
        return False

    return not any(
        s.kind in TYPE_KINDS and s.language in _JS_FAMILY
        for s in ctx.index.get(head, ())
    )


def _settled_before_lookup(
    call: RawCall,
    caller_id: str,
    walk: WalkResult,
    ctx: _WalkCtx,
    file_imports: dict[str, Import],
    edges: dict[tuple[str, str], set[int]],
    external: dict[tuple[str, str], set[int]],
) -> bool:
    """Record a call the candidate ladder never sees, if this is one.

    A bare call to a parameter (see ``_bare_call_is_param``), a JS/TS
    call on a literal or a standard global (``_js_global_receiver``),
    and a call whose receiver is typed outside the repo or names an
    outside import. Returns whether the call was recorded.
    """
    if _bare_call_is_param(call):
        _resolve_param_call(call, caller_id, ctx.index, edges, external)
        return True
    if (
        walk.kind == "foreign"
        or _js_global_receiver(call, ctx, file_imports)
        or _receiver_is_external(call, file_imports, ctx.repo_stems)
    ):
        external.setdefault((caller_id, call.text), set()).add(call.line)
        return True

    return False


def _walk_non_null_local(call: RawCall, ctx: _WalkCtx) -> WalkResult | None:
    """A TS ``x!`` receiver read through ``x``'s declaration only
    (``let c: AbortController | undefined`` then ``c!.abort()``)."""
    receiver = call.receiver or ""
    if not receiver.endswith("!") or not _WALK_PLAIN_NAME.match(receiver[:-1]):
        return None

    return _walk_local_type(call, ctx)


def _walk_one_segment(
    call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> WalkResult:
    """A one-segment receiver: walked when its declaration types it, it
    is a bare field, or it is a JVM parameter typed by a nested path.

    ``result_type.getElementType()`` on a C++ ``ShapedType`` parameter
    is read from the declaration (``_walk_declared_receiver``).
    ``repository.findAll()`` in Java, Kotlin or C++ is a call on the
    caller's field. ``builder.up()`` on a ``Health.Builder builder``
    parameter is walked too (``_walk_nested_param``), and so is a Java
    type name (``_walk_java_type_name``). Every other one-segment
    receiver (self, a typed parameter) stays with the structural rungs.
    """
    receiver = call.receiver or ""
    if not _WALK_PLAIN_NAME.match(receiver):
        return _walk_non_null_local(call, ctx) or _WALK_UNKNOWN
    declared = _walk_declared_receiver(receiver, call, caller, ctx)
    if declared is not None:
        return declared
    nested = _walk_nested_param(receiver, call, caller, ctx)
    if nested is not None:
        return nested
    result, _ = _walk_bare_field(receiver, None, call, caller, ctx)
    if result.kind == "unknown":
        named = _walk_java_type_name(receiver, call, caller, ctx)
        if named is not None:
            return named

    return result


def _walk_java_type_name(
    name: str, call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> WalkResult | None:
    """A Java receiver ``X`` in ``X.m(..)`` that names an in-repo type,
    walked as that type.

    Java reads a name as a variable before a type, so a parameter or
    local called ``X`` (``call.bound``) keeps it, and an ALL_CAPS name
    is a constant. A type is looked up first in the caller's enclosing
    classes and the member types their supertypes declare
    (``_java_scope_type``, outside of an anonymous class body), then
    through imports: it must be one the file declares, a single-type
    import names, or the file's package holds. The nearest-by-path
    guess would read ``System.getProperty(..)`` (``java.lang``, never
    imported) as some nested ``System`` type.

    Returns:
        A ``typed`` result with ``type_name`` set, else ``None``.
    """
    if (
        _site_language(call.path) != "java"
        or call.bound is not None
        or not _JVM_TYPE_SEGMENT.fullmatch(name)
        or _JVM_CONSTANT_SEGMENT.fullmatch(name)
    ):
        return None
    if caller is not None and not call.anonymous:
        # A class extending a framework type still reads imports: its
        # outside supertype rarely hides an imported in-repo type.
        scoped, stopped = _java_scope_type(
            name, caller, ctx, stop_at_open=False
        )
        if stopped:
            return None
        if scoped is not None:
            return WalkResult("typed", ((scoped,),), type_name=True)
    found = _walk_type_token(name, call.path, ctx)
    if not found:
        return None
    imp = ctx.imports_by_file.get(call.path, {}).get(name)
    if not (
        all(s.path == call.path for s in found)
        or _walk_jvm_named(list(found), imp, call.path)
    ):
        return None

    return WalkResult("typed", (tuple(found),), type_name=True)


def _walk_declared_receiver(
    name: str, call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> WalkResult | None:
    """A one-segment receiver typed by its declaration, walked from it.

    The one place a language reads a plain-name receiver's declared
    type (a parameter's, or a local's where the extractor records it)
    ahead of the structural rungs. A branch returns the walk's verdict,
    which the resolver applies like any walk: ``foreign`` sends the
    call external, ``typed`` narrows it to that type's members (one is
    the target, several narrow the ladder), ``unknown`` leaves it to
    the ladder. ``None`` means the language has no reading for this
    receiver, and the one-segment rules below run as before.

    C and C++: a typed local (``RawCall.receiver_type``), else a typed
    parameter of the caller. The typed-parameter rung compares
    ``Type.name`` with qualnames, which a namespaced C++ member never
    matches, an outside type (``mlir::Value``, ``std::vector<int>``)
    gives it nothing to say, and nothing read a local's type at all, so
    the ladder's sole candidate took the call.

    Python: ``self``/``cls``, declared by the method's class
    (``_walk_python_self``).

    Java and Kotlin: a parameter or local declared with a type the walk
    can read, outside or in-repo (``_walk_jvm_declared``).

    Rust and JS/TS: a typed parameter, kept only when its type is outside
    the repo (``_walk_outside_param``; Rust first checks the reading can
    be trusted, ``_walk_rust_param``).
    """
    local = _walk_local_type(call, ctx)
    if local is not None:
        return local
    language = _site_language(call.path)
    if language in ("java", "kotlin"):
        return _walk_jvm_declared(name, call, caller, ctx)
    if caller is None:
        return None
    if language == "python":
        return _walk_python_self(name, call, caller, ctx)
    if language == "rust":
        return _walk_rust_param(name, call, caller, ctx)
    if language in _JS_FAMILY:
        param = _walk_param(caller, name)
        if param is None or _js_param_names_repo(param.type, call.path, ctx):
            return None
        return _walk_outside_param(name, caller, ctx)
    if language in _CPP_FAMILY:
        param = _walk_param(caller, name)
        if param is None or not param.type:
            return None
        result, _ = _walk_param_type(param, None, caller, ctx)
        return result

    return None


def _walk_rust_param(
    name: str, call: RawCall, caller: Symbol, ctx: _WalkCtx
) -> WalkResult | None:
    """A Rust parameter typed outside the repo, walked: the call is
    external.

    ``rng.random_range(0..9)`` on ``mut rng: StdRng`` can only be
    rand's, but nothing read the parameter's type when it named no
    repo type, so the ladder handed the call to the repo's one
    ``random_range``. Only a ``foreign`` verdict is kept; any other
    leaves the receiver to the rungs below, as before. It abstains when
    the outside reading may be wrong (``_rust_param_abstains``).

    Only a dot-call is judged: ``filter::init_env_filter(filter)``
    names the crate's ``filter`` module, whatever a parameter called
    ``filter`` holds.
    """
    if not _rust_is_dot_call(call):
        return None
    if name == "self":
        return _walk_rust_outside_self(call, caller, ctx)
    if _walk_is_self(name, call.path):
        return None
    param = _walk_param(caller, name)
    if param is None or not param.type:
        return None
    if _rust_param_abstains(param.type, call, ctx):
        return None

    return _walk_outside_param(name, caller, ctx)


_RUST_PRELUDE_TYPES = frozenset({"Option", "Result", "Vec", "String", "Box"})


def _walk_rust_outside_self(
    call: RawCall, caller: Symbol, ctx: _WalkCtx
) -> WalkResult | None:
    """``self`` in an ``impl`` for a type visibly outside the repo,
    walked: the call is external.

    ``self.get_mut(key)`` in ``impl MergeFrom for collections::HashMap``
    can only call the map's own method. Only an owner written as a path,
    a prelude type or a primitive counts: a bare owner name may be a
    repo type the walk can't see (windows-rs ``#[implement]`` types
    deref to one). It abstains when a repo trait can bring the name to
    an outside type, so ``self.merge_from(..)`` in ``impl MergeFrom for
    Option<T>`` keeps its edge.
    """
    # The segment before the method: an impl inside ``mod debug`` is
    # ``debug.Vec.method``.
    parts = caller.qualname.split(".")
    owner = parts[-2] if len(parts) > 1 else ""
    written = "::" in owner or owner in _RUST_PRELUDE_TYPES
    if not (written or owner in _RUST_PRIMITIVES):
        return None
    if _rust_trait_brings(call, ctx):
        return None
    if _walk_container(caller, ctx).kind != "unknown":
        return None
    result = _walk_type_text(owner, caller.path, ctx)

    return result if result.kind == "foreign" else None


_JS_TYPE_HEAD = re.compile(r"(?<![\w$.])[A-Za-z_$][\w$]*")
_JS_TYPE_ARGS = re.compile(r"<[^<>]*>")


def _js_param_names_repo(text: str | None, path: str, ctx: _WalkCtx) -> bool:
    """Whether a JS/TS parameter type may name a repo type the walk
    can't read.

    The walk reads a name the file neither imports nor defines as a
    global, which a module file can only mean. A script file (no
    ``import``/``export``) also sees every other script's top-level
    types, so a repo type of that name may be what it means. And a
    dotted path off an in-repo import (``p: NS.Thing`` with ``NS`` from
    the repo's own namespace) is the repo's whatever the walk made of it.
    Type arguments don't count: ``Map<string, Rule>`` is still ``Map``.
    """
    if not text:
        return False
    while True:
        stripped = _JS_TYPE_ARGS.sub("", text)
        if stripped == text:
            break
        text = stripped
    imports = ctx.imports_by_file.get(path, {})
    for token in _JS_TYPE_HEAD.findall(text):
        imp = imports.get(token)
        if imp is not None:
            if _js_import_in_repo(imp):
                return True
            continue
        if any(
            s.kind in TYPE_KINDS and s.language in _JS_FAMILY
            for s in ctx.index.get(token, ())
        ):
            return True

    return False


def _js_import_in_repo(imp: Import) -> bool:
    """Whether a JS/TS import binding comes from the repo: its specifier
    was followed to a repo file, is relative, or names a workspace
    package. (A scoped package such as ``@playwright/test`` is outside
    however its last segment reads.)"""
    return (
        bool(getattr(imp, "origins", ()))
        or imp.source.startswith(".")
        or isinstance(imp, _WorkspaceImport)
    )


def _walk_outside_param(
    name: str, caller: Symbol, ctx: _WalkCtx
) -> WalkResult | None:
    """The caller's parameter ``name``, walked only to call it outside.

    ``signal.throwIfAborted()`` on ``signal: AbortSignal`` or
    ``logger.debug(..)`` on a pino ``logger: PinoLogger`` can only reach
    the outside type's method. A ``foreign`` reading is the verdict; any
    other leaves the receiver to the rungs that already read a parameter
    typed in the repo.
    """
    param = _walk_param(caller, name)
    if param is None or not param.type:
        return None
    result, _ = _walk_param_type(param, None, caller, ctx)
    if result.kind != "foreign":
        return None

    return result


def _rust_trait_brings(call: RawCall, ctx: _WalkCtx) -> bool:
    """Whether a repo trait the caller's crate reaches can bring
    ``call.name`` to a value of an outside type.

    A trait in a crate the caller can't use is never in scope there:
    two other Cargo packages' ``trait Write`` kept
    ``stream.write_all(..)`` on a ``TcpStream`` parameter from reading
    as std's, and on zed a ``len`` trait method elsewhere did the same
    for ``text.len()`` on a ``&str``. A trait implemented for an
    outside type in a reachable crate is listed under the same key, so
    it still counts.
    """
    return any(
        not _rust_crate_unreachable(call, method, ctx.index)
        for method in ctx.index.get(_RUST_TRAIT_REACH_KEY + call.name, ())
    )


def _rust_param_abstains(text: str, call: RawCall, ctx: _WalkCtx) -> bool:
    """Whether a Rust parameter type's outside reading can't be trusted.

    ``source: &mut Self`` names the caller's own type, which the walk
    can't look up by name. A trait in the repo can bring ``call.name``
    to an outside value (``lparam.signed_hiword()`` through ``impl
    HiLoWord for LPARAM``). And the extractor files a ``use`` inside
    ``mod tests {}`` for the whole file, so an outside import there
    (``use anyhow::Context``) shadows the repo type of that name the
    rest of the file means (``cx: &mut Context<Self>``).
    """
    if "Self" in _TYPE_TOKEN_RE.findall(text):
        return True
    if _rust_trait_brings(call, ctx):
        return True
    imports = ctx.imports_by_file.get(call.path, {})
    for token, _ in _typed_param_token_candidates(text):
        imp = imports.get(token)
        if imp is None or _import_is_in_repo(imp, ctx.repo_stems):
            continue
        if any(
            s.kind in TYPE_KINDS
            and s.kind != "type_alias"
            and s.language == "rust"
            for s in ctx.index.get(token, ())
        ):
            return True

    return False


def _walk_jvm_declared(
    name: str, call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> WalkResult | None:
    """A JVM parameter or local, walked from the type it is declared with.

    ``config.getMaxRequestSize()`` on ``MultipartConfigElement config``
    can only call the servlet API's method, so it goes external, as a
    field of that type already does; the ladder used to hand it the
    repo's lone ``getMaxRequestSize``. That holds for an outside
    interface an in-repo class implements: the declared type is all the
    call site knows, unless a Java local is built right there by an
    in-repo class (``Resource res = new OriginTrackedResource(..)``),
    which is then walked instead (``RawCall.receiver_init``).

    A parameter or Java local declared with an in-repo type is walked
    like a field of that type: ``health.getStatus()`` on ``Health
    health`` takes ``Health``'s own or inherited ``getStatus``, where
    the ladder saw every ``getStatus`` in the repo. For a parameter
    this runs ahead of the typed-parameter rung, which reads only the
    type's own name, so it missed a method an in-repo supertype
    declares and couldn't tell a method only an outside supertype holds
    (``getBean`` on an interface extending Spring's
    ``ApplicationContext``) from one the repo has.

    Java reads the type the extractor recorded
    (``RawCall.receiver_type``); Kotlin reads a parameter's (its locals
    are mostly inferred). An ``unknown`` verdict is ``None``, so a
    receiver the walk can't type stays with the rungs below.
    """
    if call.bound not in ("param", "local"):
        return None
    if _site_language(call.path) == "kotlin":
        param = _walk_param(caller, name) if call.bound == "param" else None
        text = param.type if param is not None else None
    else:
        text = call.receiver_type
    if not text or text.strip() in ("", "var"):
        return None
    result = _walk_type_text(text, call.path, ctx)
    if result.kind == "foreign" and call.receiver_init:
        built = _walk_type_text(call.receiver_init, call.path, ctx)
        if built.kind == "typed":
            return built
    if result.kind in ("foreign", "typed"):
        return result

    return None


def _walk_local_type(call: RawCall, ctx: _WalkCtx) -> WalkResult | None:
    """The walk from the declared type of a call's local receiver head.

    ``None`` when the extractor recorded no type for it (C++ records
    one: ``mlir::ShapedType t = ..``, ``auto t = cast<T>(..)``; JS/TS
    too, see ``_walk_js_local_type``).
    """
    if not call.receiver_type:
        return None
    language = _site_language(call.path)
    if language in _JS_FAMILY:
        return _walk_js_local_type(call, ctx)
    if language not in _CPP_FAMILY:
        return None

    return _walk_type_text(call.receiver_type, call.path, ctx)


def _walk_js_local_type(call: RawCall, ctx: _WalkCtx) -> WalkResult | None:
    """The walk from a JS/TS local or module-level variable's declared
    type (``const g = new Gate()``, ``let c: AbortController``).

    ``None`` leaves the call to the rungs that ran before: when the
    walk can't read the type, and when it reads as outside the repo
    but may name a repo type the walk can't see (a script file's
    unimported type, see ``_js_param_names_repo``).
    """
    result = _walk_type_text(call.receiver_type, call.path, ctx)
    if result.kind == "unknown":
        return None
    if result.kind == "foreign" and _js_param_names_repo(
        call.receiver_type, call.path, ctx
    ):
        return None

    return result


def _walk_python_self(
    name: str, call: RawCall, caller: Symbol, ctx: _WalkCtx
) -> WalkResult | None:
    """``self``/``cls`` in a Python method: the caller's class, walked.

    ``self.skipTest()`` in a ``unittest.TestCase`` subclass found no
    ``skipTest`` on the class, so the ladder's one repo ``skipTest``, on
    an unrelated class, took it. Walked, the class's own and inherited
    members decide, then a subclass's (a template hook the base calls),
    and a method none of them has is external.

    ``None`` keeps the old reading: outside a class, for a nested class
    built through ``self`` (``self._Creator(..)``: a type is no member
    the walk reads), and when a supertype clause up the class's chain
    is one the map can't place, which could hold the method.
    """
    if name not in ("self", "cls"):
        return None
    container = _walk_container(caller, ctx)
    if container.kind != "typed":
        return None
    layer = container.layers[0]
    if _python_nested_type(layer, call.name, ctx):
        return None
    if _python_supers_unread(layer, ctx):
        return None

    return container


def _python_nested_type(
    layer: tuple[Symbol, ...], name: str, ctx: _WalkCtx
) -> bool:
    """Whether a type in ``layer``, or a supertype, declares a nested
    type called ``name``."""
    level = list(layer)
    seen = {t.id for t in layer}
    for _ in range(_WALK_SUPER_DEPTH + 1):
        for owner in level:
            qual = f"{owner.qualname}.{name}"
            if any(
                s.kind in TYPE_KINDS and s.qualname == qual
                for s in ctx.by_name_path.get((name, owner.path), ())
            ):
                return True
        level = [
            s
            for t in level
            for s in _walk_supertypes(t, ctx)
            if s.id not in seen
        ]
        if not level:
            break
        seen.update(s.id for s in level)
    return False


def _python_supers_unread(layer: tuple[Symbol, ...], ctx: _WalkCtx) -> bool:
    """Whether a supertype clause up ``layer``'s chain is unread
    (``_python_supertype_clause``), memoized per layer."""
    key = tuple(t.id for t in layer)
    hit = _PY_SUPERS_UNREAD.get(key)
    if hit is None:
        hit = _python_supers_unread_uncached(layer, ctx)
        _PY_SUPERS_UNREAD[key] = hit
    return hit


def _python_supers_unread_uncached(
    layer: tuple[Symbol, ...], ctx: _WalkCtx
) -> bool:
    """``_python_supers_unread`` without the memo: breadth-first up the
    in-repo supertypes."""
    seen = {t.id for t in layer}
    level = list(layer)
    for _ in range(_WALK_SUPER_DEPTH + 2):
        nxt: list[Symbol] = []
        for owner in level:
            for stand_in in ctx.index.get(_SUPERS_KEY + owner.id, []):
                found, verdict = _python_supertype_clause(stand_in, owner, ctx)
                if verdict == _CLAUSE_UNREAD:
                    return True
                nxt.extend(t for t in found if t.id not in seen)
        if not nxt:
            break
        seen.update(t.id for t in nxt)
        level = nxt
    return False


# How a Python supertype clause reads (``_python_supertype_clause``):
# to in-repo types, to something outside the repo, or to nothing the
# map can place.
_CLAUSE_READ = "read"
_CLAUSE_OUTSIDE = "outside"
_CLAUSE_UNREAD = "unread"
# Bases that are Python's own: a class deriving from one has no repo
# supertype there.
_PY_BUILTIN_BASES = frozenset(
    {
        "object",
        "type",
        "property",
        "staticmethod",
        "classmethod",
        "dict",
        "list",
        "tuple",
        "set",
        "frozenset",
        "str",
        "bytes",
        "int",
        "float",
        "BaseException",
        "Exception",
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "ImportError",
        "IndexError",
        "IOError",
        "KeyError",
        "LookupError",
        "NotImplementedError",
        "OSError",
        "RuntimeError",
        "StopIteration",
        "TypeError",
        "ValueError",
        "Warning",
        "UserWarning",
        "DeprecationWarning",
    }
)
# Import hops followed through re-exporting modules before giving up.
_PY_REEXPORT_DEPTH = 4


def _python_supertype_clause(
    stand_in: Symbol, owner: Symbol, ctx: _WalkCtx
) -> tuple[tuple[Symbol, ...], str]:
    """The in-repo types one Python supertype clause names, and how it read.

    ``mod.Name``, with ``mod`` an in-repo module the file imports, is
    read in that module (``_python_reexported_type``): tensorflow's
    ``test.TestCase`` is ``platform/test.py``'s import of
    ``TensorFlowTestCase``, which the bare name ``TestCase`` never
    finds. A bare ``Name`` is read as a type token. A clause is outside
    when it names an import from outside the repo, a builtin, a keyword
    (``metaclass=``) or a name no repo type has, and unread when the map
    can't place it at all.
    """
    written = stand_in.qualname.strip()
    head, dot, name = written.rpartition(".")
    imports = ctx.imports_by_file.get(owner.path, {})
    if dot and head and "." not in head and "(" not in written:
        imp = imports.get(head)
        if imp is None:
            return (), _CLAUSE_UNREAD
        if not _import_is_in_repo(imp, ctx.repo_stems):
            return (), _CLAUSE_OUTSIDE
        module_file = _python_module_file(imp.source, ctx)
        if module_file is None:
            return (), _CLAUSE_UNREAD
        return _python_reexported_type(module_file, name, ctx, 0)
    if dot:
        return (), _CLAUSE_UNREAD
    imp = imports.get(written)
    if imp is not None and not _import_is_in_repo(imp, ctx.repo_stems):
        return (), _CLAUSE_OUTSIDE
    found = _walk_type_token(written, owner.path, ctx) or ()
    if found:
        return found, _CLAUSE_READ
    if written in _PY_BUILTIN_BASES or "(" in written or "=" in written:
        return (), _CLAUSE_OUTSIDE
    if imp is None and not any(
        s.kind in TYPE_KINDS for s in ctx.index.get(written, ())
    ):
        return (), _CLAUSE_OUTSIDE

    return (), _CLAUSE_UNREAD


def _python_reexported_type(
    module_file: str, name: str, ctx: _WalkCtx, depth: int
) -> tuple[tuple[Symbol, ...], str]:
    """The type ``name`` means in a Python module, and how it read.

    The module's own class ``name``, else its import of ``name``
    followed (``from x import Y as name`` follows ``Y``), else its star
    imports: ``from absl.testing.absltest import *`` puts ``TestCase``
    outside the repo when no in-repo star has it.
    """
    own = tuple(
        s
        for s in ctx.by_name_path.get((name, module_file), ())
        if s.kind in TYPE_KINDS and s.qualname == name
    )
    if own:
        return own, _CLAUSE_READ
    if depth >= _PY_REEXPORT_DEPTH:
        return (), _CLAUSE_UNREAD
    table = ctx.imports_by_file.get(module_file, {})
    imp = table.get(name)
    if imp is None:
        return _python_star_type(table, name, ctx, depth)
    if not _import_is_in_repo(imp, ctx.repo_stems):
        return (), _CLAUSE_OUTSIDE
    parent, _, last = imp.source.rpartition(".")
    target = _python_module_file(parent, ctx)
    if target is None:
        return (), _CLAUSE_UNREAD

    return _python_reexported_type(target, last, ctx, depth + 1)


def _python_star_type(
    table: dict[str, Import], name: str, ctx: _WalkCtx, depth: int
) -> tuple[tuple[Symbol, ...], str]:
    """``name`` through a module's star imports (``_PY_STAR_KEY``)."""
    stars = [imp for key, imp in table.items() if key.startswith(_PY_STAR_KEY)]
    if not stars:
        return (), _CLAUSE_UNREAD
    for star in stars:
        if not _import_is_in_repo(star, ctx.repo_stems):
            continue
        target = _python_module_file(star.source, ctx)
        if target is None:
            continue
        found = _python_reexported_type(target, name, ctx, depth + 1)
        if found[0]:
            return found
    if all(not _import_is_in_repo(s, ctx.repo_stems) for s in stars):
        return (), _CLAUSE_OUTSIDE

    return (), _CLAUSE_UNREAD


# ``_PY_MODULE_FILES`` holds this key once it has been filled.
_PY_MODULES_BUILT = "::built::"


def _python_module_file(source: str, ctx: _WalkCtx) -> str | None:
    """The file of the Python module ``source`` names (``a.b.c``),
    dotted from the repo root, or ``None``."""
    if _PY_MODULES_BUILT not in _PY_MODULE_FILES:
        paths = {path for _, path in ctx.by_name_path}
        paths.update(ctx.imports_by_file)
        for path in sorted(paths):
            if path.endswith(_PY_EXTENSIONS):
                module = _python_module_path(path).replace("/", ".")
                _PY_MODULE_FILES.setdefault(module, path)
        _PY_MODULE_FILES[_PY_MODULES_BUILT] = ""

    return _PY_MODULE_FILES.get(source) or None


def _walk_nested_param(
    name: str, call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> WalkResult | None:
    """A JVM parameter typed by a nested path (``Health.Builder``), walked.

    The typed-parameter rung reads a declared type by its outermost
    token, which for a nested path is the outer type: ``builder.up()``
    would land on the static ``Health.up``. Walked, the path is read by
    qualname, and its members (own, then inherited) decide. ``None``
    when ``name`` isn't such a parameter, which leaves the call as it
    was.
    """
    if caller is None or _site_language(call.path) not in _JVM_TYPE_LANGUAGES:
        return None
    param = _walk_param(caller, name)
    if param is None or not param.type:
        return None
    text = _declared_type_text(param.type, caller.path).strip()
    if not _WALK_DOTTED_TYPE.match(text):
        return None

    return _walk_type_text(text, caller.path, ctx)


def _walk_bare_field(
    first: str,
    nxt: str | None,
    call: RawCall,
    caller: Symbol | None,
    ctx: _WalkCtx,
) -> tuple[WalkResult, int]:
    """A receiver's first segment as a field used without ``this``.

    Java, Kotlin and C++ methods read their type's fields bare. A name
    the binding pass found no parameter or local for, and that isn't
    the caller's own parameter, is looked up as a field of the caller's
    container (own, then inherited). Anything else, a field without a
    type included, is ``unknown``, which leaves the ladder as it was.
    """
    if (
        _site_language(call.path) not in _BARE_FIELD_LANGUAGES
        or call.bound is not None
        or _walk_is_self(first, call.path)
        or _walk_param(caller, first) is not None
    ):
        return _WALK_UNKNOWN, 1
    container = _walk_container(caller, ctx)
    if container.kind != "typed":
        return _WALK_UNKNOWN, 1

    return _walk_field(container, first, nxt, ctx)


def _walk_only_transparent(segments: list[str]) -> bool:
    """Whether every segment hands back what it's called on."""
    return all(
        seg == "await" or seg[:-2] in _WALK_TRANSPARENT_CALLS
        for seg in segments
    )


def _walk_step(
    result: WalkResult,
    segment: str,
    nxt: str | None,
    ctx: _WalkCtx,
) -> tuple[WalkResult, int]:
    """Step through one segment after hop zero.

    A call goes through its declared return type, or keeps the type
    when it hands back what it's called on (``lock()``, ``.await``).
    ``X.this`` is ``X``; ``X.class`` is a ``Class`` object, outside the
    repo. Any other name is a field, else a nested type.
    """
    if segment.endswith("()"):
        name = segment[:-2]
        if name in _WALK_TRANSPARENT_CALLS:
            return result, 1
        return _walk_call(result, name, ctx), 1
    if segment in ("await", "this"):
        return result, 1
    if segment == "class":
        return _WALK_FOREIGN, 1
    stepped, used = _walk_field(result, segment, nxt, ctx)
    if stepped.kind != "unknown" or not segment[:1].isupper():
        return stepped, used

    return _walk_nested(result, segment, ctx), 1


def _walk_call(result: WalkResult, name: str, ctx: _WalkCtx) -> WalkResult:
    """The type a call segment ``name()`` returns, or ``unknown``.

    The member must be the walked type's (own, else a supertype's) and
    carry a declared return type; same-named members must agree on it.
    """
    members = _walk_find_members(result, name, ctx) or []
    texts = {m.returns for m in members}
    if len(texts) != 1 or None in texts:
        return _WALK_UNKNOWN
    member = members[0]
    text = member.returns or ""
    if _WALK_SELF_RETURN.search(text):
        owner = _walk_owner_layer(result, member)
        return WalkResult("typed", (owner,)) if owner else _WALK_UNKNOWN

    return _walk_type_text(text, member.path, ctx)


def _walk_owner_layer(
    result: WalkResult, member: Symbol
) -> tuple[Symbol, ...]:
    """The layer types ``member`` belongs to, for a ``Self`` return.

    The walked type, not the supertype that declares the method: a
    fluent builder's ``withX()`` inherited from its base still returns
    the subtype the walk is on.
    """
    owner = member.qualname.rpartition(".")[0]
    for layer in result.layers:
        if any(t.qualname == owner for t in layer):
            return layer

    return result.layers[0] if result.layers else ()


def _walk_nested(
    result: WalkResult, segment: str, ctx: _WalkCtx
) -> WalkResult:
    """A nested type ``segment`` of the walked type (``Outer.Inner``)."""
    for layer in result.layers:
        quals = {f"{t.qualname}.{segment}" for t in layer}
        found = tuple(
            s
            for s in ctx.index.get(segment, ())
            if s.kind in TYPE_KINDS
            and s.qualname in quals
            and s.language == layer[0].language
        )
        if found:
            return WalkResult("typed", (found,))

    return _WALK_UNKNOWN


def _walk_segments(receiver: str | None) -> list[str] | None:
    """A chained receiver's segments, ``?``/``!`` dropped; else ``None``.

    ``None`` for a one-segment receiver other than a bare call
    (``getRepo()``), and for one with a segment the walk can't read (an
    index, a call with arguments left in, a construction): those stay
    with the ladder.
    """
    if not receiver:
        return None
    parts = [p.rstrip("?!") for p in _WALK_SEGMENT_SPLIT.split(receiver)]
    if not all(_WALK_SEGMENT.match(p) for p in parts):
        return None
    if len(parts) < 2 and not parts[0].endswith("()"):
        return None

    return parts


def _walk_hop_zero(
    first: str,
    nxt: str | None,
    call: RawCall,
    caller: Symbol | None,
    ctx: _WalkCtx,
) -> tuple[WalkResult, int]:
    """Type a receiver's first segment: self, a typed local (C++), a
    parameter, a type, or (Java, Kotlin, C++) a field used without
    ``this``.

    Returns the result and how many segments it used: two for a
    parameter with an inline object type (``input: { client: Client }``),
    whose next segment names the member.
    """
    path = call.path
    if _walk_is_self(first, path):
        return _walk_container(caller, ctx), 1
    if first.endswith("()"):
        return _walk_bare_call(first[:-2], path, caller, ctx), 1
    local = _walk_local_type(call, ctx)
    if local is not None:
        return local, 1
    param = _walk_param(caller, first)
    if param is not None:
        return _walk_param_type(param, nxt, caller, ctx)
    found = _walk_type_token(first, path, ctx)
    if not found:
        # A name the repo has no type for is a field, a local or a
        # module alias, not a type outside the repo.
        return _walk_bare_field(first, nxt, call, caller, ctx)

    return WalkResult("typed", (found,)), 1


def _walk_param_type(
    param: Param,
    nxt: str | None,
    caller: Symbol | None,
    ctx: _WalkCtx,
) -> tuple[WalkResult, int]:
    """A typed parameter at hop zero, an inline object type included."""
    if param.type is None or caller is None:
        return _WALK_UNKNOWN, 1
    tokens = _object_type_field_tokens(param.type, f"{param.name}.{nxt}")
    if tokens is None:
        return _walk_type_text(param.type, caller.path, ctx), 1
    if not tokens:
        return _WALK_UNKNOWN, 2

    return _walk_type_text(tokens[0][0], caller.path, ctx), 2


def _walk_bare_call(
    name: str,
    path: str,
    caller: Symbol | None,
    ctx: _WalkCtx,
) -> WalkResult:
    """A bare call at hop zero: a method of the caller's container, else
    a same-file function, typed by its declared return type.

    In JS/TS, a name the file doesn't define is followed through its
    import (``_walk_imported_function``), and the function's return type
    is read in the function's own file: ``getFocusManager(node)`` names
    ``FocusManager``, which only the defining file imports.
    """
    container = _walk_container(caller, ctx)
    if container.kind == "typed":
        result = _walk_call(container, name, ctx)
        if result.kind != "unknown":
            return result
    defined = ctx.by_name_path.get((name, path), ())
    local = [s for s in defined if s.kind == "function" and s.returns]
    if not defined and _site_language(path) in _JS_FAMILY:
        imported = _walk_imported_function(name, path, ctx)
        if imported is not None:
            return _walk_type_text(imported.returns or "", imported.path, ctx)
    if len(local) != 1:
        return _WALK_UNKNOWN

    return _walk_type_text(local[0].returns or "", path, ctx)


def _walk_imported_function(
    name: str, path: str, ctx: _WalkCtx
) -> Symbol | None:
    """The one top-level function with a declared return type that
    ``path``'s in-repo import of ``name`` brings in."""
    imp = ctx.imports_by_file.get(path, {}).get(name)
    if imp is None or not _import_is_in_repo(imp, ctx.repo_stems):
        return None
    found = [
        s
        for s in ctx.index.get(imp.name or name, ())
        if s.kind == "function"
        and s.returns
        and "." not in s.qualname
        and _module_matches(imp.source, s.path)
    ]

    return found[0] if len(found) == 1 else None


def _walk_is_self(name: str, path: str) -> bool:
    """Whether ``name`` is the method's own receiver in ``path``'s language."""
    language = _site_language(path) or ""

    return name in _WALK_SELF_NAMES.get(language, _WALK_DEFAULT_SELF_NAMES)


def _walk_param(caller: Symbol | None, name: str) -> Param | None:
    """The caller's parameter called ``name`` (a TS ``x?`` included)."""
    if caller is None:
        return None
    for param in caller.params:
        if param.name.rstrip("?") == name:
            return param
    return None


def _walk_container(caller: Symbol | None, ctx: _WalkCtx) -> WalkResult:
    """The type ``self``/``this`` is inside ``caller``.

    The nearest type up the caller's qualname: in the caller's file
    first (a method in a nested function still finds its class), else
    by name the way a type token is found (a Rust ``impl`` or C++
    out-of-line method away from its type).
    """
    if caller is None:
        return _WALK_UNKNOWN
    parts = caller.qualname.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        qual = ".".join(parts[:cut])
        same = tuple(
            s
            for s in ctx.by_name_path.get((parts[cut - 1], caller.path), ())
            if s.kind in TYPE_KINDS and s.qualname == qual
        )
        if same:
            return WalkResult("typed", (same,))
        found = _walk_type_token(parts[cut - 1], caller.path, ctx)
        if found:
            return WalkResult("typed", (found,))

    return _WALK_UNKNOWN


def _walk_field(
    result: WalkResult,
    segment: str,
    nxt: str | None,
    ctx: _WalkCtx,
) -> tuple[WalkResult, int]:
    """Step through one field segment; returns the result and segments used.

    The field is looked up on the outermost layer that declares it
    (own fields, then supertypes'). Same-named types must agree on the
    field's type text, and a field without one is ``unknown``. An
    inline object type (``opts: { client: Foo }``) is resolved through
    the next segment, which it consumes.
    """
    found: list[tuple[Field, Symbol]] = []
    for layer in result.layers:
        found = [
            hit
            for owner in layer
            for hit in _walk_type_fields(owner, segment, ctx)
        ]
        if found:
            break
    texts = {f.type for f, _ in found}
    if len(texts) != 1 or None in texts:
        return _WALK_UNKNOWN, 1
    field_row, owner = found[0]
    text = field_row.type or ""
    if not text.lstrip().startswith("{"):
        return _walk_type_text(text, owner.path, ctx), 1
    member = dict(_OBJECT_TYPE_FIELD.findall(text)).get(nxt or "")
    if member is None:
        return _WALK_UNKNOWN, 2

    return _walk_type_text(member, owner.path, ctx), 2


def _walk_type_fields(
    owner: Symbol, name: str, ctx: _WalkCtx
) -> list[tuple[Field, Symbol]]:
    """``owner``'s field ``name``, else the nearest supertypes' (memoized)."""
    key = (owner.id, name)
    hit = _WALK_FIELDS.get(key)
    if hit is None:
        hit = _walk_type_fields_uncached(owner, name, ctx)
        _WALK_FIELDS[key] = hit
    return hit


def _walk_type_fields_uncached(
    owner: Symbol, name: str, ctx: _WalkCtx
) -> list[tuple[Field, Symbol]]:
    """``_walk_type_fields`` without the memo: breadth-first up supertypes."""
    level = [owner]
    seen = {owner.id}
    for _ in range(_WALK_SUPER_DEPTH + 1):
        found = [(f, t) for t in level for f in t.fields if f.name == name]
        if found:
            return found
        level = [
            s
            for t in level
            for s in _walk_supertypes(t, ctx)
            if s.id not in seen
        ]
        seen.update(s.id for s in level)
        if not level:
            break
    return []


def _walk_supertypes(owner: Symbol, ctx: _WalkCtx) -> list[Symbol]:
    """The in-repo types ``owner`` declares as its supertypes (memoized).

    A JVM supertype is read by its written path (``_walk_supertype``).
    """
    hit = _WALK_SUPERS.get(owner.id)
    if hit is None:
        stand_ins = ctx.index.get(_SUPERS_KEY + owner.id, []) + ctx.index.get(
            _SUPERS_KEY + "@" + owner.name, []
        )
        hit = [t for s in stand_ins for t in _walk_supertype(s, owner, ctx)]
        hit += [
            t
            for name in _go_embedded_types(owner)
            for t in _walk_type_token(name, owner.path, ctx) or ()
        ]
        _WALK_SUPERS[owner.id] = hit
    return hit


def _walk_supertype(
    stand_in: Symbol, owner: Symbol, ctx: _WalkCtx
) -> tuple[Symbol, ...]:
    """The in-repo types one supertype clause names.

    A JVM clause written as a nested path is read by that path:
    ``class Options extends Api.Options`` by its last segment alone
    would find the ``Options`` declaring it, and see no supertype at
    all. A Python clause is read through the module it names
    (``_python_supertype_clause``). Every other clause is read by its
    name, as a type token.
    """
    if owner.language == "python":
        return _python_supertype_clause(stand_in, owner, ctx)[0]
    written = _declared_type_text(stand_in.qualname, owner.path).strip()
    if (
        owner.language in _JVM_TYPE_LANGUAGES
        and written != stand_in.name
        and _WALK_DOTTED_TYPE.match(written)
    ):
        found = _walk_nested_type(written, owner.path, ctx)
        return found.layers[0] if found.kind == "typed" else ()

    return _walk_type_token(stand_in.name, owner.path, ctx) or ()


def _go_embedded_types(owner: Symbol) -> list[str]:
    """The types a Go struct embeds: their methods are its own."""
    if owner.language != "go":
        return []
    return [
        f.type
        for f in owner.fields
        if f.type and f.name == go_embedded_name(f.type)
    ]


def _declared_type_text(text: str, path: str) -> str:
    """``text`` without its type-use annotations, at a JVM site.

    ``LoaderZipEntries.@Nullable WrittenEntries`` is the nested type
    ``LoaderZipEntries.WrittenEntries``; read with the annotation, its
    first PascalCase token is the outer type (or, in
    ``a.b.@Nullable Logger``, the annotation itself). Stored type texts
    keep the annotation for display and type search; the resolver drops
    it when it reads one.
    """
    if "@" not in text or _site_language(path) not in _JVM_TYPE_LANGUAGES:
        return text
    return _DECLARED_TYPE_ANNOTATION.sub("", text)


def _walk_type_text(text: str, path: str, ctx: _WalkCtx) -> WalkResult:
    """The types a declared type text names, read in ``path`` (memoized).

    A foreign verdict on a text with type arguments says so
    (``WalkResult.type_args``).
    """
    text = _declared_type_text(text, path)
    key = (path, text)
    hit = _WALK_TEXTS.get(key)
    if hit is None:
        hit = _walk_type_text_uncached(text, path, ctx)
        if hit.kind == "foreign" and "<" in text:
            hit = _WALK_FOREIGN_WITH_ARGS
        _WALK_TEXTS[key] = hit
    return hit


def _walk_type_text_uncached(
    text: str, path: str, ctx: _WalkCtx
) -> WalkResult:
    """``_walk_type_text`` without the memo.

    A sequence (``X[]``, ``[X]``, ``&[X]``), a lowercase generic head
    (``list[X]``, ``std::vector<X>``, ``map[K]V``), a type under a
    module or crate outside the repo, or a text with no in-repo token
    is ``foreign``. A text that says nothing (``any``) is ``unknown``.
    Otherwise each token of the wrapper chain that names an in-repo
    type becomes a layer (``_walk_type_tokens``). A C/C++ text written
    with a scope is read by that whole path first
    (``_walk_cpp_written_type``), a TS union or type operator by what it
    means (``_walk_ts_written_type``), and a JVM nested path with type
    arguments (``JsonWriter.Members<LogEvent>``) by its path, not its
    outer type.
    """
    written = _walk_cpp_written_type(text, path, ctx)
    if written is None:
        written = _walk_ts_written_type(text, path, ctx)
    if written is not None:
        return written
    if _site_language(path) in _JVM_TYPE_LANGUAGES:
        generic = _WALK_JVM_NESTED_GENERIC.match(text.strip())
        if generic:
            return _walk_nested_type(generic.group(1), path, ctx)
    stripped = _walk_unwrapped(text.strip().lstrip("&*").strip())
    if stripped is None:
        return _WALK_FOREIGN
    if stripped in _WALK_OPEN_TEXTS or not stripped:
        return _WALK_UNKNOWN
    if _WALK_DOTTED_TYPE.match(stripped):
        return _walk_nested_type(stripped, path, ctx)
    if _walk_head_is_foreign(stripped, path, ctx):
        return _WALK_FOREIGN

    return _walk_type_tokens(stripped, path, ctx)


def _walk_type_parameter_at(token: str, path: str) -> bool:
    """``_walk_is_type_parameter``, except that a JS/TS standard
    global (``URL``) is a type in its own right, never a parameter."""
    if token in _JS_GLOBAL_RECEIVERS and _site_language(path) in _JS_FAMILY:
        return False

    return _walk_is_type_parameter(token)


def _walk_type_tokens(stripped: str, path: str, ctx: _WalkCtx) -> WalkResult:
    """The layers the tokens of an unwrapped type text name.

    Each token of the wrapper chain (``_typed_param_token_candidates``)
    that names an in-repo type becomes a layer, an alias read through
    to its target (``_walk_alias_token``). No layer is ``unknown`` when
    a token was a type parameter or an alias the walk can't read, else
    ``foreign``.
    """
    layers: list[tuple[Symbol, ...]] = []
    is_open = False
    # An alias of an outside template stays a template
    # (``WalkResult.type_args``), though the text naming it has no ``<``.
    foreign = _WALK_FOREIGN
    for token, _ in _typed_param_token_candidates(stripped):
        found = _walk_text_token(token, stripped, path, ctx)
        through = _walk_alias_token(token, found, stripped, path, ctx)
        if through is not None:
            if through.kind == "typed":
                layers.extend(through.layers)
                is_open = is_open or through.open
            elif through.kind == "unknown":
                is_open = True
            elif through.type_args:
                foreign = through
            continue
        if found:
            layers.append(found)
        elif found is not None or _walk_type_parameter_at(token, path):
            is_open = True
    if layers:
        return WalkResult("typed", tuple(layers), is_open)

    return _WALK_UNKNOWN if is_open else foreign


def _walk_alias_token(
    token: str,
    found: tuple[Symbol, ...] | None,
    stripped: str,
    path: str,
    ctx: _WalkCtx,
) -> WalkResult | None:
    """What ``token`` stands for when it names a type alias, read
    through; ``None`` when it doesn't.

    ``found`` is what the token looked up to (``_walk_text_token``): C/C++
    aliases come back in it (``_walk_cpp_aliases``), while a Rust name
    that only aliases have comes back as ``()`` (``_walk_rust_aliases``).
    """
    if found and any(_is_cpp_alias(s) for s in found):
        args = _cpp_template_args(stripped, token)
        return _walk_cpp_aliases(found, args, ctx)
    if found == () and _site_language(path) == "rust":
        return _walk_rust_aliases(token, ctx)

    return None


def _walk_text_token(
    token: str, stripped: str, path: str, ctx: _WalkCtx
) -> tuple[Symbol, ...] | None:
    """The types one ``token`` of ``stripped`` names (as
    ``_walk_type_token``), an unqualified C/C++ token looked up from
    its scope first (``_walk_cpp_bare_token``)."""
    found = _walk_type_token(token, path, ctx)
    if _site_language(path) not in _CPP_FAMILY or re.search(
        r"::\s*" + re.escape(token) + r"\b", stripped
    ):
        return found
    bare = _walk_cpp_bare_token(token, path, ctx)
    if bare is None:
        return found

    return bare or None


def _walk_cpp_bare_token(
    token: str, path: str, ctx: _WalkCtx
) -> tuple[Symbol, ...] | None:
    """The C/C++ types an unqualified ``token`` names from ``path``, in
    C++ lookup order.

    1. The file's own ``using ns::Name;`` for it, read as that written
       path (``()`` when the path leads outside the repo).
    2. The types of that name in the same file.
    3. The types and visible aliases whose scope is the innermost of
       the scopes ``path``'s definitions sit in (or global), so
       ``Status`` in a ``tf::data`` file is ``tf``'s alias, not
       ``tf::exp``'s class.

    Returns ``None`` when no candidate's scope is visible (a ``using
    namespace`` directive, which this doesn't read), so the by-path
    reading stands.
    """
    for decl in ctx.index.get(_CPP_FILE_USING_KEY + path, ()):
        if decl.name == token:
            used = _walk_cpp_written_type(decl.qualname, path, ctx)
            if used is None or used.kind == "unknown":
                return None
            return used.layers[0] if used.kind == "typed" else ()
    types = [
        s
        for s in (
            *ctx.index.get(token, ()),
            *ctx.index.get(_CPP_ALIAS_KEY + token, ()),
        )
        if _is_cpp_type(s)
        and (not _is_cpp_alias(s) or _cpp_alias_visible(s, path, ctx, True))
    ]
    same = tuple(s for s in types if s.path == path)
    if same or not types:
        return same or None
    scopes = {
        "",
        *(s.name for s in ctx.index.get(_CPP_FILE_SCOPES_KEY + path, ())),
    }
    best: list[Symbol] = []
    best_len = -1
    for sym in types:
        prefix = [s for s in _PATH_SPLIT.split(sym.qualname) if s][:-1]
        if ".".join(prefix) not in scopes:
            continue
        if len(prefix) > best_len:
            best, best_len = [sym], len(prefix)
        elif len(prefix) == best_len:
            best.append(sym)

    return tuple(_walk_nearest(best, path)) or None


# TS utility types that are still their first type argument to a
# caller (``Pick<Svc, "run">`` has ``Svc``'s ``run``).
_TS_PASS_THROUGH = re.compile(
    r"\s*(?:Partial|Readonly|Required|NonNullable|Pick|Omit|NoInfer)"
    r"\s*<(.*)>\s*\Z",
    re.S,
)
# A TS type the walk can't compute: an object type literal, a type
# query or operator, an indexed access, or a utility type whose result
# isn't its argument.
_TS_UNREADABLE = re.compile(
    r"\A\s*\{|\btypeof\b|\bkeyof\b|\binfer\b|[\w$>)\]]\[\s*[\"'\w]"
    r"|(?:\A|[^\w$.])(?:ReturnType|InstanceType|Awaited|Parameters"
    r"|ConstructorParameters|Extract|Exclude|ThisType)\s*<"
)
_TS_NULLISH = frozenset({"null", "undefined", "void"})


def _walk_ts_written_type(
    text: str, path: str, ctx: _WalkCtx
) -> WalkResult | None:
    """What a TS union or type operator names; ``None`` for any other
    text, or outside JS/TS.

    A union or intersection drops its ``null``/``undefined``/``void``
    members: one left is read on its own, several are ``foreign`` only
    when every one is (``string | Buffer``) and ``unknown`` otherwise
    (``Error | AppError``). ``Partial``, ``Readonly``, ``Required``,
    ``NonNullable``, ``Pick``, ``Omit`` and ``NoInfer`` are read as
    their first argument. ``typeof x``, ``keyof``, an indexed access,
    an object type literal and the computing utility types
    (``ReturnType<..>``) are ``unknown``: they name a type the walk
    can't work out, which isn't one outside the repo.
    """
    if _site_language(path) not in _JS_FAMILY:
        return None
    members = _ts_type_members(text)
    if len(members) > 1:
        kinds = {_walk_type_text(m, path, ctx).kind for m in members}
        return _WALK_FOREIGN if kinds == {"foreign"} else _WALK_UNKNOWN
    if len(members) == 1 and members[0] != text.strip():
        return _walk_type_text(members[0], path, ctx)
    through = _TS_PASS_THROUGH.match(text)
    if through:
        first = _ts_first_type_arg(through.group(1))
        return _walk_type_text(first, path, ctx) if first else _WALK_UNKNOWN
    if _TS_UNREADABLE.search(text):
        return _WALK_UNKNOWN

    return None


def _ts_type_members(text: str) -> list[str]:
    """The top-level ``|``/``&`` members of a TS type text, nullish
    ones dropped."""
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch in "<([{":
            depth += 1
        elif ch in ">)]}":
            depth -= 1
        elif ch in "|&" and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p and p not in _TS_NULLISH]


def _ts_first_type_arg(args: str) -> str:
    """The first top-level argument of a TS type argument list."""
    depth = 0
    for i, ch in enumerate(args):
        if ch in "<([{":
            depth += 1
        elif ch in ">)]}":
            depth -= 1
        elif ch == "," and depth == 0:
            return args[:i].strip()

    return args.strip()


# A C/C++ type written as a path: an optional leading ``::``, the
# scopes, the name. Decorations (``_CPP_TYPE_DECORATION``, ``*``, ``&``)
# and spaces are dropped before matching.
_CPP_WRITTEN_PATH = re.compile(r"(::)?((?:[A-Za-z_]\w*::)+)?([A-Za-z_]\w*)\Z")
_CPP_TYPE_DECORATION = re.compile(
    r"\b(?:const|volatile|struct|class|typename|enum)\b"
)


def _walk_cpp_written_type(
    text: str, path: str, ctx: _WalkCtx
) -> WalkResult | None:
    """The types a C/C++ type text written with a scope names.

    ``absl::Status`` is read as that whole path, not by its last token
    (which finds the repo's unrelated ``tf::experimental::Status``):

    1. the in-repo C/C++ types whose qualname ends with the path; of
       several, the innermost a scope of ``path``'s own definitions
       reaches (``internal::View`` written in ``a::utils`` is
       ``a::utils::internal``'s, as C++ lookup reads it);
    2. none, and a scope of the path is an in-repo type: a member the
       map has no symbol for (``Analysis::Info``), so ``unknown``;
    3. none, and an in-repo type of that name sits under the head
       namespace (``tflite::Interp`` for ``tflite::impl::Interp``, a
       namespace-level alias): those types;
    4. otherwise ``foreign``. ``std::`` is always foreign.

    An alias the path reaches (``Outer::Info`` for a class's ``using
    Info = Real;``, visible from any file that can see the class) is
    read through to what it names, with the written template
    arguments.

    A template is judged by its outer path (``absl::Span<int>``),
    unless its outer name is a wrapper whose argument is the type
    (``std::unique_ptr<Foo>``).

    Returns:
        The verdict, or ``None`` outside C/C++ and for a text written
        without a scope (or a name no in-repo type has), which the
        by-name reading handles.
    """
    if _site_language(path) not in _CPP_FAMILY:
        return None
    written = _CPP_TYPE_DECORATION.sub(" ", text)
    written = re.sub(r"\s+", "", written.replace("*", " ").replace("&", " "))
    if "<" in written:
        outer = written.split("<", 1)[0]
        last = outer.rsplit("::", 1)[-1]
        if (
            "::" in outer
            and last not in _WALK_LOWER_WRAPPERS
            and last not in _TRANSPARENT_TYPE_WRAPPERS
        ):
            written = outer
    match = _CPP_WRITTEN_PATH.match(written)
    if match is None or not match.group(2):
        return None
    scopes = [s for s in match.group(2).split("::") if s]
    name = match.group(3)
    if scopes[0] == "std":
        return _WALK_FOREIGN
    types = [
        s
        for s in (
            *ctx.index.get(name, ()),
            *ctx.index.get(_CPP_ALIAS_KEY + name, ()),
        )
        if _is_cpp_type(s)
        and (not _is_cpp_alias(s) or _cpp_alias_visible(s, path, ctx, False))
    ]
    if not types:
        return None
    anchored = bool(match.group(1))
    found = [
        s
        for s in types
        if _on_written_path(s.qualname, [*scopes, name], anchored)
    ]
    if found:
        found = _cpp_innermost(found, len(scopes) + 1, path, ctx)
    elif any(_is_cpp_type(s) for q in scopes for s in ctx.index.get(q, ())):
        return _WALK_UNKNOWN
    else:
        found = [
            s for s in types if scopes[0] in _PATH_SPLIT.split(s.qualname)[:-1]
        ]
    if not found:
        return _WALK_FOREIGN

    return _walk_cpp_found(found, text, name, path, ctx)


def _walk_cpp_found(
    found: list[Symbol], text: str, name: str, path: str, ctx: _WalkCtx
) -> WalkResult:
    """The verdict for the C/C++ types a written path reached: those
    nearest ``path``, each alias among them read through to its target
    with the template arguments ``text`` gives ``name``."""
    found = _walk_nearest(found, path)
    if any(_is_cpp_alias(s) for s in found):
        args = _cpp_template_args(text, name)
        return _walk_cpp_aliases(tuple(found), args, ctx)

    return WalkResult("typed", (tuple(found),))


# How many C/C++ aliases deep the walk reads before it gives up
# (``unknown``), and the aliases being read right now, so a loop
# (``using A = B; using B = A;``) ends instead of recursing.
_CPP_ALIAS_DEPTH = 6
_CPP_ALIAS_ACTIVE: set[str] = set()

# Files whose aliases other files can see: an alias in a source file
# is visible only from that file.
_CPP_HEADER_SUFFIXES = (".h", ".hh", ".hpp", ".hxx", ".inc", ".inl")


def _is_cpp_alias(sym: Symbol) -> bool:
    """Whether ``sym`` is a C/C++ ``using``/``typedef`` alias."""
    return sym.kind == "type_alias" and sym.language in _CPP_FAMILY


def _cpp_alias_visible(
    alias: Symbol, path: str, ctx: _WalkCtx, bare: bool
) -> bool:
    """Whether C++ lookup from ``path`` can see ``alias``.

    An alias in a source file is visible only from that file. Read by
    bare name (``bare``), an alias is visible only when its scope is
    global or one ``path``'s own definitions sit in, so a class's
    ``typedef GPUDevice Device;`` types ``Device`` inside the class and
    nowhere else. A written path (``Outer::Info``) names its scope, so
    only the first rule applies to it.
    """
    if alias.path != path and not alias.path.endswith(_CPP_HEADER_SUFFIXES):
        return False
    if not bare:
        return True
    segs = [s for s in _PATH_SPLIT.split(alias.qualname) if s]
    if len(segs) == 1:
        return True
    scopes = {s.name for s in ctx.index.get(_CPP_FILE_SCOPES_KEY + path, ())}

    return ".".join(segs[:-1]) in scopes


def _cpp_template_args(text: str, name: str) -> tuple[str, ...]:
    """The template arguments written after ``name`` in ``text``.

    ``("Engine",)`` for ``TrtUniquePtrType<Engine>``; ``()`` when
    ``name`` takes none there. Commas inside nested ``<>`` or ``()``
    don't split an argument.
    """
    match = re.search(r"\b" + re.escape(name) + r"\s*<", text)
    if match is None:
        return ()
    args: list[str] = []
    depth = 0
    start = match.end()
    for i in range(match.end(), len(text)):
        char = text[i]
        if char in "<(":
            depth += 1
        elif char in ">)" and depth:
            depth -= 1
        elif char in ">)":
            args.append(text[start:i].strip())
            return tuple(a for a in args if a)
        elif char == "," and not depth:
            args.append(text[start:i].strip())
            start = i + 1

    return ()


def _cpp_alias_target_text(alias: Symbol, args: tuple[str, ...]) -> str:
    """What ``alias`` names with its template parameters replaced by
    ``args``, in order (all at once, so an argument that happens to
    share a parameter's name isn't replaced again)."""
    target = alias.returns or ""
    pairs = dict(zip((p.name for p in alias.params), args))
    if not pairs:
        return target
    pattern = r"\b(" + "|".join(map(re.escape, pairs)) + r")\b"

    return re.sub(pattern, lambda m: pairs[m.group(1)], target)


def _walk_cpp_aliases(
    found: tuple[Symbol, ...], args: tuple[str, ...], ctx: _WalkCtx
) -> WalkResult:
    """``found`` with each C/C++ alias read through to what it names.

    An alias has no members, so a call on one is a call on its target,
    read in the alias's own file, with ``args`` (the use's template
    arguments) standing in for an alias template's parameters. The
    types found join ``found``'s other types in one layer; an alias
    whose target reads ``unknown`` makes the result open; when every
    target is outside the repo, the result is ``foreign`` (with type
    arguments when a target had them, so a chain off ``using Shapes =
    std::vector<Shape>`` isn't held outside the repo). A loop or a
    chain deeper than ``_CPP_ALIAS_DEPTH`` reads ``unknown``.
    """
    layer = [s for s in found if not _is_cpp_alias(s)]
    unknown = False
    type_args = False
    for alias in found:
        if not _is_cpp_alias(alias):
            continue
        if (
            not alias.returns
            or alias.id in _CPP_ALIAS_ACTIVE
            or len(_CPP_ALIAS_ACTIVE) >= _CPP_ALIAS_DEPTH
        ):
            unknown = True
            continue
        target = _cpp_alias_target_text(alias, args)
        _CPP_ALIAS_ACTIVE.add(alias.id)
        try:
            res = _walk_type_text_uncached(target, alias.path, ctx)
        finally:
            _CPP_ALIAS_ACTIVE.discard(alias.id)
        if res.kind == "typed":
            layer.extend(t for t in res.layers[0] if t not in layer)
            unknown = unknown or res.open or len(res.layers) > 1
        elif res.kind == "unknown":
            unknown = True
        elif "<" in target:
            type_args = True
    if layer:
        return WalkResult("typed", (tuple(layer),), unknown)
    if unknown:
        return _WALK_UNKNOWN

    return _WALK_FOREIGN_WITH_ARGS if type_args else _WALK_FOREIGN


# The Rust aliases being read through, so a loop (``type A = B; type B =
# A;``) or a chain deeper than ``_RUST_ALIAS_DEPTH`` reads ``unknown``.
_RUST_ALIAS_ACTIVE: set[str] = set()


def _walk_rust_aliases(token: str, ctx: _WalkCtx) -> WalkResult:
    """What the Rust ``type`` aliases called ``token`` stand for.

    An alias has no members, so a call on a value of it is a call on
    its target, read in the alias's own file: zed's ``pub type
    HashMap<K, V> = FxHashMap<K, V>;`` is outside the repo, ``type
    WrapPatch = Patch<u32>;`` is ``Patch``. Unlike a C/C++ alias, which
    C++ lookup has already narrowed to the one in scope, the name is
    looked up repo-wide, so aliases in unrelated crates can share it:
    every one outside the repo is ``foreign``, one reading they all
    share is that reading, and anything else (or a loop, or a chain too
    deep) is ``unknown``.
    """
    aliases = [
        s
        for s in ctx.index.get(token, ())
        if s.kind == "type_alias" and s.language == "rust" and s.returns
    ]
    if not aliases or len(_RUST_ALIAS_ACTIVE) >= _RUST_ALIAS_DEPTH:
        return _WALK_UNKNOWN
    seen: list[WalkResult] = []
    for alias in aliases:
        if alias.id in _RUST_ALIAS_ACTIVE:
            seen.append(_WALK_UNKNOWN)
            continue
        _RUST_ALIAS_ACTIVE.add(alias.id)
        try:
            seen.append(
                _walk_type_text_uncached(alias.returns, alias.path, ctx)
            )
        finally:
            _RUST_ALIAS_ACTIVE.discard(alias.id)
    if all(w.kind == "foreign" for w in seen):
        return _WALK_FOREIGN
    shapes = {
        (w.kind, w.open, tuple(tuple(s.id for s in t) for t in w.layers))
        for w in seen
    }

    return seen[0] if len(shapes) == 1 else _WALK_UNKNOWN


def _is_cpp_type(sym: Symbol) -> bool:
    """Whether ``sym`` is a C/C++ type."""
    return sym.kind in TYPE_KINDS and sym.language in _CPP_FAMILY


def _cpp_innermost(
    found: list[Symbol], depth: int, path: str, ctx: _WalkCtx
) -> list[Symbol]:
    """The ``found`` types whose scope above the written path is the
    longest one ``path``'s own definitions sit in; all of them when
    none is.

    ``depth`` is the written path's segment count, so what is left of
    a qualname above it is the scope the path was looked up from.
    """
    scopes = {
        "",
        *(s.name for s in ctx.index.get(_CPP_FILE_SCOPES_KEY + path, ())),
    }
    best: list[Symbol] = []
    best_len = -1
    for sym in found:
        prefix = [s for s in _PATH_SPLIT.split(sym.qualname) if s][:-depth]
        if ".".join(prefix) not in scopes:
            continue
        if len(prefix) > best_len:
            best, best_len = [sym], len(prefix)
        elif len(prefix) == best_len:
            best.append(sym)

    return best or found


def _walk_unwrapped(text: str) -> str | None:
    """``text`` past any lowercase smart pointer; ``None`` for a sequence.

    ``None`` means the text is a sequence or a lowercase generic
    container, whose methods are never the element type's.
    """
    while True:
        if text.endswith("]") or text.startswith(("[", "&[")):
            return None
        head = _WALK_GENERIC_HEAD.search(text)
        if head is None or not head.group(1)[:1].islower():
            return text
        if head.group(1) not in _WALK_LOWER_WRAPPERS:
            return None
        text = text[head.end() :].rstrip(">").strip()


def _walk_head_is_foreign(text: str, path: str, ctx: _WalkCtx) -> bool:
    """Whether ``text`` names its type through a module outside the repo.

    ``vscode.Uri``, ``http.Client``, ``serde_json::Value``: the head is
    an import from outside the repo, or (Rust) a crate the workspace
    doesn't define. A transparent wrapper after the head
    (``typing.Optional[Foo]``, ``std::sync::Arc<Foo>``) isn't judged:
    its argument is the type.
    """
    language = _site_language(path)
    if language == "rust":
        head = _WALK_RUST_HEAD.match(text)
        if head is None or head.group(2) in _TRANSPARENT_TYPE_WRAPPERS:
            return False
        name = head.group(1)
        return not (
            name in _WALK_RUST_LOCAL_HEADS
            or _RUST_CRATE_KEY + name in ctx.index
            or name in ctx.repo_stems
        )
    if language not in _WALK_MODULE_HEAD_LANGUAGES:
        return False
    head = _WALK_MODULE_HEAD.match(text)
    if head is None or head.group(2) in _TRANSPARENT_TYPE_WRAPPERS:
        return False
    imp = ctx.imports_by_file.get(path, {}).get(head.group(1))

    return imp is None or not _import_is_in_repo(imp, ctx.repo_stems)


def _walk_nested_type(text: str, path: str, ctx: _WalkCtx) -> WalkResult:
    """A dotted nested-type text (``ZipContent.Entry``), by qualname."""
    last = text.rsplit(".", 1)[-1]
    found = tuple(
        s
        for s in ctx.index.get(last, ())
        if s.kind in TYPE_KINDS
        and (s.qualname == text or s.qualname.endswith("." + text))
    )
    if not found:
        return _WALK_FOREIGN
    near = _walk_nearest(list(found), path)

    return WalkResult("typed", (tuple(near),))


def _walk_is_type_parameter(token: str) -> bool:
    """``T``, ``K``, ``SELF``: a type parameter, never a foreign type."""
    return len(token) == 1 or (token.isupper() and len(token) <= 5)


def _walk_type_token(
    token: str, path: str, ctx: _WalkCtx
) -> tuple[Symbol, ...] | None:
    """The in-repo types a bare type name means in ``path`` (memoized).

    ``None`` when it names none: an import from outside the repo, a
    name no repo type has, or (JS/TS) a name the file neither imports
    nor defines, which is a global like the DOM's ``Request``. ``()``
    when it names only a Rust ``type`` alias, which the caller reads
    through (``_walk_rust_aliases``). Otherwise the types the import
    was followed to, else the same-file types, else (Java, Kotlin) the
    type the file's import or package names (``_walk_jvm_named``), else
    those nearest ``path``. A C/C++ type nested in a class counts only
    where C++ lookup sees it (``_cpp_nested_visible``).
    """
    key = (path, token)
    if key not in _WALK_TOKENS:
        _WALK_TOKENS[key] = _walk_type_token_uncached(token, path, ctx)
    return _WALK_TOKENS[key]


def _walk_type_token_uncached(
    token: str, path: str, ctx: _WalkCtx
) -> tuple[Symbol, ...] | None:
    """``_walk_type_token`` without the memo."""
    language = _site_language(path)
    imports = (
        {}
        if language in _WHOLE_FILE_IMPORT_LANGUAGES
        else ctx.imports_by_file.get(path, {})
    )
    imp = imports.get(token)
    if imp is not None and not _import_is_in_repo(imp, ctx.repo_stems):
        return None
    origins = tuple(
        s for s in getattr(imp, "origins", ()) if s.kind in TYPE_KINDS
    )
    if origins:
        # The import was followed to the file that declares it (JS/TS
        # specifiers, Rust ``use`` paths): no guessing by name.
        return origins
    name = _imported_original_name(token, imp)
    types = _language_filtered_at(
        path,
        [
            s
            for s in (
                *ctx.index.get(name, ()),
                *ctx.index.get(_CPP_ALIAS_KEY + name, ()),
            )
            if s.kind in TYPE_KINDS
            and (
                not _is_cpp_alias(s) or _cpp_alias_visible(s, path, ctx, True)
            )
        ],
        bare=False,
    )
    real = [
        s
        for s in types
        if not (s.kind == "type_alias" and s.language == "rust")
    ]
    if language in _CPP_FAMILY:
        real = [s for s in real if _cpp_nested_visible(s, path, ctx)]
        if not real:
            # A member class the map has members for but no symbol
            # (``class Outer::Impl {..}`` out of line) may be what the
            # name means: open, not outside the repo.
            return () if _CPP_PHANTOM_KEY + name in ctx.index else None
    if not real:
        return () if types else None
    if language == "rust" and imp is not None:
        real = _walk_in_import_crate(real, imp, path, ctx)

    return _walk_pick_type(real, imp, path, language)


def _walk_pick_type(
    real: list[Symbol], imp: Import | None, path: str, language: str
) -> tuple[Symbol, ...] | None:
    """Which of the in-repo types ``real`` a bare name in ``path`` means.

    The same-file ones, else (Java, Kotlin) the one the file's import or
    package names, else those nearest ``path``. A JS/TS name the file
    neither imports nor defines is a global: ``None``.
    """
    same = tuple(s for s in real if s.path == path)
    if same:
        return same
    if language in _JS_FAMILY and imp is None:
        return None
    if language in _JVM_TYPE_LANGUAGES:
        named = _walk_jvm_named(real, imp, path)
        if named:
            return named

    return tuple(_walk_nearest(real, path))


def _walk_jvm_named(
    types: list[Symbol], imp: Import | None, path: str
) -> tuple[Symbol, ...]:
    """The JVM ``types`` a Java or Kotlin file means by their simple name.

    A single-type import names its type by fully qualified name, so
    ``Status`` in a file importing ``com.acme.health.Status`` is that
    one, not a nearer nested ``GrpcProperties.Status``; one name in
    several modules (sample apps) reads as the nearest copy. With no
    import, a top-level type of the file's own package. ``()`` when
    neither names one, so the nearest by path stands.
    """
    jvm = [s for s in types if s.language in _JVM_TYPE_LANGUAGES]
    if imp is not None and imp.source:
        exact = [s for s in jvm if _jvm_qualified_name(s) == imp.source]
        return tuple(_walk_nearest(exact, path))
    here = jvm_package_dir(path)
    if here is None:
        return ()
    own = [
        s
        for s in jvm
        if "." not in s.qualname and jvm_package_dir(s.path) == here
    ]

    return tuple(_walk_nearest(own, path))


def _jvm_qualified_name(sym: Symbol) -> str:
    """A JVM type's fully qualified name: its package, then qualname."""
    package = (jvm_package_dir(sym.path) or "").replace("/", ".")

    return f"{package}.{sym.qualname}"


def _cpp_enclosing_type(sym: Symbol, ctx: _WalkCtx) -> Symbol | None:
    """The in-repo C/C++ class ``sym`` is nested in, if any."""
    segs = [s for s in _PATH_SPLIT.split(sym.qualname) if s]
    if len(segs) < 2:
        return None
    parent = ".".join(segs[:-1])
    for t in ctx.index.get(segs[-2], ()):
        if _is_cpp_type(t) and t.qualname == parent and not _is_cpp_alias(t):
            return t

    return None


def _cpp_nested_visible(sym: Symbol, path: str, ctx: _WalkCtx) -> bool:
    """Whether C++ lookup from ``path`` can see type ``sym`` by its bare
    name.

    A type nested in a class is visible that way only inside the class
    (a file defining it or its members) or in a class derived from it.
    Any other type is always visible.
    """
    if sym.language not in _CPP_FAMILY:
        return True
    outer = _cpp_enclosing_type(sym, ctx)
    if outer is None:
        return True
    scopes = {s.name for s in ctx.index.get(_CPP_FILE_SCOPES_KEY + path, ())}
    if outer.path == path or outer.qualname in scopes:
        return True

    return any(_cpp_scope_derives(scope, outer, ctx) for scope in scopes)


def _cpp_scope_derives(scope: str, outer: Symbol, ctx: _WalkCtx) -> bool:
    """Whether the C/C++ class named ``scope`` has ``outer`` among its
    supertypes, read by clause name up to ``_WALK_SUPER_DEPTH`` levels.

    By name only: reading the clauses as types would come back through
    ``_walk_type_token``.
    """
    last = scope.rsplit(".", 1)[-1]
    level = [
        t
        for t in ctx.index.get(last, ())
        if _is_cpp_type(t) and t.qualname == scope
    ]
    seen = {t.id for t in level}
    for _ in range(_WALK_SUPER_DEPTH):
        names = {
            stand_in.name
            for t in level
            for stand_in in ctx.index.get(_SUPERS_KEY + t.id, [])
        }
        if outer.name in names:
            return True
        level = [
            t
            for n in names
            for t in ctx.index.get(n, ())
            if _is_cpp_type(t) and t.id not in seen
        ]
        seen.update(t.id for t in level)
        if not level:
            break

    return False


def _walk_in_import_crate(
    types: list[Symbol], imp: Import, path: str, ctx: _WalkCtx
) -> list[Symbol]:
    """The types in the crate a Rust ``use`` names (``language::Buffer``
    is ``language``'s, not ``text``'s); all of them when none is there
    (a re-export from a crate further down)."""
    head = imp.source.split("::", 1)[0]
    if head in _WALK_RUST_LOCAL_HEADS:
        dirs = [_rust_crate_dir(path)]
    else:
        dirs = [s.path for s in ctx.index.get(_RUST_CRATE_KEY + head, ())]
    kept = [
        t
        for t in types
        if any(t.path.startswith(d.rstrip("/") + "/") for d in dirs if d)
    ]

    return kept or types


def _imported_original_name(token: str, imp: Import | None) -> str:
    """The name ``token`` was imported under, for a renaming import.

    ``import { Widget as WD }`` binds ``WD`` to a type the repo calls
    ``Widget``; the import's source ends in that original name.
    """
    if imp is None or not imp.source:
        return token
    original = _PATH_SPLIT.split(imp.source)[-1]
    if original == token or not original[:1].isupper():
        return token

    return original


def _walk_nearest(types: list[Symbol], path: str) -> list[Symbol]:
    """The types sharing the longest directory prefix with ``path``."""
    if len(types) < 2:
        return types
    here = path.split("/")

    def shared(sym: Symbol) -> int:
        n = 0
        for a, b in zip(here, sym.path.split("/")):
            if a != b:
                break
            n += 1
        return n

    best = max(shared(s) for s in types)

    return [s for s in types if shared(s) == best]


def _walk_find_members(
    result: WalkResult,
    name: str,
    ctx: _WalkCtx,
    implementors: bool = False,
) -> list[Symbol] | None:
    """The members a call ``name`` on ``result`` can reach, nearest first.

    Each step runs over every layer, outermost first, before the next
    step starts: the type's own members; then, unless a layer derefs
    to a type the walk can't name (``None``), the members other crates
    give it (``impl Trait for Type`` there), its supertypes' members,
    and with ``implementors`` its implementors'. A wrapper's blanket
    trait impl elsewhere (``impl ItemHandle for Entity<T>``) so never
    beats the type it holds. Nothing found is ``None`` when the type
    may still reach a member the walk can't see
    (``_walk_may_reach_more``), else ``[]``.
    """
    return _walk_reached_members(result, name, ctx, implementors)[0]


def _walk_reached_members(
    result: WalkResult,
    name: str,
    ctx: _WalkCtx,
    implementors: bool,
) -> tuple[list[Symbol] | None, bool]:
    """``_walk_find_members``, and whether the members came only from
    the walked types' implementors (none of their own or inherited)."""
    found = _walk_members(result, name, ctx)
    if found:
        return found, False
    if _walk_derefs(result, ctx):
        return None, False
    found = _walk_members(result, name, ctx, loose=True)
    if not found:
        found = _walk_climbed_members(result, name, ctx)
    via_implementors = False
    if not found and implementors:
        found = _walk_implementor_members(result, name, ctx)
        via_implementors = bool(found)
    if not found and _walk_may_reach_more(result, name, ctx):
        return None, False

    return found, via_implementors


def _walk_members(
    result: WalkResult,
    name: str,
    ctx: _WalkCtx,
    loose: bool = False,
) -> list[Symbol]:
    """Own members called ``name`` of the outermost layer that has any.

    ``loose`` searches the members other crates give each layer instead
    (see ``_walk_own_members``).
    """
    for layer in result.layers:
        found = _walk_unique(
            m
            for owner in layer
            for m in _walk_own_members(owner, name, ctx, loose)
        )
        if found:
            return found
    return []


def _walk_unique(symbols: Iterable[Symbol]) -> list[Symbol]:
    """``symbols`` without repeats: one impl reached through two
    same-named types is still one member."""
    seen: set[str] = set()
    out: list[Symbol] = []
    for sym in symbols:
        if sym.id not in seen:
            seen.add(sym.id)
            out.append(sym)
    return out


def _walk_climbed_members(
    result: WalkResult, name: str, ctx: _WalkCtx
) -> list[Symbol]:
    """Supertype members called ``name``, outermost layer first."""
    for layer in result.layers:
        found = _walk_inherited_members(layer, name, ctx)
        if found:
            return found
    return []


def _walk_inherited_members(
    layer: tuple[Symbol, ...], name: str, ctx: _WalkCtx
) -> list[Symbol]:
    """``name`` on the nearest supertypes of ``layer`` that declare it."""
    seen = {t.id for t in layer}
    level = list(layer)
    for _ in range(_WALK_SUPER_DEPTH):
        level = [
            s
            for t in level
            for s in _walk_supertypes(t, ctx)
            if s.id not in seen
        ]
        if not level:
            break
        seen.update(s.id for s in level)
        found = _walk_unique(
            m for t in level for m in _walk_own_members(t, name, ctx)
        )
        if found:
            return found
    return []


def _walk_own_members(
    owner: Symbol,
    name: str,
    ctx: _WalkCtx,
    loose: bool = False,
) -> list[Symbol]:
    """``owner``'s own members called ``name`` (memoized per type).

    A member is ``<owner qualname>.<name>`` in ``owner``'s file, or
    where its language puts members: anywhere in the crate (Rust), in
    the package directory (Go), anywhere (C/C++, Kotlin). ``loose``
    asks instead for the Rust members other crates give the type
    (``_walk_is_trait_impl``).
    """
    key = (owner.id, name, loose)
    hit = _WALK_MEMBERS.get(key)
    if hit is None:
        qual = f"{owner.qualname}.{name}"
        local = _walk_is_trait_impl if loose else _walk_member_is_local
        hit = [
            c
            for c in ctx.index.get(name, ())
            if c.qualname == qual
            and c.kind not in TYPE_KINDS
            and local(c, owner, ctx)
        ]
        _WALK_MEMBERS[key] = hit
    return hit


def _walk_is_trait_impl(member: Symbol, owner: Symbol, ctx: _WalkCtx) -> bool:
    """Whether a Rust ``member`` in another crate is a trait it implements
    for ``owner`` there (``impl ToDisplayPoint for Point`` in
    ``editor``), not a member of that crate's own same-named type."""
    if owner.language != "rust" or member.language != "rust":
        return False
    crate = _rust_crate_dir(member.path)
    if crate == _rust_crate_dir(owner.path):
        return False

    return not any(
        t.kind in TYPE_KINDS
        and t.language == "rust"
        and _rust_crate_dir(t.path) == crate
        for t in ctx.index.get(owner.name, ())
    )


def _walk_member_is_local(
    member: Symbol, owner: Symbol, ctx: _WalkCtx
) -> bool:
    """Whether ``member`` can belong to ``owner`` given where both live."""
    del ctx
    if member.path == owner.path:
        return True
    if _resolution_language(member.language) != _resolution_language(
        owner.language
    ):
        return False
    if owner.language == "rust":
        return _rust_crate_dir(member.path) == _rust_crate_dir(owner.path)
    if owner.language == "go":
        return posixpath.dirname(member.path) == posixpath.dirname(owner.path)

    return owner.language in _WALK_SPREAD_MEMBER_LANGUAGES


def _walk_skips_noise_guard(
    walk: WalkResult,
    call: RawCall,
    unwalked: list[Symbol],
    candidates: list[Symbol],
) -> bool:
    """Whether a typed walk narrowed a JVM call to its type's members.

    The ladder's noise guard sends a common name (``build``, ``parse``,
    ``get``) external because a pick on the name alone is usually a
    library call. Once the walk has read the receiver's type and handed
    the ladder only that type's members, the name is no longer the
    only evidence: ``this.gradleBuild.build("x")`` on a ``GradleBuild``
    field is ``GradleBuild``'s ``build``. ``_walk_typed_verdict`` hands
    over a new list exactly when it narrowed, and passes ``unwalked``
    through otherwise.

    Args:
        walk: The call's receiver walk.
        call: The call being resolved.
        unwalked: The candidates before ``_walk_verdict``.
        candidates: The candidates it handed the ladder.

    Returns:
        True when the ladder should skip the noise guard.
    """
    return (
        walk.kind == "typed"
        and candidates is not unwalked
        and _site_language(call.path) in _JVM_TYPE_LANGUAGES
    )


def _walk_verdict(
    walk: WalkResult,
    call: RawCall,
    caller: Symbol | None,
    candidates: list[Symbol],
    same_file: list[Symbol],
    ctx: _WalkCtx,
) -> tuple[Symbol | _Noise | None, list[Symbol], list[Symbol], bool]:
    """Apply a walk to the ladder's inputs.

    ``typed``: see ``_walk_typed_verdict``. ``unknown`` on a
    ``self.field.name(..)`` chain: the caller's own container's ``name``
    is dropped from the candidates, since a field of a type is not,
    without a declared type saying so, the type itself. A bare Java
    call has no receiver to walk; its enclosing classes decide it
    (``_java_scope_verdict``).

    Returns:
        ``(target, candidates, same_file, via_implementors)``: the target
        is a symbol, the ``_NOISE`` sentinel for "external", or ``None``
        for the ladder to decide among the (possibly narrowed)
        candidates. ``via_implementors`` says a typed walk reached the
        members only through the walked types' implementors.
    """
    if walk.kind == "typed":
        return _walk_typed_verdict(walk, call, candidates, same_file, ctx)
    own = _walk_self_field_members(call, caller, ctx)
    if not own:
        return (
            *_java_scope_verdict(call, caller, candidates, same_file, ctx),
            False,
        )
    ids = {m.id for m in own}

    return (
        None,
        [c for c in candidates if c.id not in ids],
        [s for s in same_file if s.id not in ids],
        False,
    )


def _walk_typed_verdict(
    walk: WalkResult,
    call: RawCall,
    candidates: list[Symbol],
    same_file: list[Symbol],
    ctx: _WalkCtx,
) -> tuple[Symbol | _Noise | None, list[Symbol], list[Symbol], bool]:
    """A typed receiver's members decide the call.

    The members ``_walk_find_members`` reaches (an interface-typed
    field dispatches to its implementors; a type's name doesn't). One
    member is the target; several go to the ladder as the only
    candidates, so its tiebreaks pick among them and an ambiguous row
    names only them. None anywhere
    means the method isn't in the repo: external, unless the type could
    still reach one the walk can't see (the ladder decides then).
    In Rust, a member in a crate the caller's crate can't reach is
    dropped first (``_rust_crate_unreachable``), as for a ladder pick.
    """
    members, via = _walk_reached_members(
        walk, call.name, ctx, implementors=not walk.type_name
    )
    if members is None:
        return None, candidates, same_file, False
    if call.path.endswith(".rs"):
        # A value can only exist in a crate that reaches its type's.
        members = [
            m
            for m in members
            if not _rust_crate_unreachable(call, m, ctx.index)
        ]
    if len(members) == 1:
        return members[0], candidates, same_file, via
    if members:
        ids = {m.id for m in members}
        return None, members, [s for s in same_file if s.id in ids], via

    return _NOISE, candidates, same_file, False


def _walk_implementor_members(
    walk: WalkResult, name: str, ctx: _WalkCtx
) -> list[Symbol]:
    """``name`` on the types that implement the walked layer's types.

    Python looks further (``_python_descendant_members``).
    """
    for layer in walk.layers:
        found = _walk_unique(
            [
                m
                for owner in layer
                for m in _walk_owner_implementor_members(owner, name, ctx)
            ]
        )
        if found:
            return found
    return []


def _walk_owner_implementor_members(
    owner: Symbol, name: str, ctx: _WalkCtx
) -> list[Symbol]:
    """``name`` on the types that implement ``owner``."""
    subs = _walk_direct_subtypes(owner, ctx)
    if owner.language == "python":
        return _python_descendant_members(owner, subs, name, ctx)

    return [m for sub in subs for m in _walk_own_members(sub, name, ctx)]


def _walk_direct_subtypes(owner: Symbol, ctx: _WalkCtx) -> list[Symbol]:
    """The types that name ``owner`` as a supertype, in its language."""
    return [
        sub
        for sub in ctx.index.get(_SUBS_KEY + owner.name, ())
        if _resolution_language(sub.language)
        == _resolution_language(owner.language)
    ]


def _python_descendant_members(
    owner: Symbol, subs: list[Symbol], name: str, ctx: _WalkCtx
) -> list[Symbol]:
    """``name`` on ``owner``'s Python subclasses, nearest level first.

    A template hook can live further down than a direct subclass
    (``Layer.add_loss`` calls ``self._graph_network_add_loss()``, which
    only ``Functional``, a ``Model`` subclass, defines), and a subclass
    also counts what it inherits from its other bases: a mixin's
    ``self.assertProtoEquals()`` is the method its host class gets from
    ``TestCase``.
    """
    seen = {owner.id}
    level = subs
    for _ in range(_WALK_SUPER_DEPTH):
        level = [s for s in level if s.id not in seen]
        if not level:
            break
        seen.update(s.id for s in level)
        found = [
            m
            for sub in level
            for m in _walk_own_members(sub, name, ctx)
            or _walk_inherited_members((sub,), name, ctx)
        ]
        if found:
            return found
        level = [d for sub in level for d in _walk_direct_subtypes(sub, ctx)]
    return []


# Ways a type reaches methods it doesn't declare, which the walk can't
# follow: a Rust ``Deref`` target, a Python ``__getattr__``, C/C++
# (``operator->``, templates and macros fill members in), and a TS/JS
# interface (``_walk_is_structural``).
_WALK_DEREF_TRAITS = frozenset({"Deref", "DerefMut"})


def _walk_may_reach_more(walk: WalkResult, name: str, ctx: _WalkCtx) -> bool:
    """Whether a missing member may still be in the repo.

    Besides a type that reaches members it doesn't declare, a ``name``
    that is a *field* of the type is a callback slot
    (``options.postStateToWebview()``): whatever fills it, often a repo
    function of that name, is the callee, so the ladder decides.
    """
    if _walk_derefs(walk, ctx):
        return True
    for layer in walk.layers:
        if any(_walk_type_fields(owner, name, ctx) for owner in layer):
            return True
        for owner in layer:
            if owner.language in _CPP_FAMILY or _walk_is_structural(owner):
                return True
            if _walk_own_members(owner, "__getattr__", ctx):
                return True
    return False


def _walk_derefs(walk: WalkResult, ctx: _WalkCtx) -> bool:
    """Whether a layer is open or derefs to a type the walk can't name
    (Rust ``impl Deref``: ``type Target`` isn't recorded)."""
    if walk.open:
        return True

    return any(
        s.name in _WALK_DEREF_TRAITS
        for layer in walk.layers
        for owner in layer
        for s in ctx.index.get(_SUPERS_KEY + owner.id, [])
    )


def _walk_is_structural(owner: Symbol) -> bool:
    """A TS/JS interface or type alias: any object of the right shape is
    one, so an object literal can fill it and no ``implements`` names
    it. Its members aren't symbols either."""
    return owner.language in _JS_FAMILY and owner.kind in (
        "interface",
        "type_alias",
    )


def _walk_self_field_members(
    call: RawCall, caller: Symbol | None, ctx: _WalkCtx
) -> list[Symbol]:
    """The container's own ``call.name`` when ``call`` is ``self.f.name()``."""
    segments = _walk_segments(call.receiver)
    if (
        segments is None
        or len(segments) < 2
        or segments[1].endswith("()")
        or not _walk_is_self(segments[0], call.path)
    ):
        # ``self.f().g()`` may well be fluent: ``f`` returning self.
        return []
    container = _walk_container(caller, ctx)

    return _walk_members(container, call.name, ctx)


def _receiver_type_match(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
) -> Symbol | None:
    """Resolve a call through an explicit ``Type::method()`` receiver.

    ``BufferDiff::new(...)``/``BufferDiff.new(...)`` where the receiver
    is the type's own bare name (not a variable of that type) is
    stronger evidence than either the self/this or typed-parameter
    steps: it names the exact type explicitly, rather than requiring
    it be inferred from ``self``/``this`` or a declared parameter's
    annotation. Neither of those steps fires for this shape, so without
    this check the call falls into the generic same-file/import/fast-
    path ladder — which silently drops it as ambiguous whenever the
    repo defines the method name more than once elsewhere (zed's
    ``BufferDiff.new``, called from inside ``BufferDiff``'s own file,
    read zero callers despite 13 real call sites).

    C/C++ qualnames carry their namespaces
    (``tensorflow.DeviceFactory.NewDevice``), so for a C/C++ call
    written through exactly one scope (``DeviceFactory::NewDevice()``)
    that finds no exact qualname, the candidates whose qualname ends
    with ``DeviceFactory.NewDevice`` are the ones it can mean.

    Args:
        call: The raw call or reference being resolved.
        candidates: Every same-named symbol repo-wide (already looked
            up by the caller).
        index: Bare symbol name to every symbol sharing it, used to
            check whether the receiver's first segment names an
            in-repo type (``model.TYPE_KINDS``) rather than a variable.

    Returns:
        The uniquely-matching method, or ``None`` when the receiver
        doesn't name a known in-repo type, or the type doesn't narrow
        ``candidates`` to exactly one.
    """
    if not call.receiver:
        return None
    first = _PATH_SPLIT.split(call.receiver)[0]
    same_name = index.get(first, [])
    if not any(sym.kind in TYPE_KINDS for sym in same_name):
        return None
    target_qual = f"{first}.{call.name}"
    matched = [c for c in candidates if c.qualname == target_qual]
    if not matched and _cpp_scope_parts(call) == ([first], False):
        matched = [
            c
            for c in candidates
            if c.language in _CPP_FAMILY
            and _on_written_path(c.qualname, [first, call.name], False)
        ]
    if len(matched) == 1:
        return matched[0]
    return None


def _structural_match(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
) -> Symbol | None:
    """The ladder's three structural steps, strongest first.

    Self/this container, explicit ``Type::method`` receiver, then a
    typed parameter of the caller. Grouped only to keep
    ``_pick_candidate`` under the complexity ceiling; order and
    behavior are exactly what they were inline.
    """
    container_match = _container_match(call, caller, same_file)
    if container_match is not None:
        return container_match
    receiver_type = _receiver_type_match(call, candidates, index)
    if receiver_type is not None:
        return receiver_type
    return _typed_param_match(call, candidates, caller, index, file_imports)


def _rust_shape_narrowed_candidates(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
    repo_stems: set[str] | None = None,
    caller: Symbol | None = None,
) -> tuple[list[Symbol], list[Symbol], bool]:
    """Narrow candidates by Rust call shape, before the rest of
    ``_pick_candidate``'s ladder runs.

    A path whose type is an alias or a renaming ``use`` is read as the
    type it names (``_rust_alias_target``, ``_rust_rename_target``), and
    a path through a workspace crate keeps that crate's candidates
    (``_rust_crate_path_narrowed``). Then three shapes each rule out an
    entire class of candidate: a ``Type::name`` path can only reach
    that type's own members
    (``_owned_by_receiver_type``), the same path rooted at a type the
    repo doesn't define can reach nothing at all
    (``_rust_unknown_type_path``), and a ``recv.name`` dot-call can
    never reach a free function (``_drop_free_functions``, when every
    candidate is one; ``_rust_dot_call_narrowed`` for the tie a
    same-file one causes). Split out of
    ``_pick_candidate`` purely to keep that function's cyclomatic
    complexity under the project's Ruff limit — mirrors
    ``_structural_match``'s own reason for existing.
    ``_rust_type_path_receiver``/``_rust_is_dot_call`` test the same
    call text for opposite join characters (``::`` vs ``.``), so the two
    shapes are mutually exclusive by construction and at most one
    narrowing ever applies (the two ``::`` rules are exclusive too: one
    needs an in-repo type, the other needs none).

    Args:
        call: The raw call or reference being resolved.
        candidates: Every same-named, language-filtered symbol
            repo-wide.
        same_file: Same-named symbols in the calling file.
        index: Bare symbol name to every symbol sharing it.
        file_imports: The calling file's import bindings by local
            name, for the unknown-type rule's in-repo ``use`` check.
        repo_stems: Every repo file's matching stem, same purpose.
        caller: The call's enclosing symbol, for the dot-call tie's
            typed-parameter test.

    Returns:
        ``(candidates, same_file, narrowed)`` — the (possibly)
        narrowed lists, and whether either shape actually applied.
        ``narrowed`` tells the caller whether an empty ``candidates``
        here means "this call structurally cannot reach any repo
        symbol" (worth a ``_NOISE``/external verdict) as opposed to
        merely having started out empty for an unrelated reason.
    """
    owner = _rust_alias_target(call, index) or _rust_rename_target(
        call, index, file_imports
    )
    if owner is not None:
        return _rust_named_owner_narrowed(
            call,
            candidates,
            same_file,
            index,
            owner,
            _rust_foreign_owner_crates(call, index, file_imports, owner),
        )
    in_crate = _rust_crate_path_narrowed(call, candidates, index, file_imports)
    if in_crate is not None:
        keep = {c.id for c in in_crate}
        return in_crate, [c for c in same_file if c.id in keep], True
    if _rust_type_path_receiver(call, index):
        return (
            _owned_by_receiver_type(call, candidates, index, file_imports),
            _owned_by_receiver_type(call, same_file, index, file_imports),
            True,
        )
    if _rust_unknown_type_path(
        call, candidates, index, file_imports, repo_stems
    ):
        # Rooted at a type the repo doesn't define:
        # nothing here can be the target.
        return [], [], True
    if _rust_is_dot_call(call) and not _drop_free_functions(candidates):
        # Every candidate is a free function: nothing a dot-call could
        # mean. Dropping only some of them repo-wide is wrong: with
        # fewer candidates the sole-candidate rung hands a std call to
        # the repo's one method of the name (``.values()`` on a
        # ``HashMap`` to ``TreeMap.values``). ``_pick_candidate``'s veto
        # removes one once it's picked, and ``_rust_dot_call_narrowed``
        # handles the one tie it can't reach.
        return [], [], True
    dotted = _rust_dot_call_narrowed(
        call, candidates, same_file, index, caller
    )
    if dotted is not None:
        return dotted
    if _rust_is_bare_call(call):
        # A method or associated function needs ``x.`` or ``Type::``;
        # a bare ``new(cx)`` can only be a free function (or a
        # closure, a macro-local: nothing in the repo).
        kept = [c for c in candidates if c.kind != "method"]
        if len(kept) < len(candidates):
            return kept, [c for c in same_file if c.kind != "method"], True
    return candidates, same_file, False


# The head type a Rust type's text names: ``FxHashMap`` for
# ``FxHashMap<K, V>``, ``Point`` for ``&'a gpui::Point<Pixels>``.
_RUST_TYPE_HEAD = re.compile(
    r"^(?:&\s*(?:'\w+\s+)?(?:mut\s+)?)?((?:\w+::)*)(\w+)"
)
# How many aliases of aliases ``_rust_alias_target`` follows.
_RUST_ALIAS_DEPTH = 4


def _only_aliases(symbols: list[Symbol]) -> bool:
    """Whether ``symbols`` is non-empty and every one is a type alias."""
    return bool(symbols) and all(s.kind == "type_alias" for s in symbols)


def _rust_alias_heads(name: str, index: dict[str, list[Symbol]]) -> set[str]:
    """The head types the Rust aliases named ``name`` stand for."""
    heads: set[str] = set()
    for sym in index.get(name, []):
        if sym.kind != "type_alias" or sym.language != "rust":
            continue
        found = _RUST_TYPE_HEAD.match((sym.returns or "").strip())
        if found:
            heads.add(found.group(2))
    return heads


def _rust_alias_target(
    call: _Referable, index: dict[str, list[Symbol]]
) -> str | None:
    """The type a Rust ``Alias::name(..)`` path's alias stands for.

    An alias has no members, so ``_rust_type_path_receiver`` skips it
    and nothing followed it: ``collections::HashMap`` is ``type
    HashMap<K, V> = FxHashMap<K, V>``, and 1,173 ``HashMap::..`` calls
    on zed went to whichever ``default``/``new`` the ladder found.
    Followed through aliases of aliases, when every symbol of each
    name is an alias and they agree on what they name.

    Returns:
        The first name on the way that is not only an alias, or
        ``None`` when the path's type isn't an alias, the aliases
        disagree, or the chain loops or runs past
        ``_RUST_ALIAS_DEPTH``.
    """
    last = _rust_type_path_last_segment(call)
    if last is None or not _only_aliases(index.get(last, [])):
        return None
    seen = {last}
    name = last
    for _ in range(_RUST_ALIAS_DEPTH):
        heads = _rust_alias_heads(name, index)
        if len(heads) != 1:
            return None
        name = heads.pop()
        if name in seen:
            return None
        seen.add(name)
        if not _only_aliases(index.get(name, [])):
            return name

    return None


def _rust_rename_target(
    call: _Referable,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None,
) -> str | None:
    """The type a Rust ``Local::name(..)`` path's renaming ``use``
    stands for.

    ``use text::Buffer as TextBuffer`` here, or ``use
    language::TextBuffer`` here where ``language`` did ``pub use
    text::Buffer as TextBuffer``: either way ``TextBuffer::new(..)``
    means ``Buffer.new``, which no lookup by ``TextBuffer`` finds.

    Returns:
        The original name, or ``None`` when the path's type has a
        symbol of its own, isn't imported here, or the repo renames to
        it from more than one name.
    """
    last = _rust_type_path_last_segment(call)
    if last is None or index.get(last):
        return None
    binding = (file_imports or {}).get(last)
    if binding is None:
        return None
    original = binding.source.rsplit("::", 1)[-1]
    if original != last:
        return original
    originals = {s.name for s in index.get(_RUST_RENAMED_KEY + last, [])}

    return originals.pop() if len(originals) == 1 else None


def _rust_named_owner_narrowed(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    index: dict[str, list[Symbol]],
    owner: str,
    foreign: frozenset[str] = frozenset(),
) -> tuple[list[Symbol], list[Symbol], bool]:
    """``_rust_shape_narrowed_candidates`` for a path whose type an
    alias or a renaming ``use`` named: ``owner``'s own members, or
    nothing at all when the repo has no ``owner`` type and no member of
    one (``FxHashMap``: external). ``foreign`` is as in
    ``_owned_by_type``."""
    in_repo = any(s.kind in TYPE_KINDS for s in index.get(owner, []))
    if not in_repo and not any(
        _container_name(c) == owner for c in candidates
    ):
        return [], [], True

    return (
        _owned_by_type(call, candidates, index, owner, foreign),
        _owned_by_type(call, same_file, index, owner, foreign),
        True,
    )


# A Rust path of lowercase module segments: ``release_channel``,
# ``open_ai::batches``.
_RUST_MODULE_PATH = re.compile(r"[a-z_][a-z0-9_]*(::[a-z_][a-z0-9_]*)*")
_RUST_NOT_A_CRATE = frozenset(
    {"crate", "self", "super", "std", "core", "alloc"}
)


def _rust_crate_path_dirs(
    call: _Referable,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None,
) -> set[str]:
    """The directories of the workspace crate a ``some_crate::..::
    name(..)`` call names, directly or through the file's ``use`` of
    its first segment. Empty for any other call."""
    receiver = getattr(call, "receiver", None)
    if not receiver or not call.path.endswith(".rs"):
        return set()
    if getattr(call, "text", "") != f"{receiver}::{call.name}":
        return set()
    if not _RUST_MODULE_PATH.fullmatch(receiver):
        return set()
    first = receiver.split("::", 1)[0]
    binding = (file_imports or {}).get(first)
    if binding is not None:
        first = binding.source.split("::", 1)[0]
    if first in _RUST_NOT_A_CRATE:
        return set()

    return {s.path for s in index.get(_RUST_CRATE_KEY + first, [])}


def _rust_crate_path_narrowed(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None,
) -> list[Symbol] | None:
    """The candidates inside the crate a ``some_crate::name(..)`` path
    names, non-methods first.

    ``release_channel::init(cx)`` from ``zed.rs`` went to ``zed.rs``'s
    own ``init`` (the same-file rung) or stayed ambiguous among all 165
    ``init`` functions: nothing narrowed a lowercase path. On zed this
    rule gained 1,072 pairs, ``main`` and every ``init_test`` reaching
    the crates they set up.

    Returns:
        The narrowed list, or ``None`` when the call isn't a crate
        path, or no candidate is in the crate (it re-exports the
        function from elsewhere: no evidence), or every candidate is.
    """
    dirs = _rust_crate_path_dirs(call, index, file_imports)
    inside = [
        c for c in candidates if any(c.path.startswith(d + "/") for d in dirs)
    ]
    free = [c for c in inside if c.kind != "method"] or inside
    if free and len(free) < len(candidates):
        return free

    return None


def _rust_is_dot_call(call: _Referable) -> bool:
    """Whether a Rust call joins its receiver and name with ``.``,
    not ``::``.

    A Rust *method* call
    (``recv.name(..)``) can never reach a free (module-level)
    function — the language simply has no syntax for it, unlike
    Python/JS/TS's ``module.func()``, a legitimate dot-call on a
    namespace object (so this check is Rust-only, gated the same way
    ``_rust_type_path_receiver`` gates itself). ``.px(..)`` on a
    ``Styled`` trait method resolving to the unrelated free function
    ``fn px(...)`` (``crates/gpui/src/geometry.rs``) was 28 of zed's
    dekko-only ``sanity`` rows for that name alone.

    Uses ``call.text`` (via ``getattr``, since ``RawRef`` carries no
    ``text`` field at all; its ``receiver`` field
    exists but is always ``None``, which already short-circuits this
    function before ``text`` is ever read) rather than re-deriving the
    join character: for a genuine method call built by
    ``extractor._callee_parts``, ``receiver`` is the *full* qualifier
    expression's text (not just its first segment the way
    ``call.receiver`` is read elsewhere in this ladder), so ``text``
    ends in exactly ``.<name>`` for a dot-call and ``::<name>`` for a
    scoped path — never both.

    Args:
        call: The raw call or reference being resolved.

    Returns:
        True when ``call`` is a Rust call whose text ends in
        ``.<name>``.
    """
    if not call.receiver or not call.path.endswith(".rs"):
        return False
    text = getattr(call, "text", "") or ""
    return text.endswith(f".{call.name}")


def _rust_is_bare_call(call: _Referable) -> bool:
    """Whether ``call`` is a Rust call with no receiver: ``new(cx)``."""
    return (
        isinstance(call, RawCall)
        and not call.receiver
        and call.path.endswith(".rs")
    )


def _rust_dot_call_narrowed(
    call: _Referable,
    candidates: list[Symbol],
    same_file: list[Symbol],
    index: dict[str, list[Symbol]],
    caller: Symbol | None,
) -> tuple[list[Symbol], list[Symbol], bool] | None:
    """A Rust dot-call's one candidate, when a same-file function it
    can't call is all that keeps the ladder from it.

    ``recv.name(..)`` can't reach a function without ``self``, but
    ``_rust_call_excludes`` only vetoes a pick: when the calling file
    also defines a free ``name``, the same-file rung sees two symbols
    and declines, and the call stays tied with a target it can never
    mean (zed's ``picker.delegate.delete_recent_project(..)`` beside the
    file's ``async fn delete_recent_project``). So when the file
    defines such a function, the repo has exactly one ``name`` that
    takes ``self`` (``_RUST_DOT_KEY``), and the receiver isn't one of
    the caller's typed parameters, that function is the only
    candidate. Each condition was measured on zed: without the
    same-file one, std calls go to the one in-repo method of their name
    (``.values()``, ``.or(..)``); with two methods, file locality alone
    chooses (``branch.name()`` on git's ``Branch`` to ``Entry.name``);
    and a typed parameter already went through ``_typed_param_match``,
    so a method its type doesn't own is an outside one (alacritty's
    ``term: &Term`` wrappers). The count is still checked on the pick.

    Returns:
        ``(candidates, same_file, False)`` narrowed to the one method,
        or ``None`` to leave the call alone.
    """
    if not _rust_is_dot_call(call) or not any(
        _rust_takes_no_self(s) for s in same_file
    ):
        return None
    methods = index.get(_RUST_DOT_KEY + call.name, ())
    if len(methods) != 1 or _rust_typed_param_receiver(call, caller):
        return None
    only = methods[0]
    if not any(c.id == only.id for c in candidates):
        return None

    return [only], [s for s in same_file if s.id == only.id], False


def _rust_has_self(sym: Symbol) -> bool:
    """Whether ``sym`` is a Rust function or method taking ``self``."""
    return (
        sym.language == "rust"
        and sym.kind in ("function", "method")
        and bool(sym.params)
        and _is_receiver_param(sym.params[0], "rust")
    )


def _rust_takes_no_self(sym: Symbol) -> bool:
    """Whether ``sym`` is a Rust function or method a dot-call can't
    reach: one with no ``self``."""
    return (
        sym.language == "rust"
        and sym.kind in ("function", "method")
        and not _rust_has_self(sym)
    )


def _rust_typed_param_receiver(
    call: _Referable, caller: Symbol | None
) -> bool:
    """Whether a dot-call's receiver is one of the caller's parameters
    with a declared type (``term`` in ``fn lines(term: &Term)``)."""
    head = (call.receiver or "").strip().lstrip("&*").rstrip("?!")
    if caller is None or not head:
        return False

    return any(p.type and p.name.split()[-1] == head for p in caller.params)


def _drop_free_functions(symbols: list[Symbol]) -> list[Symbol]:
    """Remove free (containerless) function candidates.

    A free function's ``qualname`` equals its bare ``name`` (no
    ``.`` — see ``Symbol.qualname``'s own docstring); a method or
    associated function always has a container prefix. Used by the
    dot-call guard in ``_pick_candidate``: only
    ``kind == "function"`` is dropped, never a variable/type/other
    kind, and only when it's genuinely containerless.

    Args:
        symbols: Candidates to filter.

    Returns:
        ``symbols`` with every free-function entry removed.
    """
    return [
        s
        for s in symbols
        if not (s.kind == "function" and "." not in s.qualname)
    ]


def _rust_type_path_receiver(
    call: _Referable, index: dict[str, list[Symbol]]
) -> str | None:
    """The in-repo type a Rust ``Type::name(...)`` path is rooted at.

    Returns the receiver's last path segment when the call is a Rust
    ``::`` path whose receiver ends in the name of an in-repo type
    (``Point::new``, ``gpui::Point::new``), else ``None``. ``Self`` and
    lowercase module paths (``module::func``) never qualify.
    """
    last = _rust_type_path_last_segment(call)
    if last is None:
        return None
    # A ``type_alias`` alone doesn't qualify: an alias's
    # members live under the type it aliases, so ``Alias::new()`` has
    # no ``Alias.new`` to find and the owner rule would veto the real
    # ``Real.new``. Leave those to the ordinary ladder.
    if not any(
        sym.kind in TYPE_KINDS and sym.kind != "type_alias"
        for sym in index.get(last, [])
    ):
        return None

    return last


def _rust_type_path_last_segment(call: _Referable) -> str | None:
    """The type-shaped last receiver segment of a Rust ``::`` path.

    ``gpui::Point::<f32>::new`` gives ``Point``. Purely syntactic, no
    index lookup: ``None`` for a non-Rust call, a dot-call, ``Self``,
    and a lowercase module path (``module::func``). Type arguments are
    removed before the split: a turbofish receiver (``Vec::<T>``) ends
    in ``::<T>``, and reading ``<T>`` as the last segment gave up on
    the path (35 ambiguous ``new`` rows on zed over every ``new`` in
    the repo).
    """
    receiver = getattr(call, "receiver", None)
    if not receiver or not call.path.endswith(".rs"):
        return None
    if f"{receiver}::" not in (getattr(call, "text", "") or ""):
        return None
    bare = _strip_template_args(receiver).strip().rstrip(":")
    last = bare.rsplit("::", 1)[-1].strip()
    if not last[:1].isupper() or last == "Self":
        return None

    return last


def _rust_unknown_type_path(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None,
    repo_stems: set[str] | None,
) -> bool:
    """Whether a Rust ``Type::name`` path is rooted at a type the repo
    doesn't define at all.

    ``Default::default()``,
    ``Vec::new()``, ``Box::new()`` and a macro-generated
    ``StyleRefinement::default()`` name a std, third-party, or
    macro-minted type. No repo symbol can be the target, yet the
    generic ladder took whatever ``new``/``default`` sat in the
    caller's file (1,076 wrong edges on zed, 884 of them ``Vec``/
    ``Box``/``Default``/``String``). ``_owned_by_receiver_type``
    couldn't veto them because its gate needs an in-repo type to be
    the owner.

    True only when every way the repo could know the name comes up
    empty:

    - no in-repo symbol of *any* kind carries it. This is what needed
      Rust ``type`` aliases indexed first: ``type Alias = Real;`` makes
      ``Alias::new()`` a real in-repo call, and without the alias
      symbol this rule would send it external.
    - no candidate is a member of it. A macro-generated struct with a
      handwritten ``impl Foo { fn new() }`` has no ``Foo`` symbol but
      does have ``Foo.new``.
    - the calling file doesn't ``use`` it from inside the repo under a
      name some ``use .. as`` in the repo binds. A rename matches no
      symbol by design, and it needn't be written in this file: ``pub
      use text::Buffer as TextBuffer;`` in one crate, then ``use
      language::TextBuffer;`` here (live-testing on zed: a
      same-file-only ``as`` check lost 2 real
      ``TextBuffer::new_normalized`` edges). An in-repo ``use`` of a
      name nothing renames is a re-exported outside type.
    - it isn't an associated-type path. ``T::ProtoRequest::stop()``
      and ``Self::Output::new()`` name a type only the trait solver
      knows; the ladder's trait-method guess was right on zed (3 of
      3), so they stay with the ladder.

    Names of one or two characters are skipped: those are generic
    parameters (``T::default()``, ``Tx::new()``), which the ladder
    already treats as unknowable.

    Args:
        call: The raw call or reference being resolved.
        candidates: Every same-named, language-filtered symbol
            repo-wide.
        index: Bare symbol name to every symbol sharing it.
        file_imports: The calling file's import bindings by local name.
        repo_stems: Every repo file's matching stem, to tell an in-repo
            ``use`` from an external one. ``None`` (a caller that
            can't take a ``_NOISE`` verdict) counts every ``use`` as
            in-repo.

    Returns:
        True when no repo candidate can be this path's target.
    """
    last = _rust_type_path_last_segment(call)
    if last is None or len(last) <= 2 or not candidates:
        return False
    if index.get(last) or _rust_is_associated_type_path(call):
        return False
    if any(_container_name(cand) == last for cand in candidates):
        return False

    binding = (file_imports or {}).get(last)
    if binding is None:
        return True
    if repo_stems is not None and not _import_is_in_repo(binding, repo_stems):
        return True

    # Imported from inside the repo, yet no repo symbol carries the
    # name: only a rename explains that. Anything else is an outside
    # type a workspace crate re-exports (``collections::BTreeMap`` is
    # ``pub use std::collections::*``) or a macro-made one with no
    # handwritten members.
    return _RUST_RENAMED_KEY + last not in index


def _rust_is_associated_type_path(call: _Referable) -> bool:
    """Whether a Rust path reaches its type through another type.

    ``T::ProtoRequest::name`` and ``Self::Output::name``: a segment
    before the last one is itself type-shaped (capitalized, or
    ``Self``), where a plain module path (``std::collections::
    HashMap::name``) is lowercase all the way to the type. A turbofish
    is not a segment: ``Vec::<T>::name`` is a ``Vec`` path.
    """
    receiver = (getattr(call, "receiver", None) or "").strip()
    if receiver.startswith("<"):
        # ``<Cmd as LspCommand>::ProtoRequest::name``: the qualified
        # form of the same thing (live-testing on zed, 1 real edge).
        return True

    bare = _strip_template_args(receiver).strip().rstrip(":")
    return any(seg.strip()[:1].isupper() for seg in bare.split("::")[:-1])


def _container_name(sym: Symbol) -> str | None:
    """Bare name of the type or trait ``sym`` is a member of, if any."""
    if "." not in sym.qualname:
        return None

    return sym.qualname.rsplit(".", 1)[0].rsplit(".", 1)[-1]


def _owned_by_receiver_type(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
) -> list[Symbol]:
    """Keep only candidates a ``Type::name`` path could actually mean.

    ``_receiver_type_match`` uses an explicit type receiver as positive
    evidence only: exactly one ``Type.name`` wins, anything else falls
    through to the generic ladder *with the full candidate list*. For
    ``Point::default()`` where ``Default`` is derived (no ``Point.
    default`` symbol exists), that ladder then picked whatever
    ``default`` was nearest: ``ScrollHandle.default``, because it is
    the only ``default`` in the same file. On zed, 35 such wrong edges
    were counted that 0.43.61 exposed by no longer
    short-circuiting ``crate::``-imported receivers to ``external``
    (they were skipped before, for the wrong reason). The rule was
    always missing; that release just stopped hiding it.

    A Rust ``Type::name`` path can only name a member of ``Type``, or
    a default method of a trait ``Type`` implements. So a candidate
    survives when its container is ``Type`` itself, or is a trait. A
    free function, an unrelated struct (``Enum::Variant(..)`` landing
    on a same-named struct), or another type's method cannot be the
    target. Nothing left means no plausible repo target. Neither can
    a member of another type of that name
    (``_rust_foreign_owner_crates``).
    """
    owner = _rust_type_path_receiver(call, index)
    if owner is None:
        return candidates
    foreign = _rust_foreign_owner_crates(call, index, file_imports, owner)

    return _owned_by_type(call, candidates, index, owner, foreign)


def _owned_by_type(
    call: _Referable,
    candidates: list[Symbol],
    index: dict[str, list[Symbol]],
    owner: str,
    foreign: frozenset[str] = frozenset(),
) -> list[Symbol]:
    """The candidates a path rooted at type ``owner`` could mean: its
    own members, else a trait's (see ``_owned_by_receiver_type``).

    A member of ``owner`` in a crate in ``foreign`` is another type
    that happens to share the name (``_rust_foreign_owner_crates``),
    so it is no member of this one.
    """
    own: list[Symbol] = []
    via_trait: list[Symbol] = []
    for cand in candidates:
        container_name = _container_name(cand)
        if container_name is None:
            continue
        if container_name == owner:
            if _rust_crate_dir(cand.path) not in foreign:
                own.append(cand)
        elif any(sym.kind == "trait" for sym in index.get(container_name, [])):
            via_trait.append(cand)
    # The type's own members outrank another trait's defaults: the
    # trait allowance exists for ``Type::method()`` where ``Type``
    # itself declares no such member, not as a rival to one it does.
    # Live-testing on zed: ``RangeExt::overlaps(&a, &b)`` drifted to an
    # unrelated ``AnchorRangeExt.overlaps`` because a UFCS call's extra
    # explicit ``self`` argument made that one's arity fit better.
    kept = own or via_trait
    # One type routinely has two same-named members: an inherent
    # ``fn zero() -> Self`` and a trait impl's ``fn zero(_cx: ())``.
    # The written argument count tells them apart, and it has to be
    # applied *here*: narrowing ``same_file`` to the owner can leave
    # the wrong one as a lone same-file match, which the ladder takes
    # without an arity check (live-testing on zed: 7 ``Point::zero()``
    # calls moved from ``point.rs``'s inherent fn to the ``Dimension``
    # impl sitting in the caller's own file).
    plausible = [c for c in kept if _arity_plausible(c, call, index)]
    return plausible or kept


def _rust_foreign_owner_crates(
    call: _Referable,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None,
    owner: str,
) -> frozenset[str]:
    """The crates whose own ``owner`` type is not the one a Rust
    ``Type::name`` path names.

    The path's walk (``_RustPaths``, recorded on the file's import
    table under ``_RUST_PATH_KEY``) finds the type it means, through
    ``use`` bindings, ``pub use`` re-exports and globs: ``use
    rope::Point;`` reaches ``rope/src/point.rs``'s ``Point`` through
    ``rope.rs``'s ``pub use point::Point;``. A member of a type named
    ``owner`` sitting in a crate that declares an ``owner`` of its own
    is then a member of that other type (gpui's and terminal's
    ``Point.new``: 1,909 ambiguous ``Point::new`` rows on zed), and
    so is a derived member the path's type lacks (``sandbox``'s own
    ``SandboxPermissions::default()`` landed on ``agent_settings``'s).
    A member in a crate that declares no ``owner`` is an ``impl`` of
    a foreign type and stays (``language``'s ``impl ToTsPoint for
    rope::Point``), and trait members are never touched.

    Returns:
        Every crate (``_rust_crate_dir``) that declares a type named
        ``owner`` and holds none of the path's types; empty when the
        walk found nothing, or found an alias (whose type lives where
        it points).
    """
    receiver = getattr(call, "receiver", None) or ""
    key = _rust_path_key(receiver)
    found = (file_imports or {}).get(_RUST_PATH_KEY + key) if key else None
    if not isinstance(found, _RustOriginImport) or any(
        o.kind == "type_alias" for o in found.origins
    ):
        return frozenset()
    meant = {_rust_crate_dir(o.path) for o in found.origins}
    declaring = {
        _rust_crate_dir(s.path)
        for s in index.get(owner, [])
        if s.kind in TYPE_KINDS and s.language == "rust"
    }

    return frozenset(declaring - meant)


def _typed_param_match(
    call: _Referable,
    candidates: list[Symbol],
    caller: Symbol | None,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
) -> Symbol | None:
    """Resolve a call through one of the caller's own typed parameters.

    ``controller.initTask(...)``, where the calling function declares
    a parameter ``controller: Controller`` — the headline cline case
    for undercounted callers: the container (``self``/``this``) and
    same-file steps never look at a receiver that is neither, so a
    call through an explicitly-typed parameter of a *different* name
    than its class either fell through to a coincidental same-file
    match or, when no same-file candidate existed, straight to
    ``ambiguous`` whenever another same-named method existed anywhere
    else in the repo.

    Tries each of the declared type's own ordered candidate tokens
    (``_typed_param_token_candidates``), outermost first, and returns
    the first one with a unique match (see
    ``_TRANSPARENT_TYPE_WRAPPERS``'s comment): trying every remaining
    identifier in the type string without regard to nesting, including a
    generic *argument* buried inside an opaque wrapper, used to land a
    call on an unrelated type entirely.

    A *parameterized* token (one taking its own type arguments, e.g.
    ``Option<...>``) is tried only when it also names an in-repo
    ``TYPE_KINDS`` symbol. Without this, a token that happens to share
    a name with a well-known foreign/std generic container (``Option``,
    ``Result``) could still find a *method* candidate with that exact
    qualname — not because the repo defines such a type, but because
    Rust allows a local trait impl on a foreign generic instantiated
    with a local type argument (zed's own ``impl
    Into<SelectionEffects> for Option<Autoscroll>``, extracted with
    container name ``Option`` since dekko's impl-block naming strips
    the generic argument the same way a call's argument list already
    is). That real symbol — genuinely the *only* thing in the whole
    repo named ``Option.into`` — then silently absorbed every
    unrelated ``.into()`` call whose declared parameter type merely
    mentioned ``Option<...>`` anywhere, caught live-measuring this fix
    against zed (-3153/+56 before this gate, mostly ``Option``/
    ``Result``-shaped false positives). A *non*-parameterized token
    (``WPARAM``, a plain foreign FFI type with no generic slot) gets
    no such gate: it can never collide across differently-instantiated
    uses the way a generic container can, so a local extension-trait
    impl on it (zed's own ``impl HiLoWord for WPARAM``, gpui_windows)
    is exactly as reliable a signal as it always was — gating it the
    same way regressed real, correct matches (live-measuring: WPARAM/
    LPARAM Windows FFI extension methods).

    Args:
        call: The raw call or reference being resolved.
        candidates: Every same-named symbol repo-wide (already looked
            up by the caller).
        caller: The enclosing symbol, or ``None`` for module-level
            calls — which have no declared parameters to check.
        index: Bare symbol name to every symbol sharing it — used both
            to gate a parameterized candidate token above and by the
            Rust same-name-in-2+-crates tiebreak below.

    Returns:
        The uniquely-matching method, or ``None`` when the receiver
        isn't one of ``caller``'s declared, typed parameters, or no
        candidate token narrows ``candidates`` to exactly one (after
        the in-repo-type gate, for a parameterized token).
    """
    if caller is None or not call.receiver:
        return None
    first = _PATH_SPLIT.split(call.receiver)[0]
    param_type = next(
        (p.type for p in caller.params if p.name == first and p.type),
        None,
    )
    if not param_type:
        return None
    param_type = _declared_type_text(param_type, call.path)
    tokens = _object_type_field_tokens(param_type, call.receiver)
    if tokens is None:
        tokens = _typed_param_token_candidates(param_type)
    rust = call.path.endswith(".rs")
    for token, is_parameterized in tokens:
        # ``import { Widget as WD }``: the parameter says ``WD``, the
        # type is ``Widget``. Rust renames go through its own path rules.
        name = (
            token
            if rust
            else _imported_original_name(
                token, (file_imports or {}).get(token)
            )
        )
        # A Rust ``type`` alias doesn't open the gate:
        # ``type Result<T> = std::result::Result<T, Error>;`` is the
        # foreign generic container this gate exists to keep out, under
        # a local name.
        if is_parameterized and not any(
            sym.kind in TYPE_KINDS
            and not (sym.kind == "type_alias" and sym.path.endswith(".rs"))
            for sym in index.get(name, [])
        ):
            continue
        target_qual = f"{name}.{call.name}"
        matched = [c for c in candidates if c.qualname == target_qual]
        if len(matched) != 1:
            continue
        only = matched[0]
        if rust and _rust_typed_match_looks_cross_crate(
            call, only, token, index, file_imports, param_type
        ):
            continue
        return only
    return None


def _rust_typed_match_looks_cross_crate(
    call: _Referable,
    only: Symbol,
    outer: str,
    index: dict[str, list[Symbol]],
    file_imports: dict[str, Import] | None = None,
    type_text: str = "",
) -> bool:
    """Whether ``_typed_param_match``'s sole candidate is provably the
    *wrong* crate's same-named type.

    A declared type's
    outer identifier can genuinely name a *different* type in two
    crates (zed defines its own ``Entity<T>`` in both ``gpui`` and
    ``workspace``). Bare qualname equality (``"Entity.focus"``) can't
    tell which one a candidate method belongs to, so a method that
    exists on the *other* crate's same-named type but not the
    caller's own can still look like a unique match —
    ``view.read(cx).focus_handle(cx).focus(cx)`` inside ``gpui``
    (which cannot depend on ``workspace``) resolved to
    ``workspace::Entity.focus``.

    Only fires — and only *can* fire — when there's positive evidence
    of the wrong pick: the outer identifier names a type in 2+ crates
    *and* one of them is the caller's own crate *and* the sole
    candidate isn't in that crate. Any one of those missing (no
    same-name collision at all, or the caller's own crate doesn't
    define this type either) leaves the match untouched ("no evidence
    is not negative evidence"): this function
    can only disprove a match, never merely fail to confirm one, so a
    declared type dekko can't independently place (common: many
    typed-parameter matches target a type only ever seen through this
    one parameter annotation) is never penalized for that alone.

    Args:
        call: The raw call or reference being resolved.
        only: ``_typed_param_match``'s sole qualname-matching
            candidate.
        outer: The declared type's outermost identifier.
        index: Bare symbol name to every symbol sharing it.

    Returns:
        True only when the caller's own crate defines a same-named
        type and ``only`` isn't in it.
    """
    imp = (file_imports or {}).get(outer)
    if imp is not None and not imp.source.startswith(_RUST_IN_CRATE_PREFIXES):
        # The file says where this type comes from, and it isn't here.
        # zed's ``language`` crate defines its own ``BufferSnapshot``
        # *and* ``syntax_map.rs`` does ``use text::{BufferSnapshot, ..}``:
        # "the caller's own crate defines one too" is then no evidence
        # against ``text::BufferSnapshot.remote_id``. Integration review
        # of this guard found 37 correct edges it had disproved.
        return False

    if re.search(
        rf"\b(?!crate\b|self\b|super\b)[a-z_]\w*::{outer}\b", type_text
    ):
        # ``text: &text::BufferSnapshot`` names the foreign crate in the
        # annotation itself.
        return False

    outer_types = [s for s in index.get(outer, []) if s.kind in TYPE_KINDS]
    if len(outer_types) < 2:
        return False
    own_crate = _rust_crate_dir(call.path)
    own = [t for t in outer_types if _rust_crate_dir(t.path) == own_crate]
    if not own or _rust_crate_dir(only.path) == own_crate:
        return False
    # "The caller's crate defines one too" only disproves the match
    # when that one is actually *in scope here*: imported via
    # ``crate::``/``super::``/``self::``, or defined in this very file.
    # zed's ``markdown`` crate has a private ``struct Context<'a>`` in
    # ``html/html_minifier.rs``; ``markdown.rs`` never imports it and
    # gets ``gpui::Context`` through a prelude glob, yet the unscoped
    # version of this check disproved every ``cx.observe_global(..)``
    # edge in the file.
    #
    # A ``pub`` own-crate type is the opposite case: it reaches other
    # modules through ``pub use binding::*;``-style globs dekko can't
    # trace, so it counts as in scope without an import. ``gpui``'s
    # ``keymap.rs`` gets ``gpui::KeyBinding`` exactly that way, and
    # without this its ``binding.name()`` lands on ``ui``'s unrelated
    # ``KeyBinding.name``, a crate gpui cannot depend on.
    return (
        imp is not None
        or any(t.path == call.path for t in own)
        or any(t.exported for t in own)
    )


# Constructor method names this resolver recognizes for a class-shaped
# symbol, checked in order against ``(name, cls.path)`` — JS/TS/TSX's
# fixed ``constructor``, Python's fixed ``__init__``, and last, the
# class's own bare name (Java's ``constructor_declaration`` has no
# distinct keyword: its extracted ``name`` field is the class name).
_CONSTRUCTOR_NAMES = ("constructor", "__init__")
# Set form for ``name_delta``'s membership test — the class's-own-name
# case above needs no separate handling there, since that name is
# already the changed name itself (see ``NameDelta.changed``).
_CONSTRUCTOR_NAME_SET = frozenset(_CONSTRUCTOR_NAMES)


def constructors_of(
    cls: Symbol,
    index: dict[str, list[Symbol]],
    by_name_path: dict[tuple[str, str], list[Symbol]] | None = None,
) -> list[Symbol]:
    """The class's own explicit constructor methods, if extracted.

    ``new ClassName(...)``/bare ``ClassName(...)`` construction always
    resolves to the class symbol itself, which under-counts a class's
    real "how is this constructed" fan-in whenever the language also
    extracts an explicit constructor as its own method symbol —
    cline's ``Controller.constructor`` read fan-in 0 despite a real
    ``new Controller(...)`` call site. When one exists,
    ``_add_call_and_constructor`` adds a second edge to it alongside
    the class-level edge, so both "who constructs this class" and
    "who calls the constructor body" are counted.

    Every overload is returned, not the first: Java ctor ids are
    ``X.X``, ``X.X#2``, ... with one shared qualname, and crediting
    the first match put every construction site of an overloaded
    class on its first-declared constructor.

    A C++ class is looked up repo-wide: its header declares the
    constructors and a ``.cc`` defines them out of line
    (``Graph::Graph(...)``), and only definitions are extracted. The
    extractor builds an out-of-line definition's qualname from its
    ``Graph::`` scope, so it matches the class's own.

    The read side asks the same question of a loaded map (a class and
    its constructors are one thing to a caller), so it calls this with
    ``MapIndex.symbols_by_name`` and gets exactly the relation the
    resolver recorded edges by.

    Args:
        cls: A resolved symbol, checked only when it is class-shaped
            (``model.TYPE_KINDS``) — a plain function/method target
            returns an empty list immediately.
        index: Bare name → every symbol with it.
        by_name_path: ``(bare name, file path)`` → same-file symbols,
            a faster lookup the resolver already holds. Without it the
            same-file symbols are filtered out of ``index``.

    Returns:
        The constructor method symbols in declaration order, or an
        empty list when ``cls`` isn't a type-kind symbol or has no
        matching constructor definition.
    """
    if cls.kind not in TYPE_KINDS:
        return []
    named = _class_named_constructors(cls, index)
    if named:
        return named
    for name in _CONSTRUCTOR_NAMES:
        qual = f"{cls.qualname}.{name}"
        if by_name_path is None:
            same_file = [s for s in index.get(name, []) if s.path == cls.path]
        else:
            same_file = by_name_path.get((name, cls.path), [])
        found = [
            sym
            for sym in same_file
            if sym.kind == "method" and sym.qualname == qual
        ]
        if found:
            return sorted(found, key=lambda sym: sym.start_line)
    return []


def _class_named_constructors(
    cls: Symbol, index: dict[str, list[Symbol]]
) -> list[Symbol]:
    """A type's constructors that carry its own name (Java, C++).

    Looked up in ``index[cls.name]``, the same small list the
    construction's own candidates came from. Java constructors live
    in the class's file; C++ ones anywhere in the family (see
    ``constructors_of``).

    Args:
        cls: A type-kind symbol.
        index: Bare name → every symbol with it.

    Returns:
        The constructors, by file then line.
    """
    qual = f"{cls.qualname}.{cls.name}"
    repo_wide = cls.language in _CPP_FAMILY
    found = [
        sym
        for sym in index.get(cls.name, [])
        if sym.kind == "method"
        and sym.qualname == qual
        and (
            sym.language in _CPP_FAMILY if repo_wide else sym.path == cls.path
        )
    ]
    return sorted(found, key=lambda sym: (sym.path, sym.start_line))


def _constructor_params(ctor: Symbol) -> list[Param]:
    """A constructor's parameters as a construction site supplies them.

    A construction never writes the receiver, so Python's first
    ``__init__`` parameter comes off whatever it's named (``self``,
    ``inner_self``) and whether or not the call has a receiver:
    ``Foo(1)`` against ``__init__(self, x)`` is one argument, not a
    mismatch. A leading ``*args`` absorbs the receiver and stays.

    Args:
        ctor: A constructor method symbol.

    Returns:
        The parameters a construction's arguments bind to.
    """
    params = ctor.params
    if (
        ctor.language == "python"
        and params
        and not params[0].variadic
        and params[0].name not in _ARITY_SYNTAX_MARKER_NAMES
    ):
        return params[1:]

    return params


def _declared_param_count(ctor: Symbol) -> int:
    """How many parameters ``ctor`` declares, receiver excluded.

    Args:
        ctor: A constructor method symbol.

    Returns:
        The declared count: every parameter, defaulted or variadic
        included, less the receiver and syntax markers.
    """
    return sum(
        1
        for p in _constructor_params(ctor)
        if p.name not in _ARITY_SYNTAX_MARKER_NAMES
    )


def _arity_fits(
    cls: Symbol,
    ctor: Symbol,
    arg_count: int,
    index: dict[str, list[Symbol]],
) -> bool:
    """Whether ``arg_count`` written arguments fit ``cls``'s ``ctor``.

    A C++ constructor defined outside its class body shows no default
    arguments: they belong to the in-class declaration.
    ``InterpreterBuilder(model, resolver)`` calls a ctor whose ``.cc``
    definition lists three parameters, the third defaulted in the
    header. When that declaration matched (``_declared``), its
    defaults set the minimum. Otherwise any count up to the declared
    one fits such a constructor; ``_pick_constructor``'s exact tier
    still prefers the overload that declares exactly the written
    count.
    """
    declared = _declared(ctor, index)
    min_count, max_count = _param_arity(_constructor_params(declared))
    if not _arity_known(ctor, index) and _out_of_class_cpp_constructor(
        cls, ctor
    ):
        min_count = 0
    if arg_count < min_count:
        return False
    return max_count is None or arg_count <= max_count


def _out_of_class_cpp_constructor(cls: Symbol, ctor: Symbol) -> bool:
    """Whether ``ctor`` is a C++ definition outside ``cls``'s body."""
    return ctor.language in _CPP_FAMILY and not (
        ctor.path == cls.path
        and cls.start_line <= ctor.start_line <= cls.end_line
    )


def _pick_constructor(
    cls: Symbol,
    ctors: list[Symbol],
    call: RawCall,
    index: dict[str, list[Symbol]],
) -> tuple[Symbol | None, list[Symbol]]:
    """The constructor overload a construction's argument count selects.

    Exact declared-count matches win over range fits, the way Java
    tries fixed-arity applicability before variable-arity: for
    ``SpringApplication(Class<?>...)`` and ``(ResourceLoader,
    Class<?>...)``, one argument picks the first and two the second,
    though both fit either count. Before either tier, a literal
    argument rules out every overload whose parameter it can't be
    (``_literal_viable``): a class literal is never a
    ``ResourceLoader``, so ``new SpringApplication(A.class, B.class)``
    is the ``(Class<?>...)`` one, and ``new ErrorPage(X.class,
    "/500")`` the ``(Class, String)`` one. Overloads nothing visible
    separates (``new ErrorPage(HttpStatus.NOT_FOUND, "/404")``) are
    returned undecided, never guessed. A name counts as its declared
    type (a ``File file`` parameter is never a ``String``), but a call
    result or a field chain still has no type. A constructor the call
    site can't reach (``jvm_unreachable``, a private overload from
    another file) is no overload of it at all.

    Args:
        cls: The constructed class.
        ctors: The class's constructors, from ``constructors_of``.
        call: The construction call.
        index: The bare-name index, for each constructor's declared
            arity (``_arity_fits``).

    Returns:
        ``(ctor, [])`` when one constructor is selected;
        ``(None, overloads)`` when 2+ remain undecided; ``(None, [])``
        when none fits the written argument count, which points at a
        wrong class match rather than at a constructor, or none is
        reachable.
    """
    ctors = [c for c in ctors if not jvm_unreachable(call.path, c)]
    if not ctors:
        return None, []
    n = call.arg_count
    if n is None:
        if len(ctors) == 1:
            return ctors[0], []
        return None, ctors
    fitting = [c for c in ctors if _arity_fits(cls, c, n, index)]
    fitting = _literal_viable(fitting, call.arg_kinds)
    exact = [c for c in fitting if _declared_param_count(c) == n]
    for tier in (exact, fitting):
        if len(tier) == 1:
            return tier[0], []
        if tier:
            return None, tier

    return None, []


# Java parameter types each literal kind can be passed to (JLS 5.3: a
# method invocation has no user-defined conversions, so the lists are
# closed). Every kind also fits a type variable and ``_JAVA_ANY``.
_JAVA_PRIMITIVES = frozenset(
    {"int", "long", "short", "byte", "char", "float", "double", "boolean"}
)
_JAVA_ANY = frozenset(
    {"Object", "Serializable", "Comparable", "Constable", "ConstantDesc"}
)
_JAVA_ACCEPTS = {
    "string": frozenset({"String", "CharSequence"}) | _JAVA_ANY,
    "class": frozenset(
        {
            "Class",
            "Type",
            "AnnotatedElement",
            "GenericDeclaration",
            "TypeDescriptor",
            "OfField",
        }
    )
    | _JAVA_ANY,
    "bool": frozenset({"boolean", "Boolean"}) | _JAVA_ANY,
    "int": frozenset({"int", "long", "float", "double", "Integer", "Number"})
    | _JAVA_ANY,
    "char": frozenset({"char", "int", "long", "float", "double", "Character"})
    | _JAVA_ANY,
}
# Types a freshly constructed object, a lambda, or a name declared as
# some other reference type is never an instance of (unless it
# constructs that very type).
_JAVA_NOT_OBJECTS = _JAVA_PRIMITIVES | frozenset(
    {
        "String",
        "Class",
        "Boolean",
        "Integer",
        "Long",
        "Character",
        "Double",
        "Float",
        "Short",
        "Byte",
    }
)
_JAVA_ANNOTATION = re.compile(r"@[\w.]+(\([^)]*\))?\s*")


def _literal_viable(
    fitting: list[Symbol],
    arg_kinds: tuple[str, ...] | None,
) -> list[Symbol]:
    """Drop the overloads a literal argument can't be passed to.

    Only a choice between 2+ overloads is narrowed, and when every
    one is ruled out the count's choice stands: the literal evidence
    is not trusted over it.

    Args:
        fitting: The constructors or methods the written count fits.
        arg_kinds: The call's ``RawCall.arg_kinds``.

    Returns:
        The overloads no argument rules out, or ``fitting`` unchanged.
    """
    if arg_kinds is None or len(fitting) < 2:
        return fitting
    viable = [
        ctor
        for ctor in fitting
        if not any(
            _java_literal_rules_out(kind, *slot)
            for kind, slot in zip(arg_kinds, _java_arg_slots(ctor, arg_kinds))
        )
    ]

    return viable or fitting


def _java_arg_slots(
    ctor: Symbol,
    arg_kinds: tuple[str, ...],
) -> list[tuple[str | None, bool, bool]]:
    """What each written argument binds to in ``ctor``.

    Args:
        ctor: A Java constructor or method (``_constructor_params``
            reads either's plain parameter list).
        arg_kinds: One kind per written argument.

    Returns:
        ``(base type, is array, may be the varargs array itself)``
        per argument, the base ``None`` when the parameter has no
        declared type. An argument in the varargs slot is checked
        against the element type; when it is the slot's only
        argument it may instead be the whole array.
    """
    params = [
        p
        for p in _constructor_params(ctor)
        if p.name not in _ARITY_SYNTAX_MARKER_NAMES
    ]
    if not params:
        return [(None, False, False)] * len(arg_kinds)

    slots: list[tuple[str | None, bool, bool]] = []
    for i in range(len(arg_kinds)):
        param = params[min(i, len(params) - 1)]
        text = _JAVA_ANNOTATION.sub("", param.type or "").strip()
        whole_array = False
        if param.variadic:
            text = text.removesuffix("...").strip()
            whole_array = i == len(params) - 1 == len(arg_kinds) - 1
        array = "[" in text
        base = re.sub(r"<.*", "", text).replace("[]", "").strip()
        slots.append((base.rsplit(".", 1)[-1] or None, array, whole_array))

    return slots


def _java_literal_rules_out(
    kind: str,
    base: str | None,
    array: bool,
    whole_array: bool,
) -> bool:
    """Whether an argument of ``kind`` can't be passed as ``base``.

    Args:
        kind: The argument's ``RawCall.arg_kinds`` entry.
        base: The parameter's type, generics and qualifier dropped.
        array: Whether the parameter is an array.
        whole_array: Whether the argument may be the varargs array.

    Returns:
        ``True`` only when Java would reject the argument.
    """
    if kind == "?" or not base:
        return False
    if len(base) <= 2 and base.isupper():
        return False
    if kind == "null":
        return base in _JAVA_PRIMITIVES and not array and not whole_array
    if array:
        return True
    if kind == "lambda" and base == "Object":
        # A lambda needs a functional interface as its target type.
        return True
    if kind.startswith("new:"):
        return base in _JAVA_NOT_OBJECTS and base != kind[4:]
    if kind == "lambda" or kind.startswith("type:"):
        return base in _JAVA_NOT_OBJECTS

    return base not in _JAVA_ACCEPTS[kind]


def _without_own_constructors(candidates: list[Symbol]) -> list[Symbol]:
    """Drop constructors whose own class is also a candidate.

    Java and C++ name a constructor after its class, so ``new
    Graph(reg)`` finds the class ``Graph`` and every ``Graph.Graph``
    overload (C++ out-of-line ones in the ``.cc``, the class in the
    ``.h``) under one bare name. They are one class, not rivals: the
    class stays, and ``_add_call_and_constructor`` credits the
    overload afterwards. Collapsing before the ladder lets every rung
    (the ``#include`` tiebreak above all) compare classes with
    classes. JS/TS ``constructor`` and Python ``__init__`` never share
    a candidate list with their class, so this never fires for them.

    Args:
        candidates: Same-bare-name symbols.

    Returns:
        ``candidates`` less every method whose qualname is
        ``<C.qualname>.<C.name>`` for a type-kind candidate ``C`` in
        the same language family.
    """
    classes = {
        (c.qualname, _constructor_family(c.language))
        for c in candidates
        if c.kind in TYPE_KINDS
    }
    if not classes:
        return candidates

    return [
        c
        for c in candidates
        if c.kind != "method"
        or (c.qualname.rpartition(".")[0], _constructor_family(c.language))
        not in classes
    ]


def _constructor_family(language: str) -> str:
    """One key per language family, for matching a class to its ctors."""
    return min(_LANGUAGE_FAMILIES.get(language, frozenset({language})))


def _self_container(call: _Referable, caller: Symbol | None) -> str | None:
    """Container qualname when the call goes through self/this."""
    if caller is None or call.receiver is None:
        return None
    first = _PATH_SPLIT.split(call.receiver)[0]
    if first not in _SELF_RECEIVERS:
        return None
    if "." not in caller.qualname:
        return None
    return caller.qualname.rsplit(".", 1)[0]


def _container_match(
    call: _Referable, caller: Symbol | None, same_file: list[Symbol]
) -> Symbol | None:
    """Resolve a self/this call against the caller's own container.

    Split out of ``_pick_candidate`` (rather than inlined) to keep its
    branch count down as the ladder has grown more steps; behavior is
    unchanged from when this was inline.

    Args:
        call: The raw call or reference being resolved.
        caller: The enclosing symbol, or ``None`` for module-level
            calls.
        same_file: Like-named symbols in the calling file.

    Returns:
        The uniquely-matching same-file, same-container method, or
        ``None`` when the receiver isn't self/this or the container
        doesn't narrow to exactly one candidate.
    """
    if call.receiver not in _SELF_RECEIVERS:
        # A chained ``self.field.name(..)`` is a call on the field, not
        # on the container; the receiver walk types it.
        return None
    container = _self_container(call, caller)
    if container is None:
        return None
    target_qual = f"{container}.{call.name}"
    same = [c for c in same_file if c.qualname == target_qual]
    if len(same) == 1:
        return same[0]
    return None


def _import_match(
    call: _Referable,
    candidates: list[Symbol],
    file_imports: dict[str, Import],
    raw_imports: list[Import] | None = None,
    crate_roots: dict[str, list[str]] | None = None,
    tiebreak_hits: list[int] | None = None,
    repo_stems: set[str] | None = None,
) -> Symbol | None:
    """Match candidates against import hints for this file.

    ``raw_imports`` (whole-file-include languages only — see
    ``_WHOLE_FILE_IMPORT_LANGUAGES``) is tried as a fallback when the
    per-name hints above find nothing: a C/C++ ``#include`` binds no
    single symbol name the way ``from x import y``/``import {y} from
    'x'`` do, so ``file_imports.get(call.name)`` (keyed by a *local
    binding* name) structurally can never hit for these languages,
    regardless of what the call's own name or receiver is. Instead,
    check every ``#include`` in the file against every candidate's
    file by path (``_include_names_file``; ``repo_stems`` carries the
    shared-stem keys a bare include needs) and resolve when exactly
    one candidate's file is actually included here. Verified against
    a fixture reproducing tensorflow's
    ``rewrite_utils.cc``/``rewrite_utils_test.cc`` gtest pair (same
    file paths, same symbol names, same header) — see
    ``tests/test_resolver.py::test_cpp_call_disambiguated_via_whole_file_include``.

    ``crate_roots`` (Rust only, see ``_rust_crate_roots_index_all``) is
    tried, per hint, right after that hint's own ``_module_matches``
    attempt comes up empty: a Rust trait/type re-exported at its
    crate root (``pub use submodule::*;``) is imported elsewhere by
    crate-qualified path (``use gpui::Render;``), which
    ``_module_matches``'s file-stem check can never match against the
    symbol's *actual* declaring file. See
    ``_rust_crate_hint_matches`` for the matching rule.

    When the ``hints``
    loop above finds nothing at all -- because neither the callee name
    nor the receiver's leading segment has a local ``use`` binding to
    build a hint from in the first place -- a Rust heritage clause's
    own ``call.receiver`` is tried directly as a bare crate-name hint.
    This covers Rust's fully-qualified impl spelling
    (``impl gpui::Render for X``, no ``use gpui::Render;`` anywhere in
    the file), which previously produced an empty ``hints`` list and
    never even reached ``_rust_crate_hint_matches`` -- the crate-root
    fallback existed but had nothing to loop over.

    ``tiebreak_hits`` is an optional mutable
    single-element counter, incremented whenever
    ``_prefer_non_synthetic_crate_match`` fires inside either of the
    two crate-hint steps below -- lets ``resolve_heritage()`` disclose
    how many resolved edges rest on that convention-based tiebreak
    rather than a structural match.
    """
    # The file the import's specifier resolves to answers before any
    # hint below does: each of them tests a file *stem*, and where the
    # two disagreed on cline and claude-code the stem was the wrong one
    # every time (an alias matching another app's same-named file, an
    # import alias bound to an unrelated symbol of the local name). The
    # answer need not be among ``candidates``: an import alias ends at
    # a symbol the call's own name never finds.
    origin = _origin_match(call, file_imports)
    if origin is not None:
        return origin

    # Workspace narrowing runs next on purpose: for a package-shaped
    # specifier, ``_module_matches``'s stem test below can only ever
    # hit by coincidence (``@cline/shared/Logger`` "matching" an
    # unrelated ``Logger.ts`` in another package), so the package
    # directory is the stronger evidence and gets first say.
    candidates, narrowed = _workspace_narrowed(call, candidates, file_imports)
    if narrowed and len(candidates) == 1:
        return candidates[0]
    candidates, narrowed = _rust_own_crate_narrowed(
        call, candidates, file_imports
    )
    if narrowed and len(candidates) == 1:
        return candidates[0]

    hints: list[str] = []
    imp = file_imports.get(call.name)
    if imp is not None:
        hints.append(imp.source)
    if call.receiver:
        first = _PATH_SPLIT.split(call.receiver)[0]
        rec_imp = file_imports.get(first)
        if rec_imp is not None:
            hints.append(rec_imp.source)
    hinted = _hint_match(
        hints, candidates, crate_roots, call.path, tiebreak_hits
    )
    if hinted is not None:
        return hinted
    receiver_hint = _rust_receiver_crate_match(
        call, candidates, crate_roots, tiebreak_hits
    )
    if receiver_hint is not None:
        return receiver_hint

    return _whole_file_include_match(candidates, raw_imports, repo_stems)


def _whole_file_include_match(
    candidates: list[Symbol],
    raw_imports: list[Import] | None,
    repo_stems: set[str] | None = None,
) -> Symbol | None:
    """The one candidate whose file some ``#include`` here names.

    An include names a file by path, not by stem: a shared stem
    (``status.h`` in a dozen directories) sent every ``s.ok()`` to
    whichever ``Status.ok`` happened to be the only same-stem match.
    See ``_include_names_file`` for what counts.

    Args:
        candidates: The candidates the per-name hints could not settle.
        raw_imports: The calling file's full import list, for a
            whole-file-include language; ``None`` otherwise.
        repo_stems: The repo's key set, for the shared-stem keys a
            bare include needs; ``None`` treats every stem as shared.

    Returns:
        The single candidate in an included file, or ``None``.
    """
    if not raw_imports:
        return None
    matched = [
        c
        for c in candidates
        if any(_include_names_file(i, c.path, repo_stems) for i in raw_imports)
    ]
    if len(matched) == 1:
        return matched[0]

    return None


def _include_names_file(
    imp: Import, candidate_path: str, repo_stems: set[str] | None
) -> bool:
    """Whether one ``#include`` names the file at ``candidate_path``.

    A path include (``"x/y/foo.h"``, leading ``./``/``../`` dropped)
    names a file whose path ends with it at a component boundary,
    exactly or with both extensions dropped, so the header pairs with
    its ``x/y/foo.cc``. A bare include (``"foo.h"``) names a file of
    that stem in the including file's own directory, or anywhere when
    no other directory has a C/C++ file of that stem.

    Args:
        imp: One ``#include`` of the calling file.
        candidate_path: Repo-relative path of a candidate's file.
        repo_stems: The repo's key set (``_C_SHARED_STEM_KEY``);
            ``None`` treats every stem as shared.

    Returns:
        True when the include names the file.
    """
    source = imp.source
    while source.startswith(("./", "../")):
        source = source.split("/", 1)[1]
    want = _without_extensions(source)
    have = _without_extensions(candidate_path)
    if "/" in want:
        if candidate_path == source or candidate_path.endswith("/" + source):
            return True
        return have == want or have.endswith("/" + want)
    if have.rpartition("/")[2] != want:
        return False
    if candidate_path.rpartition("/")[0] == imp.path.rpartition("/")[0]:
        return True
    return repo_stems is not None and (
        _C_SHARED_STEM_KEY + want not in repo_stems
    )


def _without_extensions(path: str) -> str:
    """``path`` with everything after its file name's first dot dropped."""
    head, slash, base = path.rpartition("/")
    return head + slash + base.split(".", 1)[0]


def _origin_match(
    call: _Referable, file_imports: dict[str, Import]
) -> Symbol | None:
    """The one symbol the call's own import binding resolves to.

    Args:
        call: The raw call, reference or heritage clause.
        file_imports: The calling file's import bindings by local name.

    Returns:
        The one symbol those bindings lead to (see
        ``_origin_symbols``). ``None`` with no binding, no origin, or
        two or more (a type and a value declared under one name),
        which leaves the verdict to the rest of the ladder.
    """
    found = _origin_symbols(call, file_imports)
    if len(found) == 1:
        return found[0]

    return None


def _origin_symbols(
    call: _Referable, file_imports: dict[str, Import]
) -> list[Symbol]:
    """Every symbol the call's import bindings lead to.

    The call's own name as a binding, and, for ``Head.name(..)``, the
    name as a member of ``Head``'s binding (see
    ``_OriginLookup.members``).

    Args:
        call: The raw call, reference or heritage clause.
        file_imports: The calling file's import bindings by local name.

    Returns:
        The distinct symbols, empty when no binding leads anywhere.
    """
    found: dict[str, Symbol] = {}
    imp = file_imports.get(call.name)
    if isinstance(imp, _OriginImport):
        for sym in imp.origins:
            found.setdefault(sym.id, sym)
    receiver = getattr(call, "receiver", None)
    if receiver:
        head = file_imports.get(_PATH_SPLIT.split(receiver)[0])
        if isinstance(head, _OriginImport):
            for sym in head.members.get(call.name, ()):
                found.setdefault(sym.id, sym)

    return list(found.values())


def _hint_match(
    hints: list[str],
    candidates: list[Symbol],
    crate_roots: dict[str, list[str]] | None,
    caller_path: str,
    tiebreak_hits: list[int] | None = None,
) -> Symbol | None:
    """Try each ``file_imports``-derived hint against ``candidates``.

    Split out of ``_import_match`` purely to keep that function's
    cyclomatic complexity under the project's Ruff limit -- the
    per-hint ``_module_matches``-then-``_rust_crate_hint_matches``
    loop that function has long run unmodified.

    When a hint matches 2+
    crate roots, ``_prefer_non_synthetic_crate_match`` gets one more
    try before this hint gives up -- see that function's own
    docstring for why this can only ever resolve, never misresolve,
    relative to the unmodified ``len(crate_matched) == 1`` check above
    it. ``caller_path`` (``call.path``) is threaded through purely so
    that function can apply its self-crate guard, and so
    ``_relative_js_tiebreak`` can resolve a relative JS/TS specifier
    against the caller's directory.
    """
    for hint in hints:
        matched = [
            c
            for c in candidates
            if _module_matches(hint, c.path) or _kotlin_member_matches(hint, c)
        ]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            by_path = _relative_js_tiebreak(hint, matched, caller_path)
            if by_path is not None:
                return by_path
        if crate_roots:
            crate_matched = [
                c
                for c in candidates
                if _rust_crate_hint_matches(hint, c.path, crate_roots)
            ]
            if len(crate_matched) == 1:
                return crate_matched[0]
            tiebroken = _prefer_non_synthetic_crate_match(
                crate_matched, caller_path, tiebreak_hits
            )
            if tiebroken is not None:
                return tiebroken
    return None


def _kotlin_member_matches(source: str, candidate: Symbol) -> bool:
    """Whether a Kotlin import names this top-level Kotlin symbol.

    A Kotlin file can define functions and properties outside any
    class, and they are imported as package members:
    ``import org.springframework.boot.runApplication`` names
    ``runApplication`` in whichever file of that package defines it
    (``SpringApplicationExtensions.kt``). The file's stem never appears
    in the import, so ``_module_matches`` can't see it. The package is
    read off the file's directory under its source root, which is
    where Kotlin, like Java, keeps it by convention.
    """
    if candidate.language != "kotlin" or "." in candidate.qualname:
        return False
    package, _, name = source.rpartition(".")
    if name != candidate.name or not package:
        return False

    return jvm_package_dir(candidate.path) == package.replace(".", "/")


def _relative_js_tiebreak(
    hint: str,
    matched: list[Symbol],
    caller_path: str,
) -> Symbol | None:
    """Pick the one stem-matched candidate a relative import names.

    ``_module_matches`` compares file stems against the import source's
    segments, and ``extractor._imports_js`` stores a binding's source
    as ``f"{module}/{name}"``. So ``import { LimitError } from
    './errors'`` matches both ``errors.ts`` (on ``errors``) and any
    ``LimitError.tsx`` (on the appended name), and the rung gave up on
    a call its own import settles. For a relative specifier the file
    is knowable: drop the appended name, resolve the module against
    the caller's directory, and run the same extension/``index`` ladder
    the module graph uses (``_js_module_candidates``).

    Only breaks a tie ``_hint_match`` already gave up on, and only when
    exactly one tied candidate lives in a file the specifier can name.
    A package or alias specifier (``@scope/x``, ``@/x``) is left alone.

    Args:
        hint: The import source, name suffix included.
        matched: The 2+ candidates whose stem the hint matched.
        caller_path: Repo-relative path of the calling file.

    Returns:
        The single candidate in the imported file, or ``None``.
    """
    if not hint.startswith(("./", "../")):
        return None
    if not caller_path.endswith(_JS_TS_EXTENSIONS):
        return None

    module = hint.rsplit("/", 1)[0]
    joined = posixpath.normpath(
        posixpath.join(posixpath.dirname(caller_path), module)
    )
    files = set(_js_module_candidates(joined))
    in_file = [c for c in matched if c.path in files]
    if len(in_file) == 1:
        return in_file[0]

    return None


def _rust_receiver_crate_match(
    call: _Referable,
    candidates: list[Symbol],
    crate_roots: dict[str, list[str]] | None,
    tiebreak_hits: list[int] | None = None,
) -> Symbol | None:
    """Try a heritage clause's bare receiver as a
    crate-name hint directly, split out of ``_import_match`` purely to
    keep that function's cyclomatic complexity under the project's
    Ruff limit.

    Rust's fully-qualified impl spelling (``impl gpui::Render for X``)
    binds no ``use`` for either ``Render`` or ``gpui``, so
    ``_import_match``'s ordinary ``hints`` list (built only from
    ``file_imports`` lookups) stays empty and its crate-aware loop
    never runs. ``call.receiver`` (``"gpui"`` here) is itself a
    directly usable crate-name hint in that case -- reuses
    ``_rust_crate_hint_matches`` unchanged, just fed a hint sourced
    from the call site rather than a ``file_imports`` entry.

    The same ``_prefer_non_synthetic_crate_match`` fallback
    ``_hint_match`` gained also applies here, since this is the other
    call site that can produce a 2+-candidate ``crate_matched`` list.
    """
    if not crate_roots or not call.receiver:
        return None
    first = _PATH_SPLIT.split(call.receiver)[0]
    crate_matched = [
        c
        for c in candidates
        if _rust_crate_hint_matches(first, c.path, crate_roots)
    ]
    if len(crate_matched) == 1:
        return crate_matched[0]
    return _prefer_non_synthetic_crate_match(
        crate_matched, call.path, tiebreak_hits
    )


def _alias_candidates(
    call: _Referable,
    file_imports: dict[str, Import],
    index: dict[str, list[Symbol]],
) -> list[Symbol]:
    """Recover candidates when a call/ref uses a local import alias.

    ``import { real as alias } from "..."`` binds a local name to a
    definition the index knows only by its *declared* name, so a
    direct ``index.get(call.name, [])`` lookup on the alias always
    misses. This recovers the pre-alias name from the import's
    ``source`` — its last path-like segment, matching how
    ``_imports_js``/``_imports_python``/``_rust_use_leaf`` all build
    that string — and retries the lookup under that name, filtered to
    symbols whose file plausibly matches the import.

    Args:
        call: The raw call or reference whose bare name missed the
            direct index lookup.
        file_imports: Local name to import record for the calling
            file.
        index: Bare symbol name to every symbol with that name.

    Returns:
        Repo-wide candidates for the recovered original name whose
        file matches the import's source. Empty when ``call.name``
        isn't a known local import, or no original-name candidate's
        file matches — e.g. an alias for a genuinely external
        package, which must keep resolving to ``external``.
    """
    origins = _origin_symbols(call, file_imports)
    if len(origins) == 1:
        # The file the specifier resolves to settles it, as in
        # ``_import_match``: the stem test below would tie on every
        # same-named file behind a tsconfig alias.
        return origins
    imp = file_imports.get(call.name)
    if imp is None or isinstance(imp, _JsOutsideImport):
        # An npm package's binding names nothing in the repo, though its
        # specifier's last file (``sdk/client/auth.js``) shares a stem
        # with a repo file (``auth.ts``).
        return origins
    original = alias_original_name(imp.source)
    found = [
        c
        for c in index.get(original, [])
        if _module_matches(imp.source, c.path)
    ]

    return found or origins


# Rust std/core/alloc namespace roots -- a fully-qualified inline path
# (``impl std::fmt::Display for X``, ``core::mem::swap(...)``) binds no
# ``use std;`` anywhere in the file, since Rust doesn't require one to
# use a fully-qualified path. ``_receiver_is_external``'s ordinary
# check (first segment has a local ``use``-bound import) always misses
# this shape, so a same-bare-name in-repo collision (e.g. an in-repo
# ``enum Display``) silently wins instead of the receiver being
# recognized as external. Confirmed live against zed:
# ``impl std::fmt::Display for SharedUri`` resolved to an
# unrelated in-repo ``Display`` enum rather than ``(external)``, while
# the sibling ``impl std::fmt::Debug for SharedUri`` on the same line
# happened to show ``(external)`` correctly only because it has no
# in-repo collision to begin with (a different code path, not this
# check).
#
# The original fix re-split ``call.receiver`` looking for more than one
# segment -- but ``call.receiver`` is *already* flattened to a single
# bare token (``"std"``) by the time it reaches this function
# (``_heritage_rust_impl`` -> ``_heritage_name_parts`` ->
# ``_split_callee_text`` in extractor.py keeps only the first and last
# path segments, discarding everything between), so that check could
# structurally never fire. Fixed here by testing ``call.text`` instead
# -- the one field that still carries the receiver's genuine,
# unflattened structure -- split on the literal ``::`` token
# specifically (not the general ``_PATH_SPLIT``, which also matches
# ``.`` and would misclassify a same-named local variable like
# ``std.run()`` as a multi-segment path). Gated to Rust call/heritage
# sites specifically (via ``languages.spec_for_path``, the same idiom
# ``_language_filtered`` already uses) since this text-based check,
# unlike the original receiver-based one, is no longer provably
# collision-free across every language once it reads unflattened text.
_RUST_STD_NAMESPACE_ROOTS = frozenset({"std", "core", "alloc"})


def _rust_std_namespace_root_path(call: RawCall | RawHeritage) -> bool:
    """Whether ``call``/``h`` is a Rust site whose full text is a
    ``std``/``core``/``alloc``-rooted, multi-segment ``::`` path.

    Args:
        call: The raw call or heritage clause being resolved.

    Returns:
        True only for a Rust-language call/heritage site whose full
        original text (``call.text``, unflattened by extraction) has
        two or more ``::``-separated segments with a well-known
        namespace root first.
    """
    spec = languages.spec_for_path(call.path)
    if spec is None or spec.name != "rust":
        return False
    cleaned = re.split(r"[(<]", call.text, maxsplit=1)[0]
    segments = cleaned.split("::")
    return len(segments) > 1 and segments[0].strip() in (
        _RUST_STD_NAMESPACE_ROOTS
    )


def _receiver_is_external(
    call: RawCall | RawHeritage,
    file_imports: dict[str, Import],
    repo_stems: set[str],
) -> bool:
    """Check whether a call/heritage clause's receiver is a non-repo import.

    Runs before the bare-name index lookup so a call like
    ``subprocess.run(...)`` (or a heritage clause like
    ``class MyModel(pydantic.BaseModel):``) is recorded as external
    even when the repo happens to define its own same-named symbol
    elsewhere — the bare-name ladder never gets a chance to misresolve
    or strand it in the ``ambiguous`` bucket. Shared by
    ``_resolve_call`` and ``_resolve_one_heritage`` (not ``_resolve_ref``,
    which has no ``external`` bucket to feed) — only ``call.receiver``
    (and, for the Rust std-namespace check, ``call.text``/``call.path``)
    is read, neither of which ``RawRef`` exposes.

    Args:
        call: The raw call or heritage clause being resolved.
        file_imports: Local name to import record for the calling
            file.
        repo_stems: Every repo file's matching stem (see
            ``_repo_stem``), used to test whether an import's source
            plausibly names a module in this repo.

    Returns:
        True when the receiver resolves to an import whose source
        matches no file in the repo, or when the call/heritage site is
        a Rust ``std``/``core``/``alloc``-rooted multi-segment ``::``
        path (see ``_rust_std_namespace_root_path``) regardless of any
        local ``use`` binding. False when there is no receiver, the
        receiver isn't an import (local variable, ``self``, ...), or
        the import does plausibly point into the repo.
    """
    if not call.receiver:
        return False
    if _rust_std_namespace_root_path(call):
        return True
    first = _PATH_SPLIT.split(call.receiver)[0]
    imp = file_imports.get(first)
    if imp is None and _rust_path_head(call) == first:
        imp = file_imports.get(_RUST_HEAD_KEY + first)
    if imp is None:
        return False
    return not _import_is_in_repo(imp, repo_stems)


def _import_segments(source: str) -> set[str]:
    """Split an import source string into path-like segments.

    Args:
        source: Import source string (``pkg.mod.name``, ``a::b::c``).

    Returns:
        The non-empty segments, excluding relative-import markers.
    """
    return {
        s
        for s in _PATH_SPLIT.split(source)
        if s and s not in ("crate", "super", "self")
    }


def _dotted_components(source: str) -> set[str]:
    """``/``-components of an import source that could name a dotted file.

    ``_import_segments`` splits on ``.`` as well as ``/`` (right for
    ``pkg.mod.name``, wrong for ``./catalog.generated-access``), so a
    file whose *stem* contains a dot needs its own comparison set. Each
    dotted component contributes itself (the extensionless JS/TS
    spelling) and itself minus one suffix (``./user.service.js``, the
    ESM spelling of ``user.service.ts``; ``gen/foo.pb.h`` for a C++
    include). A leading-dot component (``.``, ``..``) is a relative
    marker, never a file.

    Args:
        source: Import source string.

    Returns:
        Candidate stems, possibly empty. Only ever compared against
        dotted repo stems.
    """
    out: set[str] = set()
    for part in source.split("/"):
        if "." not in part or part.startswith("."):
            continue
        out.add(part)
        out.add(part.rsplit(".", 1)[0])
    return out


def _repo_stem(path: PurePosixPath) -> str:
    """Compute the stem used to match a file against import sources.

    Args:
        path: Repo-relative path of a file.

    Returns:
        The file's stem, or its parent directory's name for index
        files (``__init__.py``, ``mod.rs``, ...) and for every Go
        file (see below).

    Go's importable unit is the *package*, declared per-directory --
    every ``.go`` file in ``pkg/slug/`` belongs to package ``slug``
    regardless of its own filename (``generator.go``, ``helpers.go``,
    ...). Unlike Python/JS/Rust/C++, where "the file's own stem is the
    importable unit" holds, a Go file's individual stem must never be
    the matching unit -- a qualified
    cross-package call (``slug.Generate(...)`` importing
    ``.../pkg/slug``) against ``pkg/slug/generator.go`` used to compare
    the import source against ``"generator"`` (the file's own stem,
    absent from the import path's segments) instead of ``"slug"`` (the
    package/directory name, present in it), so the call fell through
    to ``external`` instead of resolving. This mirrors the existing
    ``_INDEX_STEMS`` directory-name fallback but applies
    unconditionally to every ``.go`` file, not just index files.
    """
    if path.suffix == ".go" and path.parent.name:
        return path.parent.name
    stem = path.stem
    if stem in _INDEX_STEMS and path.parent.name:
        return path.parent.name
    return stem


_JVM_EXTENSIONS = (".java", ".kt")


@functools.lru_cache(maxsize=None)
def _jvm_file_keys(path: str) -> frozenset[str]:
    """Every path-shaped key a Java/Kotlin file answers an import by.

    A qualified JVM name is a path: ``org.acme.json.JsonContent`` names
    the one file ``org/acme/json/JsonContent.java`` under a source
    root. A file under a root contributes that root-stripped path
    without its extension and its package directory with a trailing
    slash (what a wildcard or package import names). A file under no
    root (a Bazel-style ``.../java/org/x/Y.java``) can only be matched
    as a path suffix, so it contributes every directory-boundary
    suffix of two or more segments, marked with a leading ``/`` so a
    rooted path can never collide with it. A single segment is never a
    key: that would be the file-stem test again, which bound every
    external class to whichever repo class shared its simple name.

    Args:
        path: Repo-relative file path.

    Returns:
        The keys, empty for a non-JVM path.
    """
    if not path.endswith(_JVM_EXTENSIONS):
        return frozenset()
    stripped = _strip_java_root(path.split("/"))
    if stripped is not None:
        noext = stripped.rsplit(".", 1)[0]
        keys = {noext}
        package, sep, _ = noext.rpartition("/")
        if sep:
            keys.add(package + "/")
        return frozenset(keys)
    segs = path.rsplit(".", 1)[0].split("/")
    return frozenset("/" + "/".join(segs[i:]) for i in range(len(segs) - 1))


@functools.lru_cache(maxsize=None)
def _jvm_import_keys(source: str) -> frozenset[str]:
    """Every path-shaped key a Java/Kotlin import source could name.

    ``a.b.C.m`` yields each dotted prefix of two or more segments
    (``a/b/C/m``, ``a/b/C``, ``a/b``): a class import names its file
    outright, and a static or nested-class import reaches the
    declaring file through a shorter prefix. The whole name as a
    package (``a/b/C/m/``) lets a wildcard import, recorded with the
    package as its source, match the package directory. The
    ``/``-marked dotted suffixes of two or more segments (``/a/b/C/m``
    down to ``/C/m``) are for files under no source root (see
    ``_jvm_file_keys``). A one-segment source (Kotlin's ``import Foo``
    of a default-package class) keeps its own name as the key.

    Args:
        source: The import's qualified name.

    Returns:
        The keys, compared against ``_repo_stems`` or a candidate
        file's ``_jvm_file_keys``.
    """
    segs = source.split(".")
    keys = {"/".join(segs[:k]) for k in range(2, len(segs) + 1)}
    keys.add("/".join(segs) + "/")
    keys.update("/" + "/".join(segs[i:]) for i in range(len(segs) - 1))
    if len(segs) == 1:
        keys.add(source)
    return frozenset(keys)


# Prefix of a ``_repo_stems`` key naming a Python root: a module or
# package an absolute Python import can start with. ``::`` never
# appears in a file stem or a JVM key, so no other test can match one.
_PY_ROOT_KEY = "::py-root::"

_PY_EXTENSIONS = (".py", ".pyi")

# Prefix of a ``_repo_stems`` key naming a C/C++ file stem (the name
# up to its first dot) that sits in two or more directories. A bare
# ``#include "util.h"`` names a file in another directory only when
# its stem is not one of these.
_C_SHARED_STEM_KEY = "::c-shared-stem::"


def _repo_stems(files: list[FileMap]) -> set[str]:
    """Every key an import is tested against to count as in-repo.

    The file stems every language's ``_import_is_in_repo`` test uses,
    plus, for each Python file, its stem and every directory on its
    path behind ``_PY_ROOT_KEY`` (the names an absolute Python import
    may start with), plus, for Java/Kotlin files, the path-shaped keys of
    ``_jvm_file_keys`` and each Kotlin top-level function or property
    as ``package/dir/name`` (it is imported as a package member, so no
    file stem ever spells it), plus each C/C++ stem shared by several
    directories behind ``_C_SHARED_STEM_KEY``. A stem never contains
    ``/`` and every JVM key of a packaged file does, so neither test
    can see the other's keys and one set travels through every resolve
    pass and pool initializer unchanged.

    Args:
        files: Every mapped file.

    Returns:
        The combined key set.
    """
    keys = {_repo_stem(PurePosixPath(fm.path)) for fm in files}
    keys.update(_c_shared_stem_keys(files))
    for fm in files:
        if fm.path.endswith(_PY_EXTENSIONS):
            path = PurePosixPath(fm.path)
            keys.add(_PY_ROOT_KEY + _repo_stem(path))
            keys.update(_PY_ROOT_KEY + part for part in path.parts[:-1])
        file_keys = _jvm_file_keys(fm.path)
        keys.update(file_keys)
        if fm.language != "kotlin" or not file_keys:
            continue
        package = jvm_package_dir(fm.path)
        if package is None:
            continue
        for sym in fm.symbols:
            if "." not in sym.qualname:
                keys.add(f"{package}/{sym.name}" if package else sym.name)
    return keys


def _c_shared_stem_keys(files: list[FileMap]) -> set[str]:
    """``_C_SHARED_STEM_KEY`` keys for C/C++ stems in 2+ directories.

    Args:
        files: Every mapped file.

    Returns:
        One key per shared stem.
    """
    dirs: dict[str, set[str]] = {}
    for fm in files:
        if fm.language not in _WHOLE_FILE_IMPORT_LANGUAGES:
            continue
        parent, _, base = fm.path.rpartition("/")
        dirs.setdefault(base.split(".", 1)[0], set()).add(parent)
    return {
        _C_SHARED_STEM_KEY + stem
        for stem, where in dirs.items()
        if len(where) > 1
    }


def _module_matches(source: str, candidate_path: str) -> bool:
    """Check whether an import source plausibly names a file.

    Args:
        source: Import source string (``pkg.mod.name``, ``a::b::c``).
        candidate_path: Repo-relative path of a candidate symbol.

    Returns:
        True when the file's stem (or its directory, for index files
        like ``__init__.py`` / ``mod.rs``) appears in the source.

    A *bare* (non-relative) JS/TS import source naming a Node core
    module (``_NODE_BUILTIN_MODULE_NAMES``) never matches, regardless
    of stem collision -- on claude-buddy, ``import {
    join } from "path"`` was matching a repo's own ``server/path.ts``
    purely because both reduce to the segment ``"path"``. A genuine
    relative import (``"./path"``) is unaffected -- only the bare
    specifier is denylisted -- and the ``candidate_path`` extension
    gate keeps this JS/TS-only, leaving every other language's
    stem-matching untouched.

    A *dotted* stem (``catalog.generated-access.ts``, Angular's
    ``user.service.ts``, a C++ ``foo.pb.h``) gets a second,
    component-wise check -- see ``_dotted_components``.
    ``_import_segments`` splits on ``.``, so such
    a stem could never appear among the segments, and a plain relative
    import of a dotted filename silently lost its import hint. Gated
    on the stem actually containing a dot, so every undotted file
    matches exactly as before.

    A Java/Kotlin candidate is matched by qualified path only (see
    ``_jvm_file_keys``), never by stem: the stem test resolved an
    external ``org.springframework.test.json.JsonContent`` import to
    spring-boot's own ``JsonContent`` before the external-import veto
    could run, and matched an in-repo import of one of three shaded
    ``JSONObject`` classes to all three, so the hint gave up and the
    call went ambiguous.

    Checked against ``source.split("/", 1)[0]``, not the whole
    ``source`` string -- ``extractor._imports_js`` encodes every
    *named* import's ``source`` as ``f"{module}/{name}"`` (e.g.
    ``"path/join"`` for the ``join`` example above, confirmed via
    direct extraction: only the rarer side-effect-import shape
    (``import "path";``, no local binding) keeps ``source`` as the
    bare module string with no suffix). Comparing the whole string
    against the denylist would silently miss every named/default/
    namespace import -- the dominant shape in the actual claude-buddy
    repro -- and only catch the side-effect case.
    """
    if (
        not source.startswith((".", "/"))
        and source.split("/", 1)[0] in _NODE_BUILTIN_MODULE_NAMES
        and candidate_path.endswith(_JS_TS_EXTENSIONS)
    ):
        return False
    if candidate_path.endswith(_JVM_EXTENSIONS):
        return bool(_jvm_file_keys(candidate_path) & _jvm_import_keys(source))
    stem = _repo_stem(PurePosixPath(candidate_path))
    if stem in _import_segments(source):
        return True
    return "." in stem and stem in _dotted_components(source)


_SYNTHETIC_CRATE_DIR_MARKERS = frozenset(
    {
        "test_fixture",
        "test_fixtures",
        "fixture",
        "fixtures",
        "testdata",
        "mock",
        "mocks",
        "vendor",
        "third_party",
    }
)


def _rust_crate_dir(candidate_path: str) -> str:
    """Best-effort crate-root directory (``src/``'s own parent) for a
    candidate's own file path, derived purely from path shape.

    Walks upward from the candidate file's own directory looking for
    the nearest ancestor directory literally named ``src`` and returns
    *its* parent -- the same convention ``_rust_crate_roots_index_all``
    keys its index by (a crate name maps to its ``src/`` directory),
    applied here in reverse to an arbitrary candidate file
    that may be nested arbitrarily deep inside that ``src/`` tree
    (unlike the root-file-only shape ``_rust_crate_roots_index_all``
    itself scans for), so a candidate several submodules deep still
    resolves to its crate's own root directory, not some intermediate
    submodule directory.

    Args:
        candidate_path: Repo-relative path of a candidate symbol
            (e.g. ``"tooling/lints/test_fixture/gpui/src/lib.rs"``).

    Returns:
        The crate directory (``src/``'s parent), e.g.
        ``"tooling/lints/test_fixture/gpui"``. Falls back to the
        candidate's own parent directory when no ``src`` ancestor is
        found -- a path shape this heuristic can't classify either
        way, which ``_looks_like_synthetic_crate_root`` will then
        correctly find no markers in.
    """
    d = _dirname(candidate_path)
    while d:
        if d.rsplit("/", 1)[-1] == "src":
            return _dirname(d)
        d = _dirname(d)
    return _dirname(candidate_path)


def _looks_like_synthetic_crate_root(crate_dir: str) -> bool:
    """Whether a Rust crate root's own *ancestor* path segments look
    like a lint-testing/vendor stand-in rather than a real workspace
    member.

    Deliberately checks every path segment *above* the crate's own
    leaf directory name (``crate_dir.rsplit("/", 1)[-1]``), never the
    leaf itself -- a real, published crate can legitimately be named
    ``test-utils``/``fixtures``/``mock-server`` (common package names
    in the wild); it is the *containing* directory trail
    (``tooling/lints/test_fixture/gpui`` -- the ``gpui`` leaf is fine,
    ``test_fixture`` one level up is the tell) that signals "this
    crate exists to test something else," per the exact zed shape this
    is scoped against (prefer a root that looks more like a real Cargo
    workspace member over one nested under a
    `test_fixture`/`vendor`-shaped path).

    Args:
        crate_dir: A crate root's ``src/``-parent directory (see
            ``_rust_crate_dir``), e.g.
            ``"tooling/lints/test_fixture/gpui"``.

    Returns:
        True when any ancestor segment (excluding the crate's own leaf
        directory) matches a known synthetic/vendor marker.
    """
    segments = crate_dir.split("/")[:-1]
    return any(seg in _SYNTHETIC_CRATE_DIR_MARKERS for seg in segments)


def _prefer_non_synthetic_crate_match(
    crate_matched: list[Symbol],
    caller_path: str,
    tiebreak_hits: list[int] | None = None,
) -> Symbol | None:
    """Heritage crate-decoy tiebreak: break a 2+-way
    crate-root collision when exactly one candidate's crate root
    doesn't look synthetic (test-fixture/vendor-shaped).

    Only ever returns non-``None`` when a step below leaves *exactly*
    one survivor -- a genuine collision between two real, non-synthetic
    crates (or two synthetic ones) stays correctly ambiguous, matching
    this module's existing "resolve only on an unambiguous signal"
    contract throughout (see ``_pick_candidate``'s own docstring and
    the "report as ambiguous rather than guessed" philosophy).
    This is a strictly additive fallback tried only *after*
    ``_rust_crate_hint_matches``'s own ``len(crate_matched) == 1``
    check has already failed -- it can only ever turn a previously-
    ambiguous edge into a resolved one, never the reverse.

    Checked *before* the synthetic-path filter: if the clause's own
    caller file lives inside one of ``crate_matched``'s own crate
    roots, that candidate wins outright, synthetic-looking or not. A
    decoy crate's own test code legitimately writing
    ``impl gpui::Render for Y`` from *inside*
    ``tooling/lints/test_fixture/gpui`` itself (the crate's own
    external name is always in scope for self-reference, Rust 2018+)
    must resolve to the decoy's own ``Render``, not get silently
    redirected to a different, unrelated real crate just because that
    other crate's path looks more legitimate: the tiebreak must not
    blindly prefer "not synthetic" when the caller itself lives inside
    the synthetic crate's own tree. This self-crate check does not
    increment ``tiebreak_hits`` -- unlike the marker-based guess below,
    "the caller's own file lives in this exact candidate's crate" is a
    structural fact, not a convention-based guess.

    Args:
        crate_matched: Every candidate whose path matched the crate
            name hint across 2+ registered crate roots -- the set
            this tiebreak narrows.
        caller_path: Repo-relative path of the file declaring the
            heritage clause being resolved (``call.path``) -- used
            only for the self-crate check above.
        tiebreak_hits: When given, incremented by one each time the
            synthetic-marker tiebreak actually fires (returns
            non-``None`` via that path) -- lets ``resolve_heritage()``
            count how many resolved edges rest on this convention-based
            guess rather than a structural match, for disclosure to
            callers (``query subtypes``/``supertypes``).

    Returns:
        The winning candidate, or ``None`` when neither step above
        narrows ``crate_matched`` to exactly one.
    """
    caller_crate_dir = _rust_crate_dir(caller_path)
    same_crate = [
        c for c in crate_matched if _rust_crate_dir(c.path) == caller_crate_dir
    ]
    if len(same_crate) == 1:
        return same_crate[0]
    non_synthetic = [
        c
        for c in crate_matched
        if not _looks_like_synthetic_crate_root(_rust_crate_dir(c.path))
    ]
    if len(non_synthetic) == 1:
        if tiebreak_hits is not None:
            tiebreak_hits[0] += 1
        return non_synthetic[0]
    return None


def _prefer_non_synthetic_crate_root(
    crate_dirs: list[str], importer_path: str
) -> str | None:
    """``dekko deps`` crate-decoy tiebreak: directory-level sibling
    of ``_prefer_non_synthetic_crate_match``, for
    ``_resolve_import_rust``'s bare-crate-name lookup.

    Import resolution has no ``Symbol`` candidates the way heritage
    resolution does at this point -- only the crate-root directory
    strings ``_rust_crate_roots_index_all`` collected for a colliding
    crate name -- so this mirrors ``_prefer_non_synthetic_crate_match``'s
    two-step logic (self-crate wins outright; otherwise the sole
    non-synthetic-looking root wins) over that different shape rather
    than reusing it directly.

    Args:
        crate_dirs: Every crate-root ``src/`` directory registered
            under the colliding crate name (``ctx.crate_roots``'s
            value for that name, already known to have 2+ entries by
            the caller).
        importer_path: Repo-relative path of the file declaring the
            ``use`` import being resolved -- used for the self-crate
            check, mirroring ``_prefer_non_synthetic_crate_match``'s
            ``caller_path``.

    Returns:
        The winning crate-root directory, or ``None`` when neither the
        self-crate check nor the synthetic-marker filter narrows
        ``crate_dirs`` to exactly one -- a genuine, still-ambiguous
        collision, left for the caller to treat as unresolved.
    """
    importer_crate_dir = _rust_crate_dir(importer_path)
    same_crate = [
        d for d in crate_dirs if _rust_crate_dir(d) == importer_crate_dir
    ]
    if len(same_crate) == 1:
        return same_crate[0]
    non_synthetic = [
        d
        for d in crate_dirs
        if not _looks_like_synthetic_crate_root(_rust_crate_dir(d))
    ]
    if len(non_synthetic) == 1:
        return non_synthetic[0]
    return None


def _rust_crate_hint_matches(
    hint: str, candidate_path: str, crate_roots: dict[str, list[str]]
) -> bool:
    """Check a Rust import hint against a candidate via its crate root.

    ``_module_matches`` only ever compares an import source against the
    *candidate's own declaring file's* stem (or its immediate parent
    directory, for index files). A trait re-exported at its crate root
    via ``pub use submodule::*;`` (e.g. ``gpui``'s ``pub use
    element::*;``) is imported elsewhere as ``use gpui::{..., Render,
    ...};``, whose source ``"gpui::Render"`` contains neither
    ``"element"`` (the real declaring file's stem) nor anything else
    ``_module_matches`` can key off, so a same-named repo-wide collision
    on the trait name (e.g. a same-named fixture crate) falls all the
    way through to ambiguous even though the import hint, read
    correctly, points unambiguously at the real trait.

    This reuses ``_rust_crate_roots_index_all`` (built once per
    ``resolve_heritage()`` call, a repo-wide crate-name -> *every*
    matching crate-root-``src/``-directory index) to check the
    *crate*, not just the file: does the hint's leading path segment
    name a known crate, and does the candidate's own file live under
    any of that crate name's root directories.

    Args:
        hint: One import source string from ``_import_match``'s hint
            list (e.g. ``"gpui::Render"``), or a bare
            heritage-clause receiver segment used directly as a
            crate-name hint.
        candidate_path: Repo-relative path of a candidate symbol.
        crate_roots: Crate name to every matching crate's ``src/``
            directory, as built by ``_rust_crate_roots_index_all``.

    Returns:
        True when ``candidate_path`` is a Rust file living under any
        root registered for the crate name in ``hint``'s leading
        segment.

    ``crate_roots`` once held one root per crate
    *name* (``dict[str, str]``), so two same-named crates (an
    in-workspace one and an unrelated same-named fixture/vendor crate
    elsewhere in the repo -- the exact zed shape this was verified
    against, ``tooling/lints/test_fixture/gpui`` shadowing the real
    ``gpui`` crate) silently collapsed onto whichever one
    ``_rust_crate_roots_index`` happened to index last, which measured
    live as a genuine 50/50 coin flip across process hash seeds: about
    half the time every affected clause resolved correctly (the real
    crate won), the other half every one of them silently resolved to
    the *wrong* (fixture) crate's same-named symbol -- confidently
    wrong data, not merely missing data. Matching *any* registered
    root instead removes the coin flip entirely: a genuine collision
    (both roots match, ``len(crate_matched) > 1``) now deterministically
    falls through to ``heritage_ambiguous`` instead of a 50%-chance
    silent misattribution, matching this module's own stated
    philosophy ("report as ambiguous rather than guessed" -- see the
    module docstring). This trades away the "lucky half" of the old
    coin flip's resolved-count along with the "unlucky half"'s silent
    wrong answers -- an intentional, examined tradeoff, not an
    oversight.

    The residual gap that "genuine collision -> ambiguous" left
    unattempted is narrowed: when
    ``len(crate_matched) > 1`` here, this function's own caller
    (``_hint_match``/``_rust_receiver_crate_match``) now tries
    ``_prefer_non_synthetic_crate_match`` before giving up -- if
    exactly one matched candidate's crate root avoids a test-fixture/
    vendor-shaped ancestor path (``_looks_like_synthetic_crate_root``),
    that one wins instead of falling through to ambiguous. A genuine
    collision between two equally-plausible-looking real crates (round
    23's own regression fixture) is untouched by this and still
    resolves ambiguous, exactly as before -- the narrowing only ever
    fires on the specific, narrower shape of "one candidate's path
    looks like a lint-testing/vendor stand-in, the other doesn't."
    """
    if not candidate_path.endswith(".rs"):
        return False
    segments = _PATH_SPLIT.split(hint)
    if not segments or not segments[0]:
        return False
    crate_dirs = crate_roots.get(segments[0], [])
    return any(
        candidate_path == d or candidate_path.startswith(f"{d}/")
        for d in crate_dirs
    )


# Reserved ``index`` namespace for Rust tuple enum variants: the key
# for variant ``Left`` holds every enum that declares a ``Left(..)``.
# It rides in the name index because that is the one repo-wide table
# already threaded through the whole ladder and into every pool
# worker; the ``::`` prefix can't collide with an identifier, and the
# index is only ever read by ``.get(name)``, never iterated.
_RUST_VARIANT_KEY = "::variant::"


# Reserved ``index`` namespaces for C/C++ one-scope calls
# (``_namespace_head_match``), riding in the index for the same reason
# as ``_RUST_VARIANT_KEY``. ``_CPP_SCOPE_KEY + H`` is present when ``H``
# is a scope of some C/C++ symbol's qualname; its one symbol is just
# the witness. ``_CPP_USING_KEY + "H::Name"`` holds the symbols a
# namespace-scope ``using``-declaration in a namespace named ``H``
# re-exports as ``H::Name``.
_CPP_SCOPE_KEY = "::cpp-scope::"
_CPP_USING_KEY = "::cpp-using::"
# Reserved ``index`` namespace for C/C++ ``using``/``typedef`` aliases:
# ``_CPP_ALIAS_KEY + name`` is the only place one is filed. Only the
# type walk reads it (``_walk_type_token_uncached``,
# ``_walk_cpp_written_type``), so no call, reference, heritage clause
# or member lookup can land on an alias, which has no members: filed
# under its plain name, a class's ``typedef X Ref;`` caught every
# ``h->Ref()`` in the repo.
_CPP_ALIAS_KEY = "::cpp-alias::"
# Reserved ``index`` namespace holding stand-ins: ``_CPP_FILE_SCOPES_KEY
# + path`` has one per scope a C/C++ file's own definitions sit in (each
# dotted qualname prefix, the stand-in's ``name``), for
# ``_cpp_innermost``.
_CPP_FILE_SCOPES_KEY = "::cpp-file-scopes::"
# Reserved ``index`` namespace holding stand-ins: ``_CPP_FILE_USING_KEY
# + path`` has one per namespace-scope ``using ns::Name;`` in that C/C++
# file (``name`` the declared name, ``qualname`` the written path), for
# ``_walk_cpp_bare_token``.
_CPP_FILE_USING_KEY = "::cpp-file-using::"
# Reserved ``index`` namespace: ``_CPP_PHANTOM_KEY + name`` is present
# when the repo has members of a C/C++ member class called ``name`` that
# the map has no symbol for (``ClientSession::Impl`` defined out of
# line), so the bare name reads open rather than outside the repo.
_CPP_PHANTOM_KEY = "::cpp-phantom::"

# Reserved ``index`` namespace for C/C++ definitions whose arity a
# prototype declares: ``_CPP_DECLARED_KEY + sym.id`` holds one copy of
# ``sym`` with the prototype's trailing defaults applied. The key's
# presence means the definition's arity is known, not just guessed
# from a ``.cc`` definition that can't repeat its header's defaults.
_CPP_DECLARED_KEY = "::cpp-declared::"
# Reserved ``index`` namespace: ``_CPP_SOURCE_LOCAL_KEY + sym.id`` is
# present when ``sym`` is a C/C++ class defined only in source files,
# a member of one defined in the member's own file, or a C++ function
# with internal linkage in a source file (``_index_cpp_source_locals``).
# Only that file can name it.
_CPP_SOURCE_LOCAL_KEY = "::cpp-source-local::"
# Reserved ``index`` namespace: ``_CPP_LOCAL_FUNCTIONS_KEY + name`` lists
# the C++ functions with internal linkage named ``name`` in source files,
# so a call drops them without scanning its candidates.
_CPP_LOCAL_FUNCTIONS_KEY = "::cpp-local-functions::"

# Reserved ``index`` namespaces for a JS/TS or Python construction
# (``_constructed_by_count``). ``_OWN_CTOR_KEY + "path::Qualname"``
# holds the ``constructor`` / ``__init__`` methods of the class with
# that qualname in that file. ``_EXTENDS_KEY + class id`` is present
# when the class has an ``extends`` clause, so it may inherit a
# constructor the map can't read off the class itself.
_OWN_CTOR_KEY = "::own-ctor::"
_EXTENDS_KEY = "::extends::"

# Reserved ``index`` namespaces holding stand-ins (``_stand_in``), not
# real symbols. ``_RUST_RENAMED_KEY + name`` is present when some Rust
# ``use .. as Name`` in the repo binds ``name``, with one stand-in per
# original name it renames (``_rust_unknown_type_path``,
# ``_rust_rename_target``). ``_RUST_CRATE_KEY + crate`` holds one
# stand-in per directory of that workspace crate, its ``path``
# (``_rust_crate_path_dirs``).
_RUST_RENAMED_KEY = "::rust-renamed::"
_RUST_CRATE_KEY = "::rust-crate::"
# Reserved import-table namespace: ``_RUST_PATH_KEY + "a::Type"`` holds
# the ``_RustOriginImport`` of a type path the file's calls write
# (``_RustPaths``, ``_rust_foreign_owner_crates``).
_RUST_PATH_KEY = "::rust-path::"
# Reserved import-table namespace: ``_RUST_HEAD_KEY + "serde_json"``
# holds the ``_RustOutsideImport`` of a path head the file has no
# binding for (``_rust_head_entries``). Only a call written
# ``serde_json::..`` reads it, never a local ``serde_json.f()``.
_RUST_HEAD_KEY = "::rust-head::"
# Reserved import-table namespace: ``_PY_STAR_KEY + "a.b"`` holds a
# Python file's ``from a.b import *``. A star binds no name, so only
# the walk reads it, to follow a supertype a module re-exports
# (``_python_reexported_type``).
_PY_STAR_KEY = "::py-star::"
# Reserved ``index`` namespace: ``_RUST_DOT_KEY + name`` holds the Rust
# functions and methods called ``name`` that take ``self``, the ones a
# dot-call can mean (``_rust_dot_call_narrowed``). Read only by
# ``.get``, so no per-call rule scans ``candidates`` for them.
_RUST_DOT_KEY = "::rust-dot::"
# Reserved ``index`` namespace: ``_RUST_TRAIT_REACH_KEY + name`` holds
# the Rust methods called ``name`` taking ``self`` that a trait declares
# or that implement one for a type their crate doesn't define (``impl
# HiLoWord for LPARAM``): the ones that can bring ``name`` to a value of
# an outside type (``_walk_rust_param``).
_RUST_TRAIT_REACH_KEY = "::rust-trait-reach::"
# Reserved ``index`` namespace: ``_JS_UNWIRED_KEY + name`` holds the
# JS/TS symbols called ``name`` when every one is a plain top-level
# function and no non-test JS/TS file uses ``name`` as a value, so no
# object can have it as a property (``_js_member_reaches_none``).
_JS_UNWIRED_KEY = "::js-unwired::"
# Reserved ``index`` namespaces holding stand-ins: ``_RUST_REACH_KEY +
# dir`` has one per crate directory the crate at ``dir`` reaches
# (``load_cargo_reach``), and ``_RUST_MANIFEST_KEY`` one per crate
# directory, for the nearest-manifest lookup (``_rust_crate_reaches``).
_RUST_REACH_KEY = "::rust-reach::"
_RUST_MANIFEST_KEY = "::rust-manifests::"
_UNNAMED_CTOR_NAMES = {
    "python": "__init__",
    "javascript": "constructor",
    "typescript": "constructor",
    "tsx": "constructor",
}
_UNNAMED_CTOR_LANGUAGES = frozenset(_UNNAMED_CTOR_NAMES)


def _build_index(files: list[FileMap]) -> dict[str, list[Symbol]]:
    """Map bare symbol name → all symbols with that name, plus the
    ``_RUST_VARIANT_KEY``, ``_CPP_SCOPE_KEY``, ``_CPP_USING_KEY``,
    ``_CPP_FILE_SCOPES_KEY``, ``_CPP_FILE_USING_KEY``,
    ``_CPP_DECLARED_KEY``, ``_OWN_CTOR_KEY``, ``_EXTENDS_KEY``,
    ``_RUST_RENAMED_KEY``, ``_RUST_DOT_KEY``, ``_RUST_TRAIT_REACH_KEY``,
    ``_JS_UNWIRED_KEY`` and ``_SUPERS_KEY`` entries."""
    index: dict[str, list[Symbol]] = {}
    for fm in files:
        for sym in fm.symbols:
            _index_symbol(sym, index)
        for entry in fm.enum_variants:
            owner, _, variant = entry.partition("::")
            index.setdefault(_RUST_VARIANT_KEY + variant, []).extend(
                s for s in fm.symbols if s.kind == "enum" and s.name == owner
            )
    for fm in files:
        for entry in fm.cpp_using:
            _index_cpp_using(entry, index)
        _index_cpp_file_using(fm, index)
        _index_cpp_file_scopes(fm, index)
    _index_cpp_declared(files, index)
    _index_cpp_source_locals(files, index)
    _index_cpp_phantoms(files, index)
    _index_constructions(files, index)
    _index_supertypes(files, index)
    _index_rust_trait_reach(index)
    _index_js_unwired(files, index)
    for name, original in sorted(rust_renames(files)):
        index.setdefault(_RUST_RENAMED_KEY + name, []).append(
            _stand_in(original)
        )

    return index


def _index_symbol(sym: Symbol, index: dict[str, list[Symbol]]) -> None:
    """File one symbol under its name, and under ``_RUST_DOT_KEY`` and
    ``_CPP_SCOPE_KEY`` where those apply; a C/C++ alias only under
    ``_CPP_ALIAS_KEY``."""
    if _is_cpp_alias(sym):
        index.setdefault(_CPP_ALIAS_KEY + sym.name, []).append(sym)
        return
    index.setdefault(sym.name, []).append(sym)
    if _rust_has_self(sym):
        index.setdefault(_RUST_DOT_KEY + sym.name, []).append(sym)
    if sym.language in _CPP_FAMILY:
        for scope in _PATH_SPLIT.split(sym.qualname)[:-1]:
            if scope:
                index.setdefault(_CPP_SCOPE_KEY + scope, [sym])


def _index_js_unwired(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """File the JS/TS names only unwired plain functions carry under
    ``_JS_UNWIRED_KEY``."""
    wired = js_value_ref_names(files)
    names = {
        s.name
        for fm in files
        for s in fm.symbols
        if s.language in _JS_FAMILY and s.name not in wired
    }
    for name in sorted(names):
        family = [s for s in index.get(name, ()) if s.language in _JS_FAMILY]
        if all(_js_plain_function(s) for s in family):
            index[_JS_UNWIRED_KEY + name] = family


def _js_plain_function(sym: Symbol) -> bool:
    """Whether ``sym`` is a function declared on its own, not a method
    or an object literal's member."""
    return (
        sym.kind == "function"
        and not sym.in_literal
        and "." not in sym.qualname
    )


def js_value_ref_names(files: list[FileMap]) -> set[str]:
    """``js_file_value_ref_names`` over every file."""
    return {
        name
        for fm in files
        for name in js_file_value_ref_names(fm.path, fm.language, fm.refs)
    }


def js_file_value_ref_names(
    path: str, language: str, refs: list[RawRef] | list[dict]
) -> set[str]:
    """The names a non-test JS/TS file uses as values with no local
    binding of that name in the way: ``{ isDirectory }``, ``obj.f =
    f``, ``g(f)``. A test's ``vi.mocked(f)`` or ``expect(f)`` hands
    ``f`` to the test framework, not to the code under test.

    ``refs`` are ``RawRef``s or their cached dicts. The incremental
    resolve gate reads this too: a file gaining or losing one changes
    which plain functions member calls in other files can reach.
    """
    if language not in _JS_FAMILY or is_test_path(path):
        return set()
    return {
        r["name"] if isinstance(r, dict) else r.name
        for r in refs
        if (r.get("bound") if isinstance(r, dict) else r.bound) is None
    }


def _index_rust_trait_reach(index: dict[str, list[Symbol]]) -> None:
    """File the ``_RUST_DOT_KEY`` methods a trait can carry to an outside
    type under ``_RUST_TRAIT_REACH_KEY``.

    A method qualifies when its owner is a trait declared in the same
    file, or when no non-trait, non-alias Rust type of the owner's name
    lives in the method's crate: an ``impl`` for a type from elsewhere
    (``impl HiLoWord for LPARAM``, a blanket ``impl<T> Ext for T``).
    """
    reach: dict[str, list[Symbol]] = {}
    for key in [k for k in index if k.startswith(_RUST_DOT_KEY)]:
        for method in index[key]:
            if "." in method.qualname and _rust_trait_can_reach(method, index):
                reach.setdefault(key[len(_RUST_DOT_KEY) :], []).append(method)
    for name, methods in reach.items():
        index[_RUST_TRAIT_REACH_KEY + name] = methods


def _rust_trait_can_reach(
    method: Symbol, index: dict[str, list[Symbol]]
) -> bool:
    """Whether ``method`` is a trait's, or implements one for a type its
    crate doesn't define (``_index_rust_trait_reach``)."""
    owner_qualname = method.qualname.rsplit(".", 1)[0]
    owner = owner_qualname.rsplit(".", 1)[-1]
    types = [
        s
        for s in index.get(owner, ())
        if s.kind in TYPE_KINDS and s.language == "rust"
    ]
    if any(
        s.kind == "trait"
        and s.path == method.path
        and s.qualname == owner_qualname
        for s in types
    ):
        return True
    crate = _rust_crate_dir(method.path)

    return not any(
        s.kind not in ("trait", "type_alias")
        and _rust_crate_dir(s.path) == crate
        for s in types
    )


def _index_cpp_file_using(fm: FileMap, index: dict[str, list[Symbol]]) -> None:
    """File ``fm``'s ``using ns::Name;`` declarations under
    ``_CPP_FILE_USING_KEY``, whatever namespace they sit in."""
    for entry in fm.cpp_using:
        written = entry.partition("=")[2]
        name = written.rsplit("::", 1)[-1]
        if "::" in written and name:
            index.setdefault(_CPP_FILE_USING_KEY + fm.path, []).append(
                _stand_in(name, qualname=written)
            )


def _index_cpp_file_scopes(
    fm: FileMap, index: dict[str, list[Symbol]]
) -> None:
    """File the scopes ``fm``'s C/C++ definitions sit in, under
    ``_CPP_FILE_SCOPES_KEY``."""
    scopes: set[str] = set()
    for sym in fm.symbols:
        if sym.language not in _CPP_FAMILY:
            continue
        segs = [s for s in _PATH_SPLIT.split(sym.qualname) if s]
        for i in range(1, len(segs)):
            scopes.add(".".join(segs[:i]))
    if scopes:
        index[_CPP_FILE_SCOPES_KEY + fm.path] = [
            _stand_in(scope) for scope in sorted(scopes)
        ]


def _index_cpp_source_locals(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """File the C/C++ classes no header defines, their members, and
    the C++ functions with internal linkage in source files, under
    ``_CPP_SOURCE_LOCAL_KEY``.

    C++ names a class only in a translation unit that sees its
    definition, and a class defined in a ``.cc`` file is seen by that
    file alone (an unnamed namespace says so outright). A class with a
    definition in any header is left out, so an out-of-line ``T::f`` in
    ``t.cc`` for a ``T`` in ``t.h`` is not local. Two source files may
    each hold a same-named class, so a member counts only when its own
    file defines the class. A ``static`` or unnamed-namespace function
    is its translation unit's own by the language's rule (in a header,
    every includer gets a copy, so headers are skipped).
    """
    homes: dict[str, set[str]] = {}
    for fm in files:
        for sym in fm.symbols:
            if _is_cpp_type(sym) and not _is_cpp_alias(sym):
                homes.setdefault(sym.qualname, set()).add(sym.path)
    for fm in files:
        if fm.path.endswith(_CPP_HEADER_SUFFIXES):
            continue
        for sym in fm.symbols:
            if sym.language in _CPP_FAMILY and _cpp_source_local(sym, homes):
                index[_CPP_SOURCE_LOCAL_KEY + sym.id] = [sym]
                if sym.kind == "function":
                    index.setdefault(
                        _CPP_LOCAL_FUNCTIONS_KEY + sym.name, []
                    ).append(sym)


def _cpp_source_local(sym: Symbol, homes: dict[str, set[str]]) -> bool:
    """Whether ``sym``, in a source file, is a class only source files
    define, a member of one its own file defines, or a C++ function with
    internal linkage. ``homes`` maps each C/C++ class qualname to the
    files defining it."""
    if sym.kind == "function":
        return sym.visibility == "private" and sym.language == "cpp"
    if sym.kind in TYPE_KINDS:
        owner = sym.qualname
        if _is_cpp_alias(sym):
            return False
    elif "." in sym.qualname:
        owner = sym.qualname.rsplit(".", 1)[0]
    else:
        return False
    paths = homes.get(owner, ())

    return sym.path in paths and not any(
        p.endswith(_CPP_HEADER_SUFFIXES) for p in paths
    )


def _cpp_source_local_elsewhere(
    call: RawCall, target: Symbol, ctx: _WalkCtx
) -> bool:
    """Whether a C/C++ ``call`` picked a class, a member of one, or a
    function that only another source file can name
    (``_CPP_SOURCE_LOCAL_KEY``)."""
    return (
        target.path != call.path
        and _site_language(call.path) in _CPP_FAMILY
        and _CPP_SOURCE_LOCAL_KEY + target.id in ctx.index
    )


def _stand_in(name: str, path: str = "", qualname: str = "") -> Symbol:
    """A placeholder carrying a name or a directory through the index
    to pool workers (see ``_RUST_RENAMED_KEY``); never a candidate.
    ``qualname`` defaults to ``name``."""
    return Symbol(
        id="",
        name=name,
        qualname=qualname or name,
        kind="module",
        path=path,
        language="rust",
    )


def _index_rust_crates(
    crates: dict[str, frozenset[str]], index: dict[str, list[Symbol]]
) -> None:
    """Record each workspace crate's directories (``_RUST_CRATE_KEY``).
    The repo root is left out: a crate there contains every path."""
    for name, dirs in crates.items():
        stand_ins = [_stand_in(name, d) for d in sorted(dirs) if d]
        if stand_ins:
            index[_RUST_CRATE_KEY + name] = stand_ins


def _index_rust_reach(
    reach: dict[str, frozenset[str]], index: dict[str, list[Symbol]]
) -> None:
    """Record which crate directories each crate reaches
    (``_RUST_REACH_KEY``) and every crate directory, deepest first
    (``_RUST_MANIFEST_KEY``)."""
    for where, dirs in reach.items():
        index[_RUST_REACH_KEY + where] = [
            _stand_in(d, d) for d in sorted(dirs)
        ]
    if reach:
        index[_RUST_MANIFEST_KEY] = [
            _stand_in(d, d) for d in sorted(reach, key=len, reverse=True)
        ]


def rust_renames(files: list[FileMap]) -> set[tuple[str, str]]:
    """Every ``(Name, Original)`` a Rust ``use .. as Name`` binds,
    across ``files``.

    ``pub use text::Buffer as TextBuffer;`` gives ``("TextBuffer",
    "Buffer")``.

    Args:
        files: The extracted files to read imports from.

    Returns:
        The local names whose ``use`` source ends in another name,
        each with that name.
    """
    return {
        (imp.name, imp.source.rsplit("::", 1)[-1])
        for fm in files
        if fm.path.endswith(".rs")
        for imp in fm.imports
        if imp.name and imp.source.rsplit("::", 1)[-1] != imp.name
    }


def _index_constructions(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """Record what a JS/TS or Python construction is checked against:
    each class's own constructors and whether it extends anything (see
    ``_OWN_CTOR_KEY`` and ``_EXTENDS_KEY``)."""
    for fm in files:
        if fm.language not in _UNNAMED_CTOR_LANGUAGES:
            continue
        ctor_name = _UNNAMED_CTOR_NAMES[fm.language]
        for sym in fm.symbols:
            if sym.kind == "method" and sym.name == ctor_name:
                owner = sym.qualname.rpartition(".")[0]
                index.setdefault(
                    f"{_OWN_CTOR_KEY}{sym.path}::{owner}", []
                ).append(sym)
        for clause in fm.heritage:
            if clause.subtype_id and clause.relation == "extends":
                index.setdefault(_EXTENDS_KEY + clause.subtype_id, [])


def _index_cpp_phantoms(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """File the names of C/C++ member classes the map has members for
    but no symbol, under ``_CPP_PHANTOM_KEY``.

    ``class ClientSession::Impl {..}`` defined out of line is no class
    symbol, only its members are (``ClientSession.Impl.M``): a member
    whose parent is not a type but whose grandparent is.
    """
    types = {
        ".".join(s for s in _PATH_SPLIT.split(sym.qualname) if s)
        for fm in files
        for sym in fm.symbols
        if sym.language in _CPP_FAMILY and sym.kind in TYPE_KINDS
    }
    for fm in files:
        for sym in fm.symbols:
            if sym.language not in _CPP_FAMILY or sym.kind in TYPE_KINDS:
                continue
            segs = [s for s in _PATH_SPLIT.split(sym.qualname) if s]
            if len(segs) < 3:
                continue
            if ".".join(segs[:-1]) not in types and ".".join(segs[:-2]) in (
                types
            ):
                index.setdefault(
                    _CPP_PHANTOM_KEY + segs[-2], [_stand_in(segs[-2])]
                )


def _index_cpp_declared(
    files: list[FileMap], index: dict[str, list[Symbol]]
) -> None:
    """Record each C/C++ definition's arity as its prototypes declare it.

    A default argument belongs to the first declaration, almost always
    the header prototype, and the ``.cc`` definition may not repeat
    it: ``ToGraph(Graph* g, Options opts = {})`` in ``scope.h`` is
    ``ToGraph(Graph* g, Options opts)`` in ``scope.cc``. A definition
    matches every prototype with the same qualname (``::`` inside a
    segment read as ``.``, since ``namespace a::b {`` is one segment)
    and the same parameter count, and takes the most defaults any of
    them declares: later declarations may add defaults, and one class
    declared twice under two build configurations can disagree.

    The symbol itself is never changed, so ``map.json``'s params and
    the extraction cache keep what the definition says.
    """
    declared: dict[tuple[str, int], int] = {}
    for fm in files:
        for entry in fm.cpp_decls:
            qualname, _, arity = entry.rpartition("/")
            count, _, defaults = arity.partition("=")
            key = (_dotted_qualname(qualname), int(count))
            declared[key] = max(declared.get(key, 0), int(defaults))
    if not declared:
        return

    for fm in files:
        for sym in fm.symbols:
            if sym.language not in _CPP_FAMILY or sym.kind not in (
                "function",
                "method",
            ):
                continue
            plain = [p for p in sym.params if not p.variadic]
            defaults = declared.get(
                (_dotted_qualname(sym.qualname), len(plain))
            )
            if defaults is not None:
                index[_CPP_DECLARED_KEY + sym.id] = [
                    _with_trailing_defaults(sym, defaults)
                ]


def _dotted_qualname(qualname: str) -> str:
    """``qualname`` with every ``::`` read as ``.``."""
    return ".".join(
        seg for seg in qualname.replace("::", ".").split(".") if seg
    )


def _with_trailing_defaults(sym: Symbol, defaults: int) -> Symbol:
    """``sym``, or a copy whose last ``defaults`` params are defaulted."""
    plain = [i for i, p in enumerate(sym.params) if not p.variadic]
    lowered = plain[len(plain) - defaults :] if defaults else []
    if all(sym.params[i].has_default for i in lowered):
        return sym

    params = list(sym.params)
    for i in lowered:
        params[i] = replace(params[i], has_default=True)
    return replace(sym, params=params)


def _declared(sym: Symbol, index: dict[str, list[Symbol]]) -> Symbol:
    """``sym`` with its prototypes' defaults, when a prototype matched."""
    shadow = index.get(_CPP_DECLARED_KEY + sym.id)
    return shadow[0] if shadow else sym


def _arity_known(sym: Symbol, index: dict[str, list[Symbol]]) -> bool:
    """Whether a prototype declares ``sym``'s arity (see ``_declared``)."""
    return _CPP_DECLARED_KEY + sym.id in index


def _index_cpp_using(entry: str, index: dict[str, list[Symbol]]) -> None:
    """Record what one ``FileMap.cpp_using`` entry re-exports.

    ``tensorflow=tsl::StatusFromTF_Status`` makes every C/C++
    ``StatusFromTF_Status`` on the path ``tsl::StatusFromTF_Status``
    reachable as ``tensorflow::StatusFromTF_Status``. A declaration in
    the global namespace re-exports nothing a one-scope call can name.
    """
    namespace, _, written = entry.partition("=")
    if not namespace:
        return
    head = namespace.rsplit(".", 1)[-1]
    anchored = written.startswith("::")
    path = [seg for seg in written.split("::") if seg]
    if len(path) < 2:
        return
    name = path[-1]
    hits = [
        s
        for s in index.get(name, [])
        if s.language in _CPP_FAMILY
        and _on_written_path(s.qualname, path, anchored)
    ]
    if hits:
        bucket = index.setdefault(f"{_CPP_USING_KEY}{head}::{name}", [])
        bucket.extend(s for s in hits if s not in bucket)


def _rust_name_is_also_a_variant(
    call: _Referable, only: Symbol, index: dict[str, list[Symbol]]
) -> bool:
    """Whether ``Name(..)`` has a second reading the map can't offer:
    some enum's tuple variant of the same name.

    dekko indexes enums, not their variants, so
    ``Left(x)`` from a glob-imported ``enum Side { Left(u8) }`` has
    exactly one in-repo candidate, an unrelated ``struct Left``, and
    the sole-candidate rung would take it with full confidence.
    Measured on zed before tuple structs were given their real arity:
    252 of 552 newly resolvable ``Name(x)`` calls were this collision
    (47 names: ``Left``, ``Text``, ``Image``, ``Path``, ``Literal``).
    Some of those are fine (a variant *payload-named* after the
    struct), and nothing in the map can tell which, so none resolve.

    Calls only: a heritage clause (``impl Trait for Left``) names a
    type in a position no variant can occupy.
    """
    return (
        isinstance(call, RawCall)
        and only.language == "rust"
        and only.kind in TYPE_KINDS
        and _RUST_VARIANT_KEY + call.name in index
    )


def _build_name_path_index(
    files: list[FileMap],
) -> dict[tuple[str, str], list[Symbol]]:
    """Map ``(bare name, file path)`` → the like-named symbols in that file.

    Lets the resolver's same-file and self-container checks be O(1)
    dict lookups instead of scanning every repo-wide candidate for a
    very common name.
    """
    index: dict[tuple[str, str], list[Symbol]] = {}
    for fm in files:
        for sym in fm.symbols:
            if not _is_cpp_alias(sym):
                index.setdefault((sym.name, sym.path), []).append(sym)
    return index


# ---------------------------------------------------------------------
# Workspace packages (JS/TS monorepos)
#
# ``import { ApiHandler } from "@cline/llms"`` names a *package*, not a
# file: nothing in the specifier is a file stem, so the stem-based
# "does this import point into the repo" test every external guard
# relied on (``_import_segments(source) & repo_stems``) called it an
# npm dependency, and the call/heritage clause landed in ``external``
# before the candidate ladder ever ran. It first showed up as one
# missing ``query subtypes`` row; measured against
# cline it was ~900 call edges, 12 heritage edges and 2,610 import
# bindings across 690 files -- the dominant import shape of the whole
# TS-monorepo repo class.
#
# The table below (package ``name`` -> package directory, declared
# workspace members only) is the JS/TS analog of
# ``_rust_crate_roots_index_all``: the import names a package root, so
# candidates are narrowed to the ones living under it. Membership is
# attached to the import binding itself (``_WorkspaceImport``) rather
# than threaded as yet another parameter, so it reaches every ladder
# step -- and every pool worker, via the already-pickled
# ``imports_by_file`` -- with no signature changes.

_WORKSPACE_MANIFESTS = frozenset({"package.json", "pnpm-workspace.yaml"})


@dataclass
class _OriginImport(Import):
    """A JS/TS import binding whose specifier was resolved to a file.

    Attributes:
        origins: The top-level symbols the binding's name leads to:
            what the resolved file declares under the binding's
            original name, and what any re-export it passes through
            ends at (see ``_OriginLookup``). Empty when the specifier
            names no repo file or nothing declares the name.
        members: The same, for each name this file uses *on* the
            binding (``Ns.name(..)``): name → symbols.
    """

    origins: tuple[Symbol, ...] = ()
    members: dict[str, tuple[Symbol, ...]] = field(default_factory=dict)


@dataclass
class _WorkspaceImport(_OriginImport):
    """An import binding whose source names an in-repo workspace package.

    Attributes:
        package_dir: Repo-relative directory of the workspace package
            the source resolves into.
    """

    package_dir: str = ""


def load_workspace_packages(root: Path) -> dict[str, str]:
    """Discover the repo's JS/TS workspace packages.

    Only *declared workspace members* count: a ``package.json`` whose
    directory matches a ``workspaces`` glob (npm/yarn/bun, array or
    ``{"packages": [...]}`` form) or a ``pnpm-workspace.yaml``
    ``packages`` entry of some manifest above it. A bare "any
    ``package.json`` with a ``name``" rule is unsound -- cline itself
    ships a stub package literally named ``vscode`` (``apps/vscode/
    standalone/runtime-files/vscode``) that is no workspace member, and
    would otherwise capture every real ``import * as vscode from
    "vscode"`` in the repo.

    Discovery reuses ``walker.find_config_files``, so ``node_modules``
    and other vendored/ignored trees are excluded exactly as they are
    for source files. A name claimed by two member directories is
    dropped: no evidence beats a coin flip.

    Args:
        root: Repository root.

    Returns:
        Package ``name`` → repo-relative package directory. Empty when
        the repo declares no workspaces, which leaves every resolution
        path byte-identical to a repo this feature never touched.
    """
    manifests = _load_workspace_manifests(root)
    return {name: m.package_dir for name, m in manifests.items()}


@dataclass(frozen=True)
class _WorkspaceManifest:
    """One workspace member's directory plus its parsed ``package.json``.

    Attributes:
        package_dir: Repo-relative package directory.
        data: The parsed manifest, kept whole: the module graph reads
            its entry-point fields (``exports``/``main``/``types``/...)
            to turn a bare package specifier into a source file.
    """

    package_dir: str
    data: dict


def _load_workspace_manifests(root: Path) -> dict[str, _WorkspaceManifest]:
    """Package ``name`` → manifest, for every declared workspace member.

    The single discovery pass behind both ``load_workspace_packages``
    (name → directory, all the symbol-level passes need) and
    ``resolve_imports`` (which also needs each member's entry-point
    fields). See ``load_workspace_packages`` for the membership rules.
    """
    named: dict[str, list[_WorkspaceManifest]] = {}
    patterns: list[tuple[str, str]] = []
    for rel in walker.find_config_files(root, _WORKSPACE_MANIFESTS):
        base = _dirname(rel)
        if rel.endswith(".yaml"):
            globs = _pnpm_workspace_globs(root, rel)
        else:
            data = _read_jsonc_config(root, rel)
            if data is None:
                continue
            name = data.get("name")
            if isinstance(name, str) and name:
                named.setdefault(name, []).append(
                    _WorkspaceManifest(package_dir=base, data=data)
                )
            globs = _package_json_workspace_globs(data)
        patterns.extend((base, g) for g in globs)

    if not patterns:
        return {}

    manifests: dict[str, _WorkspaceManifest] = {}
    for name, found in named.items():
        members = [
            m for m in found if _is_workspace_member(m.package_dir, patterns)
        ]
        if len(members) == 1:
            manifests[name] = members[0]
    return manifests


def workspace_fingerprint(root: Path) -> str:
    """Digest of the workspace package table, for cache invalidation.

    The cached call pass (``storage.resolvecache``) is gated on the
    repo's *source* path set and symbols being unchanged, neither of
    which moves when a ``package.json`` is renamed or a ``workspaces``
    glob edited -- yet either changes what the ladder resolves.

    Returns:
        A stable hex digest, or ``""`` for a repo with no workspaces.
    """
    manifests = _load_workspace_manifests(root)
    if not manifests:
        return ""
    # The entry-point fields too: they decide which file a bare
    # ``@scope/pkg`` import names, and so which symbol a call through
    # that import resolves to.
    table = [
        [
            name,
            m.package_dir,
            m.data.get("exports"),
            [m.data.get(f) for f in _JS_ENTRY_FIELDS],
        ]
        for name, m in sorted(manifests.items())
    ]
    payload = json.dumps(table, sort_keys=True, default=str).encode()
    return hashlib.sha256(payload).hexdigest()


def tsconfig_fingerprint(root: Path) -> str:
    """Digest of the tsconfig path-alias tables, for cache invalidation.

    The cached call pass reads these to tell which file a JS/TS import
    names. Editing ``compilerOptions.paths`` or ``baseUrl`` moves no
    source file and no symbol, so nothing else in the reuse gate would
    notice.

    Args:
        root: Repository root.

    Returns:
        A stable hex digest, or ``""`` for a repo with no path aliases.
    """
    tables = _load_tsconfig_alias_tables(root)
    if not tables:
        return ""
    payload = json.dumps(
        [[scope, t.base_dir, t.paths] for scope, t in sorted(tables.items())]
    ).encode()
    return hashlib.sha256(payload).hexdigest()


_CARGO_MANIFESTS = frozenset({"Cargo.toml"})
_CARGO_SECTION = re.compile(r"^\[([^\]]+)\]\s*$", re.M)
_CARGO_NAME = re.compile(r'^name\s*=\s*"([^"]+)"', re.M)
_CARGO_PATH_DEP = re.compile(r"^([\w-]+)\s*=\s*\{[^}\n]*\bpath\s*=", re.M)
_CARGO_LIB_PATH = re.compile(r'^path\s*=\s*"([^"]+)"', re.M)


def _cargo_manifests(
    root: Path,
) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """Every ``Cargo.toml`` in the repo, as its directory and its
    ``(section header, section body)`` pairs in file order.

    Read with line regexes: Python 3.10 has no TOML parser and dekko
    takes no dependencies.

    Args:
        root: Repository root.

    Yields:
        ``(manifest directory, sections)``, the directory repo-relative
        (``""`` for the root).
    """
    for rel in walker.find_config_files(root, _CARGO_MANIFESTS):
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        marks = [
            (m.start(), m.group(1)) for m in _CARGO_SECTION.finditer(text)
        ]
        marks.append((len(text), ""))
        yield (
            _dirname(rel),
            [
                (section, text[start:end])
                for (start, section), (end, _) in itertools.pairwise(marks)
            ],
        )


def load_cargo_crates(root: Path) -> dict[str, frozenset[str]]:
    """Every crate name the repo's ``Cargo.toml`` files declare, with
    the directories of the manifests that declare it.

    Each manifest's ``[package]`` name and directory name and its
    ``[lib]`` name, each with that manifest's directory, and the local
    name of every ``path =`` dependency with none (the dependency's
    own manifest gives it one), with ``-`` read as ``_`` the way a
    ``use`` spells it. The
    directory-convention index (``_rust_crate_roots_index_all``)
    misses crates whose directory differs from their name or whose
    ``[lib] path`` isn't ``src/lib.rs`` (14 of zed's 261), and a
    missed crate here would turn its imports external.

    Args:
        root: Repository root.

    Returns:
        Crate name to directories (repo-relative, ``""`` for the
        root), empty for a repo with no ``Cargo.toml``.
    """
    crates: dict[str, set[str]] = {}
    for where, sections in _cargo_manifests(root):
        for section, body in sections:
            if section in ("package", "lib"):
                found = _CARGO_NAME.search(body)
                if found:
                    crates.setdefault(
                        found.group(1).replace("-", "_"), set()
                    ).add(where)
                crate_dir = where.rsplit("/", 1)[-1]
                if section == "package" and crate_dir:
                    crates.setdefault(crate_dir.replace("-", "_"), set()).add(
                        where
                    )
            elif section.endswith("dependencies"):
                for m in _CARGO_PATH_DEP.finditer(body):
                    crates.setdefault(m.group(1).replace("-", "_"), set())

    return {name: frozenset(dirs) for name, dirs in crates.items()}


def load_cargo_lib_roots(root: Path) -> dict[str, frozenset[str]]:
    """Every library crate's name with the root file of its lib target.

    The name is the ``[lib]`` name, else the ``[package]`` name, with
    ``-`` read as ``_``; the root is ``[lib] path``, else
    ``src/lib.rs``, beside the manifest. A crate path is walked from
    its root (``_RustPaths``), and the directory convention can't find
    a root outside ``src/``: zed's ``gpui_shared_string`` declares
    ``path = "gpui_shared_string.rs"``, and the convention knew only a
    lint fixture of that name, so 176 ``SharedString::new`` sites
    walked into the fixture.

    Args:
        root: Repository root.

    Returns:
        Crate name to root files (repo-relative, whether or not they
        exist), empty for a repo with no library crate.
    """
    roots: dict[str, set[str]] = {}
    for where, sections in _cargo_manifests(root):
        named = dict(sections)
        if "package" not in named and "lib" not in named:
            continue
        lib = named.get("lib", "")
        found = _CARGO_NAME.search(lib) or _CARGO_NAME.search(
            named.get("package", "")
        )
        if found is None:
            continue
        path = _CARGO_LIB_PATH.search(lib)
        rel = path.group(1) if path else "src/lib.rs"
        rel = rel.removeprefix("./")
        roots.setdefault(found.group(1).replace("-", "_"), set()).add(
            f"{where}/{rel}" if where else rel
        )

    return {name: frozenset(files) for name, files in roots.items()}


_CARGO_DEP_KEY = re.compile(
    r"\s*([A-Za-z0-9_\-]+)\s*(?:\.workspace)?\s*=\s*(.*)"
)
_CARGO_DEP_TABLE = re.compile(r".*dependencies\.([A-Za-z0-9_\-]+)$")
_CARGO_DEP_RENAME = re.compile(r'package\s*=\s*"([^"]+)"')


def _cargo_section_lines(body: str) -> list[str]:
    """A section's lines after its header, up to an array-of-tables
    header (``[[bin]]``), which ``_CARGO_SECTION`` doesn't split on."""
    lines = []
    for line in body.split("\n")[1:]:
        if line.lstrip().startswith("["):
            break
        lines.append(line)
    return lines


def _cargo_dependencies(section: str, body: str) -> set[str]:
    """The crate names one manifest section depends on, ``-`` read as
    ``_``: every key of a ``*dependencies`` section (``name = ..``,
    ``name.workspace = true``) and a ``[dependencies.name]`` table, each
    under its ``package = ".."`` rename when it has one."""
    deps = set()
    lines = _cargo_section_lines(body)
    table = _CARGO_DEP_TABLE.match(section)
    if table:
        renamed = _CARGO_DEP_RENAME.search("\n".join(lines))
        deps.add(renamed.group(1) if renamed else table.group(1))
    if section.endswith("dependencies"):
        for line in lines:
            key = _CARGO_DEP_KEY.match(line)
            if key:
                renamed = _CARGO_DEP_RENAME.search(key.group(2))
                deps.add(renamed.group(1) if renamed else key.group(1))

    return {dep.replace("-", "_") for dep in deps}


def load_cargo_reach(root: Path) -> dict[str, frozenset[str]]:
    """Every crate's directory with the crate directories it can reach:
    itself and everything it depends on, directly or not.

    A crate is a manifest with a ``[package]`` name; its dependencies
    come from every ``*dependencies`` section, dev and build ones and
    ``[target.'cfg(..)'.dependencies]`` included, kept when they name
    a crate in the repo. Two manifests can declare one name (zed's lint
    fixture is also ``gpui``): a dependency on it reaches both. A crate
    at the repo root is left out, since its directory contains every
    path.

    Args:
        root: Repository root.

    Returns:
        Crate directory (repo-relative) to every crate directory it
        reaches, itself included; empty for a repo with no crate.
    """
    names: dict[str, str] = {}
    deps: dict[str, set[str]] = {}
    for where, sections in _cargo_manifests(root):
        named = dict(sections)
        found = _CARGO_NAME.search(named.get("package", ""))
        if found is None:
            continue
        names[where] = found.group(1).replace("-", "_")
        deps[where] = set().union(
            *(_cargo_dependencies(s, body) for s, body in sections)
        )
    dirs_by_name: dict[str, list[str]] = {}
    for where, name in names.items():
        dirs_by_name.setdefault(name, []).append(where)
    reach: dict[str, frozenset[str]] = {}
    for where in names:
        if not where:
            continue
        seen, stack = {where}, [where]
        while stack:
            for dep in deps[stack.pop()]:
                for there in dirs_by_name.get(dep, ()):
                    if there not in seen:
                        seen.add(there)
                        stack.append(there)
        reach[where] = frozenset(seen)

    return reach


def cargo_fingerprint(root: Path) -> str:
    """Digest of the repo's Rust crates, for cache invalidation.

    The cached call pass reads them to tell a ``use`` of a workspace
    crate from one of an outside crate, to narrow a
    ``some_crate::name(..)`` path to that crate's directories, to walk
    a crate path from its lib root, and to keep a dot-call inside the
    crates its own crate depends on. Adding a crate or a dependency,
    renaming one, or moving a lib root moves no source file and no
    symbol.

    Args:
        root: Repository root.

    Returns:
        A stable hex digest, or ``""`` for a repo with no crates.
    """
    crates = load_cargo_crates(root)
    if not crates:
        return ""
    table = [[name, sorted(dirs)] for name, dirs in sorted(crates.items())]
    libs = [
        [name, sorted(files)]
        for name, files in sorted(load_cargo_lib_roots(root).items())
    ]
    reach = [
        [where, sorted(dirs)]
        for where, dirs in sorted(load_cargo_reach(root).items())
    ]
    return hashlib.sha256(
        json.dumps([table, libs, reach]).encode()
    ).hexdigest()


@dataclass(frozen=True)
class _RustCrates:
    """What a Rust ``use`` path may start with and still be in-repo.

    Attributes:
        names: Every crate name from the repo's ``Cargo.toml`` files
            (see ``load_cargo_crates``).
        top_modules: Every crate's top-level modules: a file or
            directory directly under some crate's ``src/``.
        own_modules: Crate directory → every file stem and directory
            name inside that crate.
    """

    names: frozenset[str]
    top_modules: frozenset[str]
    own_modules: dict[str, frozenset[str]]

    def outside(self, imp: Import) -> bool:
        """Whether a Rust ``use`` is rooted at a crate the repo lacks.

        A lowercase first segment that names no crate and no module
        is an outside crate (``windows::core::HSTRING``,
        ``smol::process::Command``), whatever file stems its segments
        happen to match. A module counts when it is the importer's own
        crate's, for 2018 uniform paths (``mod util; use
        util::helper;``), or a top-level module of *any* crate: a
        fixture copied out of its crate (``agent``'s copy of
        ``editor.rs``) still ``use``s its old siblings.
        """
        first = imp.source.split("::", 1)[0]
        if not first[:1].islower() or first in self.names:
            return False
        if first in self.top_modules:
            return False

        own = self.own_modules.get(_rust_crate_dir(imp.path), frozenset())
        return first not in own


def _rust_crates(
    files: list[FileMap], crates: dict[str, frozenset[str]]
) -> _RustCrates | None:
    """The repo's ``_RustCrates``, or ``None`` with no crate list.

    ``None`` when no ``Cargo.toml`` declares a crate (or there was no
    root to read manifests from): without the list nothing can tell an
    outside crate from an unconventional workspace one, so every
    ``use`` keeps the stem test.

    Args:
        files: Every extracted file.
        crates: ``load_cargo_crates``'s table.
    """
    if not crates:
        return None

    own: dict[str, set[str]] = {}
    top: set[str] = set()
    for fm in files:
        if not fm.path.endswith(".rs"):
            continue
        crate = _rust_crate_dir(fm.path)
        path = PurePosixPath(fm.path)
        modules = own.setdefault(crate, set())
        modules.add(path.stem)
        modules.update(path.parts[:-1])
        rel = fm.path[len(crate) :].strip("/").split("/")
        if len(rel) >= 2 and rel[0] == "src":
            top.add(rel[1].removesuffix(".rs"))

    return _RustCrates(
        names=frozenset(crates),
        top_modules=frozenset(top),
        own_modules={k: frozenset(v) for k, v in own.items()},
    )


@dataclass
class _RustOutsideImport(Import):
    """A Rust ``use`` rooted at a crate the repo doesn't have (see
    ``_RustCrates.outside``): external, whatever its segments match."""


@dataclass
class _RustOriginImport(Import):
    """A Rust type path a file writes, with the types it names.

    Attributes:
        origins: The top-level type symbols the path reaches through
            ``use`` bindings, ``pub use`` re-exports and globs (see
            ``_RustPaths``).
    """

    origins: tuple[Symbol, ...] = ()


@dataclass
class _JsOutsideImport(Import):
    """A JS/TS import whose specifier reaches no repo file and that no
    tsconfig/jsconfig ``paths`` key could name (see
    ``_js_outside_import``): external, whatever its segments match."""


@dataclass
class _DanglingImport(Import):
    """A Python import of a module the repo doesn't have (see
    ``_PythonModules.dangling``): external, whatever its segments
    match."""


def _python_module_path(path: str) -> str:
    """A Python file's module as a ``/`` path: no extension, and a
    package's ``__init__`` stands for its directory."""
    module = path.rsplit(".", 1)[0]
    return module.removesuffix("/__init__")


@dataclass(frozen=True)
class _PythonModules:
    """Which Python modules the repo has, and what each one binds.

    Attributes:
        by_tail: Every ``/``-joined suffix of a module path (a file's,
            or a directory's that holds Python) -> the full module
            paths that end in it. An import is matched as a suffix
            because the repo's import root is rarely the repo root.
        names: Module path -> every name it defines or imports, with
            ``*`` when it has a star import.
        plain: The module paths of plain module files: not a
            package's ``__init__``, not a directory.
    """

    by_tail: dict[str, tuple[str, ...]]
    names: dict[str, frozenset[str]]
    plain: frozenset[str]

    def dangling(self, imp: Import) -> bool:
        """Whether ``imp`` binds something no repo module has.

        An absolute import is dangling when it names no module and
        its parent module neither defines nor imports the last name.
        ``from tensorflow.python.ops import gen_nn_ops`` is the shape
        that matters: ``gen_nn_ops`` is generated at build time, so
        nothing in the repo is what it binds, and every
        ``gen_nn_ops.conv2d(..)`` used to land on ``nn_ops.py``'s own
        ``conv2d`` wrapper by name. The parent check keeps a name an
        ``__init__.py`` re-exports.

        Only a package can leave a name dangling. A plain module file
        that seems not to have the name most likely assigns it as a
        variable (``tf_export = functools.partial(..)``), and module
        variables aren't symbols.

        A relative import is never dangling, and neither is a plain
        ``import a.b.c``, which binds ``a``.

        Args:
            imp: A Python import record.

        Returns:
            True when nothing in the repo is what the import binds.
        """
        source = imp.source
        if source.startswith("."):
            return False
        head, dot, _ = source.partition(".")
        if dot and imp.name == head:
            return False
        if source.replace(".", "/") in self.by_tail:
            return False
        parent, _, leaf = source.rpartition(".")
        if not parent:
            return True
        for home in self.by_tail.get(parent.replace(".", "/"), ()):
            bound = self.names.get(home, frozenset())
            if home in self.plain or leaf in bound or "*" in bound:
                return False

        return True


def _python_modules(files: list[FileMap]) -> _PythonModules:
    """Index the repo's Python modules for ``_PythonModules.dangling``.

    Args:
        files: Every mapped file.

    Returns:
        The index, empty when the repo has no Python.
    """
    tails: dict[str, set[str]] = {}
    names: dict[str, frozenset[str]] = {}
    plain: set[str] = set()
    seen: set[str] = set()
    for fm in files:
        if not fm.path.endswith(_PY_EXTENSIONS):
            continue
        module = _python_module_path(fm.path)
        if module == fm.path.rsplit(".", 1)[0]:
            plain.add(module)
        bound = {s.name for s in fm.symbols} | {i.name for i in fm.imports}
        names[module] = names.get(module, frozenset()) | bound
        parts = module.split("/")
        for end in range(1, len(parts) + 1):
            prefix = parts[:end]
            full = "/".join(prefix)
            if full in seen:
                continue
            seen.add(full)
            for start in range(end):
                tails.setdefault("/".join(prefix[start:]), set()).add(full)

    return _PythonModules(
        by_tail={k: tuple(sorted(v)) for k, v in tails.items()},
        names=names,
        plain=frozenset(plain),
    )


def _package_json_workspace_globs(data: dict) -> list[str]:
    """A ``package.json``'s ``workspaces`` globs, either spelling."""
    spec = data.get("workspaces")
    if isinstance(spec, dict):
        spec = spec.get("packages")
    if not isinstance(spec, list):
        return []
    return [g for g in spec if isinstance(g, str) and g]


def _pnpm_workspace_globs(root: Path, rel: str) -> list[str]:
    """The ``packages:`` block-list entries of a ``pnpm-workspace.yaml``.

    A deliberately tiny reader rather than a YAML dependency (dekko
    ships none): the file's real-world shape is one top-level
    ``packages:`` key holding a block list of quoted globs. The rarer
    flow spelling (``packages: ["a", "b"]``) yields nothing, which
    degrades to "no workspaces declared here", never to a wrong answer.
    """
    try:
        text = (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    globs: list[str] = []
    in_packages = False
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item.startswith("-"):
            if in_packages:
                globs.append(item[1:].strip().strip("'\""))
            continue
        if not raw[0].isspace():
            in_packages = item.split(":", 1)[0].strip() == "packages"
    return [g for g in globs if g]


def _is_workspace_member(
    package_dir: str, patterns: list[tuple[str, str]]
) -> bool:
    """Whether ``package_dir`` matches a declared workspace glob.

    Args:
        package_dir: Repo-relative directory holding a ``package.json``.
        patterns: ``(declaring manifest's directory, glob)`` pairs. A
            glob is relative to its own manifest; a leading ``!``
            excludes, and an exclusion from the same manifest wins.
    """
    included = False
    for base, pattern in patterns:
        if base and not package_dir.startswith(base + "/"):
            continue
        rel = package_dir[len(base) + 1 :] if base else package_dir
        if not rel:
            continue
        negated = pattern.startswith("!")
        glob = pattern.lstrip("!").removeprefix("./").strip("/")
        if not _glob_segments_match(glob.split("/"), rel.split("/")):
            continue
        if negated:
            return False
        included = True
    return included


def _glob_segments_match(pattern: list[str], parts: list[str]) -> bool:
    """Match path segments against glob segments (``**`` spans any)."""
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(
            _glob_segments_match(pattern[1:], parts[i:])
            for i in range(len(parts) + 1)
        )
    if not parts:
        return False
    return fnmatch.fnmatchcase(parts[0], pattern[0]) and _glob_segments_match(
        pattern[1:], parts[1:]
    )


def _workspace_package_name(source: str) -> str | None:
    """The package-name prefix of a bare JS/TS import source.

    npm names are ``name`` or ``@scope/name``, so the prefix is read
    straight off the source in O(1) rather than probing every known
    package -- this runs once per import binding in the repo.
    """
    if not source or source[0] in "./":
        return None
    parts = source.split("/")
    if source[0] != "@":
        return parts[0]
    if len(parts) < 2:
        return None
    return f"{parts[0]}/{parts[1]}"


def _workspace_tagged(
    imp: Import,
    workspace_pkgs: dict[str, str] | None,
    origins: tuple[Symbol, ...] = (),
    members: dict[str, tuple[Symbol, ...]] | None = None,
) -> Import:
    """``imp``, upgraded to the subclass carrying what is known of it.

    A ``_WorkspaceImport`` when its source names a workspace package,
    else an ``_OriginImport`` when ``origins`` or ``members`` is
    non-empty, else ``imp`` itself.
    """
    members = members or {}
    package_dir = None
    if workspace_pkgs and imp.path.endswith(_JS_TS_EXTENSIONS):
        name = _workspace_package_name(imp.source)
        package_dir = workspace_pkgs.get(name) if name else None
    if package_dir is not None:
        return _WorkspaceImport(
            path=imp.path,
            name=imp.name,
            source=imp.source,
            origins=origins,
            members=members,
            package_dir=package_dir,
        )
    if origins or members:
        return _OriginImport(
            path=imp.path,
            name=imp.name,
            source=imp.source,
            origins=origins,
            members=members,
        )

    return imp


# How many files a name is followed through before the walk gives up.
# Real barrels nest two or three deep; the cap only bounds a
# pathological chain.
_REEXPORT_DEPTH = 8


class _OriginLookup:
    """Resolves JS/TS import bindings to the symbols they name.

    ``_module_matches`` asks whether some segment of a specifier is a
    candidate's file stem. For ``./errors`` that is nearly exact; for
    a tsconfig alias (``@/lib/utils``) it matches every ``utils.ts``
    in the repo, and for an import alias (``import { a as b }``) it
    tests the wrong name altogether. The module graph resolves the
    same specifier to one file (``_resolve_import_js``), so that is
    done here, once per binding in the parent process, and the answer
    rides to every ladder step on the import record itself.

    From that file the name is followed through whatever re-exports
    it (``model.Reexport``): a named or renamed item, a star, a
    source-less rename, the file's default export, and the file's own
    import of the name (``import { X } from "./x"; export { X }``).
    Each hop's specifier is resolved from the re-exporting file's own
    path, so a barrel's alias uses the barrel's tsconfig. Without it a
    barrel was a dead end, and behind a renaming one
    (``export { default as Text } from "./ThemedText"``) the stem test
    bound every use to an unrelated file named like the import.

    Attributes:
        ctx: The import-resolution lookup structures.
        by_name_path: ``(bare name, file path)`` → same-file symbols.
    """

    def __init__(
        self,
        ctx: "_ImportResolveContext",
        by_name_path: dict[tuple[str, str], list[Symbol]],
        files: list[FileMap] | None = None,
    ) -> None:
        self.ctx = ctx
        self.by_name_path = by_name_path
        self._files: dict[tuple[str, str], str | None] = {}
        self._reexports: dict[str, list[Reexport]] = {}
        self._imports: dict[str, list[Import]] = {}
        self._bindings: dict[str, dict[str, Import]] = {}
        self._reached: dict[tuple[str, str], tuple[tuple[str, str], ...]] = {}
        for fm in files or ():
            if fm.reexports:
                self._reexports[fm.path] = fm.reexports
            if fm.path.endswith(_JS_TS_EXTENSIONS):
                self._imports[fm.path] = fm.imports

    def file_of(self, importer: str, module: str) -> str | None:
        """The repo file ``module`` names when imported from ``importer``."""
        key = (importer, module)
        if key not in self._files:
            probe = Import(path=importer, name="", source=module)
            self._files[key] = _resolve_import_js(probe, importer, self.ctx)

        return self._files[key]

    def origins(self, imp: Import) -> tuple[Symbol, ...]:
        """The top-level symbols ``imp`` binds.

        Args:
            imp: One import binding.

        Returns:
            Every top-level symbol declared under the binding's
            original name (so an import alias is undone) in the file
            its specifier resolves to, or in a file that name is
            re-exported from. Empty for a non-JS/TS file, a
            side-effect import, a specifier that names no repo file,
            or a name nothing declares.
        """
        start = self._start(imp)
        if start is None:
            return ()

        return self._symbols(self._reach(*start))

    def members(self, imp: Import, name: str) -> tuple[Symbol, ...]:
        """The top-level symbols ``Head.name`` can mean, ``imp`` being
        the binding of ``Head``.

        Two readings, both followed: ``name`` is exported by the
        module ``Head`` was imported from (``import * as Head``, or
        an object assembled from that module's own imports), and
        ``Head`` is a namespace re-export (``export * as Head from
        "./n"``), which makes ``name`` an export of ``./n``.

        Args:
            imp: The import binding of the receiver's leading segment.
            name: The member name used on it.

        Returns:
            The symbols, as ``origins`` returns them.
        """
        start = self._start(imp)
        if start is None:
            return ()
        first, original = start
        pairs = list(self._reach(first, name))
        for path, exported in self._reach(first, original):
            for rec in self._reexports.get(path, ()):
                if rec.name != exported or rec.original != "*":
                    continue
                target = self.file_of(path, rec.source)
                if target is not None:
                    pairs.extend(self._reach(target, name))

        return self._symbols(pairs)

    def _start(self, imp: Import) -> tuple[str, str] | None:
        """``(resolved file, original name)`` for a JS/TS binding."""
        if (
            not imp.name
            or "/" not in imp.source
            or not imp.path.endswith(_JS_TS_EXTENSIONS)
        ):
            return None
        module, original = imp.source.rsplit("/", 1)
        target = self.file_of(imp.path, module)
        if target is None:
            return None

        return target, original

    def _symbols(self, pairs: Iterable[tuple[str, str]]) -> tuple[Symbol, ...]:
        """The top-level symbols declared at ``(file, name)`` pairs."""
        found: dict[str, Symbol] = {}
        for path, name in pairs:
            for sym in self.by_name_path.get((name, path), ()):
                if "." not in sym.qualname:
                    found.setdefault(sym.id, sym)

        return tuple(found.values())

    def _reach(self, path: str, name: str) -> tuple[tuple[str, str], ...]:
        """Every ``(file, declared name)`` that ``name`` exported from
        ``path`` can come from, ``path`` itself first."""
        key = (path, name)
        reached = self._reached.get(key)
        if reached is None:
            seen: dict[tuple[str, str], None] = {}
            self._walk(path, name, seen, 0)
            reached = self._reached[key] = tuple(seen)

        return reached

    def _walk(
        self,
        path: str,
        name: str,
        seen: dict[tuple[str, str], None],
        depth: int,
    ) -> None:
        """Visit ``(path, name)`` and everything it is re-exported from."""
        if (path, name) in seen or depth > _REEXPORT_DEPTH:
            return
        seen[(path, name)] = None
        for rec in self._reexports.get(path, ()):
            if rec.name == "*":
                # A star never carries the default export.
                if name != "default":
                    self._hop(path, rec.source, name, seen, depth)
            elif rec.name != name:
                continue
            elif not rec.source:
                # ``export { a as b }`` / ``export default a``: the
                # file's own ``a``, declared here or imported.
                seen[(path, rec.original)] = None
                self._follow_binding(path, rec.original, seen, depth)
            elif rec.original != "*":
                self._hop(path, rec.source, rec.original, seen, depth)
        self._follow_binding(path, name, seen, depth)

    def _hop(
        self,
        path: str,
        module: str,
        name: str,
        seen: dict[tuple[str, str], None],
        depth: int,
    ) -> None:
        """Continue the walk in the file ``module`` names from ``path``."""
        target = self.file_of(path, module)
        if target is not None:
            self._walk(target, name, seen, depth + 1)

    def _follow_binding(
        self,
        path: str,
        name: str,
        seen: dict[tuple[str, str], None],
        depth: int,
    ) -> None:
        """Follow ``path``'s own import of ``name``, if it has one."""
        bindings = self._bindings.get(path)
        if bindings is None:
            bindings = self._bindings[path] = {}
            for imp in self._imports.get(path, ()):
                if imp.name:
                    bindings.setdefault(imp.name, imp)
        imp = bindings.get(name)
        if imp is None or "/" not in imp.source:
            return
        module, original = imp.source.rsplit("/", 1)
        self._hop(path, module, original, seen, depth)


# A plain Rust path segment.
_RUST_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _rust_path_key(receiver: str) -> str:
    """A Rust ``Type::name`` receiver as the path ``_RustPaths`` walks.

    ``gpui::Point::<f32>`` gives ``gpui::Point``. Empty for anything
    else: no type at the end, ``Self``, a qualified ``<T as Tr>`` form,
    or an associated type (a type-shaped segment before the last).
    """
    receiver = receiver.strip()
    if not receiver or receiver.startswith("<"):
        return ""
    segs = [
        seg.strip()
        for seg in _strip_template_args(receiver).split("::")
        if seg.strip()
    ]
    if not segs or not segs[-1][:1].isupper() or segs[-1] == "Self":
        return ""
    if any(seg[:1].isupper() for seg in segs[:-1]):
        return ""
    if not all(_RUST_IDENT.fullmatch(seg) for seg in segs):
        return ""

    return "::".join(segs)


# A type as a ``<T>`` or ``<T as Tr>`` receiver writes it: ``Vec<u8>``,
# ``notify::RecommendedWatcher``.
_RUST_WRITTEN_TYPE = re.compile(r"(?:\w+::)*\w+(?:<.*>)?")


def _rust_qualified_type(receiver: str) -> str | None:
    """The type of a whole ``<T>`` or ``<T as Tr>`` receiver: ``T``.

    ``None`` unless the receiver is one ``<..>`` from end to end, and
    for an associated type inside one (``<T::Summary as Summary>``):
    ``<Cmd as LspCommand>::ProtoRequest`` names an associated type,
    which only the trait solver knows.
    """
    receiver = receiver.strip()
    if not receiver.startswith("<"):
        return None
    depth = 0
    for i, char in enumerate(receiver):
        depth += {"<": 1, ">": -1}.get(char, 0)
        if depth == 0:
            if i != len(receiver) - 1:
                return None
            break
    inner = receiver[1:-1].strip()
    written = inner.split(" as ", 1)[0].strip()
    if not _RUST_WRITTEN_TYPE.fullmatch(written):
        return None
    segs = _strip_template_args(written).split("::")
    if any(seg.strip()[:1].isupper() for seg in segs[:-1]):
        # ``<T::Summary as Summary>``: an associated type, as above.
        return None

    return written


def _rust_self_type(caller: Symbol | None) -> str | None:
    """The type ``Self`` names inside ``caller``: its container as the
    impl wrote it (``P`` of ``P.from``, ``ext::P`` of ``ext::P.from``,
    the trait of a default method). ``None`` outside a type."""
    if caller is None or "." not in caller.qualname:
        return None
    container = caller.qualname.rsplit(".", 1)[0].rsplit(".", 1)[-1]
    if not container.rsplit("::", 1)[-1][:1].isupper():
        return None

    return container


def _rust_call_rewritten(
    call: RawCall, symbols_by_id: dict[str, Symbol]
) -> RawCall:
    """A Rust ``Self::name`` or ``<T>::name`` call written as the
    ``T::name`` it means.

    Neither shape reached the type narrowing: ``Self::new`` inside
    ``impl From<..> for P`` and ``<Vec<_>>::new()`` carried every
    ``new`` in the repo. Read as ``P::new`` and ``Vec<_>::new``, the
    owner step, the walk and the unknown-type rule apply as they do to
    a written ``Type::name``, and a ``Self::Variant(..)`` no longer
    lands on a same-named struct. Anything else is returned as-is.
    """
    receiver = call.receiver
    if not receiver or not call.path.endswith(".rs"):
        return call
    if call.text != f"{receiver}::{call.name}":
        return call
    if receiver == "Self":
        written = _rust_self_type(symbols_by_id.get(call.caller_id or ""))
    else:
        written = _rust_qualified_type(receiver)
    if written is None:
        return call

    return replace(call, receiver=written, text=f"{written}::{call.name}")


class _Unbound:
    """Sentinel: no module or ``use`` in scope binds a path's head."""


_UNBOUND = _Unbound()


class _RustPaths:
    """Walks a Rust path to the items it names.

    A path is followed module by module, the way rustc reads it: a
    crate (its lib root from ``Cargo.toml``, else the directory
    convention), ``crate``/``self``/``super``, a child module's file,
    and finally the item, looked up in that module's own top level,
    else through its ``use`` binding of the name (a ``pub use``
    re-export, a rename undone), else through each of its globs. The
    file-stem test the ladder runs instead reads ``rope::Point`` as a
    bag of words; nothing followed ``rope.rs``'s ``pub use
    point::Point;`` to the one ``Point`` it means.

    Built once per resolve in the parent process; what it finds rides
    to the pool workers on the import table (``_RUST_PATH_KEY``).

    Attributes:
        paths: Every mapped ``.rs`` file.
    """

    def __init__(
        self,
        files: list[FileMap],
        lib_roots: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self.paths = frozenset(
            fm.path for fm in files if fm.path.endswith(".rs")
        )
        self._top: dict[tuple[str, str], list[Symbol]] = {}
        self._inline: dict[str, set[str]] = {}
        self._named: dict[str, dict[str, str]] = {}
        self._globs: dict[str, list[str]] = {}
        for fm in files:
            if fm.path.endswith(".rs"):
                self._add_file(fm)
        self._libs = {
            name: sorted(f for f in roots if f in self.paths)
            for name, roots in (lib_roots or {}).items()
        }
        self._lib_files = sorted({f for v in self._libs.values() for f in v})
        self._convention = _rust_crate_roots_index_all(self.paths)
        self._roots: dict[str, str | None] = {}
        self._scope: dict[tuple[str, str], str | None | _Unbound] = {}
        self._pending: set[tuple[str, str]] = set()
        self._binders: dict[tuple[str, str], str | None | _Unbound] = {}
        self._binding: set[tuple[str, str]] = set()
        self._found: dict[tuple[str, tuple[str, ...]], tuple[Symbol, ...]] = {}

    def _add_file(self, fm: FileMap) -> None:
        """Index one Rust file's top-level items, bindings and globs."""
        inline = self._inline.setdefault(fm.path, set())
        for sym in fm.symbols:
            if "." not in sym.qualname:
                self._top.setdefault((fm.path, sym.name), []).append(sym)
            elif sym.qualname[:1].islower():
                inline.add(sym.qualname.split(".", 1)[0])
        named = self._named.setdefault(fm.path, {})
        for imp in fm.imports:
            if imp.name == "*":
                self._globs.setdefault(fm.path, []).append(
                    imp.source.removesuffix("::*")
                )
            elif imp.name and imp.name != "_":
                named.setdefault(imp.name, imp.source)

    def types_at(
        self, importer: str, segs: tuple[str, ...]
    ) -> tuple[Symbol, ...]:
        """The type symbols the path ``segs`` names from ``importer``.

        Args:
            importer: The file the path is written in.
            segs: The path's segments (``("rope", "Point")``).

        Returns:
            The top-level type-kind symbols found, empty when the path
            leaves the repo or names nothing the walk can place.
        """
        key = (importer, segs)
        found = self._found.get(key)
        if found is None:
            seen: dict[str, Symbol] = {}
            for sym in self._at(importer, list(segs), 0, set()):
                if sym.kind in TYPE_KINDS:
                    seen.setdefault(sym.id, sym)
            found = self._found[key] = tuple(seen.values())

        return found

    def _at(
        self,
        importer: str,
        segs: list[str],
        depth: int,
        seen: set[tuple[str, str]],
    ) -> list[Symbol]:
        """The items a written path names from ``importer``."""
        segs = [seg for seg in segs if seg]
        if not segs:
            return []
        if len(segs) == 1:
            return self._items(importer, segs[0], depth, seen)
        module = self._module(importer, segs[:-1], depth)
        if module is None:
            return []

        return self._items(module, segs[-1], depth, seen)

    def _items(
        self,
        module: str,
        name: str,
        depth: int,
        seen: set[tuple[str, str]],
    ) -> list[Symbol]:
        """What ``name`` means in the module file ``module``."""
        if depth > _REEXPORT_DEPTH or (module, name) in seen:
            return []
        seen.add((module, name))
        found = self._top.get((module, name))
        if found:
            return list(found)
        source = self._named.get(module, {}).get(name)
        if source is not None:
            return self._at(module, source.split("::"), depth + 1, seen)
        out: list[Symbol] = []
        for glob in self._globs.get(module, ()):
            target = self._module(module, glob.split("::"), depth + 1)
            if target is not None and target != module:
                out.extend(self._items(target, name, depth + 1, seen))

        return out

    def _module(
        self, importer: str, segs: list[str], depth: int = 0
    ) -> str | None:
        """The file of the module ``segs`` names from ``importer``."""
        if not segs:
            return importer
        current = self._head(importer, segs[0], depth)
        for seg in segs[1:]:
            if current is None:
                return None
            if seg == "super":
                current = self._parent(current)
            elif seg != "self":
                current = self._child(current, seg)

        return current

    def _head(self, importer: str, head: str, depth: int) -> str | None:
        """The module file a path's first segment names from
        ``importer``, in Rust's order: ``crate``/``self``/``super``; a
        module or ``use`` of the name in the file; the same reached
        through its globs; last, a crate of that name.

        Globs shadow crate names: collab's ``use super::*`` reaches
        its ``extension`` table module, and ``extension::Entity`` is
        that module's, not zed's ``extension`` crate's. An inline
        ``mod m { .. }`` has no file to walk, so a head naming one
        ends the walk.
        """
        if head == "crate":
            return self._crate_root(importer)
        if head == "self":
            return importer
        if head == "super":
            return self._parent(importer)
        found = self._scoped(importer, head, depth)
        if found is not _UNBOUND:
            return found

        return self._crate_file(head, importer)

    def _scoped(
        self, module: str, head: str, depth: int
    ) -> "str | None | _Unbound":
        """What ``head`` names in ``module``'s scope, globs included;
        ``_UNBOUND`` when nothing there binds it.

        Memoized: every glob's own head is looked up the same way, so
        without it the lookups fan out once per glob at every level. A
        lookup already in progress (a glob cycle) reads as unbound.
        """
        key = (module, head)
        if key in self._scope:
            return self._scope[key]
        if depth > _REEXPORT_DEPTH or key in self._pending:
            return _UNBOUND
        self._pending.add(key)
        found = self._scoped_here(module, head, depth)
        self._pending.discard(key)
        self._scope[key] = found

        return found

    def _scoped_here(
        self, module: str, head: str, depth: int
    ) -> "str | None | _Unbound":
        """``_scoped``'s lookup, unmemoized."""
        if head in self._inline.get(module, ()):
            return None
        child = self._child(module, head)
        if child is not None:
            return child
        bound = self._named.get(module, {}).get(head)
        if bound is not None:
            return self._module(module, bound.split("::"), depth + 1)
        for glob in self._globs.get(module, ()):
            target = self._module(module, glob.split("::"), depth + 1)
            if target is None or target == module:
                continue
            found = self._scoped(target, head, depth + 1)
            if found is not _UNBOUND:
                return found

        return _UNBOUND

    def binder(self, importer: str, head: str) -> "str | None | _Unbound":
        """Where a path head is bound in ``importer``'s scope.

        Args:
            importer: The file the path is written in.
            head: The path's first segment.

        Returns:
            The file whose named ``use`` binds ``head``: ``importer``
            itself, or one its globs reach (``use super::*`` reaching
            the parent's ``use .. as acp``). ``None`` when a module of
            the repo does: a child module's file, or an inline ``mod``
            of a file on the way. ``_UNBOUND`` when nothing in scope
            binds it.
        """
        return self._binder(importer, head, 0)

    def _binder(
        self, module: str, head: str, depth: int
    ) -> "str | None | _Unbound":
        """``binder``, memoized the way ``_scoped`` is."""
        key = (module, head)
        if key in self._binders:
            return self._binders[key]
        if depth > _REEXPORT_DEPTH or key in self._binding:
            return _UNBOUND
        self._binding.add(key)
        found = self._binder_here(module, head, depth)
        self._binding.discard(key)
        self._binders[key] = found

        return found

    def _binder_here(
        self, module: str, head: str, depth: int
    ) -> "str | None | _Unbound":
        """``_binder``'s lookup, unmemoized."""
        if head in self._inline.get(module, ()):
            return None
        if self._child(module, head) is not None:
            return None
        if head in self._named.get(module, {}):
            return module
        for glob in self._globs.get(module, ()):
            target = self._module(module, glob.split("::"), depth + 1)
            if target is None or target == module:
                continue
            found = self._binder(target, head, depth + 1)
            if found is not _UNBOUND:
                return found

        return _UNBOUND

    def _crate_root(self, path: str) -> str | None:
        """The root file of the crate ``path`` belongs to: the nearer of
        the convention's (``_rust_crate_root``) and a ``Cargo.toml`` lib
        root above it."""
        if path in self._roots:
            return self._roots[path]
        best = None
        base = _rust_crate_root(path, self.paths)
        if base is not None:
            best = next(
                (
                    f"{base}/{n}"
                    for n in _rust_crate_root_index_names(base, self.paths)
                    if f"{base}/{n}" in self.paths
                ),
                None,
            )
        for root in self._lib_files:
            where = _dirname(root)
            inside = not where or path.startswith(where + "/")
            if inside and (best is None or len(where) > len(_dirname(best))):
                best = root
        self._roots[path] = best

        return best

    def _parent(self, path: str) -> str | None:
        """The file of ``path``'s parent module."""
        root = self._crate_root(path)
        if root == path:
            return None
        directory, _, name = path.rpartition("/")
        if name == "mod.rs":
            directory = _dirname(directory)
        if directory:
            for cand in (f"{directory}.rs", f"{directory}/mod.rs"):
                if cand in self.paths:
                    return cand
        if root is not None and _dirname(root) == directory:
            return root

        return None

    def _child(self, path: str, seg: str) -> str | None:
        """The file of module ``seg`` declared in the module at ``path``."""
        if (
            self._crate_root(path) == path
            or path.rpartition("/")[2] == "mod.rs"
        ):
            directory = _dirname(path)
        else:
            directory = path.removesuffix(".rs")
        prefix = f"{directory}/" if directory else ""
        for cand in (f"{prefix}{seg}.rs", f"{prefix}{seg}/mod.rs"):
            if cand in self.paths:
                return cand

        return None

    def _crate_file(self, name: str, importer: str) -> str | None:
        """The root file of the crate ``name``, seen from ``importer``.

        ``Cargo.toml``'s lib root first. Two crates of one name (a real
        one and a lint fixture copy) take the importer's own, else the
        one sole root that doesn't look synthetic
        (``_looks_like_synthetic_crate_root``); with no manifest, the
        directory convention.
        """
        roots = self._libs.get(name)
        if roots:
            if len(roots) == 1:
                return roots[0]
            own = _rust_crate_dir(importer)
            mine = [r for r in roots if _rust_crate_dir(r) == own]
            if len(mine) == 1:
                return mine[0]
            real = [
                r
                for r in roots
                if not _looks_like_synthetic_crate_root(_rust_crate_dir(r))
            ]
            return real[0] if len(real) == 1 else None
        dirs = self._convention.get(name) or []
        base = (
            dirs[0]
            if len(dirs) == 1
            else _prefer_non_synthetic_crate_root(dirs, importer)
            if dirs
            else None
        )
        if base is None:
            return None

        return next(
            (
                f"{base}/{n}"
                for n in _rust_crate_root_index_names(base, self.paths)
                if f"{base}/{n}" in self.paths
            ),
            None,
        )


def _rust_written_calls(fm: FileMap) -> list[RawCall]:
    """One Rust file's calls, each as ``_rust_call_rewritten`` reads it."""
    symbols = {sym.id: sym for sym in fm.symbols}

    return [_rust_call_rewritten(call, symbols) for call in fm.calls]


def _rust_path_entries(
    fm: FileMap, rust_paths: _RustPaths
) -> dict[str, _RustOriginImport]:
    """The ``_RUST_PATH_KEY`` entries of one Rust file's import table:
    each ``Type::name`` path its calls write, with the types the walk
    finds. A path the walk can't place gets no entry."""
    out: dict[str, _RustOriginImport] = {}
    tried: set[str] = set()
    for call in _rust_written_calls(fm):
        receiver = call.receiver
        if not receiver or receiver in tried:
            continue
        if f"{receiver}::" not in (call.text or ""):
            continue
        tried.add(receiver)
        key = _rust_path_key(receiver)
        if not key or _RUST_PATH_KEY + key in out:
            continue
        origins = rust_paths.types_at(fm.path, tuple(key.split("::")))
        if origins:
            out[_RUST_PATH_KEY + key] = _RustOriginImport(
                path=fm.path, name=key, source=key, origins=origins
            )

    return out


_RUST_PRIMITIVES = frozenset(
    {
        "bool",
        "char",
        "str",
        "f32",
        "f64",
        "i8",
        "i16",
        "i32",
        "i64",
        "i128",
        "isize",
        "u8",
        "u16",
        "u32",
        "u64",
        "u128",
        "usize",
    }
)


def _rust_path_head(site: RawCall | RawHeritage) -> str | None:
    """The lowercase head of a call or heritage clause written as a
    path: ``serde_json`` of ``serde_json::from_value(..)``.

    ``None`` for ``crate``/``self``/``super``, for a turbofish
    (``find_method::<T>(..)`` names a function, not a module) and for
    anything not written ``head::..``: a local ``regex.is_match(..)``
    is no path, whatever crate shares its name.
    """
    head = (site.receiver or "").split("::", 1)[0]
    if not (head[:1].islower() and head.isidentifier()):
        return None
    if head in ("crate", "self", "super"):
        return None
    text = (site.text or "").lstrip()
    if not text.startswith(f"{head}::") or text.startswith(f"{head}::<"):
        return None

    return head


def _rust_path_heads(fm: FileMap) -> set[str]:
    """Every ``_rust_path_head`` of one Rust file's calls and heritage
    clauses."""
    return {
        head
        for site in (*_rust_written_calls(fm), *fm.heritage)
        if (head := _rust_path_head(site)) is not None
    }


def _rust_head_entries(
    fm: FileMap,
    tables: dict[str, dict[str, Import]],
    rust_paths: _RustPaths,
    rust_crates: _RustCrates | None,
) -> dict[str, _RustOutsideImport]:
    """A ``_RustOutsideImport`` for each path head of one Rust file
    that names nothing in the repo.

    The file's own ``use`` of an outside crate is already one (see
    ``_imports_by_file``). A head with no binding in the file is
    outside when what binds it through the file's globs is (``use
    super::*`` reaching the parent's ``use ext::v1 as acp``), or when
    nothing in scope binds it and it is a primitive type or names no
    crate and no module (``_RustCrates.outside``). An inline ``mod``,
    a child module or an in-repo binding keeps the head in-repo, and
    nothing is added for it.
    """
    table = tables.get(fm.path, {})
    out: dict[str, _RustOutsideImport] = {}
    for head in sorted(_rust_path_heads(fm)):
        if head in table:
            continue
        where = rust_paths.binder(fm.path, head)
        if where is None:
            continue
        probe = Import(path=fm.path, name=head, source=head)
        if isinstance(where, str):
            found = tables.get(where, {}).get(head)
            if not isinstance(found, _RustOutsideImport):
                continue
            probe = Import(path=found.path, name=head, source=found.source)
        elif not (
            rust_crates.outside(probe)
            if rust_crates is not None
            else head in _RUST_PRIMITIVES
        ):
            continue
        out[_RUST_HEAD_KEY + head] = _RustOutsideImport(
            path=probe.path, name=head, source=probe.source
        )

    return out


_RUST_IN_CRATE_PREFIXES = ("crate::", "super::", "self::")


_RELATIVE_SOURCE_PREFIXES = ("./", "../")


def _rust_std_import(imp: Import) -> bool:
    """Whether ``imp`` is a Rust ``use`` rooted at ``std``/``core``/``alloc``.

    Args:
        imp: An import record; the file's language comes from its path.

    Returns:
        True for a ``use`` in a ``.rs`` file whose source's first ``::``
        segment is one of ``_RUST_STD_NAMESPACE_ROOTS``.
    """
    if not imp.path.endswith(".rs"):
        return False

    return imp.source.split("::", 1)[0] in _RUST_STD_NAMESPACE_ROOTS


def _bare_package_import(imp: Import) -> bool:
    """Whether ``imp`` is a JS/TS import of a one-segment bare specifier.

    ``"vscode"``, ``"react"``, ``"zod"``, ``"node:fs"``: a specifier
    with no slash that is not relative is a package name, the same
    line ``_resolve_import_js`` draws for the module graph. Not
    covered: ``@scope/name`` and anything with a slash, which can be
    a tsconfig path alias (``@core/controller``, ``src/state``) that
    this test has no table for, and ``#name``, a package's own
    ``imports`` map.

    Args:
        imp: An import record; the file's language comes from its path.

    Returns:
        True for such an import in a JS/TS file.
    """
    if not imp.path.endswith(_JS_TS_EXTENSIONS):
        return False
    # Every binding's source carries its imported name as a last
    # segment (``vscode/Uri``); a side-effect import has no name.
    module = imp.source.rsplit("/", 1)[0] if imp.name else imp.source
    return bool(module) and not (
        "/" in module or module.startswith((".", "@", "#"))
    )


def _import_is_in_repo(imp: Import, repo_stems: set[str]) -> bool:
    """Whether an import binding plausibly points into this repo.

    True for a workspace-package import (see ``_WorkspaceImport``), or
    when any segment of the source is a repo file stem -- the original,
    file-shaped test, which a package-shaped specifier can only ever
    pass by coincidence. A dotted filename's stem is never a single
    segment, hence the second, component-wise check (see
    ``_dotted_components``). A Java/Kotlin import is tested by its
    qualified path instead (see ``_jvm_import_keys``), and a one-
    segment bare JS/TS specifier is a package, never a repo file (see
    ``_bare_package_import``). An absolute Python import is tested by
    its first segment against the repo's Python roots
    (``_PY_ROOT_KEY``).
    """
    if isinstance(imp, _WorkspaceImport):
        return True
    if isinstance(
        imp, (_RustOutsideImport, _DanglingImport, _JsOutsideImport)
    ):
        # ``use windows::core::HSTRING;`` passed the stem test because
        # zed has a ``windows.rs``, and ``HSTRING::new(..)`` ran the
        # ladder over every ``new`` in the repo. A Python import of a
        # generated module (``gen_nn_ops``) is the same: nothing in
        # the repo is what it binds.
        return False
    if imp.path.endswith(_PY_EXTENSIONS) and not imp.source.startswith("."):
        # An absolute Python import is in-repo iff its first segment is
        # a module or package the repo has in Python. The any-segment
        # stem test called ``import numpy as np`` in-repo because
        # tensorflow has a ``numpy.cc``, so every ``np.array(..)`` ran
        # the ladder and 5,822 sites landed on the repo's own
        # ``np_array_ops.py::array``.
        return _PY_ROOT_KEY + imp.source.split(".")[0] in repo_stems
    if _bare_package_import(imp):
        # ``import * as vscode from "vscode"`` names an npm package,
        # whatever the repo's files are called. The stem test passed
        # it on cline because of ``webview/src/vscode.ts``, so
        # ``vscode.Uri.file(..)`` reached the sole-candidate rung and
        # landed on a test stub of the VS Code API: 79 wrong caller/
        # callee pairs there, and ``cwd()`` from ``"process"`` bound to
        # a repo method on claude-code. A workspace package is told
        # apart above.
        return False
    if imp.path.endswith(_JVM_EXTENSIONS):
        # A qualified JVM name is a path, not a bag of words: the
        # import is in-repo iff it names a repo file, package or
        # Kotlin top-level member (``_repo_stems``). The stem test
        # called ``import java.util.jar.Manifest`` in-repo because
        # spring-boot has a ``Manifest.java`` of its own, and bound 40
        # ``Manifest`` call sites to the buildpack's class; 4,564 of
        # the repo's 23,528 "in-repo" imports named no repo file.
        return bool(_jvm_import_keys(imp.source) & repo_stems)
    if _rust_std_import(imp):
        # ``use std::path::Path;`` is external by definition, whatever
        # file stems its later segments match. The stem test passed it
        # whenever the repo had a file named like a std module (zed's
        # ``crates/path`` and ``crates/collections``), so ``Path::new``
        # reached gpui's own ``Path.new`` at 1,377 sites and
        # ``HashMap::new()`` was disclosed as ambiguous among every
        # ``new`` in the repo. The full-path form (``std::path::Path::
        # new``) was already external (``_rust_std_namespace_root_
        # path``); this is the same call through a ``use``.
        return False
    if imp.source.startswith(_RUST_IN_CRATE_PREFIXES):
        # ``use crate::{AgentTool};`` is in-repo by definition, whatever
        # the file stems say. The stem test fails it whenever the crate
        # root merely *re-exports* the name (``pub use thread::*;``):
        # ``_import_segments`` drops ``crate`` itself, leaving only
        # ``AgentTool``, which is no file's stem. 218 of zed's 2,503
        # ``heritage_external`` entries named an in-repo trait this way,
        # and ``query subtypes AgentTool`` showed 11 of 35 implementors
        # with no hint that 24 were missing. A file reaching the same
        # trait through a glob resolved fine, which was the tell.
        return True
    if imp.source.startswith(_RELATIVE_SOURCE_PREFIXES):
        # ``import { run } from "./index"`` / ``from "."`` / ``from
        # ".."``: a relative specifier is in-repo by definition, and the
        # stem test can't see it. An index file's matching stem is its
        # *directory* name (``acp`` for ``acp/index.ts``, see
        # ``_repo_stem``), which ``./index`` and ``.`` never spell, so
        # the binding looked external and ``_shadowed_by_external_
        # import`` threw the call to noise. Recording ``await
        # import("./index")`` as an import cost cline 9 correct
        # test-to-module call edges until this was fixed.
        return True
    if _import_segments(imp.source) & repo_stems:
        return True
    return bool(_dotted_components(imp.source) & repo_stems)


def _workspace_narrowed(
    call: _Referable,
    candidates: list[Symbol],
    file_imports: dict[str, Import],
) -> tuple[list[Symbol], bool]:
    """Narrow ``candidates`` to the workspace package the name came from.

    Only the call's *own name* binding is used (``import { X } from
    "@scope/pkg"`` then ``X(...)`` / ``implements X``). A receiver
    binding (``Ns.fn()``) is deliberately not: ``Ns`` is routinely a
    namespace one package re-exports from another, where the imported
    package's directory says nothing about where ``fn`` lives.

    Within the package, exported candidates are preferred -- a name
    importable from outside the package is by definition exported, so
    a same-named private helper or method is not the target.

    Zero in-package candidates means a cross-package re-export (the
    name is defined elsewhere and re-exported through this package's
    barrel): that is *no* evidence, not negative evidence, so the
    candidate list is returned untouched.

    Returns:
        ``(candidates, narrowed)`` -- ``narrowed`` is True only when
        the returned list is a strict in-package subset.
    """
    imp = file_imports.get(call.name)
    if not isinstance(imp, _WorkspaceImport):
        return candidates, False
    prefix = f"{imp.package_dir}/" if imp.package_dir else ""
    inside = [c for c in candidates if c.path.startswith(prefix)]
    if not inside:
        return candidates, False
    exported = [c for c in inside if c.exported]
    return (exported or inside), True


def _rust_own_crate_narrowed(
    call: _Referable,
    candidates: list[Symbol],
    file_imports: dict[str, Import],
) -> tuple[list[Symbol], bool]:
    """Narrow to the importing file's own crate for a ``crate::`` import.

    The Rust counterpart of ``_workspace_narrowed``. ``use crate::Foo;``
    says ``Foo`` is reachable from *this* crate's root, so when the
    repo has two ``Foo``s, the one inside this crate is the one meant
    (on zed, ``Foo::build()`` landed on an
    unrelated crate's ``Foo.build``, a crate that isn't even a
    dependency). Checked for the call's own name and for its
    receiver's leading segment.

    Zero in-crate candidates is the common, legitimate case of a crate
    root re-exporting another crate's type (``editor``: ``pub use
    multi_buffer::MultiBuffer;``), so it is no evidence and the list is
    returned untouched.
    """
    # A bare call's own name is the imported binding. With a receiver,
    # the name is a member *of that receiver* and an import of the same
    # word is a coincidence: ``proto::view::Variant::Editor(..)`` is not
    # the ``Editor`` this file imported from ``crate::``.
    # ``RawRef`` carries neither ``receiver`` nor ``text``.
    receiver = getattr(call, "receiver", None)
    text = getattr(call, "text", "") or ""
    names = [] if receiver else [call.name]
    if receiver and text == f"{receiver}::{call.name}":
        # Only a pure ``Type::name`` path. For a chained receiver
        # (``Store::global(cx).read(cx)``) the import says where
        # ``Store`` lives, which is nothing about ``read``: live-testing
        # on zed had that landing on the crate's one free ``fn read``.
        names.append(_PATH_SPLIT.split(receiver)[0])
    # ``crate::point(..)`` spells the crate root out at the call site
    # itself: no import needed to know it means this crate.
    literal = text.startswith(_RUST_IN_CRATE_PREFIXES)
    if not literal and not any(
        (imp := file_imports.get(n)) is not None
        and imp.source.startswith(_RUST_IN_CRATE_PREFIXES)
        for n in names
    ):
        return candidates, False
    own = _rust_crate_dir(call.path)
    inside = [c for c in candidates if _rust_crate_dir(c.path) == own]
    if not inside or len(inside) == len(candidates):
        return candidates, False
    return inside, True


def _python_star_entries(fm: FileMap) -> dict[str, Import]:
    """A Python file's star imports, keyed under ``_PY_STAR_KEY``; none
    for any other file."""
    if not fm.path.endswith(_PY_EXTENSIONS):
        return {}

    return {
        _PY_STAR_KEY + imp.source: imp for imp in fm.imports if imp.name == "*"
    }


def _imports_by_file(
    files: list[FileMap],
    workspace_pkgs: dict[str, str] | None = None,
    lookup: _OriginLookup | None = None,
    rust_crates: _RustCrates | None = None,
    python_modules: _PythonModules | None = None,
    rust_paths: _RustPaths | None = None,
) -> dict[str, dict[str, Import]]:
    """Map file path → local name → import record.

    ``workspace_pkgs`` (see ``load_workspace_packages``), when given,
    upgrades every JS/TS binding that names a workspace package to a
    ``_WorkspaceImport``. ``lookup``, when given, attaches to every
    JS/TS binding the symbols its specifier resolves to (see
    ``_OriginLookup``). ``rust_crates``, when given, turns every Rust
    ``use`` of an outside crate into a ``_RustOutsideImport``.
    ``python_modules``, when given, turns every Python import of a
    module the repo doesn't have into a ``_DanglingImport``.
    ``rust_paths``, when given, adds each Rust file's walked type paths
    (``_rust_path_entries``) and its path heads that name nothing in
    the repo (``_rust_head_entries``). With none of them, every record
    is left as-is.

    A Python or Rust glob binds no name, so it stays out of the name
    table; a Python one is kept under ``_PY_STAR_KEY``.
    """
    out: dict[str, dict[str, Import]] = {}
    for fm in files:
        table = out.setdefault(fm.path, {})
        used = _member_names(fm) if lookup is not None else {}
        python = fm.path.endswith(_PY_EXTENSIONS)
        rust = fm.path.endswith(".rs")
        table.update(_python_star_entries(fm))
        for imp in fm.imports:
            if imp.name in table or ((python or rust) and imp.name == "*"):
                continue
            if (
                python
                and python_modules is not None
                and python_modules.dangling(imp)
            ):
                table[imp.name] = _DanglingImport(
                    path=imp.path, name=imp.name, source=imp.source
                )
                continue
            origins: tuple[Symbol, ...] = ()
            members: dict[str, tuple[Symbol, ...]] = {}
            if lookup is not None:
                origins = lookup.origins(imp)
                for name in sorted(used.get(imp.name, ())):
                    found = lookup.members(imp, name)
                    if found:
                        members[name] = found
            if (
                rust_crates is not None
                and imp.path.endswith(".rs")
                and not imp.source.startswith(_RUST_IN_CRATE_PREFIXES)
                and rust_crates.outside(imp)
            ):
                table[imp.name] = _RustOutsideImport(
                    path=imp.path, name=imp.name, source=imp.source
                )
                continue
            table[imp.name] = _js_outside_tagged(
                _workspace_tagged(imp, workspace_pkgs, origins, members),
                lookup,
            )
    if rust_paths is not None:
        _add_rust_path_entries(files, out, rust_paths, rust_crates)

    return out


def _js_outside_tagged(imp: Import, lookup: _OriginLookup | None) -> Import:
    """``imp``, as a ``_JsOutsideImport`` when ``_js_outside_import``
    holds for it."""
    if lookup is None or not _js_outside_import(imp, lookup):
        return imp

    return _JsOutsideImport(path=imp.path, name=imp.name, source=imp.source)


def _js_outside_import(imp: Import, lookup: _OriginLookup) -> bool:
    """Whether a JS/TS binding's specifier is surely outside the repo.

    The stem test reads ``import { context } from "@opentelemetry/api"``
    as in-repo whenever some repo file is named ``api``, and the
    sole-candidate rung then binds ``context.active()`` to the repo's
    one ``active``. A non-relative specifier the module graph can't
    reach is an npm package, unless a tsconfig/jsconfig ``paths`` key
    (from any config, including ones dekko doesn't resolve aliases
    from) could name it, or it is shaped like an alias declared
    outside tsconfig (``~``, ``#``, ``@/``): those keep the stem test.

    Args:
        imp: The binding, already tagged by ``_workspace_tagged``.
        lookup: The repo's origin lookup.

    Returns:
        True when ``imp`` names nothing the repo could hold.
    """
    prefixes = lookup.ctx.ts_alias_prefixes
    if (
        prefixes is None
        or not imp.name
        or not imp.path.endswith(_JS_TS_EXTENSIONS)
        or isinstance(imp, _OriginImport)
    ):
        return False
    # A binding's source carries its imported name as a last segment.
    module = imp.source.rsplit("/", 1)[0]
    if not module or module.startswith((".", "~", "#", "@/")):
        return False
    if any(module == a or module.startswith(a + "/") for a in prefixes):
        return False

    return lookup.file_of(imp.path, module) is None


def _add_rust_path_entries(
    files: list[FileMap],
    tables: dict[str, dict[str, Import]],
    rust_paths: _RustPaths,
    rust_crates: _RustCrates | None,
) -> None:
    """Add every Rust file's ``_rust_path_entries`` and
    ``_rust_head_entries`` to its table.

    A pass of its own, after every table is built: a head bound
    through a glob is looked up in the table of the file that binds
    it.
    """
    rust = [fm for fm in files if fm.path.endswith(".rs")]
    heads = {
        fm.path: _rust_head_entries(fm, tables, rust_paths, rust_crates)
        for fm in rust
    }
    for fm in rust:
        tables[fm.path].update(_rust_path_entries(fm, rust_paths))
        tables[fm.path].update(heads[fm.path])


def _member_names(fm: FileMap) -> dict[str, set[str]]:
    """Receiver head → the names a JS/TS file uses on it.

    ``LlmsModels.registerProvider(..)`` gives ``{"LlmsModels":
    {"registerProvider"}}``. Read off the calls and heritage clauses,
    the two usage kinds that carry a receiver.

    Args:
        fm: One extracted file.

    Returns:
        Empty for a non-JS/TS file.
    """
    used: dict[str, set[str]] = {}
    if not fm.path.endswith(_JS_TS_EXTENSIONS):
        return used
    for site in (*fm.calls, *fm.heritage):
        if site.receiver:
            head = _PATH_SPLIT.split(site.receiver)[0]
            used.setdefault(head, set()).add(site.name)

    return used


def _build_adjacency(graph: CallGraph) -> None:
    """Fill ``calls_out`` / ``calls_in`` from the edge list."""
    for edge in graph.edges:
        graph.calls_out.setdefault(edge.caller, []).append(edge.callee)
        graph.calls_in.setdefault(edge.callee, []).append(edge.caller)
    for table in (graph.calls_out, graph.calls_in):
        for key in table:
            table[key] = sorted(set(table[key]))


# ---------------------------------------------------------------------
# Module-level dependency graph (``dekko deps``)
#
# A structurally different resolution problem from everything above:
# every ladder step in this file resolves a bare *name* (a call,
# reference, or heritage clause) against repo-wide symbol candidates.
# An import source string names a *module/file*, not a symbol — there
# is no "same-file"/"typed-parameter"/"receiver-type" candidate ladder
# to run, since a source string built from dots/slashes either maps to
# exactly one real file once resolved, or it doesn't (see each
# per-language resolver's own docstring for its construction rule).
# ``resolve_imports`` is therefore its own self-contained pass, not a
# thin wrapper around ``_pick_candidate``.


@dataclass(frozen=True)
class _ImportResolveContext:
    """Precomputed, read-only lookup structures for import resolution.

    Built once per ``resolve_imports`` call (O(files)) and shared
    read-only across every import in the repo, so no per-language
    resolver ever re-scans the full file list — every lookup below is
    O(1) or bounded by a file's own path depth, never O(files) per
    import (see ``resolve_imports``'s own docstring for why this
    matters at scale).

    Attributes:
        paths: Every file path known to the map, for direct membership
            checks.
        py_package_roots: Top-level Python package name (the basename
            of a directory containing ``__init__.py`` whose own parent
            does not) → the directory path(s) with that basename. Used
            to resolve absolute (non-relative) Python imports against
            the repo's real package layout, wherever that layout lives
            (``src/pkg/...``, ``pkg/...``, ...) rather than assuming
            packages sit directly at the repo root.
        java_suffix_index: Path suffix (with any of the well-known
            Maven/Gradle source-root prefixes stripped, plus the raw
            path itself) → matching real ``.java``/``.kt`` file
            path(s). Lets ``import com.foo.Bar;`` resolve against
            ``src/main/java/com/foo/Bar.java``-style layouts without
            hardcoding one specific root.
        kotlin_package_members: ``(package directory, name)`` → the
            Kotlin file(s) defining that top-level function or
            property (see ``_kotlin_package_members``).
        cpp_basename_index: C/C++ header/source basename → matching
            real path(s), scoped to C/C++-shaped extensions only (a
            same-named Python/JS file must never satisfy a ``#include``
            filename search).
        crate_roots: Rust workspace-member crate name → every matching
            crate root directory (its ``src/``), for every crate this
            repo's convention-based detection can find (see
            ``_rust_crate_roots_index_all``). Lets a bare, non-``crate``/
            ``self``/``super`` ``use`` path be recognized as a
            cross-crate, in-workspace import rather than assumed
            external by default. Collision-aware: a crate
            name matching two or more directories (e.g. a real crate
            plus a same-named test-fixture/vendor stand-in) keeps every
            match here rather than picking one, so
            ``_resolve_import_rust`` can apply the same synthetic-crate
            tiebreak that already applies to heritage resolution
            instead of silently guessing.
        ts_path_aliases: Each discovered ``tsconfig.json``/
            ``jsconfig.json``'s own directory (its scope) → the
            resolved ``_TsConfigAliasTable`` (``baseUrl``/``paths``,
            with its own ``extends`` chain already merged in) that
            governs JS/TS/TSX files under that directory. Empty when
            ``resolve_imports`` was called with no ``root`` (see its
            docstring) — every existing in-memory-``FileMap`` caller
            keeps today's "bare specifier is always external" behavior
            for ``_resolve_import_js`` exactly, since this dict never
            gets populated without a real filesystem root to search.
        ts_alias_prefixes: Every ``compilerOptions.paths`` key, ``*``
            and trailing ``/`` stripped, from any ``tsconfig*.json`` or
            ``jsconfig*.json`` in the repo (see ``_ts_alias_prefixes``).
            ``None`` without a root.
        workspace_manifests: JS/TS workspace package name → its
            directory and parsed ``package.json`` (see
            ``_load_workspace_manifests``), so a bare ``@scope/pkg``
            specifier resolves to that package's source entry file
            instead of reading as an npm dependency. Empty without a
            root or without declared workspaces.
    """

    paths: frozenset[str]
    py_package_roots: dict[str, list[str]] = field(default_factory=dict)
    java_suffix_index: dict[str, list[str]] = field(default_factory=dict)
    kotlin_package_members: dict[tuple[str, str], list[str]] = field(
        default_factory=dict
    )
    cpp_basename_index: dict[str, list[str]] = field(default_factory=dict)
    crate_roots: dict[str, list[str]] = field(default_factory=dict)
    workspace_manifests: dict[str, "_WorkspaceManifest"] = field(
        default_factory=dict
    )
    ts_path_aliases: dict[str, "_TsConfigAliasTable"] = field(
        default_factory=dict
    )
    ts_alias_prefixes: frozenset[str] | None = None


def _dirname(path: str) -> str:
    """Repo-relative parent directory of ``path`` (``""`` at the root)."""
    head, _, _ = path.rpartition("/")
    return head


def _ancestor_dir(path: str, levels: int) -> str:
    """Walk ``levels`` directories up from ``path`` (clamped at root)."""
    if levels <= 0 or not path:
        return path
    parts = path.split("/")
    if levels >= len(parts):
        return ""
    return "/".join(parts[:-levels])


def _first_match(paths: frozenset[str], candidates: list[str]) -> str | None:
    """First of ``candidates`` that names a real file, else ``None``."""
    for c in candidates:
        if c in paths:
            return c
    return None


def _dir_module_candidates(
    base_dir: str,
    parts: list[str],
    file_ext: str,
    index_names: tuple[str, ...],
) -> list[str]:
    """File-path candidates for ``parts`` as a module path under
    ``base_dir``, in a directory-per-package language (Python/Rust).

    ``parts`` is treated as fully naming a module: either a leaf file
    (``base_dir/parts/joined.ext``) or a package/sub-module directory
    (``base_dir/parts/joined/<one of index_names>``). With ``parts``
    empty, only the package-index form is meaningful (there is no
    bare-file candidate for "the current directory itself").
    ``index_names`` takes more than one entry only for Rust's crate
    root, whose own index file is ``lib.rs``/``main.rs`` rather than
    the ordinary ``mod.rs`` every other package directory uses.

    Args:
        base_dir: Directory the module path is rooted at (``""`` for
            the repo root).
        parts: Dotted/``::``-separated path segments, already split.
        file_ext: Leaf-module file extension (``.py``, ``.rs``).
        index_names: Package-index filename(s) to try, in order
            (``("__init__.py",)``, ``("mod.rs",)``, or
            ``("lib.rs", "main.rs")`` for a Rust crate root).

    Returns:
        Candidate repo-relative paths, most-specific first.
    """
    if not parts:
        return [
            f"{base_dir}/{name}" if base_dir else name for name in index_names
        ]
    joined = "/".join(parts)
    base = f"{base_dir}/{joined}" if base_dir else joined
    return [f"{base}{file_ext}"] + [f"{base}/{name}" for name in index_names]


def _resolve_two_candidate_lists(
    paths: frozenset[str], full: list[str], dropped_last: list[str] | None
) -> str | None:
    """Pick between "last segment is a submodule" vs. "last segment is
    a symbol inside the parent module" — the ambiguity every dotted/
    ``::``-path import source shares (see ``_resolve_import_python``'s
    docstring for why this ambiguity exists at all).

    ``full`` (the submodule reading) always wins when it matches a
    real file: if ``pkg/sub/mod.py`` genuinely exists, ``from pkg.sub
    import mod`` names that real submodule, full stop — real Python
    import semantics have no actual ambiguity here, regardless of
    whether ``pkg/sub/__init__.py`` also happens to exist (it almost
    always does, for any properly laid-out package, which would make
    "both readings match a real file" fire on virtually every import
    if treated as a coin-flip ambiguity instead of a strict fallback).
    ``dropped_last`` is only consulted when ``full`` matches nothing.

    Args:
        paths: Every known file path.
        full: Candidates treating every segment as part of the module
            path (the "last segment is itself a submodule" reading),
            tried first.
        dropped_last: Candidates with the last segment dropped (the
            "last segment is a symbol imported from the parent module"
            reading), tried only when ``full`` finds nothing; ``None``
            when that reading doesn't apply.

    Returns:
        The resolved path, or ``None`` when neither reading matches a
        real file.
    """
    match = _first_match(paths, full)
    if match is not None:
        return match
    if dropped_last is not None:
        return _first_match(paths, dropped_last)
    return None


def _resolve_import_python(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a Python import source to a repo file.

    ``Import.source`` for a Python ``from`` import is ``"{base}{sep}
    {imported_name}"`` (see ``extractor._imports_python``) — the
    *imported name* is always appended to the module path, whether
    that name is itself a submodule (``from . import sibling``) or a
    plain symbol defined inside the named module (``from .mod import
    Foo``). Static text alone can't tell those two shapes apart (this
    is the real gap in the ideation doc's "source is already the
    resolved module path" assumption — even the corrected design
    doc's own worked example undercounts it), so every segment split
    is tried both ways via ``_resolve_two_candidate_lists``: the full
    dotted path as a submodule, and the path with its last segment
    dropped (the parent module) plus that segment treated as a symbol
    living inside it. A plain ``import a.b.c`` has no such ambiguity
    (every segment is definitely a module-path segment), but since
    ``Import`` doesn't record which of the two statement shapes
    produced a given record, the same two-reading check is applied
    uniformly — the "submodule" reading is tried first and is the one
    that matches for ``import`` statements in practice.

    Relative imports (leading dots) resolve against the importer's own
    directory, walking up one level per dot beyond the first. Absolute
    imports are only attempted when the first dotted segment names a
    real top-level package in this repo (a directory with its own
    ``__init__.py`` whose parent isn't itself a package) — found via
    ``ctx.py_package_roots``, which is layout-agnostic (works for a
    package sitting at the repo root or nested under ``src/``), unlike
    a literal repo-root-only check.
    """
    source = imp.source
    ndots = len(source) - len(source.lstrip("."))
    rest = source[ndots:]
    parts = rest.split(".") if rest else []

    if ndots:
        base_dir = _ancestor_dir(_dirname(importer_path), ndots - 1)
    else:
        if not parts:
            return None
        roots = ctx.py_package_roots.get(parts[0], [])
        if len(roots) != 1:
            return None
        base_dir = roots[0]
        parts = parts[1:]
        if not parts:
            return None

    full = _dir_module_candidates(base_dir, parts, ".py", ("__init__.py",))
    dropped = (
        _dir_module_candidates(base_dir, parts[:-1], ".py", ("__init__.py",))
        if parts
        else None
    )
    return _resolve_two_candidate_lists(ctx.paths, full, dropped)


_JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx")

# Only the canonical basenames are discovered for v1 -- a repo whose
# real ``paths`` config lives only in a non-canonically-named variant
# (``tsconfig.build.json``, TS "solution style" ``references``) keeps
# today's external-by-default behavior for those aliases.
_TSCONFIG_BASENAMES = frozenset({"tsconfig.json", "jsconfig.json"})

# Bounded recursion depth for an ``extends`` chain, paired with a
# visited-set cycle guard (``_merge_tsconfig_scope``) -- a malformed
# config chain must degrade to "no inherited paths", never hang or
# blow the recursion limit.
_TSCONFIG_EXTENDS_DEPTH_CAP = 5


@dataclass(frozen=True)
class _TsConfigAliasTable:
    """One ``tsconfig.json``/``jsconfig.json`` scope's resolved
    ``baseUrl``/``paths``, its own ``extends`` chain already merged in.

    Attributes:
        base_dir: ``compilerOptions.baseUrl``, resolved to a
            repo-relative path. Alias targets in ``paths`` are joined
            against this, mirroring ``_resolve_import_js``'s own
            relative-import ``base_dir``-joining idiom rather than a
            new path-joining convention.
        paths: ``compilerOptions.paths``, as ``(pattern, targets)``
            pairs in declaration order -- order matters, since a JS
            import matches the *first* pattern that fits, not the most
            specific one (this follows tsc's actual documented
            first-declared-pattern-wins behavior, not
            longest-prefix-wins).
    """

    base_dir: str
    paths: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _strip_jsonc_comments(text: str) -> str:
    """Strip ``//`` and ``/* */`` comments from JSONC text.

    String-boundary-aware: a scanner state tracks whether the cursor is
    currently inside a ``"..."`` string literal (respecting ``\\"``
    escapes), so a ``//`` or ``/*`` occurring *inside* a string value
    (a URL, a path containing ``//``) is never mistaken for a comment
    start -- the one failure mode a naive regex-based stripper would
    get wrong on a real-world config. A block comment is replaced with
    a single space (not deleted outright) so two tokens separated only
    by ``/* ... */`` don't get accidentally joined; a line comment is
    dropped along with its trailing newline-less remainder, leaving the
    line break itself intact so line numbers in a ``json.loads`` error
    (for a config that's still malformed after stripping) stay useful.

    Trailing commas are a separate, later pass
    (``_strip_trailing_commas``) -- kept apart so each pass has one
    job, per this module's own single-responsibility convention.

    Args:
        text: Raw ``tsconfig.json``/``jsconfig.json`` file contents.

    Returns:
        ``text`` with every comment removed, ready for
        ``_strip_trailing_commas`` and then ``json.loads``.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """Drop a trailing comma right before a closing ``}``/``]``.

    Runs after ``_strip_jsonc_comments``, so only whitespace (never a
    comment) can separate the comma from its closer. Kept
    string-boundary-aware for the same reason ``_strip_jsonc_comments``
    is -- a naive ``re.sub(r",(\\s*[}\\]])", ...)`` would also fire on
    a literal ``",}"``-shaped substring inside a JSON string *value*
    (unlikely in a tsconfig path string, but not a risk worth taking
    for a hand-rolled parser this module leans on for a "skip rather
    than guess" discipline elsewhere).

    Args:
        text: JSONC text with comments already stripped.

    Returns:
        ``text`` with every trailing comma removed, safe to hand to
        ``json.loads``.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _read_jsonc_config(root: Path, rel: str) -> dict | None:
    """Read and parse one JSONC config file, or ``None`` on any
    failure.

    Never raises -- an unreadable file, a parse failure even after
    comment/trailing-comma stripping, or a non-object top level all
    cause this one config to be silently skipped (matching this
    module's "skip rather than guess" discipline): one broken
    ``tsconfig.json`` in a monorepo must not take down ``dekko map``.

    Args:
        root: Repository root.
        rel: Repo-relative path to the config file.

    Returns:
        The parsed top-level object, or ``None``.
    """
    try:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        data = json.loads(_strip_trailing_commas(_strip_jsonc_comments(text)))
    except (json.JSONDecodeError, RecursionError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _normalize_ts_paths(
    paths_raw: object,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``compilerOptions.paths`` (a JSON object) → declaration-ordered
    ``(pattern, targets)`` pairs, malformed entries dropped rather than
    raising.
    """
    if not isinstance(paths_raw, dict):
        return ()
    out: list[tuple[str, tuple[str, ...]]] = []
    for pattern, targets in paths_raw.items():
        if not isinstance(pattern, str) or not isinstance(targets, list):
            continue
        cleaned = tuple(t for t in targets if isinstance(t, str))
        if cleaned:
            out.append((pattern, cleaned))
    return tuple(out)


def _resolve_ts_extends_target(
    config_rel: str, extends_spec: str
) -> str | None:
    """Repo-relative path an ``extends`` entry names, or ``None``.

    Only a repo-relative ``extends`` value (``"./..."``/``"../..."``)
    is followed -- an ``extends`` target that would resolve through
    ``node_modules`` package resolution (e.g. ``"@tsconfig/node18/
    tsconfig.json"``) is a real, common convention this module doesn't
    attempt to resolve (out of scope: no package resolution), and is
    silently skipped, contributing nothing to the merge.

    Args:
        config_rel: Repo-relative path of the config declaring
            ``extends``.
        extends_spec: One raw ``extends`` string value.

    Returns:
        The resolved repo-relative config path (``.json`` appended when
        missing, matching tsc's own extension-inference), or ``None``
        when ``extends_spec`` isn't repo-relative.
    """
    if not (extends_spec.startswith("./") or extends_spec.startswith("../")):
        return None
    config_dir = _dirname(config_rel)
    joined = posixpath.normpath(
        f"{config_dir}/{extends_spec}" if config_dir else extends_spec
    )
    if not joined.endswith(".json"):
        joined = f"{joined}.json"
    return joined


_TsPathsOrNone = tuple[tuple[str, tuple[str, ...]], ...] | None


def _inherited_tsconfig_scope(
    root: Path, raw: dict, rel: str, depth: int, visited: frozenset[str]
) -> tuple[str | None, _TsPathsOrNone]:
    """Merge every ``extends`` target of one config, in array order.

    Split out of ``_merge_tsconfig_scope`` to keep that function's own
    branch count under this project's complexity cap -- a later
    ``extends`` array entry overriding an earlier one's contribution
    mirrors ``tsc``'s own last-wins merge order for multiple base
    configs (TS 5+ array ``extends``).

    Args:
        root: Repository root.
        raw: This config's already-parsed top-level object.
        rel: Repo-relative path of the config declaring ``extends``.
        depth: This config's own recursion depth (its targets recurse
            at ``depth + 1``).
        visited: Config paths already visited in this chain.

    Returns:
        ``(base_dir, paths)`` inherited from the ``extends`` chain,
        either ``None`` when nothing in the chain declares one.
    """
    inherited_base_dir: str | None = None
    inherited_paths: _TsPathsOrNone = None
    extends = raw.get("extends")
    extends_specs = (
        extends
        if isinstance(extends, list)
        else [extends]
        if isinstance(extends, str)
        else []
    )
    for spec in extends_specs:
        if not isinstance(spec, str):
            continue
        target = _resolve_ts_extends_target(rel, spec)
        if target is None:
            continue
        parent_base, parent_paths = _merge_tsconfig_scope(
            root, target, depth + 1, visited
        )
        if parent_base is not None:
            inherited_base_dir = parent_base
        if parent_paths is not None:
            inherited_paths = parent_paths
    return inherited_base_dir, inherited_paths


def _own_tsconfig_scope(
    raw: dict, config_dir: str
) -> tuple[str | None, _TsPathsOrNone]:
    """This config's *own* (non-inherited) ``baseUrl``/``paths``.

    Args:
        raw: This config's already-parsed top-level object.
        config_dir: This config's own repo-relative directory, for
            resolving a relative ``baseUrl`` against.

    Returns:
        ``(base_dir, paths)`` — ``base_dir`` is ``None`` when this
        config declares no ``baseUrl`` of its own; ``paths`` is
        ``None`` when this config's ``compilerOptions`` has no
        ``paths`` key at all (as opposed to an empty ``paths: {}``,
        which is a real declaration that must still replace an
        inherited table — see ``_merge_tsconfig_scope``).
    """
    compiler_options = raw.get("compilerOptions")
    if not isinstance(compiler_options, dict):
        return None, None
    base_dir = None
    base_url_raw = compiler_options.get("baseUrl")
    if isinstance(base_url_raw, str):
        joined = posixpath.normpath(
            f"{config_dir}/{base_url_raw}" if config_dir else base_url_raw
        )
        base_dir = "" if joined == "." else joined
    paths = (
        _normalize_ts_paths(compiler_options.get("paths"))
        if "paths" in compiler_options
        else None
    )
    return base_dir, paths


def _merge_tsconfig_scope(
    root: Path, rel: str, depth: int, visited: frozenset[str]
) -> tuple[str | None, _TsPathsOrNone]:
    """Resolve one config's own ``baseUrl``/``paths``, with its
    ``extends`` chain (if any) merged in first.

    Recurses into each ``extends`` target before reading this config's
    own ``compilerOptions``, per real tsc merge semantics: ``paths``
    inherits whole-key-replaces (a config that declares
    ``compilerOptions.paths`` at all replaces the parent's ``paths``
    entirely, never merged per-alias) and ``baseUrl`` inherits only
    when this config doesn't declare its own. A depth cap plus a
    visited-set cycle guard means a malformed chain (an ``extends``
    cycle, a chain deeper than realistic) degrades to "no inherited
    paths" rather than recursing forever.

    Args:
        root: Repository root.
        rel: Repo-relative path of the config to resolve.
        depth: Current recursion depth (0 at the entry point).
        visited: Config paths already visited in this chain, for the
            cycle guard.

    Returns:
        ``(base_dir, paths)`` -- either may be ``None`` when neither
        this config nor its ``extends`` chain declares one.
        ``base_dir`` is *not* defaulted here (see
        ``_load_tsconfig_alias_tables`` for the "." default, applied
        once at the scope's own leaf level).
    """
    if rel in visited or depth > _TSCONFIG_EXTENDS_DEPTH_CAP:
        return None, None
    raw = _read_jsonc_config(root, rel)
    if raw is None:
        return None, None
    visited = visited | {rel}

    inherited_base_dir, inherited_paths = _inherited_tsconfig_scope(
        root, raw, rel, depth, visited
    )
    own_base_dir, own_paths = _own_tsconfig_scope(raw, _dirname(rel))

    base_dir = own_base_dir if own_base_dir is not None else inherited_base_dir
    paths = own_paths if own_paths is not None else inherited_paths
    return base_dir, paths


def _load_tsconfig_alias_tables(root: Path) -> dict[str, _TsConfigAliasTable]:
    """Discover and parse every ``tsconfig.json``/``jsconfig.json`` in
    the repo into a per-directory alias table, each config's own
    ``extends`` chain already merged in.

    Discovery reuses ``walker.find_config_files`` (the same
    exclude-aware enumeration ``discover()`` uses for source files), so
    a ``node_modules/some-pkg/tsconfig.json`` decoy is excluded the
    same way any other vendored file already is. A config that
    resolves to no ``paths`` anywhere in its own ``extends`` chain
    contributes nothing (no entry in the returned dict) -- there is
    nothing for ``_nearest_ts_config_scope`` to usefully find there.

    Args:
        root: Repository root.

    Returns:
        Each discovered config's own directory (``""`` for a
        repo-root ``tsconfig.json``) → its resolved
        ``_TsConfigAliasTable``.
    """
    tables: dict[str, _TsConfigAliasTable] = {}
    for rel in walker.find_config_files(root, _TSCONFIG_BASENAMES):
        base_dir, paths = _merge_tsconfig_scope(root, rel, 0, frozenset())
        if not paths:
            continue
        config_dir = _dirname(rel)
        if base_dir is None:
            base_dir = config_dir
        tables[config_dir] = _TsConfigAliasTable(
            base_dir=base_dir, paths=paths
        )
    return tables


_TS_CONFIG_PATTERNS = ("tsconfig*.json", "jsconfig*.json")


def _ts_alias_prefixes(root: Path) -> frozenset[str]:
    """Every ``paths`` key any tsconfig/jsconfig in the repo declares.

    Read from every config file, not only the canonical basenames
    ``_load_tsconfig_alias_tables`` resolves aliases from: a solution
    ``tsconfig.json`` can leave its ``paths`` to a referenced
    ``tsconfig.app.json``, and an import through such an alias must
    not be read as an npm package.

    Args:
        root: Repository root.

    Returns:
        Each key with its ``*`` wildcard and trailing ``/`` removed.
    """
    out: set[str] = set()
    for rel in walker.find_config_files(
        root, frozenset(), _TS_CONFIG_PATTERNS
    ):
        raw = _read_jsonc_config(root, rel)
        options = raw.get("compilerOptions") if raw else None
        paths = options.get("paths") if isinstance(options, dict) else None
        if isinstance(paths, dict):
            out.update(str(key).rstrip("*").rstrip("/") for key in paths)
    out.discard("")
    return frozenset(out)


def _nearest_ts_config_scope(
    importer_path: str, ts_path_aliases: dict[str, _TsConfigAliasTable]
) -> _TsConfigAliasTable | None:
    """Deepest ``ts_path_aliases`` scope governing ``importer_path``.

    Walks from the importer's own directory upward (the same
    repeated-ancestor-directory-walk shape ``_rust_crate_root`` already
    uses for its own nearest-scope lookup, applied here to
    ``ts_path_aliases``'s directory keys instead of crate-root
    markers), so a monorepo's per-package ``tsconfig.json`` takes
    priority over a root-level one for files under that package --
    matching real ``tsc`` resolution order.

    Args:
        importer_path: Repo-relative path of the importing file.
        ts_path_aliases: Every discovered scope, keyed by its own
            directory.

    Returns:
        The nearest governing ``_TsConfigAliasTable``, or ``None`` when
        no config governs this file at all.
    """
    if not ts_path_aliases:
        return None
    d = _dirname(importer_path)
    while True:
        table = ts_path_aliases.get(d)
        if table is not None:
            return table
        if not d:
            return None
        d = _dirname(d)


def _match_ts_path_pattern(module_source: str, pattern: str) -> str | None:
    """Match ``module_source`` against one ``paths`` key.

    Args:
        module_source: The bare import specifier being resolved.
        pattern: One ``compilerOptions.paths`` key -- either a literal
            string, or a string with at most one ``*`` wildcard (per
            the TS spec).

    Returns:
        The wildcard capture (the substring matched by ``*``) for a
        wildcard pattern, ``""`` for a non-wildcard exact match, or
        ``None`` when ``pattern`` doesn't apply to ``module_source``.
    """
    if "*" not in pattern:
        return "" if module_source == pattern else None
    prefix, _, suffix = pattern.partition("*")
    if not (
        module_source.startswith(prefix) and module_source.endswith(suffix)
    ):
        return None
    if len(module_source) < len(prefix) + len(suffix):
        return None
    return module_source[len(prefix) : len(module_source) - len(suffix)]


def _js_module_candidates(joined: str) -> list[str]:
    """Extension/index-file candidate ladder for a resolved JS/TS
    module path.

    Shared by relative-import resolution (``_resolve_import_js``) and
    tsconfig path-alias resolution (``_resolve_ts_path_alias``) so both
    apply the exact same NodeNext/ESM specifier-extension-stripping
    second pass, rather than a second, parallel candidate-generation
    implementation.

    Args:
        joined: A resolved, ``posixpath.normpath``-clean module path
            with no extension guaranteed yet.

    Returns:
        Candidate repo-relative paths, most-specific (as written)
        first.
    """
    candidates = [joined]
    candidates += [f"{joined}{ext}" for ext in _JS_EXTENSIONS]
    candidates += [f"{joined}/index{ext}" for ext in _JS_EXTENSIONS]
    # NodeNext/ESM-style TypeScript requires relative specifiers to
    # carry the *compiled* extension ("./foo.js") even when the real
    # source is foo.ts -- the specifier and the source file's actual
    # extension deliberately disagree. Appending an extension onto
    # `joined` as-is never reaches foo.ts in that case (it would only
    # try foo.js.ts, foo.js.tsx, ...), so a second candidate stem with
    # the specifier's own JS/TS extension stripped is tried too,
    # re-running the same extension ladder against it.
    stem, specifier_ext = posixpath.splitext(joined)
    if specifier_ext in _JS_EXTENSIONS:
        candidates += [f"{stem}{ext}" for ext in _JS_EXTENSIONS]
    return candidates


def _resolve_ts_path_alias(
    module_source: str, scope: _TsConfigAliasTable, paths: frozenset[str]
) -> str | None:
    """Resolve a bare specifier against one tsconfig scope's alias
    table.

    Tries each ``(pattern, targets)`` pair in the scope's own
    declaration order (first-declared-pattern-that-matches wins, not
    longest-prefix -- matches documented ``tsc`` behavior); within a
    matching pattern, each target is tried in order (first real-file
    match wins, mirroring ``_first_match``'s existing "try candidates
    in order" convention used everywhere else in this module). Each
    candidate target is joined against ``scope.base_dir`` and run
    through the same extension/index-file ladder
    (``_js_module_candidates``) relative-import resolution already
    applies.

    Args:
        module_source: The bare import specifier being resolved.
        scope: The governing tsconfig scope (see
            ``_nearest_ts_config_scope``).
        paths: Every file path known to the map.

    Returns:
        The resolved repo-relative path, or ``None`` when no pattern
        matches, or a matching pattern's targets all miss.
    """
    for pattern, targets in scope.paths:
        capture = _match_ts_path_pattern(module_source, pattern)
        if capture is None:
            continue
        for target in targets:
            resolved_target = (
                target.replace("*", capture, 1) if "*" in target else target
            )
            joined = posixpath.normpath(
                f"{scope.base_dir}/{resolved_target}"
                if scope.base_dir
                else resolved_target
            )
            match = _first_match(paths, _js_module_candidates(joined))
            if match is not None:
                return match
    return None


# Build-output directory names a manifest's entry points routinely
# point into. None of them is source, and none is in the map (build
# output is gitignored), so each is swapped for ``src`` -- or dropped --
# to find the file the entry was compiled *from*.
_JS_BUILD_DIRS = frozenset(
    {"dist", "build", "lib", "out", "esm", "cjs", "es", "umd", "types"}
)
# Manifest fields naming the package's root entry, most source-like
# first. ``source`` is the (informal, bundler-honored) pointer at real
# source; the rest normally name build output.
_JS_ENTRY_FIELDS = ("source", "types", "typings", "module", "main")
_JS_DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")
# ``exports`` conditions selecting a specific runtime/bundler target
# rather than the package's general entry -- tried last.
_JS_NICHE_EXPORT_CONDITIONS = frozenset(
    {
        "browser", "worker", "workerd", "deno", "bun", "react-native",
        "react-server", "edge-light", "electron", "development",
    }
)  # fmt: skip


def _resolve_workspace_entry(
    module_source: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a bare specifier naming a workspace package to a file.

    ``"@cline/llms"`` -> the package's root entry; ``"@cline/llms/
    browser"`` -> its ``./browser`` subpath. Entry targets come from
    the manifest (``exports``, then ``source``/``types``/``module``/
    ``main`` for the root), each mapped from build output back to
    source (see ``_workspace_source_candidates``), then from the
    near-universal conventions ``src/<subpath>`` and ``<subpath>``.
    The first candidate that is a real mapped file wins.

    Returns:
        The entry file's repo-relative path, or ``None`` when the
        specifier names no workspace package or none of its candidate
        entries exists in the map -- which leaves it ``external``,
        honestly, rather than guessing a file.
    """
    if not ctx.workspace_manifests:
        return None
    name = _workspace_package_name(module_source)
    manifest = ctx.workspace_manifests.get(name) if name else None
    if manifest is None or name is None:
        return None

    subpath = module_source[len(name) :].strip("/")
    targets = _manifest_entry_targets(manifest.data, subpath)
    targets += [f"src/{subpath}" if subpath else "src/index"]
    targets += [subpath or "index"]
    for target in targets:
        for rel in _workspace_source_candidates(target):
            joined = posixpath.normpath(
                f"{manifest.package_dir}/{rel}"
                if manifest.package_dir
                else rel
            )
            found = _first_match(ctx.paths, _js_module_candidates(joined))
            if found is not None:
                return found
    return None


def _manifest_entry_targets(data: dict, subpath: str) -> list[str]:
    """Package-relative entry targets a manifest declares for a subpath.

    Args:
        data: Parsed ``package.json``.
        subpath: ``""`` for the package root, else the specifier's
            remainder (``"browser"`` for ``"@scope/pkg/browser"``).

    Returns:
        Every string target found, in preference order: the matching
        ``exports`` entry's leaves (all conditions -- dekko has no
        "active condition", and every one of them was compiled from
        the same source), then for the root only the classic
        single-entry fields.
    """
    key = f"./{subpath}" if subpath else "."
    targets: list[str] = []
    exports = data.get("exports")
    if isinstance(exports, str) and not subpath:
        targets.append(exports)
    elif isinstance(exports, dict):
        if not any(k.startswith(".") for k in exports):
            # A bare conditions object is sugar for {".": {...}}.
            exports = {".": exports}
        if key in exports:
            targets += _export_leaves(exports[key])
        else:
            targets += _export_pattern_targets(exports, key)
    if not subpath:
        targets += [
            data[f] for f in _JS_ENTRY_FIELDS if isinstance(data.get(f), str)
        ]
    return [t for t in targets if t]


def _export_leaves(node: object) -> list[str]:
    """Every string leaf of an ``exports`` value, conditions flattened.

    General-purpose conditions (``import``/``require``/``default``/
    ``types``/...) come before environment-specific ones
    (``_JS_NICHE_EXPORT_CONDITIONS``), whatever order the manifest
    lists them in. dekko has no "active condition" to evaluate, and a
    manifest conventionally lists its most specific condition first --
    cline's ``@cline/llms`` leads with ``browser``, which would send
    every importer's edge to ``index.browser.ts`` instead of the
    ``index.ts`` a Node/extension-host consumer actually loads.
    """
    general: list[str] = []
    niche: list[str] = []
    _collect_export_leaves(node, False, general, niche)
    return general + niche


def _collect_export_leaves(
    node: object, in_niche: bool, general: list[str], niche: list[str]
) -> None:
    """Depth-first walk behind ``_export_leaves``."""
    if isinstance(node, str):
        (niche if in_niche else general).append(node)
    elif isinstance(node, list):
        for item in node:
            _collect_export_leaves(item, in_niche, general, niche)
    elif isinstance(node, dict):
        for condition, value in node.items():
            _collect_export_leaves(
                value,
                in_niche or condition in _JS_NICHE_EXPORT_CONDITIONS,
                general,
                niche,
            )


def _export_pattern_targets(exports: dict, key: str) -> list[str]:
    """Targets from ``exports`` subpath patterns (``"./*"``) for ``key``."""
    targets: list[str] = []
    for pattern, node in exports.items():
        if pattern.count("*") != 1:
            continue
        head, tail = pattern.split("*")
        if not (key.startswith(head) and key.endswith(tail)):
            continue
        if len(key) < len(head) + len(tail):
            continue
        middle = key[len(head) : len(key) - len(tail)]
        targets += [leaf.replace("*", middle) for leaf in _export_leaves(node)]
    return targets


def _workspace_source_candidates(target: str) -> list[str]:
    """Package-relative source paths a manifest entry target may mean.

    ``./dist/index.js`` -> ``dist/index.js`` as written (a package may
    point straight at source), then with its leading build-output
    directories swapped for ``src`` (``src/index.js``) and dropped
    (``index.js``). A ``.d.ts`` suffix is reduced to its stem first;
    ``_js_module_candidates`` then re-runs its own extension ladder
    (including the ``.js`` -> ``.ts`` pass) over each result.
    """
    rel = posixpath.normpath(target.removeprefix("./"))
    for suffix in _JS_DECLARATION_SUFFIXES:
        if rel.endswith(suffix):
            rel = rel[: -len(suffix)]
            break

    candidates = [rel]
    parts = rel.split("/")
    stripped = list(parts)
    while len(stripped) > 1 and stripped[0] in _JS_BUILD_DIRS:
        stripped = stripped[1:]
    if stripped != parts:
        candidates.append("/".join(["src", *stripped]))
        candidates.append("/".join(stripped))
    return candidates


def _resolve_import_js(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a JS/TS/TSX import source to a repo file.

    ``Import.source`` is ``"{module_source}/{imported_name}"`` (see
    ``extractor._imports_js``) — the module path is recovered by
    dropping the last ``/``-segment, safe regardless of how many
    slashes the real module path itself contains (the appended name is
    always exactly the last segment). A side-effect import
    (``imp.name == ""``, no local binding) stores ``source`` bare with
    no appended name to strip, so the drop is skipped for that shape —
    stripping unconditionally would truncate a real path segment (e.g.
    ``"opentui-spinner/react"`` down to ``"opentui-spinner"``).

    Bare specifiers (no leading ``.``/``..``) are resolved first against
    a ``tsconfig.json``/``jsconfig.json`` ``compilerOptions.paths``
    alias governing this importer's directory (``ctx.ts_path_aliases``,
    empty whenever ``resolve_imports`` was called with no filesystem
    ``root`` — see ``_ImportResolveContext``'s docstring), then, failing
    that, as a path relative to the repo root (a bare,
    repo-root-relative specifier with no leading ``./`` and no governing
    tsconfig alias, e.g. ``import { x } from 'src/bootstrap/state.js'``,
    is a real third convention seen in the wild, not just "relative" or
    "alias-configured"). The root-relative attempt is gated on the
    specifier containing at least one ``/`` — a single-segment bare
    specifier (``"react"``, ``"lodash"``) is overwhelmingly a real npm
    package name in practice, so leaving it external bounds the
    false-positive risk of an npm package name coincidentally matching
    an in-repo path. Only once every attempt misses does the specifier
    fall through to "external".

    Between those two sits the workspace-package attempt (see
    ``_resolve_workspace_entry``): ``"@cline/llms"`` is an
    in-repo package in a monorepo that declares it as a workspace
    member, and resolves to that package's source entry file. After
    the tsconfig alias (explicit per-scope config outranks a
    repo-wide convention), before root-relative (a declared package
    name is stronger evidence than a path that happens to exist).
    """
    module_source = imp.source.rsplit("/", 1)[0] if imp.name else imp.source
    if not (module_source.startswith("./") or module_source.startswith("../")):
        scope = _nearest_ts_config_scope(importer_path, ctx.ts_path_aliases)
        if scope is not None:
            resolved = _resolve_ts_path_alias(module_source, scope, ctx.paths)
            if resolved is not None:
                return resolved
        workspace_entry = _resolve_workspace_entry(module_source, ctx)
        if workspace_entry is not None:
            return workspace_entry
        if "/" in module_source:
            joined = posixpath.normpath(module_source)
            root_relative = _first_match(
                ctx.paths, _js_module_candidates(joined)
            )
            if root_relative is not None:
                return root_relative
        return None
    base_dir = _dirname(importer_path)
    joined = posixpath.normpath(
        f"{base_dir}/{module_source}" if base_dir else module_source
    )
    return _first_match(ctx.paths, _js_module_candidates(joined))


_RUST_INDEX_STEMS = ("mod", "lib", "main")
# Every directory's own index-file name is "mod.rs" except the crate
# root, which uses "lib.rs" (library crates) or "main.rs" (binary
# crates) instead — tried in this order for every directory reached
# during resolution, since only the crate-root case ever matches
# lib.rs/main.rs and it's cheaper to try all three unconditionally
# than to track "is this directory the crate root" separately.
_RUST_INDEX_NAMES = ("mod.rs", "lib.rs", "main.rs")


def _rust_self_base(importer_path: str) -> str:
    """The directory ``self::``-relative Rust paths resolve against.

    An index-style file (``mod.rs``/``lib.rs``/``main.rs``) *is* its
    directory's own module, so ``self::`` there means "this directory".
    A leaf file (``foo.rs``) is a module named ``foo`` whose own
    submodules (Rust 2018+ per-file modules) live in a sibling ``foo/``
    directory, so ``self::`` there means that virtual ``foo/`` path,
    not ``foo.rs``'s own containing directory.
    """
    d = _dirname(importer_path)
    stem = importer_path.rsplit("/", 1)[-1].removesuffix(".rs")
    if stem in _RUST_INDEX_STEMS:
        return d
    return f"{d}/{stem}" if d else stem


def _rust_crate_root(importer_path: str, paths: frozenset[str]) -> str | None:
    """Nearest ancestor directory of ``importer_path`` containing
    ``lib.rs``/``main.rs`` — or, failing that, a ``src/`` directory
    whose immediate parent directory name matches a ``.rs`` file
    directly inside it (``crates/editor/src/editor.rs`` for a
    ``crates/editor/`` crate) — this repo's best-effort stand-in for
    the crate root ``crate::`` paths resolve against, absent any
    ``Cargo.toml``/workspace parsing (out of scope; dekko does not
    parse build manifests).

    The second heuristic exists because Cargo.toml's ``[lib] path =
    "src/<name>.rs"`` (or ``[[bin]] path = ...``) override is common in
    real-world workspaces (confirmed against zed: 216/222 of its
    crates using a ``[lib] path`` override follow exactly this
    crate-dir-name-matches-filename-stem shape) — without it, a
    literal-``lib.rs``-only check silently misresolves the vast
    majority of ``crate::``-prefixed imports as external on any repo
    using this convention. It's also exactly what ``cargo`` itself
    infers by default when no ``[lib]`` override exists, and matches
    the filename zed's own override *chooses* — not an arbitrary
    guess.

    Returns ``None`` when neither shape is found in any ancestor (e.g.
    a fixture with no crate-root file, a Rust ``tests/`` integration-
    test file compiled as its own crate, or a crate whose Cargo.toml
    points somewhere this heuristic doesn't cover, such as zed's
    ``language_onboarding`` crate mapping ``[lib] path =
    "src/python.rs"`` — still an honest "can't tell", not a wrong
    answer).
    """
    d = _dirname(importer_path)
    while True:
        if f"{d}/lib.rs" in paths or f"{d}/main.rs" in paths:
            return d
        base = d.rsplit("/", 1)[-1] if d else ""
        parent = _dirname(d)
        if base == "src" and parent:
            crate_name = parent.rsplit("/", 1)[-1]
            if f"{d}/{crate_name}.rs" in paths:
                return d
        if not d:
            return None
        d = _dirname(d)


def _rust_crate_root_index_names(
    base: str, paths: frozenset[str]
) -> tuple[str, ...]:
    """``_RUST_INDEX_NAMES``, plus the crate's own custom root filename
    when ``base`` was found via ``_rust_crate_root``'s second
    (named-file) heuristic rather than a literal ``lib.rs``/``main.rs``
    -- e.g. ``"gpui.rs"`` for ``crates/gpui/src``.

    Needed because ``_dir_module_candidates`` has no other way to know a
    ``crate::X`` item re-exported at crate-root scope (not a submodule)
    might live in that custom-named file rather than one of the three
    standard index names (zed's ``crate::App`` for a ``[lib] path =
    "src/gpui.rs"`` crate never resolved, since the fixed
    ``_RUST_INDEX_NAMES`` tuple has no way to know this crate's own root
    file isn't named ``lib.rs``/``main.rs``/``mod.rs``).

    Args:
        base: The crate root directory, as found by
            ``_rust_crate_root`` (or looked up in ``ctx.crate_roots``
            for a cross-crate import).
        paths: Every known file path.

    Returns:
        ``_RUST_INDEX_NAMES``, extended with the crate's own
        custom-named root file when one exists in ``paths`` and isn't
        already one of the standard names.
    """
    if f"{base}/lib.rs" in paths or f"{base}/main.rs" in paths:
        return _RUST_INDEX_NAMES
    parent = _dirname(base)
    crate_name = parent.rsplit("/", 1)[-1] if parent else ""
    custom = f"{base}/{crate_name}.rs"
    if crate_name and custom in paths:
        return (*_RUST_INDEX_NAMES, f"{crate_name}.rs")
    return _RUST_INDEX_NAMES


def _rust_crate_roots_index_all(paths: frozenset[str]) -> dict[str, list[str]]:
    """Repo-wide Rust crate name → every matching crate-root directory.

    Applies convention-based detection across every ``src/`` directory
    in the repo, proactively rather than reactively (mirroring
    ``_rust_crate_root``'s own per-importer logic): a workspace-member
    crate's name is the name of the directory containing its ``src/
    lib.rs``/``src/main.rs`` (or, for a custom ``[lib] path`` override,
    its ``src/<crate-name>.rs``) -- ``_rust_crate_root``'s own
    convention, reused rather than reinvented. Lets a cross-crate ``use
    other_crate::X;`` import in a Cargo workspace resolve against the
    sibling crate's real root directory, without parsing ``Cargo.toml``
    (out of scope; see ``_rust_crate_root``'s own docstring for why).

    Scoped to the ``<crate>/src/...`` nesting shape only -- the same
    shape confirmed dominant against zed in ``_rust_crate_root``'s own
    docstring. A crate root file sitting directly at its crate
    directory with no ``src/`` nesting, or a crate whose external/
    public name (a ``[package] name = "..."`` override) differs from
    its directory name, is not found here -- an acceptable,
    documentable residual gap, the same "honest can't tell" shape
    ``_rust_crate_root`` itself already accepts for its own edge
    case.

    Collision-aware: retains *every* directory that matches a given
    crate name rather than letting one silently win. Built once per
    ``resolve_heritage()`` call and threaded through
    ``_pick_candidate``/``_import_match`` as that path's
    ``crate_roots``, and also built once per
    ``resolve_imports()`` call and threaded through
    ``_ImportResolveContext.crate_roots`` for ``_resolve_import_rust``'s
    bare-crate-name lookup -- both call sites now share this single
    collision-aware index rather than ``resolve_imports()`` using an
    earlier single-winner variant.

    Zed's
    ``crates/gpui`` (the real crate) and
    ``tooling/lints/test_fixture/gpui`` (a same-named synthetic test
    fixture) both convention-match crate name ``"gpui"`` -- a
    since-removed single-winner predecessor of this index meant that
    collision was a genuine, measured 50/50 coin flip per process hash
    seed (see ``_rust_crate_hint_matches``'s docstring and this design
    doc's "Implemented" note for the live zed measurement): winning
    half the time resolved every affected clause correctly, losing the
    other half silently misattributed every one of them to the wrong
    (fixture) crate's same-named symbol. Kept as every candidate
    (``_rust_crate_hint_matches``) rather than resolved to one here,
    since only that function's caller has the full candidate-symbol
    list needed to tell "matches one real root" apart from "matches
    two, still genuinely ambiguous" -- converting the coin flip into a
    deterministic, honest "ambiguous" for the genuinely unresolvable
    case, at the cost of the coin flip's lucky-draw resolved count.

    The heritage crate-decoy tiebreak narrows that residual gap
    without touching this index's own shape: a genuine 2+-root
    collision here still deterministically falls through to
    ``_rust_crate_hint_matches``'s ``len(crate_matched) > 1`` branch
    unchanged, but that branch's own caller now gets one more chance
    (``_prefer_non_synthetic_crate_match``) to recover a resolution
    when exactly one matched root's path doesn't look like a
    test-fixture/vendor stand-in -- see that function's docstring.

    The same index and an
    analogous directory-level tiebreak
    (``_prefer_non_synthetic_crate_root``) are threaded through
    ``_resolve_import_rust`` too, closing the identical gap in
    ``dekko deps``'s module-dependency-graph resolution already closed
    for heritage resolution -- the single-winner predecessor
    this function replaced there is gone; every reader of
    ``crate_roots`` throughout this module (heritage and import
    resolution both) now sees the same collision-aware
    ``dict[str, list[str]]`` shape.

    Args:
        paths: Every known file path.

    Returns:
        Crate name → every ``src/`` directory this convention finds
        matching that name, in path-iteration order (deduplicated).
    """
    roots: dict[str, list[str]] = {}
    for p in paths:
        if not p.endswith(".rs"):
            continue
        src_dir = _dirname(p)
        if src_dir.rsplit("/", 1)[-1] != "src":
            continue
        crate_dir = _dirname(src_dir)
        if not crate_dir:
            continue
        crate_name = crate_dir.rsplit("/", 1)[-1]
        name = p.rsplit("/", 1)[-1]
        if name in ("lib.rs", "main.rs") or name == f"{crate_name}.rs":
            dirs = roots.setdefault(crate_name, [])
            if src_dir not in dirs:
                dirs.append(src_dir)
    return roots


def _rust_local_module_base(
    seg: str, importer_path: str, paths: frozenset[str]
) -> str | None:
    """The base ``seg`` resolves against, when it names a child module
    of the importer's own module position — shadowing a same-named
    workspace crate.

    Rust 2018+ resolves a bare
    leading ``use`` segment against the local scope before a crate
    name — ``mod localmod;`` (or its per-file sibling directory,
    ``localmod/``) declared alongside the importing file wins over a
    workspace crate that happens to share the same name. File
    existence is used as the evidence (not ``mod`` declaration
    parsing, out of scope — see ``_resolve_import_rust``'s docstring):
    a Rust 2018+ per-file submodule either has a matching
    ``<base>/<seg>.rs`` file or a matching ``<base>/<seg>/mod.rs``
    (the pre-2018 directory-module shape), and one of those two must
    exist on disk for the module to be reachable at all — an inline
    ``mod x { ... }`` block has neither and is correctly not matched
    here, leaving it to fall through to the crate lookup below
    unchanged.

    Tries ``_rust_self_base(importer_path)`` first (the ordinary case,
    and the same base ``self::``/``super::`` already resolve
    against). ``_rust_self_base`` only recognizes the literal
    ``lib.rs``/``main.rs``/``mod.rs`` index names as "this file's own
    base is its own directory", though — a crate whose Cargo ``[lib]
    path`` override gives its root file a custom name (zed's own
    ``crates/gpui/src/gpui.rs``, ~216/222 of its crates per
    ``_rust_crate_root``'s own docstring) is treated as an ordinary
    leaf module one directory level too deep, exactly the file this
    rule's own motivating example (``mod util;`` inside ``gpui.rs``
    itself) needs. Retried against the importer's own directory when
    the importer's filename is itself a recognized crate-root index
    name for that directory (``_rust_crate_root_index_names``, which
    only needs the directory, not a separate crate-root discovery
    walk — the importer's own directory already *is* the candidate
    crate root being tested here).

    Args:
        seg: The ``use`` path's first segment.
        importer_path: The importing file's repo-relative path.
        paths: Every known file path.

    Returns:
        The base ``seg`` resolves against (``_rust_self_base``'s
        result, or the importer's own directory for the custom-named
        crate-root case above), or ``None`` when neither shape names
        an on-disk local module.
    """
    self_base = _rust_self_base(importer_path)
    if (
        f"{self_base}/{seg}.rs" in paths
        or f"{self_base}/{seg}/mod.rs" in paths
    ):
        return self_base
    own_dir = _dirname(importer_path)
    own_name = importer_path.rsplit("/", 1)[-1]
    if (
        own_dir
        and own_name in _rust_crate_root_index_names(own_dir, paths)
        and (
            f"{own_dir}/{seg}.rs" in paths
            or f"{own_dir}/{seg}/mod.rs" in paths
        )
    ):
        return own_dir
    return None


def _resolve_import_rust(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a Rust ``use`` path to a repo file.

    Dispatches on the leading path segment: ``crate::`` resolves
    against the crate root (``_rust_crate_root``), ``self::``/
    ``super::`` (one or more, e.g. ``super::super::foo``) against the
    importer's own module position (``_rust_self_base``, walked up
    once per ``super``). A bare crate name recognized as another
    workspace member (looked up in ``ctx.crate_roots``, see
    ``_rust_crate_roots_index_all``) resolves against *that* crate's
    own root the same way ``crate::`` does -- a Cargo workspace's
    sibling crates are referenced by bare crate name too, not just
    genuine third-party dependencies. Any other
    bare crate name is external by construction.

    ``ctx.crate_roots`` is collision-aware (``dict[str, list[str]]``):
    a crate name matching exactly one directory resolves against it
    directly; a crate name matching two or more (a real crate plus a
    same-named test-fixture/vendor stand-in, e.g. zed's ``gpui``) falls
    back to ``_prefer_non_synthetic_crate_root`` -- the
    directory-level sibling of the heritage-resolution tiebreak
    (``_prefer_non_synthetic_crate_match``) -- rather than guessing;
    a genuine, still-ambiguous collision (or no synthetic-marker signal
    to break the tie) resolves to ``None`` here and is correctly
    reported external below, not misattributed.

    Like Python, the trailing segment is ambiguous between "a
    submodule" and "an item defined in the parent module" — resolved
    the same way, via ``_resolve_two_candidate_lists``.

    A bare first segment was always
    looked up in ``ctx.crate_roots`` first, but Rust 2018+ resolves a
    bare path against the *local scope first* — a sibling ``mod
    localmod;`` declared in (or reachable from) the importing file's
    own module shadows a same-named workspace crate. Confirmed on zed:
    ``crates/gpui/src/gpui.rs`` declares ``mod util;`` and does ``pub
    use util::{FutureExt, Timeout};`` — the bare segment ``util``
    matched the sibling workspace crate ``crates/util`` (gpui has no
    such dependency) instead of ``crates/gpui/src/util.rs``, which
    really exists. 13 such impossible cross-crate module edges were
    fabricating a 100-file/12-crate false dependency cycle in ``dekko
    deps --cycles``. Checked before the crate-name lookup, via
    ``_rust_local_module_base``'s plain file-existence test — no
    ``mod``-declaration parsing, so an inline ``mod x { ... }`` (no
    file) is correctly untouched.

    A glob (``a::*``) names module ``a`` itself, so only the full-path
    reading applies (``_rust_glob_module``). A glob or ``self::`` path
    that lands on the importing file is no dependency: the extractor
    writes a ``use super::*`` inside ``mod tests {}`` as ``self::``.
    """
    segs = imp.source.split("::")
    glob = segs[-1] == "*"
    if glob:
        segs = segs[:-1]
    if not segs:
        return None
    base, rest, at_crate_root = _rust_use_base(segs, importer_path, ctx)
    if glob:
        found = _rust_glob_module(base, rest, ctx.paths)
        return None if found == importer_path else found
    if base is None or not rest:
        return None
    # A nested package directory's own index file is always mod.rs —
    # lib.rs/main.rs (or a custom-named crate root, see
    # _rust_crate_root_index_names) only ever names the crate root
    # itself, reached here when ``base`` is a crate root (``crate::``
    # or a cross-crate import) and ``rest``/``rest[:-1]`` is empty.
    # Trying every applicable index name whenever the remaining
    # segment list is empty covers both shapes without needing to
    # track "is base the crate root" separately.
    index_names = (
        _rust_crate_root_index_names(base, ctx.paths)
        if at_crate_root
        else _RUST_INDEX_NAMES
    )
    full = _dir_module_candidates(base, rest, ".rs", index_names)
    dropped = _dir_module_candidates(base, rest[:-1], ".rs", index_names)
    found = _resolve_two_candidate_lists(ctx.paths, full, dropped)
    if found == importer_path and segs[0] == "self":
        return None

    return found


def _rust_use_base(
    segs: list[str], importer_path: str, ctx: _ImportResolveContext
) -> tuple[str | None, list[str], bool]:
    """Where a Rust ``use`` path's head puts it.

    Returns:
        ``(base directory, segments left under it, whether the base is
        a crate root)``; the base is ``None`` for an outside crate.
    """
    at_crate_root = False
    if segs[0] == "crate":
        base = _rust_crate_root(importer_path, ctx.paths)
        rest = segs[1:]
        at_crate_root = True
    elif segs[0] in ("self", "super"):
        base = _rust_path_self_base(segs[0], importer_path, ctx.paths)
        i = 0
        while i < len(segs) and segs[i] == "super":
            base = _dirname(base)
            i += 1
        if i < len(segs) and segs[i] == "self":
            i += 1
        rest = segs[i:]
    elif (
        local_base := _rust_local_module_base(
            segs[0], importer_path, ctx.paths
        )
    ) is not None:
        base = local_base
        rest = segs
    else:
        crate_dirs = ctx.crate_roots.get(segs[0])
        if not crate_dirs:
            base = None
        elif len(crate_dirs) == 1:
            base = crate_dirs[0]
        else:
            base = _prefer_non_synthetic_crate_root(crate_dirs, importer_path)
        rest = segs[1:]
        at_crate_root = True

    return base, rest, at_crate_root


def _rust_path_self_base(
    head: str, importer_path: str, paths: frozenset[str]
) -> str:
    """The directory a ``self::``/``super::`` path starts from.

    ``_rust_self_base``, except that ``self`` in a crate root named
    after its crate (``src/auto_update_helper.rs``) is the root's own
    directory, as for ``lib.rs``. The extractor writes ``use
    super::dialog::f`` inside the root's ``mod windows_impl {}`` as
    ``self::dialog::f``, which has to reach ``src/dialog.rs``.
    """
    own_dir = _dirname(importer_path)
    own_name = importer_path.rsplit("/", 1)[-1]
    if (
        head == "self"
        and own_dir
        and own_name in _rust_crate_root_index_names(own_dir, paths)
    ):
        return own_dir

    return _rust_self_base(importer_path)


def _rust_glob_module(
    base: str | None, rest: list[str], paths: frozenset[str]
) -> str | None:
    """The file of the module a Rust glob names: ``rest`` under
    ``base``, or ``base``'s own module when ``rest`` is empty (``use
    super::*``: ``a.rs``, ``a/mod.rs``, or the crate root in ``a``)."""
    if base is None:
        return None
    if rest:
        return _first_match(
            paths, _dir_module_candidates(base, rest, ".rs", _RUST_INDEX_NAMES)
        )
    names = _rust_crate_root_index_names(base, paths)
    own = [f"{base}.rs"] if base else []

    return _first_match(
        paths, own + _dir_module_candidates(base, [], ".rs", names)
    )


def _resolve_import_java(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a Java ``import`` to a repo file.

    Java's package-equals-directory convention is fully mechanical
    (``com.foo.Bar`` → ``.../com/foo/Bar.java``) — the only real work
    is finding *which* source root the path is relative to, since
    Maven/Gradle nest Java sources under ``src/main/java``/``src/test/
    java`` rather than the repo root. ``ctx.java_suffix_index`` (built
    once, see ``_java_suffix_index``) already indexes every file under
    both its raw path and its root-stripped suffix, so this is a
    single dict lookup, not a per-import scan. A class written in
    Kotlin is imported the same way, so ``C.kt`` is the fallback.

    A nested type (``a.b.Outer.Inner``, any depth) or a static member
    (``import static a.b.Outer.helper``) has no file of its own; it
    resolves to the file of its enclosing type (see
    ``_jvm_enclosing_type_file``).
    """
    del importer_path
    found = _jvm_type_file(imp.source, (".java", ".kt"), ctx)
    if found is not None:
        return found

    return _jvm_enclosing_type_file(imp.source, (".java", ".kt"), ctx)


def _resolve_import_kotlin(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a Kotlin ``import`` to a repo file.

    Kotlin keeps Java's package-equals-directory convention, and
    imports Java classes as freely as Kotlin ones. In order:

    1. ``a.b.C`` as ``a/b/C.kt``, then ``a/b/C.java``. Kotlin first, so
       a Kotlin importer of a type that exists in both languages (docs
       samples ship as Java/Kotlin twins) gets the Kotlin one.
    2. A package member: a top-level function or property defined in
       exactly one Kotlin file of package ``a.b``.
    3. A nested type or a static member (``a.b.Outer.Inner``, any
       depth): the enclosing type's file, by step 1's lookup (see
       ``_jvm_enclosing_type_file``).
    """
    del importer_path
    found = _jvm_type_file(imp.source, (".kt", ".java"), ctx)
    if found is not None:
        return found
    package, _, name = imp.source.rpartition(".")
    members = ctx.kotlin_package_members.get((package.replace(".", "/"), name))
    if members is not None and len(members) == 1:
        return members[0]

    return _jvm_enclosing_type_file(imp.source, (".kt", ".java"), ctx)


def _jvm_type_file(
    source: str, extensions: tuple[str, ...], ctx: _ImportResolveContext
) -> str | None:
    """The one file declaring JVM type ``source``, trying each extension.

    Only a unique match counts; the first extension that has one wins.
    """
    stem = source.replace(".", "/")
    for ext in extensions:
        matches = sorted(set(ctx.java_suffix_index.get(stem + ext, [])))
        if len(matches) == 1:
            return matches[0]
        if matches:
            return None
    return None


def _jvm_enclosing_type_file(
    source: str, extensions: tuple[str, ...], ctx: _ImportResolveContext
) -> str | None:
    """The file of the type enclosing a nested type or static member.

    ``a.b.Outer.Mid.Inner`` and ``a.b.Outer.helper`` have no file of
    their own: they live in ``a/b/Outer.java``. Strips one segment at a
    time and looks the rest up as a type. The walk stops at a
    lower-case segment, since that is a package and no type encloses a
    package, at a single segment, and at a prefix that names more than
    one file (ambiguous, so not guessed past). A lower-case segment
    stripped *off* (``helper``) is fine: that's a member.

    Args:
        source: The import's dotted path.
        extensions: File extensions to try, in preference order.
        ctx: The import-resolution indexes.

    Returns:
        The one enclosing type's file, or ``None``.
    """
    head = source
    while "." in head:
        head = head.rpartition(".")[0]
        last = head.rpartition(".")[2]
        if "." not in head or not last[:1].isupper():
            return None
        found = _jvm_type_file(head, extensions, ctx)
        if found is not None:
            return found
        stem = head.replace(".", "/")
        if any(ctx.java_suffix_index.get(stem + ext) for ext in extensions):
            return None

    return None


_CPP_EXTENSIONS = (
    ".h", ".hpp", ".hh", ".hxx", ".c", ".cpp", ".cc", ".cxx",
)  # fmt: skip


def _resolve_import_cpp(
    imp: Import, importer_path: str, ctx: _ImportResolveContext
) -> str | None:
    """Resolve a C/C++ ``#include`` to a repo file by filename search.

    A ``#include`` binds no package-qualified path the way Java's
    ``import`` does (per ``extractor._imports_cpp``'s own docstring),
    so this is a basename search over every C/C++-shaped file in the
    repo (``ctx.cpp_basename_index``), not a direct path check.
    Resolves only when the basename is unique — two headers with the
    same name in different directories are conservatively left
    external rather than guessed (this design's "skip rather than
    guess" rule).

    Deliberately does not distinguish ``#include "local.h"`` (quoted)
    from ``#include <system.h>`` (angle-bracket) — ``Import.source``
    has already had both delimiter forms stripped by extraction time
    (see ``extractor._strip_quotes``) with no record of which one was
    used, and adding that distinction would mean touching
    ``extractor.py``/``languages.py``, out of this design's stated
    scope (no new tree-sitter work). In practice this only matters if
    a repo happens to have its own file literally named the same as a
    system header, which the basename-uniqueness check above already
    guards against for the common case.

    The importing file itself is excluded from its own basename
    candidate pool — a header including its own basename is not a
    meaningful construct in valid C/C++ (it would either be an
    include-guard bug or, more commonly under this design, an
    artifact of the *real* same-basename file being vendored/excluded
    from the map, which must not silently resolve to "self" instead
    of correctly falling through to external).
    """
    basename = imp.source.rsplit("/", 1)[-1]
    matches = [
        m
        for m in ctx.cpp_basename_index.get(basename, [])
        if m != importer_path
    ]
    return matches[0] if len(matches) == 1 else None


_IMPORT_RESOLVERS: dict[
    str, Callable[[Import, str, _ImportResolveContext], str | None]
] = {
    "python": _resolve_import_python,
    "javascript": _resolve_import_js,
    "typescript": _resolve_import_js,
    "tsx": _resolve_import_js,
    "rust": _resolve_import_rust,
    "java": _resolve_import_java,
    "kotlin": _resolve_import_kotlin,
    "c": _resolve_import_cpp,
    "cpp": _resolve_import_cpp,
}


def _external_label_js(imp: Import) -> str:
    """External-disclosure label for a JS/TS/TSX import.

    ``Import.source`` has the imported name appended (see
    ``_resolve_import_js``'s docstring), so two named imports from the
    same external package (``import {useState, useEffect} from
    "react"``) would otherwise show up as two differently-suffixed
    "external sources" (``react/useState``, ``react/useEffect``)
    instead of the one external dependency they actually are. Strips
    the appended name back off for display, the same recovery
    ``_resolve_import_js`` already does before attempting resolution.
    A side-effect import (``imp.name == ""``) has no appended name to
    strip — the source is already bare, so stripping is skipped for
    that shape (same guard as ``_resolve_import_js``).
    """
    return imp.source.rsplit("/", 1)[0] if imp.name else imp.source


_EXTERNAL_LABELS: dict[str, Callable[[Import], str]] = {
    "javascript": _external_label_js,
    "typescript": _external_label_js,
    "tsx": _external_label_js,
}


def bare_import_source(imp: Import, language: str) -> str:
    """The bare, name-suffix-stripped module source for an import —
    ``imp.source`` verbatim for every language except JS/TS/TSX (see
    ``_external_label_js``).

    Used both for ``ModuleGraph.external``'s disclosure label and for
    ``query.py``'s ``--exact`` import matching (see
    ``query._source_matches``) — both want "the string a developer
    would write to mean this module", not the raw stored
    ``Import.source``, which for JS/TS has an arbitrary local binding
    name appended (see ``extractor._imports_js``).
    """
    labeler = _EXTERNAL_LABELS.get(language)
    return labeler(imp) if labeler is not None else imp.source


# Go is deliberately absent: real Go import-path resolution needs
# ``go.mod``'s module-prefix declaration, which dekko does not parse
# (out of scope). Every Go import is reported external rather than guessed
# from a bare directory-name match, which would silently misresolve
# as often as it helped. Any other/generic language falls through the
# same way.


def import_resolution_supported(language: str) -> bool:
    """Whether ``resolve_imports`` can resolve this language's imports
    to in-repo files at all.

    ``False`` for Go (and any Tier-2/generic-grammar language) — see
    the comment just above this function for why Go specifically has
    no entry in :data:`_IMPORT_RESOLVERS`: every import for such a
    language reports external unconditionally, which reads
    identically to "import resolution is broken" on an all-Go repo
    (``dekko deps``'s "0 resolved import edges" headline, awesome-go
    rounds 27/28/29) unless a caller checks this first and discloses
    the gap explicitly.

    Args:
        language: A ``FileMap.language``/``Symbol.language`` value.

    Returns:
        ``True`` if ``language`` has a real per-language resolver
        registered, ``False`` otherwise.
    """
    return language in _IMPORT_RESOLVERS


def _py_package_roots(paths: frozenset[str]) -> dict[str, list[str]]:
    """Top-level Python package name → directory path(s).

    A directory counts as a top-level package root when it has its own
    ``__init__.py`` and its parent directory does not (so a nested
    subpackage like ``pkg/sub`` is reached by walking from ``pkg``,
    never listed as its own independent root named ``sub``).

    Args:
        paths: Every file path known to the map.

    Returns:
        Basename → matching root directory path(s) (almost always
        zero or one; more than one means two same-named top-level
        packages exist, left for the caller's own ambiguity handling).
    """
    init_dirs = {
        p[: -len("/__init__.py")] if "/" in p else ""
        for p in paths
        if p.endswith("__init__.py")
    }
    roots: dict[str, list[str]] = {}
    for d in init_dirs:
        if not d:
            continue
        parent = _dirname(d)
        parent_init = f"{parent}/__init__.py" if parent else "__init__.py"
        if parent in init_dirs and parent_init in paths:
            continue
        basename = d.rsplit("/", 1)[-1]
        roots.setdefault(basename, []).append(d)
    return roots


# Segment sequences tried, after the source-set scan in
# ``_strip_java_root``, as a directory-boundary subsequence match
# anywhere in the path, not just a literal prefix at position 0, since
# a real multi-module Maven/Gradle repo nests each module's own
# ``src`` under a module directory (``spring-core/src/main/java/...``,
# confirmed live against spring-boot), not at the repo root. The bare
# ``src`` catches layouts with no language directory at all.
_JAVA_ROOT_SEGMENTS = (("src",),)


def _java_suffix_index(paths: frozenset[str]) -> dict[str, list[str]]:
    """JVM file path/root-stripped-suffix → matching real path(s).

    Every ``.java`` and ``.kt`` file is indexed under its own full
    path *and* (when one of the well-known Maven/Gradle source-root segment
    sequences appears anywhere in its path, at a directory boundary)
    the path with everything up to and including that root stripped —
    so ``_resolve_import_java``'s single dict lookup works whether the
    repo nests sources directly under ``src/main/java`` or under
    ``<module>/src/main/java``, without hardcoding one specific
    layout or module-directory depth as "the" root.

    Args:
        paths: Every file path known to the map.

    Returns:
        Lookup key → matching path(s) (almost always zero or one).
    """
    index: dict[str, list[str]] = {}
    for p in paths:
        if not p.endswith((".java", ".kt")):
            continue
        index.setdefault(p, []).append(p)
        segs = p.split("/")
        suffix = _strip_java_root(segs)
        if suffix is not None:
            index.setdefault(suffix, []).append(p)
    return index


def _kotlin_package_members(
    files: list[FileMap],
) -> dict[tuple[str, str], list[str]]:
    """``(package directory, top-level name)`` → Kotlin file(s).

    The package directory is the file's directory under its source
    root (``_strip_java_root``), so ``import a.b.fn`` looks up
    ``("a/b", "fn")``. Only top-level symbols count: a member of a
    class is imported through the class.
    """
    index: dict[tuple[str, str], list[str]] = {}
    for fm in files:
        if fm.language != "kotlin":
            continue
        package = jvm_package_dir(fm.path)
        if package is None:
            continue
        for name in {s.name for s in fm.symbols if "." not in s.qualname}:
            index.setdefault((package, name), []).append(fm.path)
    return index


def jvm_package_dir(path: str) -> str | None:
    """A JVM file's directory under its source root: its package path.

    ``core/x/src/main/kotlin/org/a/F.kt`` → ``org/a``; ``""`` for the
    default package; ``None`` when no source root is in the path.
    """
    directory = _strip_java_root([*path.split("/")[:-1], ""])
    return directory.rstrip("/") if directory is not None else None


def _strip_java_root(segs: list[str]) -> str | None:
    """The path under the JVM source root stripped from ``segs``, or
    ``None`` when no root appears.

    Any ``src/<sourceSet>/java*`` or ``src/<sourceSet>/kotlin*``
    directory is a source root first: Gradle names source sets freely
    (``intTest``, ``dockerTest``, ``testFixtures``, ``json-shade``) and
    the language directory may be ``javaTemplates`` or a multi-release
    ``java9``; spring-boot keeps 348 JVM files under such roots, whose
    imports went unresolved when only ``main`` and ``test`` counted.
    Then ``_JAVA_ROOT_SEGMENTS``, whose bare ``src`` catches the rest.
    """
    for i in range(len(segs) - 3):
        if segs[i] == "src" and segs[i + 2].startswith(("java", "kotlin")):
            return "/".join(segs[i + 3 :])
    for root_segs in _JAVA_ROOT_SEGMENTS:
        n = len(root_segs)
        for i in range(len(segs) - n):
            if tuple(segs[i : i + n]) == root_segs:
                return "/".join(segs[i + n :])
    return None


def _cpp_basename_index(paths: frozenset[str]) -> dict[str, list[str]]:
    """C/C++ file basename → matching real path(s), scoped to
    C/C++-shaped extensions only (a same-named file in another
    language must never satisfy a ``#include`` filename search).
    """
    index: dict[str, list[str]] = {}
    for p in paths:
        if not p.endswith(_CPP_EXTENSIONS):
            continue
        index.setdefault(p.rsplit("/", 1)[-1], []).append(p)
    return index


def _import_resolve_context(
    files: list[FileMap],
    root: Path | None,
    workspace_manifests: dict[str, _WorkspaceManifest] | None = None,
) -> _ImportResolveContext:
    """Build the import-resolution lookup structures for ``files``.

    Args:
        files: Per-file extraction results.
        root: Repository root, for the tsconfig alias tables and the
            workspace package table. ``None`` leaves both empty.
        workspace_manifests: Already-loaded workspace manifests.
            ``None`` loads them from ``root``.

    Returns:
        The context every ``_resolve_import_*`` function reads.
    """
    if workspace_manifests is None:
        workspace_manifests = (
            _load_workspace_manifests(root) if root is not None else {}
        )
    paths = frozenset(fm.path for fm in files)

    return _ImportResolveContext(
        paths=paths,
        py_package_roots=_py_package_roots(paths),
        java_suffix_index=_java_suffix_index(paths),
        kotlin_package_members=_kotlin_package_members(files),
        cpp_basename_index=_cpp_basename_index(paths),
        crate_roots=_rust_crate_roots_index_all(paths),
        ts_path_aliases=(
            _load_tsconfig_alias_tables(root) if root is not None else {}
        ),
        ts_alias_prefixes=(
            _ts_alias_prefixes(root) if root is not None else None
        ),
        workspace_manifests=workspace_manifests,
    )


def _module_dependencies(fm: FileMap) -> Iterator[tuple[Import, str]]:
    """Every module ``fm`` depends on, with the name each one carries.

    Its imports, then its re-exports: ``export { X } from "./x"``
    depends on ``./x`` exactly as an import of it does, and names no
    local binding, so it is given here as a side-effect-shaped import
    carrying the exported name (``*`` for a star).

    Args:
        fm: One extracted file.

    Yields:
        ``(import record, name on the module-graph edge)``.
    """
    for imp in fm.imports:
        yield imp, imp.name
    for rec in fm.reexports:
        if rec.source:
            yield Import(path=fm.path, name="", source=rec.source), rec.name


def resolve_imports(
    files: list[FileMap],
    root: Path | None = None,
    workspace_manifests: dict[str, _WorkspaceManifest] | None = None,
    ctx: _ImportResolveContext | None = None,
) -> ModuleGraph:
    """Resolve every file's raw imports into a file-to-file dependency
    graph.

    Per-language resolution (see each ``_resolve_import_*`` function)
    turns ``Import.source`` — raw, unresolved text at extraction time
    (a dotted Python path, a JS/TS relative specifier, a Rust ``use``
    path, a Java package path, or a C/C++ include path) — into an
    in-repo file path, or leaves it unresolved (external: stdlib,
    third-party, or a source string this pass can't confidently place).
    A self-import (a file importing itself) is recorded as a genuine
    edge, not filtered out — ``find_cycles`` reports it as a distinct
    1-node self-cycle. An import matching more than one plausible
    in-repo file is left unresolved rather than guessed, the same
    "skip rather than guess" discipline the call/heritage resolvers
    already apply everywhere.

    Every per-language resolver is O(1) (a handful of dict lookups and
    bounded ancestor-directory walks) once ``_ImportResolveContext``'s
    indices are built, so the whole pass is O(total imports) after one
    O(files) index-build pass — no O(imports x files) scan anywhere,
    the shape that would make this pathologically slow on a large
    repo (verified live against spring-boot's Java-heavy corpus).

    Args:
        files: Per-file extraction results.
        root: Repository root, used only to discover and parse
            ``tsconfig.json``/``jsconfig.json`` (see
            ``_load_tsconfig_alias_tables``) so a JS/TS ``@/*``-style
            path-alias import can resolve to a real in-repo file
            instead of staying external by construction. ``None`` (the
            default) skips that discovery entirely, matching this
            function's own long-standing "pure function of
            already-extracted ``FileMap``s" shape exactly for every
            caller that doesn't opt in — including the entire
            in-memory-``FileMap`` test suite. Also used to discover
            the JS/TS workspace package table, unless the caller
            already has it.
        workspace_manifests: Already-loaded workspace manifests (see
            ``_load_workspace_manifests``), so ``resolve()`` pays for
            one discovery pass rather than two. ``None`` loads them
            from ``root`` (or nothing, without a root).
        ctx: The lookup structures ``resolve()`` already built for
            these same files (see ``_import_resolve_context``).
            ``None`` builds them here.

    Returns:
        The resolved ``ModuleGraph``.
    """
    if ctx is None:
        ctx = _import_resolve_context(files, root, workspace_manifests)

    edge_names: dict[tuple[str, str], set[str]] = {}
    external: dict[str, set[str]] = {}
    for fm in files:
        resolver = _IMPORT_RESOLVERS.get(fm.language)
        for imp, name in _module_dependencies(fm):
            target = resolver(imp, fm.path, ctx) if resolver else None
            if target is None:
                external.setdefault(fm.path, set()).add(
                    bare_import_source(imp, fm.language)
                )
                continue
            edge_names.setdefault((fm.path, target), set()).add(name)

    edges = [
        ModuleEdge(importer=i, imported=j, names=sorted(names))
        for (i, j), names in sorted(edge_names.items())
    ]
    deps_out: dict[str, list[str]] = {}
    deps_in: dict[str, list[str]] = {}
    for edge in edges:
        deps_out.setdefault(edge.importer, []).append(edge.imported)
        deps_in.setdefault(edge.imported, []).append(edge.importer)
    for table in (deps_out, deps_in):
        for key in table:
            table[key] = sorted(set(table[key]))

    return ModuleGraph(
        edges=edges,
        deps_out=deps_out,
        deps_in=deps_in,
        external={path: sorted(names) for path, names in external.items()},
    )


def find_cycles(deps_out: dict[str, list[str]]) -> list[list[str]]:
    """Find every circular-dependency cluster in a module graph.

    Tarjan's strongly-connected-components algorithm over ``deps_out``
    — chosen over a simpler "does any cycle exist" DFS because the
    useful answer for a refactor question ("can I safely split this
    file without breaking a cycle") is *which* files are mutually
    entangled, not just yes/no: an SCC of size 2+ *is* the answer to
    "these files can't be split apart without addressing the cycle
    first". A size-1 SCC is only interesting when its sole member
    imports itself (a genuine, if rare, self-import — e.g. a re-export
    gone wrong); reported as a distinct 1-file cycle, not conflated
    with a real multi-file SCC.

    Implemented iteratively (an explicit work stack, not recursive
    call frames) — a straightforward recursive Tarjan would blow
    Python's default recursion limit on a large repo's genuinely deep
    import chain (confirmed a real risk, not a theoretical one, on
    larger real-world repos). O(V + E), the same complexity class as
    ``trace.py``'s own BFS.

    Args:
        deps_out: File path → sorted paths it imports (``ModuleGraph.
            deps_out``, or the same-shaped field loaded onto
            ``MapIndex.module_deps_out`` — this takes the plain dict
            rather than a ``ModuleGraph``/``MapIndex`` object so both
            the resolver-time and query-time callers can share it).

    Returns:
        Every cycle (an SCC with 2+ members, or a 1-member SCC with a
        self-loop), each as its member paths sorted ascending. Sorted
        by descending size then ascending members for deterministic
        output.
    """
    nodes = sorted(
        set(deps_out) | {n for targets in deps_out.values() for n in targets}
    )
    indices: dict[str, int] = {}
    low_link: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []
    counter = 0

    for root in nodes:
        if root in indices:
            continue
        counter = _strongconnect(
            root,
            deps_out,
            indices,
            low_link,
            on_stack,
            tarjan_stack,
            sccs,
            counter,
        )

    cycles = [
        sorted(comp)
        for comp in sccs
        if len(comp) >= 2
        or (len(comp) == 1 and comp[0] in deps_out.get(comp[0], []))
    ]
    cycles.sort(key=lambda c: (-len(c), c))
    return cycles


def _strongconnect(
    root: str,
    deps_out: dict[str, list[str]],
    indices: dict[str, int],
    low_link: dict[str, int],
    on_stack: set[str],
    tarjan_stack: list[str],
    sccs: list[list[str]],
    counter: int,
) -> int:
    """One iterative Tarjan traversal rooted at ``root``.

    Split out of ``find_cycles`` purely to keep that function's
    cyclomatic complexity under the project's Ruff limit — behaviorally
    this is the classic iterative-Tarjan work-stack loop: each frame is
    ``(node, iterator-over-node's-successors)``, resumed in place
    (the same ``Iterator`` object) rather than recursing, so a single
    frame per call depth level never accumulates on Python's own call
    stack regardless of how deep the import graph's DFS tree goes.

    Args:
        root: Unvisited node to start this traversal from.
        deps_out: File path → paths it imports.
        indices: Discovery-order index per visited node (mutated).
        low_link: Low-link value per visited node (mutated).
        on_stack: Nodes currently on ``tarjan_stack`` (mutated).
        tarjan_stack: The algorithm's own node stack (mutated).
        sccs: Completed strongly-connected components (mutated).
        counter: Next discovery-order index to assign.

    Returns:
        The updated discovery-order counter.
    """
    call_stack: list[tuple[str, Iterator[str]]] = [
        (root, iter(deps_out.get(root, [])))
    ]
    indices[root] = counter
    low_link[root] = counter
    counter += 1
    tarjan_stack.append(root)
    on_stack.add(root)

    while call_stack:
        node, it = call_stack[-1]
        descended = False
        for succ in it:
            if succ not in indices:
                indices[succ] = counter
                low_link[succ] = counter
                counter += 1
                tarjan_stack.append(succ)
                on_stack.add(succ)
                call_stack.append((succ, iter(deps_out.get(succ, []))))
                descended = True
                break
            if succ in on_stack:
                low_link[node] = min(low_link[node], indices[succ])
        if descended:
            continue

        call_stack.pop()
        if low_link[node] == indices[node]:
            component: list[str] = []
            while True:
                w = tarjan_stack.pop()
                on_stack.discard(w)
                component.append(w)
                if w == node:
                    break
            sccs.append(component)
        if call_stack:
            parent = call_stack[-1][0]
            low_link[parent] = min(low_link[parent], low_link[node])

    return counter
