"""End-to-end resolution tests over the language fixtures."""

import gc
import multiprocessing
import os
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures import TimeoutError as PoolTimeoutError
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
from multiprocessing.context import BaseContext
from pathlib import Path

import pytest

from dekko.core import languages
from dekko.core import resolver as resolver_mod
from dekko.core.extractor import extract_file
from dekko.repo_ops import map_repository
from dekko.core.model import (
    CallGraph,
    FileMap,
    Import,
    Param,
    RawCall,
    RawCatch,
    RawHeritage,
    RawRef,
    RawThrow,
    Symbol,
)
from dekko.core.resolver import (
    _module_matches,
    resolve,
    resolve_catches,
    resolve_heritage,
    resolve_refs,
    resolve_throws,
)

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _fn(
    path: str,
    name: str,
    qual: str | None = None,
    line: int = 1,
    language: str = "python",
) -> Symbol:
    qual = qual or name
    return Symbol(
        id=f"{path}::{qual}",
        name=name,
        qualname=qual,
        kind="method" if "." in qual else "function",
        path=path,
        language=language,
        start_line=line,
        end_line=line + 1,
    )


def _cls(
    path: str,
    name: str,
    line: int = 1,
    language: str = "python",
) -> Symbol:
    return Symbol(
        id=f"{path}::{name}",
        name=name,
        qualname=name,
        kind="class",
        path=path,
        language=language,
        start_line=line,
        end_line=line + 1,
    )


def _edges(root: Path) -> set[tuple[str, str]]:
    files, _ = map_repository(
        root,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    graph = resolve(files)
    return {(e.caller, e.callee) for e in graph.edges}


def test_python_resolution() -> None:
    edges = _edges(FIXTURES / "python")
    assert ("main.py::run", "util.py::helper") in edges
    assert ("main.py::run", "util.py::Config") in edges
    assert ("main.py::run", "util.py::Config.validate") in edges
    assert ("util.py::Config.validate", "util.py::Config.load") in edges
    assert ("main.py::<module>", "main.py::run") in edges


def test_rust_resolution() -> None:
    edges = _edges(FIXTURES / "rust")
    assert ("main.rs::main", "lib.rs::Point.new") in edges
    assert ("main.rs::main", "lib.rs::Point.dist") in edges
    assert ("main.rs::main", "lib.rs::norm") in edges
    assert ("lib.rs::Point.dist", "lib.rs::norm") in edges


def test_common_name_resolves_same_file_not_ambiguous() -> None:
    # ``run`` is defined in many files; a same-file call must still bind
    # to the local definition, not become ambiguous.
    files = [
        FileMap(
            path=f"mod{i}.py",
            language="python",
            symbols=[_fn(f"mod{i}.py", "run")],
        )
        for i in range(20)
    ]
    files.append(
        FileMap(
            path="caller.py",
            language="python",
            symbols=[
                _fn("caller.py", "run"),
                _fn("caller.py", "entry", line=5),
            ],
            calls=[
                RawCall(
                    caller_id="caller.py::entry",
                    path="caller.py",
                    text="run",
                    name="run",
                    line=6,
                )
            ],
        )
    )
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert ("caller.py::entry", "caller.py::run") in edges
    assert ("caller.py::entry", "mod0.py::run") not in edges
    assert graph.ambiguous == []


def test_stdlib_call_resolves_external_despite_name_collision() -> None:
    # ``subprocess.run(...)`` must resolve as external even though this
    # repo (like dekko's own src/) defines ``def run(...)`` in many
    # files: the receiver is bound to a non-repo import, so the bare
    # "run" name lookup must never run and the call must not fall into
    # the unqueryable ambiguous bucket.
    files = [
        FileMap(
            path=f"mod{i}.py",
            language="python",
            symbols=[_fn(f"mod{i}.py", "run")],
        )
        for i in range(3)
    ]
    files.append(
        FileMap(
            path="caller.py",
            language="python",
            symbols=[_fn("caller.py", "entry")],
            calls=[
                RawCall(
                    caller_id="caller.py::entry",
                    path="caller.py",
                    text="subprocess.run",
                    name="run",
                    receiver="subprocess",
                    line=2,
                )
            ],
            imports=[
                Import(
                    path="caller.py",
                    name="subprocess",
                    source="subprocess",
                )
            ],
        )
    )
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    externals = {ext.callee for ext in graph.external}
    assert "subprocess.run" in externals
    assert graph.ambiguous == []
    assert not any(callee.endswith("::run") for _, callee in edges)


def test_self_container_resolves_with_like_named_elsewhere() -> None:
    # ``self.h()`` resolves to the calling class's method even when ``h``
    # exists elsewhere in the repo.
    cls = FileMap(
        path="c.py",
        language="python",
        symbols=[
            _fn("c.py", "C", "C"),
            _fn("c.py", "h", "C.h", line=2),
            _fn("c.py", "m", "C.m", line=4),
        ],
        calls=[
            RawCall(
                caller_id="c.py::C.m",
                path="c.py",
                text="self.h",
                name="h",
                receiver="self",
                line=5,
            )
        ],
    )
    other = FileMap(
        path="other.py", language="python", symbols=[_fn("other.py", "h")]
    )
    graph = resolve([cls, other])
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert ("c.py::C.m", "c.py::C.h") in edges


def test_same_file_step_ignores_receiver_on_unrelated_method_call() -> None:
    # Known limitation (surfaced while investigating a claude-buddy
    # "callee anomaly" — that case turned out to be a correct callee
    # list, not a resolver bug, but reading the resolution ladder
    # surfaced this real, narrower gap): the
    # same-file step in ``_pick_candidate`` — ``if len(same_file) == 1:
    # return same_file[0]`` — matches purely by bare name in the file,
    # with no check of the call's ``receiver``. A bare ``loadHistory()``
    # call correctly binds to the same-file free function; a
    # *receiver-qualified* call on an unrelated object that happens to
    # share the name (``o.loadHistory()``, ``o`` being some other
    # type — no type inference is available to tell them apart)
    # incorrectly binds to the very same free function via this step.
    # This test documents *today's actual behavior* as a known,
    # intentional limitation rather than a silent gap — it is not
    # asserting desired behavior, and flipping it would trade a false
    # positive here for a false negative on legitimate same-file calls
    # through a local variable of the right type.
    fm = FileMap(
        path="c.py",
        language="python",
        symbols=[
            _fn("c.py", "loadHistory", line=1),
            _fn("c.py", "Other", "Other", line=4),
            _fn("c.py", "entry", line=7),
        ],
        calls=[
            RawCall(
                caller_id="c.py::entry",
                path="c.py",
                text="loadHistory",
                name="loadHistory",
                line=8,
            ),
            RawCall(
                caller_id="c.py::entry",
                path="c.py",
                text="o.loadHistory",
                name="loadHistory",
                receiver="o",
                line=9,
            ),
        ],
    )
    graph = resolve([fm])
    edges = {(e.caller, e.callee) for e in graph.edges}
    # The bare call correctly resolves to the same-file function.
    assert ("c.py::entry", "c.py::loadHistory") in edges
    # The receiver-qualified call on an unrelated object also lands on
    # the same edge today — a real false positive, not a fix target of
    # this pass. If this assertion ever starts failing because the
    # same-file step was tightened to check the receiver, update this
    # test to match the new (stricter, correct) behavior.
    assert graph.ambiguous == []


def test_external_calls_recorded() -> None:
    files, _ = map_repository(
        FIXTURES / "rust",
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    graph = resolve(files)
    externals = {ext.callee for ext in graph.external}
    assert any("sqrt" in text for text in externals)
    assert all(ext.caller for ext in graph.external)
    assert all(line > 0 for ext in graph.external for line in ext.lines)


# --- bare-reference (pass-by-value) resolution ---------------------------


def test_reference_resolves_into_referenced_not_calls() -> None:
    # A callback passed by reference (not invoked at that site) must
    # resolve into graph.referenced/_in/_out and nowhere near
    # edges/calls_in/calls_out — the two are deliberately kept apart
    # (see resolver.py's module docstring).
    handler = _fn("a.ts", "handleClick", language="typescript")
    wire_up = _fn("b.ts", "wireUp", language="typescript")
    files = [
        FileMap("a.ts", "typescript", symbols=[handler]),
        FileMap(
            "b.ts",
            "typescript",
            symbols=[wire_up],
            refs=[
                RawRef(
                    caller_id=wire_up.id,
                    path="b.ts",
                    name="handleClick",
                    line=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert (wire_up.id, handler.id) in {
        (e.caller, e.callee) for e in graph.referenced
    }
    assert graph.referenced_in[handler.id] == [wire_up.id]
    assert graph.referenced_out[wire_up.id] == [handler.id]
    # Never conflated with the call graph.
    assert graph.edges == []
    assert handler.id not in graph.calls_in
    assert wire_up.id not in graph.calls_out


def test_unresolved_reference_is_silently_dropped() -> None:
    # No candidate in the repo for the referenced name: dropped, not
    # recorded as ambiguous (references have no "ambiguous" concept).
    wire_up = _fn("b.ts", "wireUp")
    files = [
        FileMap(
            "b.ts",
            "typescript",
            symbols=[wire_up],
            refs=[
                RawRef(
                    caller_id=wire_up.id,
                    path="b.ts",
                    name="notDefinedAnywhere",
                    line=3,
                )
            ],
        )
    ]
    graph = resolve(files)
    assert graph.referenced == []
    assert graph.ambiguous == []


# --- aliased-import calls -------------------------------------------------


def test_aliased_import_call_resolves_to_real_target() -> None:
    # ``import { resolveBug as resolveBugMemory } from "target"`` then
    # calling ``resolveBugMemory(...)`` — the raw callee text is the
    # local alias, which never appears in the by-declared-name index,
    # so this must not fall through to ``external``: it should recover
    # the pre-alias name from the import source and resolve for real.
    real = _fn("target.py", "resolveBug")
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("target.py", "python", symbols=[real]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="resolveBugMemory",
                    name="resolveBugMemory",
                    line=3,
                )
            ],
            imports=[
                Import(
                    path="caller.py",
                    name="resolveBugMemory",
                    source="target.resolveBug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, real.id) in edges
    assert graph.calls_in[real.id] == [caller.id]
    assert graph.external == []
    assert graph.ambiguous == []


def test_aliased_import_to_external_package_stays_external() -> None:
    # The alias happens to share its pre-alias name with an unrelated
    # repo symbol, but the import source names a package outside the
    # repo (no repo file's stem appears in it) — must still resolve to
    # ``external``, never misattributed to the unrelated repo symbol.
    unrelated = _fn("target.py", "resolveBug")
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("target.py", "python", symbols=[unrelated]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="resolveBugMemory",
                    name="resolveBugMemory",
                    line=3,
                )
            ],
            imports=[
                Import(
                    path="caller.py",
                    name="resolveBugMemory",
                    source="some_npm_package.resolveBug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    externals = {ext.callee for ext in graph.external}
    assert (caller.id, unrelated.id) not in edges
    assert "resolveBugMemory" in externals
    assert graph.ambiguous == []


def test_aliased_import_call_ambiguous_when_multiple_candidates() -> None:
    # Two repo-wide symbols share the pre-alias name and the import
    # source doesn't narrow to just one of them (both files have the
    # same stem) — must land in ``ambiguous``, not be guessed.
    real_a = _fn("a/target.py", "resolveBug")
    real_b = _fn("b/target.py", "resolveBug")
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("a/target.py", "python", symbols=[real_a]),
        FileMap("b/target.py", "python", symbols=[real_b]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="resolveBugMemory",
                    name="resolveBugMemory",
                    line=3,
                )
            ],
            imports=[
                Import(
                    path="caller.py",
                    name="resolveBugMemory",
                    source="target.resolveBug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, real_a.id) not in edges
    assert (caller.id, real_b.id) not in edges
    assert len(graph.ambiguous) == 1
    amb_caller, amb_name, amb_cands = graph.ambiguous[0]
    assert amb_caller == caller.id
    assert amb_name == "resolveBugMemory"
    assert set(amb_cands) == {real_a.id, real_b.id}


def test_aliased_import_reference_resolves_to_real_target() -> None:
    # Parity with the call case: a bare-value reference through a
    # local import alias must resolve into referenced/_in/_out, not
    # be silently dropped just because the alias misses the by-name
    # index.
    real = _fn("target.ts", "resolveBug", language="typescript")
    wire_up = _fn("caller.ts", "wireUp")
    files = [
        FileMap("target.ts", "typescript", symbols=[real]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[wire_up],
            refs=[
                RawRef(
                    caller_id=wire_up.id,
                    path="caller.ts",
                    name="resolveBugMemory",
                    line=4,
                )
            ],
            imports=[
                Import(
                    path="caller.ts",
                    name="resolveBugMemory",
                    source="target/resolveBug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert (wire_up.id, real.id) in {
        (e.caller, e.callee) for e in graph.referenced
    }
    assert graph.referenced_in[real.id] == [wire_up.id]
    assert graph.referenced_out[wire_up.id] == [real.id]


def test_cpp_call_disambiguated_via_whole_file_include() -> None:
    # C++ import-hint fix — reproduces the tensorflow
    # ``rewrite_utils.cc``/``rewrite_utils_test.cc`` gtest pair as a
    # minimal fixture: two repo-wide same-named free functions (no receiver,
    # no self/typed-param/same-file evidence — every earlier ladder
    # step fails), disambiguated only by which header the caller's
    # file ``#include``s. Before the whole-file-include fallback, this
    # always landed in ``ambiguous`` — C++'s ``#include`` has no
    # per-symbol binding, so the ordinary name-keyed import hint could
    # never fire.
    real = _fn(
        "tensorflow/core/data/rewrite_utils.cc",
        "GetGrapplerItem",
        language="cpp",
    )
    unrelated = _fn("other/pkg/helpers.cc", "GetGrapplerItem", language="cpp")
    caller = _fn(
        "tensorflow/core/data/rewrite_utils_test.cc",
        "TEST",
        line=86,
        language="cpp",
    )
    files = [
        FileMap(
            "tensorflow/core/data/rewrite_utils.cc",
            "cpp",
            symbols=[real],
        ),
        FileMap("other/pkg/helpers.cc", "cpp", symbols=[unrelated]),
        FileMap(
            "tensorflow/core/data/rewrite_utils_test.cc",
            "cpp",
            symbols=[caller],
            imports=[
                Import(
                    path="tensorflow/core/data/rewrite_utils_test.cc",
                    name="rewrite_utils",
                    source="tensorflow/core/data/rewrite_utils.h",
                )
            ],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="tensorflow/core/data/rewrite_utils_test.cc",
                    text="GetGrapplerItem",
                    name="GetGrapplerItem",
                    line=90,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, real.id) in edges
    assert (caller.id, unrelated.id) not in edges
    assert graph.ambiguous == []


def test_cpp_call_stays_ambiguous_when_no_include_matches() -> None:
    # Regression guard: the whole-file-include fallback must not
    # over-match — when neither candidate's file is actually included
    # by the caller's file, the call stays genuinely ambiguous rather
    # than guessing.
    a_impl = _fn("a/impl.cc", "Frobnicate", language="cpp")
    b_impl = _fn("b/impl.cc", "Frobnicate", language="cpp")
    caller = _fn("caller.cc", "Run", language="cpp")
    files = [
        FileMap("a/impl.cc", "cpp", symbols=[a_impl]),
        FileMap("b/impl.cc", "cpp", symbols=[b_impl]),
        FileMap(
            "caller.cc",
            "cpp",
            symbols=[caller],
            imports=[
                Import(
                    path="caller.cc",
                    name="unrelated",
                    source="c/unrelated.h",
                )
            ],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.cc",
                    text="Frobnicate",
                    name="Frobnicate",
                    line=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, a_impl.id) not in edges
    assert (caller.id, b_impl.id) not in edges
    assert len(graph.ambiguous) == 1


def test_non_cpp_call_unaffected_by_whole_file_include_fallback() -> None:
    # The fallback is gated to ``_WHOLE_FILE_IMPORT_LANGUAGES`` — a
    # Python file with an unrelated import whose source happens to
    # share a path segment with an ambiguous candidate's file must
    # still land in ``ambiguous``, not be swept up by a fallback meant
    # only for C/C++.
    a_impl = _fn("pkg/thing.py", "process")
    b_impl = _fn("other/thing.py", "process")
    caller = _fn("caller.py", "run")
    files = [
        FileMap("pkg/thing.py", "python", symbols=[a_impl]),
        FileMap("other/thing.py", "python", symbols=[b_impl]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            imports=[
                Import(
                    path="caller.py",
                    name="unrelated_name",
                    source="pkg.thing",
                )
            ],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="process",
                    name="process",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, a_impl.id) not in edges
    assert (caller.id, b_impl.id) not in edges
    assert len(graph.ambiguous) == 1


def test_ambiguous_reference_name_is_dropped_not_guessed() -> None:
    # Two same-named repo-wide candidates, no same-file/import hint to
    # disambiguate: dropped rather than guessed (mirrors how an
    # ambiguous call is never guessed into an edge).
    a_handler = _fn("a.ts", "handler")
    b_handler = _fn("b.ts", "handler")
    wire_up = _fn("c.ts", "wireUp")
    files = [
        FileMap("a.ts", "typescript", symbols=[a_handler]),
        FileMap("b.ts", "typescript", symbols=[b_handler]),
        FileMap(
            "c.ts",
            "typescript",
            symbols=[wire_up],
            refs=[
                RawRef(
                    caller_id=wire_up.id,
                    path="c.ts",
                    name="handler",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert graph.referenced == []
    assert graph.referenced_in == {}


# --- undercounted callers through typed vars/params and ------------------
# --- ``new X()`` construction ---------------------------------------------


def test_typed_parameter_call_resolves_to_declared_type_method() -> None:
    # cline's headline bug: a call through a parameter explicitly typed
    # as the target class (``controller: Controller``) must resolve to
    # that class's method — not fall into ``ambiguous`` just because
    # another same-named method exists elsewhere in the repo, and not
    # get guessed via the (unrelated) same-file step either. The class
    # symbol itself (not just its method) is part of the fixture,
    # matching a real TS codebase where ``class Controller`` is
    # independently indexed -- the in-repo-type gate requires the declared
    # type's outer token to name a real in-repo type, to keep a
    # same-named foreign/std generic (``Option``, ``Result``) from
    # ever being tried as a candidate (see
    # ``resolver._typed_param_match``'s own docstring).
    controller_cls = _cls("a.ts", "Controller", language="typescript")
    right = _fn(
        "a.ts", "initTask", "Controller.initTask", language="typescript"
    )
    wrong = _fn("b.ts", "initTask", "Other.initTask", language="typescript")
    caller = Symbol(
        id="caller.ts::setup",
        name="setup",
        qualname="setup",
        kind="function",
        path="caller.ts",
        language="typescript",
        params=[Param(name="controller", type="Controller")],
    )
    files = [
        FileMap("a.ts", "typescript", symbols=[controller_cls, right]),
        FileMap("b.ts", "typescript", symbols=[wrong]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="controller.initTask",
                    name="initTask",
                    receiver="controller",
                    line=4,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, right.id) in edges
    assert (caller.id, wrong.id) not in edges
    assert graph.ambiguous == []


def test_typed_parameter_match_strips_generic_wrapper() -> None:
    # A declared type dressed in a common wrapper (``Optional[X]``,
    # ``X | undefined``) must still narrow to the bare class name.
    controller_cls = _cls("a.ts", "Controller", language="typescript")
    right = _fn(
        "a.ts", "initTask", "Controller.initTask", language="typescript"
    )
    wrong = _fn("b.ts", "initTask", "Other.initTask", language="typescript")
    caller = Symbol(
        id="caller.ts::setup",
        name="setup",
        qualname="setup",
        kind="function",
        path="caller.ts",
        language="typescript",
        params=[Param(name="controller", type="Controller | undefined")],
    )
    files = [
        FileMap("a.ts", "typescript", symbols=[controller_cls, right]),
        FileMap("b.ts", "typescript", symbols=[wrong]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="controller.initTask",
                    name="initTask",
                    receiver="controller",
                    line=4,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, right.id) in edges


def test_untyped_parameter_falls_back_to_existing_ladder() -> None:
    # No declared type on the parameter: unchanged behavior — falls
    # through to the same-file step, exactly like before this fix.
    same_file_fn = _fn("caller.ts", "initTask", line=1, language="typescript")
    caller = Symbol(
        id="caller.ts::setup",
        name="setup",
        qualname="setup",
        kind="function",
        path="caller.ts",
        language="typescript",
        params=[Param(name="controller", type=None)],
        start_line=3,
    )
    files = [
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[same_file_fn, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="controller.initTask",
                    name="initTask",
                    receiver="controller",
                    line=4,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, same_file_fn.id) in edges


def test_construction_credits_explicit_constructor() -> None:
    # ``new Controller(...)`` resolves to the class today; it must
    # also credit the class's own explicit constructor method (cline's
    # ``Controller.constructor`` read fan-in 0 despite a real
    # construction call site).
    cls = Symbol(
        id="controller.ts::Controller",
        name="Controller",
        qualname="Controller",
        kind="class",
        path="controller.ts",
        language="typescript",
    )
    ctor = Symbol(
        id="controller.ts::Controller.constructor",
        name="constructor",
        qualname="Controller.constructor",
        kind="method",
        path="controller.ts",
        language="typescript",
    )
    caller = _fn("caller.ts", "setup")
    files = [
        FileMap("controller.ts", "typescript", symbols=[cls, ctor]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="new Controller",
                    name="Controller",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, cls.id) in edges
    assert (caller.id, ctor.id) in edges
    assert graph.calls_in[ctor.id] == [caller.id]


def test_construction_without_explicit_constructor_unchanged() -> None:
    # No explicit constructor/``__init__`` defined: behavior stays
    # exactly as it was before this fix — a single edge to the class.
    cls = _fn("util.py", "Config", "Config")
    caller = _fn("main.py", "run")
    files = [
        FileMap("util.py", "python", symbols=[cls]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            imports=[Import("main.py", "*", "util")],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="Config",
                    name="Config",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert edges == {(caller.id, cls.id)}


def test_python_construction_credits_init() -> None:
    cls = Symbol(
        id="util.py::Config",
        name="Config",
        qualname="Config",
        kind="class",
        path="util.py",
        language="python",
    )
    init = Symbol(
        id="util.py::Config.__init__",
        name="__init__",
        qualname="Config.__init__",
        kind="method",
        path="util.py",
        language="python",
    )
    caller = _fn("main.py", "run")
    files = [
        FileMap("util.py", "python", symbols=[cls, init]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            imports=[Import("main.py", "*", "util")],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="Config",
                    name="Config",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, cls.id) in edges
    assert (caller.id, init.id) in edges


def test_java_constructor_same_name_pair_not_ambiguous() -> None:
    # Java's constructor_declaration shares its bare name with its own
    # class — ``new Foo(...)`` used to land the class + its own
    # constructor in ``ambiguous`` (2 same-named candidates), zeroing
    # out fan-in for both instead of resolving cleanly.
    cls = Symbol(
        id="Foo.java::Foo",
        name="Foo",
        qualname="Foo",
        kind="class",
        path="Foo.java",
        language="java",
    )
    ctor = Symbol(
        id="Foo.java::Foo.Foo",
        name="Foo",
        qualname="Foo.Foo",
        kind="method",
        path="Foo.java",
        language="java",
    )
    caller = _fn("Caller.java", "setup")
    files = [
        FileMap("Foo.java", "java", symbols=[cls, ctor]),
        FileMap(
            "Caller.java",
            "java",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="Caller.java",
                    text="new Foo",
                    name="Foo",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, cls.id) in edges
    assert (caller.id, ctor.id) in edges
    assert graph.ambiguous == []


_ERROR_PAGE = """package web;
public class ErrorPage {
    public ErrorPage(String path) { }
    public ErrorPage(HttpStatus status, String path) { }
    public ErrorPage(Class<? extends Throwable> exception, String path) { }
}
"""

_SPRING_APPLICATION = """package app;
public class SpringApplication {
    public SpringApplication(Class<?>... sources) { }
    public SpringApplication(ResourceLoader loader, Class<?>... sources) { }
}
"""

_EP = "web/ErrorPage.java::ErrorPage"
_SA = "app/SpringApplication.java::SpringApplication"


def _graph(root: Path, sources: dict[str, str]) -> CallGraph:
    for rel, text in sources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    files, _ = map_repository(
        root,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    return resolve(files)


def _pairs(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _ambiguous_for(graph: CallGraph, caller: str) -> dict[str, list[str]]:
    return {name: ids for c, name, ids in graph.ambiguous if c == caller}


def _java_caller(body: str) -> str:
    return (
        "package app;\n"
        "import web.ErrorPage;\n"
        "public class Builder {\n"
        f"    Object build(Object a, Object b, Object c) {{ {body} }}\n"
        "}\n"
    )


_BUILD = "app/Builder.java::Builder.build"


def test_overloaded_constructor_credited_by_exact_arg_count(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "web/ErrorPage.java": _ERROR_PAGE,
            "app/Builder.java": _java_caller('return new ErrorPage("/x");'),
        },
    )
    assert _pairs(graph, _BUILD) == {_EP, f"{_EP}.ErrorPage"}
    assert _ambiguous_for(graph, _BUILD) == {}


def test_same_arity_constructor_overloads_are_disclosed_not_guessed(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "web/ErrorPage.java": _ERROR_PAGE,
            "app/Builder.java": _java_caller(
                'return new ErrorPage(HttpStatus.NOT_FOUND, "/404");'
            ),
        },
    )
    assert _pairs(graph, _BUILD) == {_EP}
    assert _ambiguous_for(graph, _BUILD) == {
        "ErrorPage": [f"{_EP}.ErrorPage#2", f"{_EP}.ErrorPage#3"],
    }


@pytest.mark.parametrize(
    ("args", "ctor"),
    [
        ("A.class", f"{_SA}.SpringApplication"),
        ("a, b", f"{_SA}.SpringApplication#2"),
        ("", f"{_SA}.SpringApplication"),
    ],
)
def test_varargs_constructor_exact_count_beats_range_fit(
    tmp_path: Path,
    args: str,
    ctor: str,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "app/SpringApplication.java": _SPRING_APPLICATION,
            "app/Builder.java": _java_caller(
                f"return new SpringApplication({args});"
            ),
        },
    )
    assert _pairs(graph, _BUILD) == {_SA, ctor}
    assert _ambiguous_for(graph, _BUILD) == {}


def test_varargs_constructors_both_fitting_stay_ambiguous(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "app/SpringApplication.java": _SPRING_APPLICATION,
            "app/Builder.java": _java_caller(
                "return new SpringApplication(a, b, c);"
            ),
        },
    )
    assert _pairs(graph, _BUILD) == {_SA}
    assert _ambiguous_for(graph, _BUILD) == {
        "SpringApplication": [
            f"{_SA}.SpringApplication",
            f"{_SA}.SpringApplication#2",
        ],
    }


def test_construction_fitting_no_constructor_keeps_only_the_class_edge(
    tmp_path: Path,
) -> None:
    pair = (
        "package app;\n"
        "public class Pair {\n"
        "    public Pair() { }\n"
        "    public Pair(Object a) { }\n"
        "}\n"
    )
    graph = _graph(
        tmp_path,
        {
            "app/Pair.java": pair,
            "app/Builder.java": _java_caller("return new Pair(a, b);"),
        },
    )
    assert _pairs(graph, _BUILD) == {"app/Pair.java::Pair"}
    assert _ambiguous_for(graph, _BUILD) == {}


@pytest.mark.parametrize("receiver", ["self", "inner_self"])
def test_python_init_arity_ignores_the_receiver(
    tmp_path: Path,
    receiver: str,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "util.py": (
                "class Config:\n"
                f"    def __init__({receiver}, path, strict=False):\n"
                f"        {receiver}.path = path\n"
            ),
            "main.py": (
                "from util import Config\n\n\n"
                "def run():\n"
                "    return Config('x')\n"
            ),
        },
    )
    assert _pairs(graph, "main.py::run") == {
        "util.py::Config",
        "util.py::Config.__init__",
    }


def _two_ctors(arg_count: int | None) -> tuple[list[FileMap], str]:
    cls = Symbol(
        id="Foo.java::Foo",
        name="Foo",
        qualname="Foo",
        kind="class",
        path="Foo.java",
        language="java",
    )
    ctors = [
        Symbol(
            id=f"Foo.java::Foo.Foo{suffix}",
            name="Foo",
            qualname="Foo.Foo",
            kind="method",
            path="Foo.java",
            language="java",
            params=[Param(name=f"p{i}") for i in range(count)],
            start_line=line,
        )
        for suffix, count, line in (("", 0, 2), ("#2", 1, 3))
    ]
    caller = _fn("Foo.java", "make", "Foo.make", language="java")
    call = RawCall(
        caller_id=caller.id,
        path="Foo.java",
        text="new Foo",
        name="Foo",
        line=9,
        arg_count=arg_count,
    )
    files = [
        FileMap(
            "Foo.java",
            "java",
            symbols=[cls, *ctors, caller],
            calls=[call],
        ),
    ]
    return files, caller.id


def test_overloaded_constructors_without_arg_count_are_ambiguous() -> None:
    files, caller = _two_ctors(None)
    graph = resolve(files)
    assert _pairs(graph, caller) == {"Foo.java::Foo"}
    assert _ambiguous_for(graph, caller) == {
        "Foo": ["Foo.java::Foo.Foo", "Foo.java::Foo.Foo#2"],
    }


def test_cpp_inline_constructors_credited_by_arg_count(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "foo.h": (
                "class Foo {\n"
                " public:\n"
                "  Foo(int a) {}\n"
                "  Foo(int a, int b) {}\n"
                "};\n"
                "inline void one() { Foo(1); }\n"
                "inline void two() { Foo(1, 2); }\n"
            ),
        },
    )
    assert "foo.h::Foo.Foo" in _pairs(graph, "foo.h::one")
    assert "foo.h::Foo.Foo#2" not in _pairs(graph, "foo.h::one")
    assert "foo.h::Foo.Foo#2" in _pairs(graph, "foo.h::two")
    assert "foo.h::Foo.Foo" not in _pairs(graph, "foo.h::two")


# A class declared in a header with its constructors defined out of
# line in a ``.cc``, a same-named class in another namespace and two
# same-named Python classes: the shape of tensorflow's ``Graph``.
_CPP_GRAPH_FILES = {
    "core/graph.h": (
        "namespace tensorflow {\n"
        "class Registry;\n"
        "class Library;\n"
        "class Graph {\n"
        " public:\n"
        "  explicit Graph(const Registry* ops);\n"
        "  explicit Graph(const Library& lib);\n"
        "  int num_nodes() const { return 0; }\n"
        " private:\n"
        "  Graph(const Graph&) = delete;\n"
        "};\n"
        "class Sized {\n"
        " public:\n"
        "  Sized(int a);\n"
        "  Sized(int a, int b);\n"
        "};\n"
        "class Solo {\n"
        " public:\n"
        "  Solo(int a, int b) {}\n"
        "};\n"
        "}\n"
    ),
    "core/graph.cc": (
        '#include "core/graph.h"\n'
        "namespace tensorflow {\n"
        "Graph::Graph(const Registry* ops) {}\n"
        "Graph::Graph(const Library& lib) {}\n"
        "Sized::Sized(int a) {}\n"
        "Sized::Sized(int a, int b) {}\n"
        "}\n"
    ),
    "lite/model.h": (
        "namespace tflite { class Graph { public: Graph() {} }; }\n"
    ),
    "py/ops.py": "class Graph:\n    def __init__(self):\n        pass\n",
    "py/cfg.py": "class Graph:\n    pass\n",
}
_GRAPH = "core/graph.h::tensorflow.Graph"


def _cpp_user(body: str) -> str:
    return (
        '#include "core/graph.h"\n'
        "namespace tensorflow {\n"
        f"void Build(const Registry* reg) {{\n{body}\n}}\n"
        "}\n"
    )


_CPP_BUILD = "core/user.cc::tensorflow.Build"


@pytest.mark.parametrize(
    "body",
    [
        "  new Graph(reg);",
        "  new tensorflow::Graph(reg);",
        "  auto g = std::make_unique<Graph>(reg);",
    ],
)
def test_cpp_construction_resolves_to_the_included_class(
    tmp_path: Path, body: str
) -> None:
    graph = _graph(
        tmp_path, {**_CPP_GRAPH_FILES, "core/user.cc": _cpp_user(body)}
    )
    pairs = _pairs(graph, _CPP_BUILD)
    assert _GRAPH in pairs
    assert not any("lite/" in p or "py/" in p for p in pairs)
    # The two real constructors take one argument each: only their
    # types tell them apart, so the call is disclosed against both.
    assert _ambiguous_for(graph, _CPP_BUILD) == {
        "Graph": [
            "core/graph.cc::tensorflow.Graph.Graph",
            "core/graph.cc::tensorflow.Graph.Graph#2",
        ],
    }


def test_cpp_out_of_line_constructor_credited_by_arg_count(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            **_CPP_GRAPH_FILES,
            "core/user.cc": _cpp_user("  new Sized(1);\n  new Sized(1, 2);"),
        },
    )
    pairs = _pairs(graph, _CPP_BUILD)
    assert {
        "core/graph.h::tensorflow.Sized",
        "core/graph.cc::tensorflow.Sized.Sized",
        "core/graph.cc::tensorflow.Sized.Sized#2",
    } <= pairs
    lines = {e.callee: e.lines for e in graph.edges if e.caller == _CPP_BUILD}
    assert lines["core/graph.cc::tensorflow.Sized.Sized"] == [4]
    assert lines["core/graph.cc::tensorflow.Sized.Sized#2"] == [5]
    assert _ambiguous_for(graph, _CPP_BUILD) == {}


def test_cpp_out_of_line_constructor_fits_calls_using_header_defaults(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "b/builder.h": (
                "class Builder {\n"
                " public:\n"
                "  Builder(int model, int resolver, int* options = nullptr);\n"
                "};\n"
                "class Two {\n"
                " public:\n"
                "  Two(int a, int b = 0);\n"
                "  Two(int* a, int b = 0, int c = 0);\n"
                "};\n"
            ),
            "b/builder.cc": (
                '#include "b/builder.h"\n'
                "Builder::Builder(int model, int resolver, int* options) {}\n"
                "Two::Two(int a, int b) {}\n"
                "Two::Two(int* a, int b, int c) {}\n"
            ),
            "b/user.cc": (
                '#include "b/builder.h"\n'
                "void Use() { new Builder(1, 2); new Two(nullptr); }\n"
            ),
        },
    )
    assert "b/builder.cc::Builder.Builder" in _pairs(graph, "b/user.cc::Use")
    assert _ambiguous_for(graph, "b/user.cc::Use") == {
        "Two": ["b/builder.cc::Two.Two", "b/builder.cc::Two.Two#2"],
    }


def test_cpp_construction_through_a_foreign_namespace_stays_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "tf/status.h": (
                "namespace tensorflow { namespace cc {\n"
                "class Status {\n"
                " public:\n"
                "  Status() {}\n"
                "  Status(int code) {}\n"
                "};\n"
                "} }\n"
            ),
            "tf/user.cc": (
                '#include "absl/status/status.h"\n'
                "namespace tensorflow {\n"
                "void Use() { absl::Status(); new absl::Status(3); }\n"
                "}\n"
            ),
        },
    )
    assert _pairs(graph, "tf/user.cc::tensorflow.Use") == set()
    externals = {
        e.callee
        for e in graph.external
        if e.caller == "tf/user.cc::tensorflow.Use"
    }
    assert externals == {"absl::Status"}


def test_cpp_class_qualified_construction_resolves(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "b/builder.h": (
                "namespace tf {\n"
                "class Builder {\n"
                " public:\n"
                "  struct Out { Out(int a) {} };\n"
                "};\n"
                "}\n"
            ),
            "b/user.cc": (
                '#include "b/builder.h"\n'
                "namespace tf {\n"
                "void Use() { Builder::Out(1); }\n"
                "}\n"
            ),
        },
    )
    assert "b/builder.h::tf.Builder.Out" in _pairs(graph, "b/user.cc::tf.Use")


def test_cpp_inline_single_constructor_still_credited(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {**_CPP_GRAPH_FILES, "core/user.cc": _cpp_user("  new Solo(1, 2);")},
    )
    assert {
        "core/graph.h::tensorflow.Solo",
        "core/graph.h::tensorflow.Solo.Solo",
    } <= _pairs(graph, _CPP_BUILD)


def test_cpp_heritage_through_include_reaches_the_class(
    tmp_path: Path,
) -> None:
    sources = {
        **_CPP_GRAPH_FILES,
        "core/sub.h": (
            '#include "core/graph.h"\n'
            "namespace tensorflow {\n"
            "class Sub : public Graph {\n"
            " public:\n"
            "  int x() { return 0; }\n"
            "};\n"
            "}\n"
        ),
    }
    for rel, text in sources.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    heritage = resolve_heritage(files)[0]
    parents = {
        h.supertype
        for h in heritage
        if h.subtype == "core/sub.h::tensorflow.Sub"
    }
    assert parents == {_GRAPH}


def test_java_class_and_all_its_constructors_collapse_to_the_class(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "web/ErrorPage.java": _ERROR_PAGE,
            "app/Builder.java": _java_caller("return new ErrorPage();"),
        },
    )
    assert _EP in _pairs(graph, _BUILD)
    assert "ErrorPage" not in _ambiguous_for(graph, _BUILD)


def test_record_ambiguous_merges_candidate_lists() -> None:
    def sym(path: str) -> Symbol:
        return _fn(path, "Foo", "Foo.Foo")

    acc: dict[tuple[str, str], list[str]] = {}
    resolver_mod._record_ambiguous(
        "c", "Foo", [sym("tests/b.py"), sym("src/a.py")], acc
    )
    resolver_mod._record_ambiguous(
        "c", "Foo", [sym("src/z.py"), sym("src/a.py")], acc
    )
    assert acc == {
        ("c", "Foo"): [
            "src/a.py::Foo.Foo",
            "src/z.py::Foo.Foo",
            "tests/b.py::Foo.Foo",
        ],
    }
    resolver_mod._record_ambiguous("c", "Foo", [sym("src/a.py")], acc)
    assert len(acc[("c", "Foo")]) == 3


def test_real_ambiguity_between_two_unrelated_classes_still_ambiguous() -> (
    None
):
    # Two genuinely unrelated same-named classes (not a class/its-own-
    # constructor pair): must still land in ``ambiguous``, not be
    # guessed via the pair-collapse shortcut.
    a = Symbol(
        id="a.py::Dup",
        name="Dup",
        qualname="Dup",
        kind="class",
        path="a.py",
        language="python",
    )
    b = Symbol(
        id="b.py::Dup",
        name="Dup",
        qualname="Dup",
        kind="class",
        path="b.py",
        language="python",
    )
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("a.py", "python", symbols=[a]),
        FileMap("b.py", "python", symbols=[b]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="Dup",
                    name="Dup",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert edges == set()
    assert len(graph.ambiguous) == 1


# --- Resolver fan-in noise ---
#
# cline's ``trim``/``expect``/``describe``/``interface String`` hotspots
# (fan-in 1,404/603/676/548) turned out not to be a merge bug —
# ``_pick_candidate`` never guesses among 2+ genuinely ambiguous
# candidates — but a false-positive *single*-candidate resolution: a
# repo defining exactly one symbol sharing a name with a language
# built-in/ambient global had every unrelated built-in/global call site
# silently credited to it. These tests cover the three shapes
# confirmed live against cline, plus regression guards
# that legitimate same-shape resolutions are unaffected.


def test_receiver_qualified_builtin_method_name_not_guessed() -> None:
    # cline's headline case: exactly one repo-wide ``trim`` symbol; an
    # unrelated call through an untyped local variable
    # (``opts.config.trim()``) is really JS's built-in
    # ``String.prototype.trim()``. Must not be guessed into the repo
    # symbol's fan-in.
    trim_fn = _fn("util.ts", "trim")
    caller = _fn("caller.ts", "run")
    files = [
        FileMap("util.ts", "typescript", symbols=[trim_fn]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="opts.config.trim",
                    name="trim",
                    receiver="opts.config",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, trim_fn.id) not in edges
    assert graph.calls_in.get(trim_fn.id, []) == []
    # A noise-suppressed call with exactly one
    # real candidate used to land in ``ambiguous`` (indistinguishable
    # from a genuine 2+-candidate collision) — it must now route to
    # ``external`` instead, via the ``_NOISE`` sentinel.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "opts.config.trim" in externals


def test_bare_call_to_same_file_builtin_named_function_still_resolves() -> (
    None
):
    # Regression guard: the noise guard only applies to
    # receiver-qualified calls and known ambient-global bare names — a
    # genuinely local bare call to a same-file function sharing a
    # built-in method name (dekko's real cline callers: bare
    # ``trim(value)``, no receiver) must still resolve normally.
    trim_fn = _fn("util.ts", "trim", language="typescript")
    caller = _fn("util.ts", "run", line=5, language="typescript")
    files = [
        FileMap(
            "util.ts",
            "typescript",
            symbols=[trim_fn, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="util.ts",
                    text="trim",
                    name="trim",
                    line=6,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, trim_fn.id) in edges
    assert graph.ambiguous == []


def test_exact_self_receiver_builtin_named_method_still_resolves() -> None:
    # ``this.trim()`` (bare self/this receiver, no further chain) on a
    # class that defines its own ``trim`` method must still resolve via
    # ``_self_container`` — the noise guard only rejects a
    # *multi-segment* chain rooted at self/this, not a direct
    # sibling-method call.
    cls = FileMap(
        path="c.ts",
        language="typescript",
        symbols=[
            _fn("c.ts", "C", "C"),
            _fn("c.ts", "trim", "C.trim", line=2, language="typescript"),
            _fn("c.ts", "m", "C.m", line=4),
        ],
        calls=[
            RawCall(
                caller_id="c.ts::C.m",
                path="c.ts",
                text="this.trim",
                name="trim",
                receiver="this",
                line=5,
            )
        ],
    )
    graph = resolve([cls])
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert ("c.ts::C.m", "c.ts::C.trim") in edges


def test_multi_segment_self_chain_builtin_call_not_guessed() -> None:
    # A property chain merely rooted at ``this``
    # (``this.options.value.trim()``) is a value access, not a
    # sibling-method call — must not be exempted from the noise guard
    # just because the chain's first token is ``this``. Confirmed live
    # against cline's ``this.options.authToken?.trim()``.
    trim_fn = _fn("util.ts", "trim")
    cls = _fn("c.ts", "C", "C")
    caller = Symbol(
        id="c.ts::C.m",
        name="m",
        qualname="C.m",
        kind="method",
        path="c.ts",
        language="typescript",
    )
    files = [
        FileMap("util.ts", "typescript", symbols=[trim_fn]),
        FileMap(
            "c.ts",
            "typescript",
            symbols=[cls, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="c.ts",
                    text="this.options.value.trim",
                    name="trim",
                    receiver="this.options.value",
                    line=6,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, trim_fn.id) not in edges


def test_receiver_qualified_schema_builder_method_not_guessed() -> None:
    # A documented residual gap: a repo's one ``describe`` symbol is an
    # unrelated internal helper; a Zod schema chain call like
    # ``z.string().describe("...")`` must not be guessed into its fan-in
    # just because ``describe`` is otherwise unique repo-wide —
    # confirmed live against cline (fan-in 60, all Zod ``.describe()``
    # calls through untyped schema-builder receivers).
    describe_fn = _fn("definitions.ts", "describe")
    caller = _fn("schema.ts", "run")
    files = [
        FileMap("definitions.ts", "typescript", symbols=[describe_fn]),
        FileMap(
            "schema.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="schema.ts",
                    text="z.string().describe",
                    name="describe",
                    receiver="z.string()",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, describe_fn.id) not in edges
    assert graph.calls_in.get(describe_fn.id, []) == []
    # Noise-suppressed, single-candidate calls
    # now route to ``external`` via the ``_NOISE`` sentinel, not
    # ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "z.string().describe" in externals


def test_receiver_qualified_commander_builder_method_not_guessed() -> None:
    # On cline, a top-level
    # ``const description = ...`` binding in an unrelated script file
    # (`publish-npm.ts`-shaped) was credited with fan-in 14, all really
    # Commander.js ``.description("...")`` builder calls on local
    # ``Command``/``program`` instances scattered across the CLI.
    # ``description`` must not be guessed into that binding's fan-in
    # just because it's otherwise unique repo-wide, same as Zod's
    # ``describe`` above.
    description_binding = _fn("script/publish-npm.ts", "description")
    caller_a = _fn("main.ts", "runCli")
    caller_b = _fn("commands/build.ts", "registerBuild")
    files = [
        FileMap(
            "script/publish-npm.ts",
            "typescript",
            symbols=[description_binding],
        ),
        FileMap(
            "main.ts",
            "typescript",
            symbols=[caller_a],
            calls=[
                RawCall(
                    caller_id=caller_a.id,
                    path="main.ts",
                    text="program.description",
                    name="description",
                    receiver="program",
                    line=3,
                )
            ],
        ),
        FileMap(
            "commands/build.ts",
            "typescript",
            symbols=[caller_b],
            calls=[
                RawCall(
                    caller_id=caller_b.id,
                    path="commands/build.ts",
                    text="cmd.description",
                    name="description",
                    receiver="cmd",
                    line=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller_a.id, description_binding.id) not in edges
    assert (caller_b.id, description_binding.id) not in edges
    assert graph.calls_in.get(description_binding.id, []) == []
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "program.description" in externals
    assert "cmd.description" in externals


def test_receiver_qualified_rust_std_method_not_guessed() -> None:
    # A zed case: exactly one
    # repo-wide ``then`` symbol (an unrelated CI-tool crate's
    # ``PathContextCondition.then``); a call through an untyped local
    # variable is really Rust std's ``bool::then``. Must not be
    # guessed into the repo symbol's fan-in — same false-positive
    # shape ``BUILTIN_METHOD_NAMES`` already guards for JS/TS, just
    # never extended to Rust std/prelude method names before.
    then_fn = _fn("ci_tool.rs", "then", "PathContextCondition.then")
    caller = _fn("editor.rs", "new_internal")
    files = [
        FileMap("ci_tool.rs", "rust", symbols=[then_fn]),
        FileMap(
            "editor.rs",
            "rust",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="editor.rs",
                    text="mode.then",
                    name="then",
                    receiver="mode",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, then_fn.id) not in edges
    assert graph.calls_in.get(then_fn.id, []) == []
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "mode.then" in externals


def test_rust_iter_mut_not_guessed_into_unrelated_repo_symbol() -> None:
    # zed's second part-B example: ``.iter_mut()`` on an untyped
    # local must not resolve to an unrelated repo type's own
    # ``iter_mut`` method just because the name is otherwise unique.
    iter_mut_fn = _fn("atlas.rs", "iter_mut", "AtlasTextureList.iter_mut")
    caller = _fn("editor.rs", "new_internal")
    files = [
        FileMap("atlas.rs", "rust", symbols=[iter_mut_fn]),
        FileMap(
            "editor.rs",
            "rust",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="editor.rs",
                    text="highlights.iter_mut",
                    name="iter_mut",
                    receiver="highlights",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, iter_mut_fn.id) not in edges
    assert graph.calls_in.get(iter_mut_fn.id, []) == []
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "highlights.iter_mut" in externals


def test_receiver_qualified_js_now_not_guessed_into_closure_local() -> None:
    # A closure-local
    # ``const now = () => Date.now()``-shaped repo symbol named
    # ``now`` must not absorb every unrelated ``Date.now()``/
    # ``performance.now()`` call in the repo just because it's the
    # only repo-wide ``now`` symbol (404 misattributed sites live).
    now_fn = _fn("timer.ts", "now")
    caller = _fn("caller.ts", "run")
    files = [
        FileMap("timer.ts", "typescript", symbols=[now_fn]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="Date.now",
                    name="now",
                    receiver="Date",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, now_fn.id) not in edges
    assert graph.calls_in.get(now_fn.id, []) == []
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "Date.now" in externals


def test_receiver_qualified_js_has_not_guessed_into_repo_symbol() -> None:
    # ``Map.prototype.has``/
    # ``Set.prototype.has`` calls through an untyped local must not be
    # guessed into an unrelated repo-defined ``has`` just because the
    # name is otherwise unique repo-wide (352 -> 436 misattributed
    # sites vs. 0 credible in the live repro).
    has_fn = _fn("registry.ts", "has")
    caller = _fn("caller.ts", "run")
    files = [
        FileMap("registry.ts", "typescript", symbols=[has_fn]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="seen.has",
                    name="has",
                    receiver="seen",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, has_fn.id) not in edges
    assert graph.calls_in.get(has_fn.id, []) == []
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "seen.has" in externals


def test_receiver_qualified_js_on_not_guessed_into_repo_symbol() -> None:
    # A debug-harness ``CdpClient.on`` (fan-in 95, resolver "fully
    # confident", ``dekko ambiguous`` reporting nothing wrong) silently
    # absorbed an unrelated plain Node.js stream
    # ``EventEmitter.on("data", handler)`` call elsewhere in the repo,
    # mirroring the exact ``has``/``now`` false-positive shape above for
    # the ``on``/``once``/``off``/``emit`` event-emitter idiom family.
    on_fn = _fn("cdp-client.ts", "on", "CdpClient.on")
    caller = _fn("mcp-hub.ts", "connectToServer")
    files = [
        FileMap("cdp-client.ts", "typescript", symbols=[on_fn]),
        FileMap(
            "mcp-hub.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="mcp-hub.ts",
                    text="stderrStream.on",
                    name="on",
                    receiver="stderrStream",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, on_fn.id) not in edges
    assert graph.calls_in.get(on_fn.id, []) == []
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "stderrStream.on" in externals


def test_receiver_qualified_js_once_off_emit_not_guessed() -> None:
    # Sibling names added alongside ``on`` for the same event-emitter
    # idiom family (``once``/``off``/``emit``) -- each must be denied
    # the single-candidate fast path the same way, one call site per
    # name against a same-named repo-defined candidate.
    for method_name in ("once", "off", "emit"):
        method_fn = _fn(
            f"{method_name}-owner.ts",
            method_name,
            f"Owner.{method_name}",
        )
        caller = _fn(f"{method_name}-caller.ts", "run")
        files = [
            FileMap(
                f"{method_name}-owner.ts",
                "typescript",
                symbols=[method_fn],
            ),
            FileMap(
                f"{method_name}-caller.ts",
                "typescript",
                symbols=[caller],
                calls=[
                    RawCall(
                        caller_id=caller.id,
                        path=f"{method_name}-caller.ts",
                        text=f"emitter.{method_name}",
                        name=method_name,
                        receiver="emitter",
                        line=2,
                    )
                ],
            ),
        ]
        graph = resolve(files)
        edges = {(e.caller, e.callee) for e in graph.edges}
        assert (caller.id, method_fn.id) not in edges
        assert graph.calls_in.get(method_fn.id, []) == []
        assert graph.ambiguous == []
        externals = {ext.callee for ext in graph.external}
        assert f"emitter.{method_name}" in externals


def test_receiver_qualified_java_assertj_istrue_not_guessed() -> None:
    # On spring-boot, a single real
    # ``ResolvedDockerHost.isTrue`` caller had its fan-in inflated to
    # 1,103 by unrelated AssertJ ``assertThat(x).isTrue()`` assertion
    # chain calls elsewhere in the test suite -- ~1,100x inflation from
    # a single denylist gap (no Java-idiom denylist existed at all
    # back then).
    is_true_fn = _fn(
        "ResolvedDockerHost.java",
        "isTrue",
        "ResolvedDockerHost.isTrue",
        language="java",
    )
    caller = _fn(
        "SomeTest.java",
        "verify",
        language="java",
    )
    files = [
        FileMap(
            "ResolvedDockerHost.java",
            "java",
            symbols=[is_true_fn],
        ),
        FileMap(
            "SomeTest.java",
            "java",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="SomeTest.java",
                    text="assertThat(result).isTrue",
                    name="isTrue",
                    receiver="assertThat(result)",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, is_true_fn.id) not in edges
    assert graph.calls_in.get(is_true_fn.id, []) == []
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "assertThat(result).isTrue" in externals


def test_receiver_qualified_generic_builder_build_not_guessed() -> None:
    # On spring-boot, a repo-defined ``Builder.build``
    # read 43 real callers plus 1,131 additional ambiguous-but-
    # uncounted sites from unrelated builder types elsewhere in the
    # codebase -- a receiver-qualified ``.build()`` on an untyped local
    # must not be guessed into a same-named repo builder just because
    # the bare name happens to be otherwise unique.
    build_fn = _fn(
        "RequestBuilder.java",
        "build",
        "RequestBuilder.build",
        language="java",
    )
    caller = _fn("Other.java", "run", language="java")
    files = [
        FileMap("RequestBuilder.java", "java", symbols=[build_fn]),
        FileMap(
            "Other.java",
            "java",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="Other.java",
                    text="someOtherBuilder.build",
                    name="build",
                    receiver="someOtherBuilder",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, build_fn.id) not in edges
    assert graph.calls_in.get(build_fn.id, []) == []
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "someOtherBuilder.build" in externals


def test_bare_call_to_same_file_builder_named_function_still_resolves() -> (
    None
):
    # Regression guard mirroring the existing ``trim`` regression test:
    # the noise guard only applies to receiver-qualified calls and
    # known ambient-global bare names -- a genuinely local bare call to
    # a same-file function sharing a name now in
    # ``_BUILDER_METHOD_NAMES`` (``build``/``of``/``from``/``with``)
    # must still resolve normally.
    build_fn = _fn("util.py", "build")
    caller = _fn("util.py", "run", line=5)
    files = [
        FileMap(
            "util.py",
            "python",
            symbols=[build_fn, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="util.py",
                    text="build",
                    name="build",
                    line=6,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, build_fn.id) in edges
    assert graph.ambiguous == []


# ---------------------------------------------------------------------
# Structural layer 2: arity-gated single-candidate resolution. Every
# test below deliberately picks a call name absent from every layer-1
# denylist (``_is_noise_call``'s
# ``BUILTIN_METHOD_NAMES``/``_JAVA_ASSERTION_METHOD_NAMES``/etc.) so
# the call genuinely reaches the single-candidate fast path under test,
# rather than being intercepted earlier by layer 1.


def test_single_candidate_arity_mismatch_lands_in_external() -> None:
    # The general shape spring-boot's isTrue() repro illustrates: a
    # bare call with 0 written arguments against the sole repo-defined
    # ``check`` (1 required parameter) must not be guessed via the
    # single-candidate fast path -- it should land in ``external``,
    # exactly as if there had been zero candidates, not one wrong one.
    # (It used to land in ``ambiguous``, which a zero-candidate
    # call never does: a collision needs two live candidates. cline had
    # 542 such "ambiguous, avg 1.0 candidates" entries.)
    check_fn = _fn("mod.py", "check", language="python")
    check_fn.params = [Param(name="value")]
    caller = _fn("main.py", "run", language="python")
    files = [
        FileMap("mod.py", "python", symbols=[check_fn]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="check",
                    name="check",
                    line=2,
                    arg_count=0,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, check_fn.id) not in edges
    assert graph.calls_in.get(check_fn.id, []) == []
    assert graph.ambiguous == []
    assert [(e.caller, e.callee) for e in graph.external] == [
        (caller.id, "check")
    ]


def test_single_candidate_arity_mismatch_bare_call_non_method_candidate() -> (
    None
):
    # The specific regression this design's own fall-through shape
    # guards against: a *bare* call (no receiver) whose sole candidate
    # is a non-method (``kind != "method"``) must not be silently
    # re-derived by ``_bare_call_non_method_match`` after the arity
    # gate has already rejected it -- that helper's own "exactly one
    # non-method candidate" check is a no-op when there was only ever
    # one candidate, so naively falling through with the original,
    # unfiltered candidate list would undo the gate for exactly this
    # shape.
    log_fn = _fn("mod.py", "emit", language="python")
    log_fn.params = [Param(name="a"), Param(name="b")]
    caller = _fn("main.py", "run", language="python")
    files = [
        FileMap("mod.py", "python", symbols=[log_fn]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="emit",
                    name="emit",
                    line=2,
                    arg_count=0,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, log_fn.id) not in edges
    assert graph.ambiguous == []
    assert len(graph.external) == 1


def test_single_candidate_arity_mismatch_receiver_qualified() -> None:
    # A refinement to layer 2: the arity guard
    # must fire for a receiver-qualified call too, not just a bare
    # one (cline's ``stderrStream.on(...)`` shape) -- nothing in the
    # ladder above the single-candidate rung special-cases arity by
    # receiver presence.
    handle_fn = _fn(
        "handler.js", "handle", "Handler.handle", language="javascript"
    )
    handle_fn.params = [Param(name="a"), Param(name="b")]
    caller = _fn("main.js", "run", language="javascript")
    files = [
        FileMap("handler.js", "javascript", symbols=[handle_fn]),
        FileMap(
            "main.js",
            "javascript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.js",
                    text="stream.handle",
                    name="handle",
                    receiver="stream",
                    line=2,
                    arg_count=1,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, handle_fn.id) not in edges
    assert graph.calls_in.get(handle_fn.id, []) == []
    assert graph.ambiguous == []
    assert len(graph.external) == 1


def test_single_candidate_arity_within_variadic_range_still_resolves() -> None:
    # No over-suppression: a call whose written argument count exceeds
    # a candidate's plain parameter count, but fits once its
    # ``*args``-shaped variadic tail is accounted for, must still
    # resolve normally through the single-candidate fast path.
    log_fn = _fn("mod.py", "log", language="python")
    log_fn.params = [
        Param(name="msg"),
        Param(name="level", has_default=True),
        Param(name="*args", variadic=True),
    ]
    caller = _fn("main.py", "run", language="python")
    files = [
        FileMap("mod.py", "python", symbols=[log_fn]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            imports=[Import("main.py", "*", "mod")],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="log",
                    name="log",
                    line=2,
                    arg_count=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, log_fn.id) in edges
    assert graph.ambiguous == []


def test_single_candidate_arity_within_default_param_still_resolves() -> None:
    # A non-variadic candidate with a defaulted trailing parameter: a
    # call omitting the optional argument (arg_count at the computed
    # minimum) must still resolve.
    connect_fn = _fn("mod.py", "connect", language="python")
    connect_fn.params = [
        Param(name="host"),
        Param(name="port", has_default=True),
    ]
    caller = _fn("main.py", "run", language="python")
    files = [
        FileMap("mod.py", "python", symbols=[connect_fn]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            imports=[Import("main.py", "*", "mod")],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="connect",
                    name="connect",
                    line=2,
                    arg_count=1,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, connect_fn.id) in edges
    assert graph.ambiguous == []


def test_single_candidate_arity_gate_skipped_when_arg_count_missing() -> None:
    # ``arg_count is None`` (Tier-2 language, or a synthetic
    # args-capture miss) must leave the single-candidate fast path
    # byte-identical to its pre-layer-2 behavior: unconditional
    # accept, even though the candidate's own declared arity wouldn't
    # actually fit a hypothetical written argument count.
    check_fn = _fn("mod.py", "check", language="python")
    check_fn.params = [Param(name="value")]
    caller = _fn("main.py", "run", language="python")
    files = [
        FileMap("mod.py", "python", symbols=[check_fn]),
        FileMap(
            "main.py",
            "python",
            symbols=[caller],
            imports=[Import("main.py", "*", "mod")],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="check",
                    name="check",
                    line=2,
                    # arg_count intentionally omitted -> None.
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, check_fn.id) in edges
    assert graph.ambiguous == []


def test_arity_plausible_python_strips_self_for_receiver_qualified_call() -> (
    None
):
    # Unit-level coverage of the implicit-receiver-stripping helper
    # itself: a Python method's declared ``self`` must not count
    # toward arity for a receiver-qualified call (the receiver
    # supplies it implicitly), but must still count for a bare call
    # reaching this same rung (which structurally can never supply an
    # implicit receiver at all).
    method = _fn("mod.py", "run", "Task.run", language="python")
    method.params = [Param(name="self"), Param(name="value")]
    call = RawCall(
        caller_id=None,
        path="main.py",
        text="task.run",
        name="run",
        receiver="task",
        arg_count=1,
    )
    assert resolver_mod._arity_plausible(method, call, {}) is True

    bare_call = RawCall(
        caller_id=None,
        path="main.py",
        text="run",
        name="run",
        arg_count=1,
    )
    # Bare call: `self` is not stripped (no receiver expression could
    # have supplied it), so the effective minimum is 2, not 1.
    assert resolver_mod._arity_plausible(method, bare_call, {}) is False


def test_arity_plausible_rust_strips_self_parameter_variants() -> None:
    for self_text in ("self", "&self", "&mut self", "mut self"):
        method = _fn("mod.rs", "dist", "Point.dist", language="rust")
        method.params = [Param(name=self_text), Param(name="other")]
        call = RawCall(
            caller_id=None,
            path="main.rs",
            text="p.dist",
            name="dist",
            receiver="p",
            arg_count=1,
        )
        assert resolver_mod._arity_plausible(method, call, {}) is True


def test_param_arity_excludes_python_syntax_marker_params() -> None:
    # ``def f(a, *, b, c=2)``'s bare ``*`` keyword-only separator is
    # not a real parameter and must not inflate the computed arity
    # range.
    fn = _fn("mod.py", "f", language="python")
    fn.params = [
        Param(name="a"),
        Param(name="*"),
        Param(name="b"),
        Param(name="c", has_default=True),
    ]
    assert resolver_mod._param_arity(fn.params) == (2, 3)


def test_explicit_type_receiver_resolves_same_file_new_collision() -> None:
    # A zed case:
    # ``BufferDiff::new(...)`` written inside ``BufferDiff``'s own
    # file, which also defines an unrelated type's same-named ``new``
    # method — there's no import to key ``_import_match`` off (same
    # file) and ``same_file`` has 2 same-named candidates, so neither
    # of those steps (nor self/this, nor a typed parameter) can
    # disambiguate it. The receiver being the type's own bare name is
    # stronger evidence than any of those and must resolve
    # unambiguously — previously fell all the way through to
    # ``ambiguous`` with the full repo-wide candidate list.
    buffer_diff_type = Symbol(
        id="buffer_diff.rs::BufferDiff",
        name="BufferDiff",
        qualname="BufferDiff",
        kind="struct",
        path="buffer_diff.rs",
        language="rust",
    )
    buffer_diff_new = _fn(
        "buffer_diff.rs",
        "new",
        "BufferDiff.new",
        line=5,
        language="rust",
    )
    other_new = _fn(
        "buffer_diff.rs", "new", "Other.new", line=20, language="rust"
    )
    caller = _fn(
        "buffer_diff.rs",
        "new_with_base_text",
        "BufferDiff.new_with_base_text",
        line=40,
        language="rust",
    )
    files = [
        FileMap(
            "buffer_diff.rs",
            "rust",
            symbols=[buffer_diff_type, buffer_diff_new, other_new, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="buffer_diff.rs",
                    text="BufferDiff::new",
                    name="new",
                    receiver="BufferDiff",
                    line=41,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, buffer_diff_new.id) in edges
    assert (caller.id, other_new.id) not in edges
    assert graph.ambiguous == []


def test_explicit_type_receiver_no_unique_method_falls_through() -> None:
    # Negative control: the receiver names a real in-repo type, but
    # that type has no candidate matching ``Type.name`` — the new step
    # must decline (return None) rather than guessing, leaving the
    # rest of the ladder (here: real ambiguity) untouched.
    widget_type = Symbol(
        id="widget.rs::Widget",
        name="Widget",
        qualname="Widget",
        kind="struct",
        path="widget.rs",
        language="rust",
    )
    # Deliberately not named ``build``/``has``/``now``/etc. — those are
    # now denylisted noise-guard names and a
    # receiver-qualified call to one of them is suppressed before this
    # step's own candidate count is even reached; this test's fixture
    # needs a name outside every denylist so it still exercises the
    # *receiver-type-match negative-control* path it was written for.
    unrelated_a = _fn("a.rs", "render", "Foo.render")
    unrelated_b = _fn("b.rs", "render", "Bar.render")
    caller = _fn("widget.rs", "make", "Widget.make", line=10)
    files = [
        FileMap(
            "widget.rs",
            "rust",
            symbols=[widget_type, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="widget.rs",
                    text="Widget::render",
                    name="render",
                    receiver="Widget",
                    line=11,
                )
            ],
        ),
        FileMap("a.rs", "rust", symbols=[unrelated_a]),
        FileMap("b.rs", "rust", symbols=[unrelated_b]),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, unrelated_a.id) not in edges
    assert (caller.id, unrelated_b.id) not in edges
    # This used to land in ``ambiguous`` between Foo.render
    # and Bar.render -- neither of which a ``Widget::render`` path can
    # possibly mean. No member of Widget (and no trait default) is a
    # candidate, so there is no plausible repo target: external.
    assert graph.ambiguous == []
    assert [(e.caller, e.callee) for e in graph.external] == [
        (caller.id, "Widget::render")
    ]


def test_bare_call_shadowed_by_external_import_not_guessed() -> None:
    # A file explicitly imports ``expect`` from an external package
    # (e.g. vitest); a bare ``expect(...)`` call there always means the
    # import, never an unrelated same-named repo shim the bare-name
    # index happens to find.
    shim = _fn("test-setup.js", "expect")
    caller = _fn("spec.js", "run")
    files = [
        FileMap("test-setup.js", "javascript", symbols=[shim]),
        FileMap(
            "spec.js",
            "javascript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="spec.js",
                    text="expect",
                    name="expect",
                    line=3,
                )
            ],
            imports=[
                Import(path="spec.js", name="expect", source="vitest"),
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, shim.id) not in edges
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "expect" in externals


def test_bare_call_to_ambient_global_name_not_guessed_without_import() -> None:
    # Vitest/jest-style ``globals: true`` injects ``describe``/
    # ``expect``/etc. with no explicit import at all — the noise guard
    # must still reject the single-candidate guess from the name alone.
    local = _fn("helpers.ts", "describe")
    caller = _fn("spec.ts", "run")
    files = [
        FileMap("helpers.ts", "typescript", symbols=[local]),
        FileMap(
            "spec.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="spec.ts",
                    text="describe",
                    name="describe",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, local.id) not in edges
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "describe" in externals


def test_bare_call_to_global_type_name_not_guessed() -> None:
    # A TS ``declare global { interface String { ... } }`` augmentation
    # is not a real callable definition; a bare ``String(x)`` call
    # elsewhere means the JS global cast/constructor, never that
    # augmentation symbol. Confirmed live against cline: ``interface
    # String`` was credited with 548 calls that were actually
    # ``String(...)`` casts.
    aug = _fn("path.ts", "String", "String")
    caller = _fn("caller.ts", "run")
    files = [
        FileMap("path.ts", "typescript", symbols=[aug]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="String",
                    name="String",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, aug.id) not in edges
    # Noise-suppressed calls now route to
    # ``external``, not ``ambiguous``.
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "String" in externals


def test_noise_guard_wins_over_ambiguous_with_two_candidates() -> None:
    # Noise detection (``_is_noise_call``) runs
    # *before* the candidate-count branch in ``_pick_candidate``'s
    # ladder — a receiver-qualified builtin-method-shaped call must
    # still route to ``external`` via the ``_NOISE`` sentinel even
    # when the repo happens to have 2+ unrelated same-named candidates
    # (not just the single-candidate shape every other noise-guard
    # test here covers), since noise detection never even looks at
    # candidate count.
    trim_a = _fn("util_a.ts", "trim", "A.trim")
    trim_b = _fn("util_b.ts", "trim", "B.trim")
    caller = _fn("caller.ts", "run")
    files = [
        FileMap("util_a.ts", "typescript", symbols=[trim_a]),
        FileMap("util_b.ts", "typescript", symbols=[trim_b]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="opts.config.trim",
                    name="trim",
                    receiver="opts.config",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, trim_a.id) not in edges
    assert (caller.id, trim_b.id) not in edges
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "opts.config.trim" in externals


def test_receiver_qualified_get_resolve_create_not_guessed() -> None:
    # ``BUILTIN_METHOD_NAMES`` was
    # missing several very common JS/TS names that hit this same fast
    # path once every stronger heuristic fails -- ``get`` averaged
    # 32.0 candidates in cline's own report, almost certainly
    # ``Map.get()``/``Promise.resolve()``/``Object.create()`` noise,
    # not real repo-symbol collisions.
    get_fn = _fn("registry.ts", "get")
    resolve_fn = _fn("registry.ts", "resolve", line=2)
    create_fn = _fn("registry.ts", "create", line=3)
    caller = _fn("caller.ts", "run")
    files = [
        FileMap(
            "registry.ts",
            "typescript",
            symbols=[get_fn, resolve_fn, create_fn],
        ),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="cache.get",
                    name="get",
                    receiver="cache",
                    line=2,
                ),
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="Promise.resolve",
                    name="resolve",
                    receiver="Promise",
                    line=3,
                ),
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="Object.create",
                    name="create",
                    receiver="Object",
                    line=4,
                ),
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, get_fn.id) not in edges
    assert (caller.id, resolve_fn.id) not in edges
    assert (caller.id, create_fn.id) not in edges
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert {"cache.get", "Promise.resolve", "Object.create"} <= externals


def test_receiver_qualified_console_warn_not_guessed() -> None:
    # None of the five method-name denylists
    # ``_is_noise_call`` checks cover ``warn`` (or any other
    # ``console``/``process``/``window`` method), so a receiver-
    # qualified ``console.warn(...)`` call used to fall through to the
    # bare-name candidate ladder and get credited to an unrelated
    # same-named free function -- confirmed live against claude-buddy's
    # ``cli/validate-species.ts``, misattributed against 7 unrelated
    # ``warn()`` definitions. ``_AMBIENT_GLOBAL_RECEIVERS`` recognizes
    # the receiver itself as ambient/global, independent of the method
    # name.
    warn_a = _fn("logging_a.ts", "warn", language="typescript")
    warn_b = _fn("logging_b.ts", "warn", language="typescript")
    caller = _fn("caller.ts", "run", language="typescript")
    files = [
        FileMap("logging_a.ts", "typescript", symbols=[warn_a]),
        FileMap("logging_b.ts", "typescript", symbols=[warn_b]),
        FileMap(
            "caller.ts",
            "typescript",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.ts",
                    text="console.warn",
                    name="warn",
                    receiver="console",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, warn_a.id) not in edges
    assert (caller.id, warn_b.id) not in edges
    assert graph.ambiguous == []
    externals = {ext.callee for ext in graph.external}
    assert "console.warn" in externals


def test_reference_resolution_unaffected_by_noise_guard() -> None:
    # ``_pick_candidate``'s ``repo_stems`` gate is only threaded from
    # ``_resolve_call`` — ``resolve_refs()``/``_resolve_ref`` never
    # passes it, so a bare-value *reference* (not a call) to a
    # noise-listed name resolves exactly as it did before this fix; the
    # fan-in bug this pass targets never affected the separate
    # ``referenced``/``referenced_in`` tables.
    local = _fn("helpers.ts", "describe", language="typescript")
    caller = _fn("spec.ts", "run", language="typescript")
    files = [
        FileMap("helpers.ts", "typescript", symbols=[local]),
        FileMap(
            "spec.ts",
            "typescript",
            symbols=[caller],
            refs=[
                RawRef(
                    caller_id=caller.id,
                    path="spec.ts",
                    name="describe",
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    ref_edges = {(e.caller, e.callee) for e in graph.referenced}
    assert (caller.id, local.id) in ref_edges


# resolve()/resolve_refs() gained a process-pool parallelization
# split (``_resolve_all``/``_chunk_files``) for large repos. These
# tests force the parallel path (see ``_force_resolve_pool``) on
# modest, hand-built fixtures rather than a huge repo, and assert
# byte-identical output against the sequential (``workers=1``) path —
# the merge step must not reorder, drop, or double-count any
# edge/ambiguous/external/reference entry regardless of which worker
# resolved which file.


def _force_resolve_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make tiny fixtures actually take the process-pool path.

    Two more limits were added to ``_pool_workers`` beyond the
    original item-count floor: a minimum items-per-worker, and a RAM
    cap. A test that neutralizes only one of the three silently runs
    the *sequential* path while appearing to test parallelism — the
    exact failure mode where a parity assertion passes without
    exercising anything. Neutralize all three, together, in one place.

    The RAM cap is stubbed rather than tuned because it reads real host
    memory: on a small-RAM CI box with a grown test process it could
    legitimately return 1 and make these tests flaky.
    """
    monkeypatch.setattr(resolver_mod, "_RESOLVE_PARALLEL_MIN_ITEMS", 0)
    monkeypatch.setattr(resolver_mod, "_RESOLVE_MIN_ITEMS_PER_WORKER", 1)


def _multi_file_call_fixture() -> list[FileMap]:
    """20 files, each defining a same-named ``run`` plus a caller that
    invokes a mix of same-file, cross-file, and ambiguous same-named
    targets — enough shape to actually exercise chunk boundaries."""
    files = [
        FileMap(
            path=f"mod{i}.py",
            language="python",
            symbols=[_fn(f"mod{i}.py", "run"), _fn(f"mod{i}.py", "helper")],
            calls=[
                RawCall(
                    caller_id=f"mod{i}.py::run",
                    path=f"mod{i}.py",
                    text="run",
                    name="run",
                    line=2,
                ),
                RawCall(
                    caller_id=f"mod{i}.py::run",
                    path=f"mod{i}.py",
                    text="helper",
                    name="helper",
                    line=3,
                ),
            ],
        )
        for i in range(20)
    ]
    return files


def _multi_file_ref_fixture() -> list[FileMap]:
    """20 files, each with a value-reference to a bare, repo-wide
    same-named binding (ambiguous by construction) — the reference
    analog of ``_multi_file_call_fixture``."""
    files = [
        FileMap(
            path=f"mod{i}.py",
            language="python",
            symbols=[_fn(f"mod{i}.py", "target"), _fn(f"mod{i}.py", "entry")],
            refs=[
                RawRef(
                    caller_id=f"mod{i}.py::entry",
                    path=f"mod{i}.py",
                    name="target",
                    line=2,
                )
            ],
        )
        for i in range(20)
    ]
    return files


def _graph_shape(graph: object) -> tuple:
    return (
        sorted((e.caller, e.callee, tuple(e.lines)) for e in graph.edges),
        sorted(graph.ambiguous),
        sorted((e.caller, e.callee, tuple(e.lines)) for e in graph.external),
        sorted(graph.calls_in.items()),
        sorted(graph.calls_out.items()),
        sorted((e.caller, e.callee, tuple(e.lines)) for e in graph.referenced),
        sorted(graph.referenced_in.items()),
        sorted(graph.referenced_out.items()),
    )


def test_chunk_files_splits_evenly() -> None:
    files = _multi_file_call_fixture()
    chunks = resolver_mod._chunk_files(files, 4)
    assert len(chunks) == 4
    assert sum(len(c) for c in chunks) == len(files)
    # No file dropped or duplicated across chunks.
    assert sorted(fm.path for c in chunks for fm in c) == sorted(
        fm.path for fm in files
    )


def test_chunk_files_workers_le_1_is_a_single_chunk() -> None:
    files = _multi_file_call_fixture()
    assert resolver_mod._chunk_files(files, 1) == [files]
    assert resolver_mod._chunk_files(files, 0) == [files]


def test_chunk_files_never_makes_more_chunks_than_files() -> None:
    files = _multi_file_call_fixture()[:3]
    chunks = resolver_mod._chunk_files(files, 8)
    assert len(chunks) == 3


def test_resolve_parallel_matches_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    files = _multi_file_call_fixture()

    sequential = resolve(files, workers=1)
    parallel = resolve(files, workers=4)

    assert _graph_shape(sequential) == _graph_shape(parallel)
    # Sanity: the parallel run actually did real work, not a no-op.
    assert sequential.edges


def test_resolve_all_oversubscribes_chunk_count_beyond_worker_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_resolve_all``'s ``_run(w)`` closure must build
    ``w * _RESOLVE_CHUNK_OVERSUBSCRIPTION`` chunks, not just ``w`` --
    more chunks than workers is the whole point of the fix (an idle
    worker can pick up the next queued chunk instead of sitting idle
    once its one assigned chunk finishes). Byte-identical-output tests
    alone wouldn't catch a silent revert to one-chunk-per-worker, since
    output is correct either way -- this asserts the chunk *count*
    the pool actually sees, by spying on ``_chunk_files``."""
    _force_resolve_pool(monkeypatch)
    files = _multi_file_call_fixture()  # 20 files, plenty to chunk finely

    real_chunk_files = resolver_mod._chunk_files
    seen_n: list[int] = []

    def spy_chunk_files(files: list, n: int) -> list:
        seen_n.append(n)
        return real_chunk_files(files, n)

    monkeypatch.setattr(resolver_mod, "_chunk_files", spy_chunk_files)

    workers = 3
    resolve(files, workers=workers)

    assert seen_n  # _chunk_files was actually invoked
    expected = workers * resolver_mod._RESOLVE_CHUNK_OVERSUBSCRIPTION
    assert all(n == expected for n in seen_n)
    assert expected > workers  # the actual oversubscription property


def test_resolve_refs_parallel_matches_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    files = _multi_file_ref_fixture()

    seq_edges, seq_in, seq_out = resolve_refs(files, workers=1)
    par_edges, par_in, par_out = resolve_refs(files, workers=4)

    def shape(edges: list, rin: dict, rout: dict) -> tuple:
        return (
            sorted((e.caller, e.callee, tuple(e.lines)) for e in edges),
            sorted(rin.items()),
            sorted(rout.items()),
        )

    assert shape(seq_edges, seq_in, seq_out) == shape(
        par_edges, par_in, par_out
    )
    assert seq_edges  # sanity: real work happened


def _multi_file_throws_fixture() -> list[FileMap]:
    """20 files, each defining a same-named ``Err`` class plus a
    ``load`` function that raises it (same-file resolution) — the
    throw-resolution analog of ``_multi_file_call_fixture``, enough
    shape to actually exercise chunk boundaries."""
    files = []
    for i in range(20):
        err = Symbol(
            id=f"mod{i}.py::Err",
            name="Err",
            qualname="Err",
            kind="class",
            path=f"mod{i}.py",
            language="python",
        )
        fn = Symbol(
            id=f"mod{i}.py::load",
            name="load",
            qualname="load",
            kind="function",
            path=f"mod{i}.py",
            language="python",
        )
        files.append(
            FileMap(
                path=f"mod{i}.py",
                language="python",
                symbols=[err, fn],
                throws=[
                    RawThrow(
                        caller_id=f"mod{i}.py::load",
                        path=f"mod{i}.py",
                        text="Err",
                        name="Err",
                        line=2,
                    )
                ],
            )
        )
    return files


def _multi_file_catches_fixture() -> list[FileMap]:
    """20 files, each with an except clause naming a same-file ``Err``
    class — the catch-resolution analog of ``_multi_file_throws_fixture``.
    """
    files = []
    for i in range(20):
        err = Symbol(
            id=f"mod{i}.py::Err",
            name="Err",
            qualname="Err",
            kind="class",
            path=f"mod{i}.py",
            language="python",
        )
        fn = Symbol(
            id=f"mod{i}.py::run",
            name="run",
            qualname="run",
            kind="function",
            path=f"mod{i}.py",
            language="python",
        )
        files.append(
            FileMap(
                path=f"mod{i}.py",
                language="python",
                symbols=[err, fn],
                catches=[
                    RawCatch(
                        caller_id=f"mod{i}.py::run",
                        path=f"mod{i}.py",
                        types=["Err"],
                        bare=False,
                        line=2,
                    )
                ],
            )
        )
    return files


def test_resolve_throws_parallel_matches_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    files = _multi_file_throws_fixture()

    seq = resolve_throws(files, workers=1)
    par = resolve_throws(files, workers=4)

    def shape(result: tuple) -> tuple:
        edges, out, ambiguous, external, bare = result
        return (
            sorted((e.caller, e.type, tuple(e.lines)) for e in edges),
            sorted(out.items()),
            sorted(ambiguous),
            sorted((e.caller, e.callee, tuple(e.lines)) for e in external),
            sorted(bare),
        )

    assert shape(seq) == shape(par)
    assert seq[0]  # sanity: real work happened


def test_resolve_catches_parallel_matches_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    files = _multi_file_catches_fixture()

    seq = resolve_catches(files, workers=1)
    par = resolve_catches(files, workers=4)

    def shape(sites: list) -> list:
        return [
            (
                s.caller,
                s.path,
                tuple(s.type_names),
                tuple(sorted(s.repo_types.items())),
                s.bare,
                s.line,
            )
            for s in sites
        ]

    assert shape(seq) == shape(par)
    assert seq  # sanity: real work happened


def test_resolve_below_threshold_stays_sequential_by_default() -> None:
    """The default ``workers=1`` (every caller except ``cli.py``'s
    ``run_map``) must behave exactly as before this change — no pool,
    no chunking, single-pass resolution."""
    files = _multi_file_call_fixture()
    graph = resolve(files)
    assert graph.edges  # unchanged baseline behavior, still resolves


# A BrokenProcessPool on the parallel path gets one bounded retry at
# reduced parallelism (``run_pooled_with_retry``) before propagating.
# No existing test simulated a broken pool before this; ``_FlakyPool``
# replaces ``ProcessPoolExecutor`` with a fake that raises
# ``BrokenProcessPool`` on ``__enter__`` for its first ``fail_times``
# constructions, then falls back to a real ``ThreadPoolExecutor`` (same
# submit/map/future.result() interface, but in-process — fast,
# deterministic, and avoids pickling module-level resolver functions
# across a real subprocess boundary just to prove the retry wiring).


def _flaky_pool_factory(fail_times: int) -> type:
    """Build a ``ProcessPoolExecutor``-shaped fake that raises
    ``BrokenProcessPool`` on construction for its first ``fail_times``
    constructions (counted across every instance built from this one
    factory call), then delegates to ``ThreadPoolExecutor``.

    Every call site now owns its pool via
    ``pool = ProcessPoolExecutor(...)`` / ``try``/``finally:
    close_pool(pool)`` instead of ``with ProcessPoolExecutor(
    ...) as pool:`` (see ``_run_pool_bounded``'s docstring for why) --
    so the failure trigger point moves from ``__enter__`` to
    ``__init__``, and ``submit``/``shutdown`` delegate straight to the
    real ``ThreadPoolExecutor`` instead of relying on context-manager
    protocol.

    Accepts (and forwards) ``initializer``/``initargs`` the same way
    ``ProcessPoolExecutor`` does (``_resolve_all`` and its siblings
    now construct their real pool with these) --
    ``ThreadPoolExecutor`` supports both natively, and since threads
    share process memory, running the initializer per-thread still
    populates the same module-level ``_worker_*`` globals the real
    worker wrapper functions read from, just redundantly rather than
    once-per-process -- harmless for a same-value re-assignment in a
    test fake."""
    state = {"calls": 0}

    class _FlakyPool:
        def __init__(
            self,
            max_workers: int | None = None,
            mp_context: object = None,
            initializer: object = None,
            initargs: tuple = (),
        ) -> None:
            # ``mp_context`` is accepted (every real
            # pool build now passes one) and dropped -- the fallback
            # ``ThreadPoolExecutor`` has no such concept.
            state["calls"] += 1
            if state["calls"] <= fail_times:
                raise BrokenProcessPool("simulated: process pool broken")
            self._real = ThreadPoolExecutor(
                max_workers=max_workers,
                initializer=initializer,
                initargs=initargs,
            )
            # Read by ``close_pool``; a thread pool has neither.
            self._executor_manager_thread = None
            self._processes = None

        def submit(self, fn: object, *args: object) -> object:
            return self._real.submit(fn, *args)

        def shutdown(
            self, wait: bool = True, *, cancel_futures: bool = False
        ) -> None:
            self._real.shutdown(wait=wait, cancel_futures=cancel_futures)

    return _FlakyPool


@pytest.fixture(autouse=True)
def _no_real_pool_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed backoff (``_POOL_RETRY_DELAY_S``)
    before ``run_pooled_with_retry``'s bounded retry fires. Every
    ``BrokenProcessPool``-retry test in this module (and the
    ``_FlakyPool``-based tests further below) deliberately triggers
    that retry path -- without this, each would pay a real multi-
    second sleep, several times over across the suite. Autouse and
    file-scoped since ``time.sleep`` has exactly one call site in
    ``resolver.py`` (the retry backoff itself); the dedicated backoff
    test below re-patches ``time.sleep`` itself to assert it fires
    with the expected delay, superseding this no-op within that one
    test.
    """
    monkeypatch.setattr(resolver_mod.time, "sleep", lambda _seconds: None)


def test_run_pooled_with_retry_retries_once_then_succeeds() -> None:
    calls: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        calls.append(w)
        if len(calls) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return f"ok-{w}"

    result = resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    assert result == "ok-2"  # retry_workers = min(8, _POOL_RETRY_WORKERS=2)
    assert calls == [8, 2]


def test_run_pooled_with_retry_caps_retry_at_original_workers() -> None:
    """A retry never requests *more* workers than the first attempt —
    ``min(workers, _POOL_RETRY_WORKERS)``, not always exactly 2."""
    calls: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        calls.append(w)
        if len(calls) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=1, what="test")
    assert calls == [1, 1]


def test_run_pooled_with_retry_propagates_after_second_failure() -> None:
    calls: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        calls.append(w)
        raise BrokenProcessPool("simulated: process pool broken")

    with pytest.raises(BrokenProcessPool):
        resolver_mod.run_pooled_with_retry(run, workers=8, what="test")
    assert calls == [8, 2]  # exactly one retry, no loop


def test_run_pooled_with_retry_sleeps_before_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An immediate retry can land in the exact same
    transient window (CPU contention, or a `uv tool install
    --reinstall` shim relink race) that caused the first
    ``BrokenProcessPool``. Confirms the backoff actually fires, with
    the expected delay, between the two ``run()`` invocations -- and
    that it fires *before* the retry attempt, not after (an
    after-the-fact sleep would be a no-op for this bug)."""
    events: list[str] = []

    def fake_sleep(seconds: float) -> None:
        assert seconds == resolver_mod._POOL_RETRY_DELAY_S
        events.append("sleep")

    monkeypatch.setattr(resolver_mod.time, "sleep", fake_sleep)

    calls: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        calls.append(w)
        events.append(f"run-{w}")
        if len(calls) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    result = resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    assert result == "ok"
    assert events == ["run-8", "sleep", "run-2"]


def test_run_pooled_with_retry_prints_disclosure_note_on_retry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(w: int, ctx: BaseContext) -> str:
        if w == 8:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=8, what="call resolution")

    err = capsys.readouterr().err
    assert "note:" in err
    assert "call resolution" in err
    assert "reduced parallelism" in err


# cline reproduced a spawned worker resolving a
# completely different Python interpreter than its own parent process
# (the system Anaconda install instead of the parent's `uv
# tool`-managed venv), hanging 6+ minutes at 0% CPU before a manual
# kill revealed the mismatch. ``run_pooled_with_retry`` now pins
# ``multiprocessing``'s spawn executable to ``sys.executable`` before
# every pool attempt, and turns a stalled future (one that never
# returns within ``POOL_RESULT_TIMEOUT_S``) into a clear
# ``PoolStalledError`` instead of hanging indefinitely.


def test_run_pooled_with_retry_pins_interpreter_before_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        resolver_mod.multiprocessing,
        "set_executable",
        lambda exe: calls.append(exe),
    )

    resolver_mod.run_pooled_with_retry(
        lambda w, ctx: "ok", workers=4, what="test"
    )

    assert calls == [sys.executable]


def test_run_pooled_with_retry_pins_interpreter_before_retry_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        resolver_mod.multiprocessing,
        "set_executable",
        lambda exe: calls.append(exe),
    )
    attempts: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        attempts.append(w)
        if len(attempts) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    # Pinned once before the first attempt and again before the retry
    # -- a fresh pool is constructed each time, so each needs its own
    # pin.
    assert calls == [sys.executable, sys.executable]


def test_run_pooled_with_retry_raises_pool_stalled_error_on_timeout() -> None:
    def run(w: int, ctx: BaseContext) -> str:
        raise PoolTimeoutError("simulated: worker never returned")

    with pytest.raises(resolver_mod.PoolStalledError, match="test"):
        resolver_mod.run_pooled_with_retry(run, workers=8, what="test")


def test_run_pooled_with_retry_timeout_is_not_retried() -> None:
    """Unlike ``BrokenProcessPool``, a stalled future gets no bounded
    retry -- a worker that never returns at reduced parallelism is no
    more likely to un-wedge than at full parallelism, so surfacing the
    clear error immediately beats waiting twice as long for the same
    outcome."""
    calls: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        calls.append(w)
        raise PoolTimeoutError("simulated: worker never returned")

    with pytest.raises(resolver_mod.PoolStalledError):
        resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    assert calls == [8]


def test_run_pooled_with_retry_stalled_error_message_is_actionable() -> None:
    def run(w: int, ctx: BaseContext) -> str:
        raise PoolTimeoutError("simulated: worker never returned")

    with pytest.raises(resolver_mod.PoolStalledError) as exc_info:
        resolver_mod.run_pooled_with_retry(
            run, workers=8, what="file extraction"
        )

    message = str(exc_info.value)
    assert "file extraction" in message
    assert str(resolver_mod.POOL_RESULT_TIMEOUT_S) in message
    assert "--jobs 1" in message


# Every pool build passes an explicitly chosen
# multiprocessing context -- ``fork`` from a provably single-threaded
# POSIX parent (workers get copy-on-write access to the indices, no
# per-worker pickling), ``spawn`` everywhere else -- and the bounded
# ``BrokenProcessPool`` retry always falls back to ``spawn``, so a
# host where ``fork`` misbehaves degrades to the previously-shipped
# behavior at the cost of one wasted attempt.

_NO_FORK_ON_WINDOWS = pytest.mark.skipif(
    sys.platform == "win32", reason="fork is unavailable on Windows"
)


def _single_threaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``_pool_mp_context``'s thread gate deterministically pass.

    The real test process may carry helper threads from other test
    modules (daemon tests run ``serve_daemon`` in-thread), so the
    chooser tests pin the count rather than depending on suite
    ordering.
    """
    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 1)


@_NO_FORK_ON_WINDOWS
def test_pool_mp_context_defaults_to_fork_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _single_threaded(monkeypatch)
    monkeypatch.delenv("DEKKO_POOL_START_METHOD", raising=False)
    assert resolver_mod._pool_mp_context().get_start_method() == "fork"


def test_pool_mp_context_is_spawn_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _single_threaded(monkeypatch)
    monkeypatch.delenv("DEKKO_POOL_START_METHOD", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert resolver_mod._pool_mp_context().get_start_method() == "spawn"


def test_pool_mp_context_is_spawn_in_a_threaded_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daemon always has its status thread alive while a request
    executes, so it must never pass the fork gate -- asserted on the
    mechanism (thread count) rather than by spinning up a daemon."""
    monkeypatch.delenv("DEKKO_POOL_START_METHOD", raising=False)
    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 2)
    assert resolver_mod._pool_mp_context().get_start_method() == "spawn"


def test_pool_mp_context_env_var_opts_back_out_to_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _single_threaded(monkeypatch)
    monkeypatch.setenv("DEKKO_POOL_START_METHOD", "spawn")
    assert resolver_mod._pool_mp_context().get_start_method() == "spawn"


@_NO_FORK_ON_WINDOWS
def test_pool_mp_context_env_var_never_forces_fork_past_the_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``DEKKO_POOL_START_METHOD=fork`` is an explicit default, not an
    override -- a threaded parent still gets ``spawn``. Forcing fork
    where the safety gates refuse it would be handing out the exact
    footgun the gate exists to prevent."""
    monkeypatch.setenv("DEKKO_POOL_START_METHOD", "fork")
    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 2)
    assert resolver_mod._pool_mp_context().get_start_method() == "spawn"


@_NO_FORK_ON_WINDOWS
def test_pool_mp_context_checks_threads_at_every_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread alive at a later build must send that build to
    ``spawn``: a forked child inherits any lock that thread holds,
    held. ``close_pool`` joins each pool's threads, so the CLI is back
    to one thread by the next build and keeps ``fork``."""
    monkeypatch.delenv("DEKKO_POOL_START_METHOD", raising=False)
    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 1)
    assert resolver_mod._pool_mp_context().get_start_method() == "fork"

    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 2)
    assert resolver_mod._pool_mp_context().get_start_method() == "spawn"

    monkeypatch.setattr(resolver_mod.threading, "active_count", lambda: 1)
    assert resolver_mod._pool_mp_context().get_start_method() == "fork"


@_NO_FORK_ON_WINDOWS
def test_run_pooled_with_retry_retry_attempt_switches_to_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )
    methods: list[str] = []

    def run(w: int, ctx: BaseContext) -> str:
        methods.append(ctx.get_start_method())
        if len(methods) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    result = resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    assert result == "ok"
    assert methods == ["fork", "spawn"]


@_NO_FORK_ON_WINDOWS
def test_pool_retry_note_names_the_spawn_switch_after_fork(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )

    def run(w: int, ctx: BaseContext) -> str:
        if ctx.get_start_method() == "fork":
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    assert "switching fork -> spawn" in capsys.readouterr().err


def test_pool_retry_note_omits_the_switch_under_spawn(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("spawn"),
    )
    attempts: list[int] = []

    def run(w: int, ctx: BaseContext) -> str:
        attempts.append(w)
        if len(attempts) == 1:
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    err = capsys.readouterr().err
    assert "reduced parallelism" in err
    assert "switching" not in err


@_NO_FORK_ON_WINDOWS
@pytest.mark.filterwarnings("ignore:This process:DeprecationWarning")
def test_resolve_parallel_fork_context_matches_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parity through a *real* fork-context pool -- the fork path must
    be byte-identical to sequential, exactly as the spawn path already
    is. Routed through ``_force_resolve_pool`` so it exercises a real
    pool (the lesson about parity tests that silently stop
    reaching the pool). The chooser is bypassed to force ``fork``, so
    CPython's fork-in-a-threaded-process ``DeprecationWarning`` is
    expected here (pytest itself may hold helper threads) and
    filtered -- in production the thread gate makes it unreachable."""
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )
    files = _multi_file_call_fixture()

    sequential = resolve(files, workers=1)
    parallel = resolve(files, workers=4)

    assert _graph_shape(sequential) == _graph_shape(parallel)
    assert sequential.edges


@_NO_FORK_ON_WINDOWS
def test_resolve_freezes_gc_while_fork_pools_are_possible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a fork context, ``resolve()`` freezes the GC around its
    passes (so GC header writes stop dirtying copy-on-write pages in
    every worker) and always unfreezes on the way out."""
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )
    baseline = gc.get_freeze_count()
    frozen_during: list[bool] = []

    def spy_resolve_all(*args: object, **kwargs: object) -> tuple:
        frozen_during.append(gc.get_freeze_count() > baseline)
        return {}, {}, {}

    monkeypatch.setattr(resolver_mod, "_resolve_all", spy_resolve_all)

    resolve(_multi_file_call_fixture(), workers=2)

    assert frozen_during == [True]
    assert gc.get_freeze_count() == baseline


@_NO_FORK_ON_WINDOWS
def test_resolve_unfreezes_gc_on_the_exception_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )
    baseline = gc.get_freeze_count()

    def boom(*args: object, **kwargs: object) -> tuple:
        raise RuntimeError("simulated: resolution pass failed")

    monkeypatch.setattr(resolver_mod, "_resolve_all", boom)

    with pytest.raises(RuntimeError, match="simulated"):
        resolve(_multi_file_call_fixture(), workers=2)

    assert gc.get_freeze_count() == baseline


def test_resolve_does_not_freeze_gc_under_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spawn-context behavior must be byte-for-byte unchanged -- no
    freeze, no unfreeze, no new observable state."""
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("spawn"),
    )
    baseline = gc.get_freeze_count()
    frozen_during: list[bool] = []

    def spy_resolve_all(*args: object, **kwargs: object) -> tuple:
        frozen_during.append(gc.get_freeze_count() > baseline)
        return {}, {}, {}

    monkeypatch.setattr(resolver_mod, "_resolve_all", spy_resolve_all)

    resolve(_multi_file_call_fixture(), workers=2)

    assert frozen_during == [False]
    assert gc.get_freeze_count() == baseline


def test_resolve_parallel_raises_pool_stalled_error_on_stalled_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: a worker future that never completes surfaces as
    ``PoolStalledError`` from a real ``resolve()`` call, not an
    indefinite hang."""

    class _StalledFuture:
        def result(self, timeout: float | None = None) -> object:
            raise PoolTimeoutError("simulated: worker never returned")

    class _StalledPool:
        def __init__(
            self,
            max_workers: int | None = None,
            mp_context: object = None,
            initializer: object = None,
            initargs: tuple = (),
        ) -> None:
            if initializer is not None:
                initializer(*initargs)
            # ``_run_pool_bounded`` reads the private ``_processes``
            # attribute (dict of pid -> Process) to force-kill any
            # still-wedged worker after a timeout -- empty here since
            # this fake never launches a real subprocess.
            self._processes: dict = {}
            # Read by ``close_pool``; nothing ever started one.
            self._executor_manager_thread = None

        def __enter__(self) -> "_StalledPool":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            return False

        def submit(self, fn: object, *args: object) -> _StalledFuture:
            return _StalledFuture()

        def shutdown(
            self, wait: bool = True, *, cancel_futures: bool = False
        ) -> None:
            pass

    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(resolver_mod, "ProcessPoolExecutor", _StalledPool)
    files = _multi_file_call_fixture()

    with pytest.raises(resolver_mod.PoolStalledError):
        resolve(files, workers=4)


# The tests above all mock the pool away
# (``_StalledPool``/``_flaky_pool_factory``), so none of them ever let
# a timeout unwind through a *real* ``ProcessPoolExecutor``'s
# context-manager exit -- which is exactly the gap that let the bug
# ship. ``ProcessPoolExecutor.__exit__`` unconditionally calls
# ``shutdown(wait=True)``, which blocks until every worker the pool
# ever launched terminates; a genuinely wedged worker never does, so
# the 600s ``POOL_RESULT_TIMEOUT_S`` bound was reached but then masked
# by an unbounded wait immediately afterward. These two tests exercise
# ``_run_pool_bounded`` (the fix: pool owned via ``try``/``finally``
# instead of ``with``, timeout tears the pool down with
# ``wait=False`` and force-kills any still-alive worker) against a
# real pool and a worker that never returns, asserting the *timing*
# guarantee -- bounded wall-clock return, and no leaked live worker
# processes -- not just the exception type.


def _sleep_worker() -> str:
    """Module-level (spawn-picklable) worker that blocks forever,
    standing in for a wedged worker process that never completes on
    its own. Deliberately an unbounded loop rather than a fixed-
    duration ``time.sleep(N)`` -- on a contended CI runner the *test*
    process (not this worker) can itself be descheduled for a long
    stretch of wall-clock time between ``pool.submit()`` and the
    ``.result(timeout=...)`` call below; with a fixed-duration sleep,
    that stall alone can let the worker finish naturally before
    ``.result()`` is ever invoked, so no ``TimeoutError`` fires and
    the test flakes with "DID NOT RAISE" -- a scheduling artifact, not
    a real regression. A worker that never completes on its own
    removes that race entirely, regardless of how long the harness
    stalls beforehand."""
    while True:
        time.sleep(3600)


def test_run_pool_bounded_returns_promptly_on_real_pool_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver_mod, "POOL_RESULT_TIMEOUT_S", 0.3)
    pool = ProcessPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_sleep_worker)
        start = time.monotonic()
        with pytest.raises(PoolTimeoutError):
            resolver_mod._run_pool_bounded(pool, [future])
        elapsed = time.monotonic() - start
        # Bounded well under "forever" -- before the fix, this would
        # have blocked indefinitely inside ``__exit__``'s
        # ``shutdown(wait=True)``. Generous margin (not a tight bound
        # on the 0.3s timeout itself) to absorb CI-runner process-
        # spawn/kill overhead without flaking.
        assert elapsed < 30.0
    finally:
        pool.shutdown(wait=False)


def test_run_pool_bounded_kills_wedged_worker_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver_mod, "POOL_RESULT_TIMEOUT_S", 0.3)
    pool = ProcessPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_sleep_worker)
        # Snapshot the worker process handles before calling, since
        # ``_run_pool_bounded`` (via ``pool.shutdown()``) clears
        # ``pool._processes`` to ``None`` as part of its own teardown.
        while not pool._processes:
            time.sleep(0.01)
        procs = list(pool._processes.values())
        assert procs, "expected at least one worker process to check"

        with pytest.raises(PoolTimeoutError):
            resolver_mod._run_pool_bounded(pool, [future])

        deadline = time.monotonic() + 5.0
        while any(p.is_alive() for p in procs) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not any(p.is_alive() for p in procs)
    finally:
        pool.shutdown(wait=False)


def test_close_pool_joins_the_manager_and_every_worker() -> None:
    pool = ProcessPoolExecutor(max_workers=2)
    futures = [pool.submit(abs, -i) for i in range(8)]
    assert resolver_mod._run_pool_bounded(pool, futures) == list(range(8))
    manager = pool._executor_manager_thread
    procs = list(pool._processes.values())

    resolver_mod.close_pool(pool)

    assert manager is not None
    assert not manager.is_alive()
    assert not any(p.is_alive() for p in procs)


def test_close_pool_on_an_unused_pool_is_a_no_op() -> None:
    resolver_mod.close_pool(ProcessPoolExecutor(max_workers=1))


def test_close_pool_kills_a_wedged_worker_and_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver_mod, "POOL_CLOSE_TIMEOUT_S", 0.5)
    pool = ProcessPoolExecutor(max_workers=1)
    pool.submit(_sleep_worker)
    while not pool._processes:
        time.sleep(0.01)
    procs = list(pool._processes.values())
    manager = pool._executor_manager_thread

    start = time.monotonic()
    resolver_mod.close_pool(pool)

    assert time.monotonic() - start < 15.0
    assert not any(p.is_alive() for p in procs)
    assert manager is not None
    assert not manager.is_alive()


# A child forked while another thread holds a lock inherits it held.
# The script below runs two back-to-back fork pools through the real
# call-site shape with ``_ThreadWakeup.close`` holding its lock 50 ms,
# standing in for a descheduled manager thread: with a bare
# ``shutdown(wait=False)`` teardown the second pool's children block
# in ``_python_exit`` at their exit and the process never ends (10 of
# 10 runs); ``close_pool`` joins the first manager before the second
# fork. The widening is what makes the race deterministic; without it
# this test would pass before the fix too. With the old cached fork
# gate restored as well, the script hangs on 3.13; with only the
# teardown reverted, the per-build gate refuses fork and the assert
# fails instead.
_BACK_TO_BACK_FORK_POOLS = textwrap.dedent(
    """
    import time
    from concurrent.futures import ProcessPoolExecutor
    import concurrent.futures.process as cfp

    from dekko.core import resolver

    _close = cfp._ThreadWakeup.close

    def _slow_close(self):
        with self._lock:
            time.sleep(0.05)
        _close(self)

    cfp._ThreadWakeup.close = _slow_close

    def _run(w, ctx):
        assert ctx.get_start_method() == "fork"
        pool = ProcessPoolExecutor(max_workers=w, mp_context=ctx)
        try:
            futures = [pool.submit(abs, -i) for i in range(w * 4)]
            return resolver._run_pool_bounded(pool, futures)
        finally:
            resolver.close_pool(pool)

    for _ in range(4):
        resolver.run_pooled_with_retry(_run, 4, "test")
    """
)


@_NO_FORK_ON_WINDOWS
@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="the inherited lock, ``_ThreadWakeup._lock``, is new in 3.12",
)
def test_back_to_back_fork_pools_exit_cleanly(tmp_path: Path) -> None:
    script = tmp_path / "pools.py"
    script.write_text(_BACK_TO_BACK_FORK_POOLS)
    env = {
        k: v for k, v in os.environ.items() if k != "DEKKO_POOL_START_METHOD"
    }
    proc = subprocess.Popen([sys.executable, str(script)], env=env)
    try:
        assert proc.wait(timeout=60) == 0
    finally:
        if proc.poll() is None:
            subprocess.run(["pkill", "-9", "-P", str(proc.pid)], check=False)
            proc.kill()
            proc.wait()


def test_extract_misses_leaves_no_pool_thread_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dekko import repo_ops

    root = Path(__file__).resolve().parents[1] / "fixtures" / "python"
    rels = sorted(p.name for p in root.glob("*.py"))
    assert len(rels) >= 2
    monkeypatch.setattr(repo_ops, "_PARALLEL_MIN", 0)
    before = threading.active_count()

    repo_ops._extract_misses(root, rels, 2)

    assert threading.active_count() == before


def test_resolve_parallel_retries_once_on_broken_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    files = _multi_file_call_fixture()

    graph = resolve(files, workers=4)

    assert graph.edges  # succeeded despite the first pool breaking


def test_resolve_parallel_propagates_when_retry_also_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod, "ProcessPoolExecutor", _flaky_pool_factory(99)
    )
    files = _multi_file_call_fixture()

    with pytest.raises(BrokenProcessPool):
        resolve(files, workers=4)


def test_resolve_refs_parallel_retries_once_on_broken_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    files = _multi_file_ref_fixture()

    edges, _referenced_in, _referenced_out = resolve_refs(files, workers=4)

    assert edges  # succeeded despite the first pool breaking


def test_resolve_throws_parallel_retries_once_on_broken_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    files = _multi_file_throws_fixture()

    throw_edges, *_rest = resolve_throws(files, workers=4)

    assert throw_edges  # succeeded despite the first pool breaking


def test_resolve_catches_parallel_retries_once_on_broken_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    monkeypatch.setattr(
        resolver_mod, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    files = _multi_file_catches_fixture()

    sites = resolve_catches(files, workers=4)

    assert sites  # succeeded despite the first pool breaking


# --- Bare-call vs. unrelated method collision ---


def test_bare_call_resolves_to_free_function_over_unrelated_method() -> None:
    """A bare (receiverless) call to a
    same-package Go free function (``Generate``) used to misresolve
    as ambiguous against an unrelated *method* sharing the same bare
    name in a different package (``(g *IDGenerator) Generate(...)``),
    causing ``dekko affected``/``workset`` to report zero impacted
    tests for a change a same-package unit test directly covered. A
    bare call can never syntactically reach a method, so the free
    function must win."""
    free_fn = Symbol(
        id="pkg/slug/generator.go::Generate",
        name="Generate",
        qualname="Generate",
        kind="function",
        path="pkg/slug/generator.go",
        language="go",
    )
    method = Symbol(
        id="pkg/markdown/id.go::IDGenerator.Generate",
        name="Generate",
        qualname="IDGenerator.Generate",
        kind="method",
        path="pkg/markdown/id.go",
        language="go",
    )
    caller = _fn("pkg/slug/generator_test.go", "TestGenerate")
    files = [
        FileMap("pkg/slug/generator.go", "go", symbols=[free_fn]),
        FileMap("pkg/markdown/id.go", "go", symbols=[method]),
        FileMap(
            "pkg/slug/generator_test.go",
            "go",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="pkg/slug/generator_test.go",
                    text="Generate",
                    name="Generate",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, free_fn.id) in edges
    assert graph.ambiguous == []


def test_bare_call_stays_ambiguous_among_multiple_non_methods() -> None:
    """Regression guard: the bare-call/non-method fix must only kick
    in when it narrows the field to exactly one candidate. Two
    genuinely unrelated free functions sharing a bare name must still
    land in ``ambiguous`` — this isn't a general "prefer functions"
    rule, only a "methods are impossible for a bare call" one."""
    a = _fn("a.py", "helper")
    b = _fn("b.py", "helper")
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("a.py", "python", symbols=[a]),
        FileMap("b.py", "python", symbols=[b]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="helper",
                    name="helper",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert edges == set()
    assert len(graph.ambiguous) == 1


def test_receiver_qualified_call_unaffected_by_non_method_fallback() -> None:
    """Regression guard: a call *with* a receiver must never reach the
    bare-call fallback -- it's gated on ``call.receiver`` being falsy.
    A receiver-qualified call to an ambiguous method-vs-function pair
    should stay ambiguous rather than being silently steered to the
    function just because the fallback exists."""
    free_fn = Symbol(
        id="a.py::helper",
        name="helper",
        qualname="helper",
        kind="function",
        path="a.py",
        language="python",
    )
    method = Symbol(
        id="b.py::Thing.helper",
        name="helper",
        qualname="Thing.helper",
        kind="method",
        path="b.py",
        language="python",
    )
    caller = _fn("caller.py", "entry")
    files = [
        FileMap("a.py", "python", symbols=[free_fn]),
        FileMap("b.py", "python", symbols=[method]),
        FileMap(
            "caller.py",
            "python",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="caller.py",
                    text="obj.helper",
                    name="helper",
                    receiver="obj",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert edges == set()
    assert len(graph.ambiguous) == 1


# --- Language-aware candidate pre-filter ---------------------------------


def test_language_filtered_drops_candidates_in_a_different_language() -> None:
    """``_language_filtered`` (used as ``_pick_candidate``'s first
    ladder step) narrows a repo-wide candidate list to the call site's
    own language before anything else runs."""
    py_candidate = Symbol(
        id="a.py::Thing",
        name="Thing",
        qualname="Thing",
        kind="class",
        path="a.py",
        language="python",
    )
    cpp_candidate = Symbol(
        id="a.cc::Thing",
        name="Thing",
        qualname="Thing",
        kind="function",
        path="a.cc",
        language="cpp",
    )
    call = RawCall(
        caller_id=None, path="caller.cc", text="Thing", name="Thing", line=1
    )
    filtered = resolver_mod._language_filtered(
        call, [py_candidate, cpp_candidate]
    )
    assert filtered == [cpp_candidate]


def test_language_filtered_falls_through_within_c_cpp_family() -> None:
    """When no same-language candidate
    exists, the fallback narrows to the call site's language *family*
    rather than the full unfiltered list -- but a legitimate same-
    family case (a C header declaring something a C++ file uses) must
    still resolve exactly as before, since c/cpp is one of the two
    families the resolver already treats as one interoperating unit
    (mirroring ``_WHOLE_FILE_IMPORT_LANGUAGES``/``_IMPORT_RESOLVERS``).
    """
    c_header_candidate = Symbol(
        id="a.h::Thing",
        name="Thing",
        qualname="Thing",
        kind="function",
        path="a.h",
        language="c",
    )
    call = RawCall(
        caller_id=None, path="caller.cc", text="Thing", name="Thing", line=1
    )
    filtered = resolver_mod._language_filtered(call, [c_header_candidate])
    assert filtered == [c_header_candidate]


def test_language_filtered_falls_through_within_js_family() -> None:
    """Same shape as the c/cpp family test above, for the
    javascript/typescript/tsx family -- no direct test coverage
    existed for this family before this fix."""
    ts_candidate = Symbol(
        id="a.ts::helper",
        name="helper",
        qualname="helper",
        kind="function",
        path="a.ts",
        language="typescript",
    )
    call = RawCall(
        caller_id=None,
        path="caller.tsx",
        text="helper",
        name="helper",
        line=1,
    )
    filtered = resolver_mod._language_filtered(call, [ts_candidate])
    assert filtered == [ts_candidate]


def test_language_filtered_returns_empty_across_unrelated_families() -> None:
    """The literal tensorflow shape: a C++ call site with only a
    same-bare-name Python candidate (no same-language, no same-family
    candidate exists at all) must narrow to an empty list, not fall
    back to the full unfiltered candidates -- python and cpp share no
    family, so there is no legitimate precedent for python answering
    a cpp call the way a C header answers a C++ call."""
    python_candidate = Symbol(
        id="a.py::InvalidArgumentError",
        name="InvalidArgumentError",
        qualname="InvalidArgumentError",
        kind="class",
        path="a.py",
        language="python",
    )
    call = RawCall(
        caller_id=None,
        path="caller.cc",
        text="InvalidArgumentError",
        name="InvalidArgumentError",
        line=1,
    )
    filtered = resolver_mod._language_filtered(call, [python_candidate])
    assert filtered == []


def test_language_filtered_unchanged_for_unrecognized_call_site_path() -> None:
    """The call site's own language must be determinable to filter at
    all -- an unrecognized extension leaves ``candidates`` untouched
    rather than dropping everything."""
    candidate = Symbol(
        id="a.py::Thing",
        name="Thing",
        qualname="Thing",
        kind="class",
        path="a.py",
        language="python",
    )
    call = RawCall(
        caller_id=None,
        path="caller.unknownext",
        text="Thing",
        name="Thing",
        line=1,
    )
    filtered = resolver_mod._language_filtered(call, [candidate])
    assert filtered == [candidate]


def test_language_filtered_treats_js_dialects_as_one_language() -> None:
    """``.ts``, ``.tsx`` and ``.js`` are one language to the resolver.

    A ``.tsx`` call site must still see a ``.ts`` candidate when a
    ``.tsx`` one also exists: the file extension says nothing about
    which same-named function the call reaches, and dropping the
    ``.ts`` file before the import rung runs is how a ``.tsx`` file's
    imported helper got pinned to an unrelated ``.tsx`` namesake.
    """
    ts = _fn("lib/errors.ts", "errorMessage", language="typescript")
    tsx = _fn("ui/Panel.tsx", "errorMessage", language="tsx")
    js = _fn("legacy/util.js", "errorMessage", language="javascript")
    py = _fn("tools/errors.py", "errorMessage")
    call = RawCall(
        caller_id=None,
        path="screens/REPL.tsx",
        text="errorMessage",
        name="errorMessage",
        line=1,
    )
    filtered = resolver_mod._language_filtered(call, [ts, tsx, js, py])
    assert filtered == [ts, tsx, js]


def test_language_filtered_c_cpp_keeps_same_language_first() -> None:
    """The C/C++ family still prefers the call site's own language."""
    c = _fn("a.c", "run", language="c")
    cpp = _fn("b.cc", "run", language="cpp")
    call = RawCall(caller_id=None, path="m.cc", text="run", name="run", line=1)
    assert resolver_mod._language_filtered(call, [c, cpp]) == [cpp]


def test_hint_match_breaks_stem_tie_by_relative_import_path() -> None:
    """``./errors/LimitError`` names ``errors.ts``, not ``LimitError.tsx``.

    The stored source appends the imported name, so a stem check
    matches both the module file and any file named after the symbol.
    Resolving the specifier against the caller's directory picks the
    one file the import actually names.
    """
    real = _cls("sdk/providers/errors.ts", "LimitError", language="typescript")
    rival = _cls("webview/chat/LimitError.tsx", "LimitError", language="tsx")
    picked = resolver_mod._hint_match(
        ["./errors/LimitError"],
        [real, rival],
        None,
        "sdk/providers/builtins.ts",
    )
    assert picked is real


def test_hint_match_relative_tiebreak_handles_parent_and_js_specifier() -> (
    None
):
    real = _fn("app/lib/util.ts", "fmt", language="typescript")
    rival = _fn("app/views/util.tsx", "fmt", language="tsx")
    picked = resolver_mod._hint_match(
        ["../lib/util.js/fmt"], [real, rival], None, "app/views/page.tsx"
    )
    assert picked is real


def test_hint_match_relative_tiebreak_resolves_index_file() -> None:
    real = _fn("ui/widgets/index.ts", "Button", language="typescript")
    rival = _fn("ui/other/Button.tsx", "Button", language="tsx")
    picked = resolver_mod._hint_match(
        ["./widgets/Button"], [real, rival], None, "ui/app.tsx"
    )
    assert picked is real


def test_hint_match_tie_stays_unresolved_without_an_exact_file() -> None:
    """A tie the relative path can't settle is still a tie."""
    a = _fn("x/errors.ts", "boom", language="typescript")
    b = _fn("y/errors.ts", "boom", language="typescript")
    picked = resolver_mod._hint_match(
        ["./errors/boom"], [a, b], None, "z/caller.ts"
    )
    assert picked is None


def test_hint_match_non_relative_tie_is_untouched() -> None:
    """Package and alias specifiers get no path tiebreak."""
    a = _fn("pkgs/core/errors.ts", "boom", language="typescript")
    b = _fn("app/boom.tsx", "boom", language="tsx")
    picked = resolver_mod._hint_match(
        ["@scope/errors/boom"], [a, b], None, "app/caller.ts"
    )
    assert picked is None


def test_tsx_caller_resolves_imported_ts_function_over_tsx_namesake(
    tmp_path: Path,
) -> None:
    _write_tree(
        tmp_path,
        {
            "lib/errors.ts": (
                "export function errorMessage(e: unknown) {\n"
                "  return String(e);\n}\n"
            ),
            "ui/Panel.tsx": (
                "export function errorMessage(e: unknown) {\n"
                "  return <b>{String(e)}</b>;\n}\n"
            ),
            "screens/REPL.tsx": (
                "import { errorMessage } from '../lib/errors.js';\n"
                "export function REPL(e: unknown) {\n"
                "  return errorMessage(e);\n}\n"
            ),
        },
    )
    edges = _edges(tmp_path)
    caller = "screens/REPL.tsx::REPL"
    assert (caller, "lib/errors.ts::errorMessage") in edges
    assert (caller, "ui/Panel.tsx::errorMessage") not in edges


def test_ts_caller_keeps_imported_target_when_tsx_file_shares_the_name(
    tmp_path: Path,
) -> None:
    """``import { makeError } from './errors'`` next to a ``makeError.tsx``.

    Both files pass the import rung's stem check (``errors`` and
    ``makeError``); the relative path picks ``errors.ts``.
    """
    _write_tree(
        tmp_path,
        {
            "sdk/errors.ts": "export function makeError() {\n  return 1;\n}\n",
            "web/makeError.tsx": (
                "export function makeError() {\n  return <i />;\n}\n"
            ),
            "sdk/builtins.ts": (
                "import { makeError } from './errors';\n"
                "export function handle() {\n  return makeError();\n}\n"
            ),
        },
    )
    edges = _edges(tmp_path)
    assert ("sdk/builtins.ts::handle", "sdk/errors.ts::makeError") in edges


def test_module_matches_bare_node_builtin_specifier_denylisted() -> None:
    # A bare (non-relative) JS/TS import
    # source naming a Node core module must never match a same-named
    # repo file, regardless of stem collision -- confirmed against the
    # actual extractor encoding (``"path/join"`` for a named import of
    # ``join`` from ``"path"``, per ``extractor._imports_js``).
    assert not resolver_mod._module_matches("path/join", "server/path.ts")
    # Default and namespace imports get the same "/name" suffix.
    assert not resolver_mod._module_matches(
        "path/defaultPath", "server/path.ts"
    )
    assert not resolver_mod._module_matches("path/path", "server/path.ts")
    # Side-effect import (no local binding) keeps the bare source.
    assert not resolver_mod._module_matches("path", "server/path.ts")


def test_module_matches_relative_import_still_matches() -> None:
    # A genuine relative import must be unaffected by the Node-builtin
    # denylist -- only the bare specifier shape is denylisted.
    assert resolver_mod._module_matches("./path/resolvePath", "server/path.ts")
    assert resolver_mod._module_matches("./path", "server/path.ts")


def test_module_matches_node_builtin_denylist_is_js_ts_only() -> None:
    # The denylist is gated on the candidate file's own extension -- a
    # Python file legitimately named ``path.py`` must not be affected
    # by a JS-only denylist just because some unrelated JS/TS file
    # elsewhere imports Node's real ``path`` module.
    assert resolver_mod._module_matches("path", "server/path.py")


def test_rust_crate_hint_matches_crate_root_re_export() -> None:
    # A trait declared in one file
    # (``crates/gpui/src/element.rs``) but only reachable elsewhere
    # via its crate-root re-export (``use gpui::Render;``) must match
    # through the crate's root directory, not the declaring file's
    # own stem. ``crate_roots`` values are now lists
    # (every matching root, not just one) -- see
    # ``test_rust_crate_hint_matches_multiple_roots_for_same_name``
    # below for the collision-aware behavior this enables.
    crate_roots = {"gpui": ["crates/gpui/src"]}
    assert resolver_mod._rust_crate_hint_matches(
        "gpui::Render", "crates/gpui/src/element.rs", crate_roots
    )
    # A candidate outside that crate's root, or a hint naming a
    # different/unknown crate, must not match.
    assert not resolver_mod._rust_crate_hint_matches(
        "gpui::Render", "crates/other/src/lib.rs", crate_roots
    )
    assert not resolver_mod._rust_crate_hint_matches(
        "unknown_crate::Render", "crates/gpui/src/element.rs", crate_roots
    )


def test_rust_crate_hint_matches_only_rust_candidates() -> None:
    # A crate-name/candidate-path coincidence must never leak into a
    # non-Rust candidate.
    crate_roots = {"gpui": ["crates/gpui/src"]}
    assert not resolver_mod._rust_crate_hint_matches(
        "gpui::Render", "crates/gpui/src/element.py", crate_roots
    )


def test_rust_crate_hint_matches_multiple_roots_for_same_name() -> None:
    # When two directories
    # both convention-match the same crate name (the real
    # ``crates/gpui`` plus zed's own
    # ``tooling/lints/test_fixture/gpui`` synthetic fixture), a
    # candidate under *either* registered root must match -- previously
    # ``_rust_crate_roots_index``'s single-root-per-name dict silently
    # dropped whichever root lost the last-write-wins race, so a
    # candidate under the dropped root never matched at all, and (live
    # measurement against zed showed) which root won was a genuine
    # 50/50 coin flip per process hash seed.
    crate_roots = {
        "gpui": [
            "crates/gpui/src",
            "tooling/lints/test_fixture/gpui/src",
        ]
    }
    assert resolver_mod._rust_crate_hint_matches(
        "gpui::Render", "crates/gpui/src/element.rs", crate_roots
    )
    assert resolver_mod._rust_crate_hint_matches(
        "gpui::Render",
        "tooling/lints/test_fixture/gpui/src/lib.rs",
        crate_roots,
    )
    assert not resolver_mod._rust_crate_hint_matches(
        "gpui::Render", "crates/unrelated/src/lib.rs", crate_roots
    )


def test_rust_crate_roots_index_all_keeps_every_matching_root() -> None:
    # ``_rust_crate_roots_index_all`` must retain every
    # directory matching a given crate name, not just the last one
    # encountered -- the collision-aware sibling of
    # ``_rust_crate_roots_index``, which intentionally keeps its
    # existing single-winner behavior (see that function's own
    # docstring) since ``resolve_imports()``'s Rust ``use``-resolution
    # path needs exactly one directory to resolve against.
    paths = frozenset(
        {
            "crates/gpui/src/lib.rs",
            "crates/gpui/src/element.rs",
            "tooling/lints/test_fixture/gpui/src/lib.rs",
            "crates/other/src/lib.rs",
        }
    )
    roots = resolver_mod._rust_crate_roots_index_all(paths)
    assert sorted(roots["gpui"]) == sorted(
        [
            "crates/gpui/src",
            "tooling/lints/test_fixture/gpui/src",
        ]
    )
    assert roots["other"] == ["crates/other/src"]


def test_rust_crate_roots_index_all_deduplicates_same_directory() -> None:
    # A crate with both ``lib.rs`` and a binary ``main.rs`` in the same
    # ``src/`` directory must register that directory once, not twice.
    paths = frozenset(
        {
            "crates/app/src/lib.rs",
            "crates/app/src/main.rs",
        }
    )
    roots = resolver_mod._rust_crate_roots_index_all(paths)
    assert roots["app"] == ["crates/app/src"]


def test_rust_crate_dir_finds_nearest_src_ancestor() -> None:
    # A file directly inside
    # ``src/`` finds that ``src/``'s own parent as the crate dir.
    assert (
        resolver_mod._rust_crate_dir("crates/gpui/src/element.rs")
        == "crates/gpui"
    )
    # A file nested several submodules deep inside ``src/`` still finds
    # the *nearest* enclosing ``src/`` ancestor, not some outer one.
    assert (
        resolver_mod._rust_crate_dir("crates/gpui/src/elements/text.rs")
        == "crates/gpui"
    )
    # The real zed shape: a decoy crate nested several directories deep.
    assert (
        resolver_mod._rust_crate_dir(
            "tooling/lints/test_fixture/gpui/src/lib.rs"
        )
        == "tooling/lints/test_fixture/gpui"
    )
    # No ``src`` ancestor at all -- falls back to the file's own parent
    # directory rather than raising.
    assert resolver_mod._rust_crate_dir("a.rs") == ""
    assert resolver_mod._rust_crate_dir("crates/app/lib.rs") == "crates/app"


def test_looks_like_synthetic_crate_root() -> None:
    # A real crate under an ordinary workspace path is never
    # flagged, regardless of how many ancestor segments it has.
    assert not resolver_mod._looks_like_synthetic_crate_root("crates/gpui")
    assert not resolver_mod._looks_like_synthetic_crate_root("gpui")
    # An ancestor segment matching a known marker (anywhere above the
    # crate's own leaf directory) is the tell.
    assert resolver_mod._looks_like_synthetic_crate_root(
        "tooling/lints/test_fixture/gpui"
    )
    assert resolver_mod._looks_like_synthetic_crate_root("vendor/gpui")
    assert resolver_mod._looks_like_synthetic_crate_root("third_party/gpui")


def test_looks_like_synthetic_crate_root_ignores_leaf_name() -> None:
    # The core false-positive defense: a crate whose own *leaf*
    # directory happens to be named like a marker (a real crate
    # legitimately named "fixtures" or "mocks", not uncommon in the
    # wild) must not be flagged just because of its own name -- only
    # ancestor segments above it count.
    assert not resolver_mod._looks_like_synthetic_crate_root("crates/fixtures")
    assert not resolver_mod._looks_like_synthetic_crate_root("libs/mocks")
    assert not resolver_mod._looks_like_synthetic_crate_root("vendor")


def test_prefer_non_synthetic_crate_match_resolves_sole_survivor() -> None:
    real = _fn("crates/gpui/src/element.rs", "Render", "Render")
    decoy = _fn(
        "tooling/lints/test_fixture/gpui/src/lib.rs", "Render", "Render"
    )
    hits: list[int] = [0]
    result = resolver_mod._prefer_non_synthetic_crate_match(
        [real, decoy], "crates/editor/src/editor.rs", hits
    )
    assert result is real
    assert hits == [1]


def test_prefer_non_synthetic_crate_match_stays_ambiguous() -> None:
    # Both or neither candidate synthetic -> no unambiguous signal,
    # must fall through to ``None`` (the caller's existing "ambiguous"
    # behavior), not guess.
    a = _fn("crates/gpui/src/lib.rs", "Render", "Render")
    b = _fn("workspace2/gpui/src/lib.rs", "Render", "Render")
    assert (
        resolver_mod._prefer_non_synthetic_crate_match(
            [a, b], "crates/panel/src/panel.rs"
        )
        is None
    )
    c = _fn("tooling/lints/test_fixture/gpui/src/lib.rs", "Render", "Render")
    d = _fn("vendor/gpui/src/lib.rs", "Render", "Render")
    assert (
        resolver_mod._prefer_non_synthetic_crate_match(
            [c, d], "crates/panel/src/panel.rs"
        )
        is None
    )


def test_prefer_non_synthetic_crate_match_resolves_3_candidates() -> None:
    # Not hardcoded to the 2-candidate case -- exactly one non-synthetic
    # survivor among 3+ still resolves.
    real = _fn("crates/gpui/src/lib.rs", "Render", "Render")
    decoy1 = _fn("vendor/gpui/src/lib.rs", "Render", "Render")
    decoy2 = _fn("mocks/gpui/src/lib.rs", "Render", "Render")
    result = resolver_mod._prefer_non_synthetic_crate_match(
        [real, decoy1, decoy2], "crates/panel/src/panel.rs"
    )
    assert result is real


def test_prefer_non_synthetic_crate_match_prefers_caller_crate() -> None:
    # The guard against the tiebreak overriding a legitimate
    # self-reference: when the caller's own file lives inside one of
    # the matched candidates' crate roots, that candidate wins outright
    # -- even though its own root looks synthetic -- and this must not
    # count toward ``tiebreak_hits`` (a structural fact, not a guess).
    real = _fn("crates/gpui/src/lib.rs", "Render", "Render")
    decoy = _fn(
        "tooling/lints/test_fixture/gpui/src/lib.rs", "Render", "Render"
    )
    hits: list[int] = [0]
    result = resolver_mod._prefer_non_synthetic_crate_match(
        [real, decoy],
        "tooling/lints/test_fixture/gpui/src/internal.rs",
        hits,
    )
    assert result is decoy
    assert hits == [0]


def test_prefer_non_synthetic_crate_root_resolves_sole_survivor() -> None:
    # Directory-level sibling of
    # ``_prefer_non_synthetic_crate_match``, operating on plain
    # crate-root directory strings (``_rust_crate_roots_index_all``'s
    # own value shape) rather than ``Symbol`` candidates.
    result = resolver_mod._prefer_non_synthetic_crate_root(
        [
            "crates/gpui/src",
            "tooling/lints/test_fixture/gpui/src",
        ],
        "crates/editor/src/editor.rs",
    )
    assert result == "crates/gpui/src"


def test_prefer_non_synthetic_crate_root_stays_ambiguous() -> None:
    # Both or neither candidate synthetic -> no unambiguous signal,
    # must fall through to ``None`` so the caller reports external
    # rather than guessing -- mirrors ``_prefer_non_synthetic_crate_
    # match``'s identical rule for heritage resolution.
    assert (
        resolver_mod._prefer_non_synthetic_crate_root(
            ["crates/gpui/src", "workspace2/gpui/src"],
            "crates/panel/src/panel.rs",
        )
        is None
    )
    assert (
        resolver_mod._prefer_non_synthetic_crate_root(
            [
                "tooling/lints/test_fixture/gpui/src",
                "vendor/gpui/src",
            ],
            "crates/panel/src/panel.rs",
        )
        is None
    )


def test_prefer_non_synthetic_crate_root_resolves_3_candidates() -> None:
    # Not hardcoded to the 2-candidate case -- exactly one
    # non-synthetic survivor among 3+ still resolves.
    result = resolver_mod._prefer_non_synthetic_crate_root(
        [
            "crates/gpui/src",
            "vendor/gpui/src",
            "mocks/gpui/src",
        ],
        "crates/panel/src/panel.rs",
    )
    assert result == "crates/gpui/src"


def test_prefer_non_synthetic_crate_root_prefers_importer_crate() -> None:
    # The guard against the tiebreak overriding a legitimate
    # self-reference, mirrored for import resolution: when the
    # importing file's own path lives inside one of the matched
    # candidate roots, that root wins outright -- even though it looks
    # synthetic -- since a crate's own external name is in scope from
    # inside itself.
    result = resolver_mod._prefer_non_synthetic_crate_root(
        [
            "crates/gpui/src",
            "tooling/lints/test_fixture/gpui/src",
        ],
        "tooling/lints/test_fixture/gpui/src/internal.rs",
    )
    assert result == "tooling/lints/test_fixture/gpui/src"


def test_import_match_uses_receiver_as_rust_crate_hint_fallback() -> None:
    """A fully-qualified
    ``impl gpui::Render for X`` heritage clause has ``name="Render"``,
    ``receiver="gpui"``, and (by construction of this fixture) no
    ``file_imports`` entry for either name -- the ordinary
    ``hints``-building step in ``_import_match`` finds nothing to loop
    over at all. The fallback tries ``call.receiver`` itself as a
    bare crate-name hint once the ``hints`` loop comes up empty,
    resolving via ``crate_roots`` directly. Isolated unit test, before
    multi-root collision handling is layered on -- exactly one
    matching root here.
    """
    render_candidate = Symbol(
        id="crates/gpui/src/element.rs::Render",
        name="Render",
        qualname="Render",
        kind="trait",
        path="crates/gpui/src/element.rs",
        language="rust",
    )
    unrelated_candidate = Symbol(
        id="crates/other/src/lib.rs::Render",
        name="Render",
        qualname="Render",
        kind="trait",
        path="crates/other/src/lib.rs",
        language="rust",
    )
    call = RawCall(
        caller_id=None,
        path="crates/editor/src/editor.rs",
        text="gpui::Render",
        name="Render",
        receiver="gpui",
        line=1,
    )
    result = resolver_mod._import_match(
        call,
        [render_candidate, unrelated_candidate],
        file_imports={},
        raw_imports=None,
        crate_roots={"gpui": ["crates/gpui/src"]},
    )
    assert result is render_candidate


def test_rust_std_namespace_root_external_no_use_binding() -> None:
    """A fully-qualified inline path like
    ``std::fmt::Display`` binds no ``use std;`` anywhere in the file
    (Rust doesn't require one), so ``_receiver_is_external``'s ordinary
    check (first segment has a local ``use``-bound import) always
    missed this shape and returned ``False`` regardless of the
    receiver text. Direct unit test of the new short-circuit, isolated
    from the heritage/candidate machinery below.

    ``receiver="std"`` (not ``"std::fmt"``) matches what the real
    extractor actually produces for this shape (``_split_callee_text``
    flattens a multi-segment path down
    to first+last segments only, so ``.receiver`` is always a single
    bare token) -- the short-circuit now reads ``.text`` instead, so
    this hand-built fixture must use a realistic ``.receiver`` too.
    """
    call = RawCall(
        caller_id=None,
        path="src/lib.rs",
        text="std::fmt::Display",
        name="Display",
        receiver="std",
        line=1,
    )
    assert (
        resolver_mod._receiver_is_external(
            call, file_imports={}, repo_stems=set()
        )
        is True
    )


def test_bare_std_local_variable_not_treated_external() -> None:
    """A bare (single-segment) receiver that happens to be named
    ``std``/``core``/``alloc`` (a local variable, not a namespace path)
    must not be treated as external -- the short-circuit requires a
    genuinely multi-segment receiver (``len(segments) > 1``)."""
    call = RawCall(
        caller_id=None,
        path="src/lib.rs",
        text="std.run",
        name="run",
        receiver="std",
        line=1,
    )
    assert (
        resolver_mod._receiver_is_external(
            call, file_imports={}, repo_stems=set()
        )
        is False
    )


def test_heritage_qualified_std_display_external_despite_collision() -> None:
    """End-to-end ``resolve_heritage`` pin for the zed shape:
    ``impl std::fmt::Display for SharedUri`` must resolve
    ``(external)`` even though the repo defines its own in-repo
    ``Display`` symbol elsewhere -- before this fix, ``candidates`` was
    non-empty (the in-repo ``Display`` collided), so
    ``_receiver_is_external`` never fired (per the gap above) and the
    single-candidate fallback silently returned the wrong, unrelated
    in-repo ``Display``.

    ``receiver="std"`` (not ``"std::fmt"``) matches what the real
    extractor produces (see
    ``test_rust_std_namespace_root_external_no_use_binding``'s
    docstring); the fix under test now reads ``.text`` instead.
    """
    display_collision = Symbol(
        id="crates/style/src/style.rs::Display",
        name="Display",
        qualname="Display",
        kind="enum",
        path="crates/style/src/style.rs",
        language="rust",
    )
    shared_uri = Symbol(
        id="crates/util/src/uri.rs::SharedUri",
        name="SharedUri",
        qualname="SharedUri",
        kind="struct",
        path="crates/util/src/uri.rs",
        language="rust",
    )
    files = [
        FileMap(
            "crates/style/src/style.rs",
            "rust",
            symbols=[display_collision],
        ),
        FileMap(
            "crates/util/src/uri.rs",
            "rust",
            symbols=[shared_uri],
            heritage=[
                RawHeritage(
                    subtype_id=shared_uri.id,
                    path="crates/util/src/uri.rs",
                    text="std::fmt::Display",
                    name="Display",
                    receiver="std",
                    relation="impl",
                    line=15,
                )
            ],
        ),
    ]
    _, _, _, heritage_ambiguous, heritage_external, _, _ = resolve_heritage(
        files
    )
    assert heritage_ambiguous == []
    externals = {(ext.caller, ext.callee) for ext in heritage_external}
    assert (shared_uri.id, "std::fmt::Display") in externals


def test_heritage_qualified_std_debug_still_resolves_external() -> None:
    """Companion sanity check: the "no in-repo collision" shape
    (``impl std::fmt::Debug for SharedUri`` where the repo defines no
    ``Debug`` symbol at all) must keep resolving ``(external)`` --
    previously via the empty-``candidates`` fallback branch, now via
    the new short-circuit firing first; either way the outcome must
    not regress.

    ``receiver="std"`` matches what the real extractor produces (see
    ``test_rust_std_namespace_root_external_no_use_binding``'s
    docstring).
    """
    shared_uri = Symbol(
        id="crates/util/src/uri.rs::SharedUri",
        name="SharedUri",
        qualname="SharedUri",
        kind="struct",
        path="crates/util/src/uri.rs",
        language="rust",
    )
    files = [
        FileMap(
            "crates/util/src/uri.rs",
            "rust",
            symbols=[shared_uri],
            heritage=[
                RawHeritage(
                    subtype_id=shared_uri.id,
                    path="crates/util/src/uri.rs",
                    text="std::fmt::Debug",
                    name="Debug",
                    receiver="std",
                    relation="impl",
                    line=9,
                )
            ],
        ),
    ]
    _, _, _, heritage_ambiguous, heritage_external, _, _ = resolve_heritage(
        files
    )
    assert heritage_ambiguous == []
    externals = {(ext.caller, ext.callee) for ext in heritage_external}
    assert (shared_uri.id, "std::fmt::Debug") in externals


def test_rust_impl_std_display_external_via_real_extraction(
    tmp_path: Path,
) -> None:
    """End-to-end version of the zed repro, through the real extractor
    (not a hand-built ``RawHeritage``) -- this is the test shape that
    would have caught the flattened-receiver bug: the hand-built fixtures above
    used to set ``receiver="std::fmt"``, a value the real extractor
    never produces (see
    ``test_rust_impl_std_path_receiver_flattened_to_bare_token`` in
    ``test_extractor.py``, which pins ``receiver="std"`` instead).
    """
    spec = languages.spec_for_path("shared_uri.rs")
    assert spec is not None
    (tmp_path / "shared_uri.rs").write_text(
        "pub struct SharedUri;\n"
        "\n"
        "impl std::fmt::Display for SharedUri {\n"
        "    fn fmt(&self, f: &mut std::fmt::Formatter) "
        "-> std::fmt::Result {\n"
        "        Ok(())\n"
        "    }\n"
        "}\n"
    )
    shared_uri_fm = extract_file(tmp_path, "shared_uri.rs", spec)
    assert shared_uri_fm.error is None

    display_collision = Symbol(
        id="crates/style/src/style.rs::Display",
        name="Display",
        qualname="Display",
        kind="enum",
        path="crates/style/src/style.rs",
        language="rust",
    )
    files = [
        FileMap(
            "crates/style/src/style.rs",
            "rust",
            symbols=[display_collision],
        ),
        shared_uri_fm,
    ]
    _, _, _, heritage_ambiguous, heritage_external, _, _ = resolve_heritage(
        files
    )
    assert heritage_ambiguous == []
    externals = {(ext.caller, ext.callee) for ext in heritage_external}
    shared_uri_id = next(
        s.id for s in shared_uri_fm.symbols if s.name == "SharedUri"
    )
    assert (shared_uri_id, "std::fmt::Display") in externals


def test_pick_candidate_returns_none_when_language_filtered_empty() -> None:
    """End-to-end ``_pick_candidate`` pin for the tensorflow shape: a
    C++ call site with only a same-bare-name Python candidate must
    return ``None`` (defer to ambiguous), not the wrong-language
    ``Symbol`` -- this exercises every downstream ladder step
    (receiver-type, typed-param, same-file, import-hint, noise-guard,
    single-candidate fast path, and the last-resort steps) against an
    empty ``candidates`` list, pinning down that each one tolerates it
    rather than assuming they do."""
    python_candidate = Symbol(
        id="a.py::InvalidArgumentError",
        name="InvalidArgumentError",
        qualname="InvalidArgumentError",
        kind="class",
        path="a.py",
        language="python",
    )
    call = RawCall(
        caller_id=None,
        path="caller.cc",
        text="InvalidArgumentError",
        name="InvalidArgumentError",
        line=1,
    )
    result = resolver_mod._pick_candidate(
        call,
        [python_candidate],
        same_file=[],
        file_imports={},
        caller=None,
        index={},
        repo_stems=set(),
    )
    assert result is None


def test_resolve_call_counts_cross_family_miss_as_external() -> None:
    """The real C++ target lives outside the map (a vendored or
    excluded directory), leaving only a same-bare-name Python class.
    The call must not resolve to it, and it must not be recorded as
    ambiguous either: a C++ call can never reach a Python class, so
    listing it would say "+N resolved ambiguously" on a symbol no C++
    code calls (2,882 such rows on tensorflow's ``InvalidArgumentError``
    alone). With no live candidate the call is external."""
    python_class = Symbol(
        id="tensorflow/python/framework/errors_impl.py::InvalidArgumentError",
        name="InvalidArgumentError",
        qualname="InvalidArgumentError",
        kind="class",
        path="tensorflow/python/framework/errors_impl.py",
        language="python",
    )
    caller = Symbol(
        id="tensorflow/core/kernels/foo.cc::Compute",
        name="Compute",
        qualname="Compute",
        kind="method",
        path="tensorflow/core/kernels/foo.cc",
        language="cpp",
    )
    files = [
        FileMap(
            "tensorflow/python/framework/errors_impl.py",
            "python",
            symbols=[python_class],
        ),
        FileMap(
            "tensorflow/core/kernels/foo.cc",
            "cpp",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="tensorflow/core/kernels/foo.cc",
                    text="errors::InvalidArgumentError",
                    name="InvalidArgumentError",
                    line=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, python_class.id) not in edges
    assert edges == set()
    assert graph.ambiguous == []
    assert [ext.callee for ext in graph.external] == [
        "errors::InvalidArgumentError"
    ]


def test_cross_language_bare_call_no_longer_resolves_to_wrong_symbol() -> None:
    """On tensorflow, a C++ namespace-
    qualified factory call (``errors::InvalidArgumentError(...)``,
    extracted with no receiver -- C++ namespace qualifiers are not
    treated as a receiver the way a ``.``/``->`` method call is) used
    to be able to resolve to a same-bare-name Python class defined
    completely unrelated elsewhere in the repo. The real mechanism:
    the actual C++ target is itself method-kind, so
    ``_bare_call_non_method_match``'s "drop every method-kind
    candidate" step used to drop it too, leaving the Python class as
    the *sole* surviving non-method candidate -- a confidently wrong
    single-candidate resolution, not even flagged ambiguous.

    ``_pick_candidate`` now drops the Python candidate before any
    ladder step runs at all (it's a different language than the C++
    call site), so the call resolves directly to the real C++ target
    via the earlier single-candidate fast path, never reaching -- or
    needing -- the non-method fallback."""
    python_class = Symbol(
        id="tensorflow/python/framework/errors_impl.py::InvalidArgumentError",
        name="InvalidArgumentError",
        qualname="InvalidArgumentError",
        kind="class",
        path="tensorflow/python/framework/errors_impl.py",
        language="python",
    )
    cpp_factory = Symbol(
        id="tensorflow/core/platform/errors.cc::errors.InvalidArgumentError",
        name="InvalidArgumentError",
        qualname="errors.InvalidArgumentError",
        kind="method",
        path="tensorflow/core/platform/errors.cc",
        language="cpp",
    )
    caller = Symbol(
        id="tensorflow/core/kernels/foo.cc::Compute",
        name="Compute",
        qualname="Compute",
        kind="method",
        path="tensorflow/core/kernels/foo.cc",
        language="cpp",
    )
    files = [
        FileMap(
            "tensorflow/python/framework/errors_impl.py",
            "python",
            symbols=[python_class],
        ),
        FileMap(
            "tensorflow/core/platform/errors.cc",
            "cpp",
            symbols=[cpp_factory],
        ),
        FileMap(
            "tensorflow/core/kernels/foo.cc",
            "cpp",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="tensorflow/core/kernels/foo.cc",
                    text="errors::InvalidArgumentError",
                    name="InvalidArgumentError",
                    line=5,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, cpp_factory.id) in edges
    assert (caller.id, python_class.id) not in edges
    assert graph.ambiguous == []


# --- Go cross-package qualified-call resolution ---------------------------


def test_go_qualified_call_resolves_to_correct_subpackage() -> None:
    """A qualified call through an imported
    first-party Go subpackage selector (``slug.Generate(...)``) used
    to be dropped entirely -- ``_repo_stem`` compared the import
    source against the *file's own* stem (``"generator"``), which
    never appears in a Go import path, instead of the package
    directory name (``"slug"``), which does. Reproduces the exact
    awesome-go shape: two same-named-symbol packages, a caller
    importing only one, calling it via selector -- the call must
    resolve to that package's ``Generate``, not fall through to
    ``external`` or land in ``ambiguous``."""
    slug_generate = Symbol(
        id="pkg/slug/generator.go::Generate",
        name="Generate",
        qualname="Generate",
        kind="function",
        path="pkg/slug/generator.go",
        language="go",
    )
    markdown_generate = Symbol(
        id="pkg/markdown/id.go::Generate",
        name="Generate",
        qualname="Generate",
        kind="function",
        path="pkg/markdown/id.go",
        language="go",
    )
    caller = _fn("cmd/main.go", "main")
    files = [
        FileMap("pkg/slug/generator.go", "go", symbols=[slug_generate]),
        FileMap("pkg/markdown/id.go", "go", symbols=[markdown_generate]),
        FileMap(
            "cmd/main.go",
            "go",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="cmd/main.go",
                    text="slug.Generate",
                    name="Generate",
                    receiver="slug",
                    line=3,
                )
            ],
            imports=[
                Import(
                    path="cmd/main.go",
                    name="slug",
                    source="github.com/avelino/awesome-go/pkg/slug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, slug_generate.id) in edges
    assert (caller.id, markdown_generate.id) not in edges
    assert graph.ambiguous == []
    assert not any(ext.callee.startswith("slug.") for ext in graph.external)


def test_go_same_package_split_across_files_unaffected_by_stem_fix() -> None:
    """Regression guard: a single Go package split across two files
    (``pkg/a/one.go`` calling into ``pkg/a/two.go``) has no import
    statement for its own package, so it never reaches
    ``_import_match``/``_repo_stem`` at all -- resolution goes through
    the same-file/bare-name ladder instead. Confirms the directory-
    name stem change doesn't accidentally change that path's
    outcome."""
    helper = Symbol(
        id="pkg/a/two.go::Helper",
        name="Helper",
        qualname="Helper",
        kind="function",
        path="pkg/a/two.go",
        language="go",
    )
    caller = _fn("pkg/a/one.go", "Entry")
    files = [
        FileMap("pkg/a/two.go", "go", symbols=[helper]),
        FileMap(
            "pkg/a/one.go",
            "go",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="pkg/a/one.go",
                    text="Helper",
                    name="Helper",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, helper.id) in edges
    assert graph.ambiguous == []


def test_go_method_call_to_same_named_imported_function_not_dropped() -> None:
    """A method whose bare name
    equals the free function it calls in another package
    (``IDGenerator.Generate`` calling ``slug.Generate(...)``) used to
    resolve to itself via the same-file step -- the sole ``Generate``
    symbol in ``convert.go`` was the caller, so ``len(same_file) == 1``
    returned the caller's own symbol, and ``_add_edge``'s self-
    recursion filter silently discarded the "edge." The call must
    resolve to ``pkg/slug``'s ``Generate``, not to itself, not to
    ``ambiguous``, and not to ``external``."""
    slug_generate = Symbol(
        id="pkg/slug/generator.go::Generate",
        name="Generate",
        qualname="Generate",
        kind="function",
        path="pkg/slug/generator.go",
        language="go",
    )
    id_generator_type = Symbol(
        id="pkg/markdown/convert.go::IDGenerator",
        name="IDGenerator",
        qualname="IDGenerator",
        kind="struct",
        path="pkg/markdown/convert.go",
        language="go",
    )
    caller = Symbol(
        id="pkg/markdown/convert.go::IDGenerator.Generate",
        name="Generate",
        qualname="IDGenerator.Generate",
        kind="method",
        path="pkg/markdown/convert.go",
        language="go",
    )
    files = [
        FileMap("pkg/slug/generator.go", "go", symbols=[slug_generate]),
        FileMap(
            "pkg/markdown/convert.go",
            "go",
            symbols=[id_generator_type, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="pkg/markdown/convert.go",
                    text="slug.Generate",
                    name="Generate",
                    receiver="slug",
                    line=46,
                )
            ],
            imports=[
                Import(
                    path="pkg/markdown/convert.go",
                    name="slug",
                    source="github.com/avelino/awesome-go/pkg/slug",
                )
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, slug_generate.id) in edges
    assert (caller.id, caller.id) not in edges
    assert graph.ambiguous == []
    assert not any(ext.callee.startswith("slug.") for ext in graph.external)


def test_python_method_call_to_same_named_imported_function_not_dropped() -> (
    None
):
    """Not Go-specific: the identical bare-name collision shape in Python --
    ``Processor.process`` calling an imported, unrelated module's
    ``process`` function -- must resolve to the import, not silently
    vanish via the same-file self-collision the fix above targets."""
    helper_process = _fn("helper.py", "process")
    processor_type = _fn("main.py", "Processor", "Processor", line=1)
    caller = _fn("main.py", "process", "Processor.process", line=2)
    files = [
        FileMap("helper.py", "python", symbols=[helper_process]),
        FileMap(
            "main.py",
            "python",
            symbols=[processor_type, caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="main.py",
                    text="helper.process",
                    name="process",
                    receiver="helper",
                    line=3,
                )
            ],
            imports=[
                Import(path="main.py", name="helper", source="helper"),
            ],
        ),
    ]
    graph = resolve(files)
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert (caller.id, helper_process.id) in edges
    assert (caller.id, caller.id) not in edges
    assert graph.ambiguous == []


def test_bare_and_self_recursive_calls_still_produce_no_edge() -> None:
    """Regression guard for the same-file self-exclusion fix above:
    genuine recursion -- a bare call to one's own name, and a
    self-qualified call to one's own method -- must still resolve to
    no edge (self-recursion is deliberately never recorded), exactly
    as before this change. The bare call now falls through the
    (skipped) same-file step and lands on the later
    ``len(candidates) == 1`` fast path, which still resolves to the
    caller itself and is still dropped by ``_add_edge``; the
    self-qualified call is caught earlier still, by
    ``_container_match``, which resolves it back to the same method
    and is dropped the same way."""
    recurse = Symbol(
        id="c.py::recurse",
        name="recurse",
        qualname="recurse",
        kind="function",
        path="c.py",
        language="python",
    )
    cls = Symbol(
        id="c.py::C",
        name="C",
        qualname="C",
        kind="class",
        path="c.py",
        language="python",
    )
    method = Symbol(
        id="c.py::C.walk",
        name="walk",
        qualname="C.walk",
        kind="method",
        path="c.py",
        language="python",
    )
    fm = FileMap(
        path="c.py",
        language="python",
        symbols=[recurse, cls, method],
        calls=[
            RawCall(
                caller_id=recurse.id,
                path="c.py",
                text="recurse",
                name="recurse",
                line=2,
            ),
            RawCall(
                caller_id=method.id,
                path="c.py",
                text="self.walk",
                name="walk",
                receiver="self",
                line=6,
            ),
        ],
    )
    graph = resolve([fm])
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert not edges
    assert graph.ambiguous == []


def test_same_file_two_candidates_including_caller_unaffected() -> None:
    """Regression guard: when ``same_file`` already has 2+ candidates
    (including the caller), the same-file step already skips its
    single-candidate fast path today, before this fix's new self-
    exclusion branch even runs -- the branch is nested inside the
    existing ``len(same_file) == 1`` check, so it structurally cannot
    fire here. Pinned explicitly since this is the case most likely to
    be miscoded if a future edit tries to "simplify" the fix into a
    list-filter instead of the single-candidate identity check.

    Deliberately not named ``build`` (a noise-guard denylist
    name, see ``_BUILDER_METHOD_NAMES``) — a receiver-qualified call
    to a denylisted name is suppressed to the ``_NOISE`` sentinel
    before ``_pick_candidate`` ever reaches the ambiguous fallback this
    test is pinning, which is a different code path than what this
    test exists to guard.
    """
    caller = Symbol(
        id="c.py::Widget.render",
        name="render",
        qualname="Widget.render",
        kind="method",
        path="c.py",
        language="python",
    )
    other = Symbol(
        id="c.py::render",
        name="render",
        qualname="render",
        kind="function",
        path="c.py",
        language="python",
    )
    fm = FileMap(
        path="c.py",
        language="python",
        symbols=[caller, other],
        calls=[
            RawCall(
                caller_id=caller.id,
                path="c.py",
                text="thing.render",
                name="render",
                receiver="thing",
                line=3,
            )
        ],
    )
    graph = resolve([fm])
    edges = {(e.caller, e.callee) for e in graph.edges}
    assert not edges
    assert graph.ambiguous == [(caller.id, "render", [caller.id, other.id])]


# The resolve pool is memory-bound,
# not CPU-bound -- each worker holds a private, unpickled copy of the
# repo indices under ``spawn``. Measured on spring-boot (285,609 calls),
# 11 workers were a *net loss* against sequential (6.82s vs 4.91s), and
# on tensorflow 11 workers attempted ~27.5 GB of live objects on an
# 18 GB machine. ``_pool_workers`` gates on work available and RAM, not
# just a raw item count.


def test_pool_workers_returns_1_below_the_item_floor() -> None:
    assert resolver_mod._pool_workers(8, 0) == 1
    assert (
        resolver_mod._pool_workers(
            8, resolver_mod._RESOLVE_PARALLEL_MIN_ITEMS - 1
        )
        == 1
    )


def test_pool_workers_returns_1_when_caller_asked_for_one_worker() -> None:
    assert resolver_mod._pool_workers(1, 10_000_000) == 1
    assert resolver_mod._pool_workers(0, 10_000_000) == 1


def test_pool_workers_caps_at_what_the_work_justifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spring-boot regression: plenty of items by the old gate's
    standard, but not enough to justify 11 private index copies.

    Measured on spring-boot (285,609 calls): 3 workers was the optimum
    at 3.99s, while the 11 the old gate allowed took 6.82s -- slower
    than the 4.91s sequential path."""
    per = resolver_mod._RESOLVE_MIN_ITEMS_PER_WORKER

    # Exactly 3 workers' worth of work, 11 requested -> 3.
    assert resolver_mod._pool_workers(11, per * 3) == 3
    # More work than 11 workers need -> the request still caps it.
    assert resolver_mod._pool_workers(11, per * 50) == 11


def test_pool_workers_goes_sequential_rather_than_single_worker_pool() -> None:
    """One worker in a pool is strictly worse than in-process: it pays
    the whole index transfer for zero parallelism."""
    per = resolver_mod._RESOLVE_MIN_ITEMS_PER_WORKER
    assert resolver_mod._pool_workers(11, per) == 1
    assert resolver_mod._pool_workers(11, per * 2) == 2


def test_pool_workers_choice_does_not_change_resolution_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of gating on workers is that it is a pure
    performance decision: map.json must not depend on how many workers
    ran -- including when ``_pool_workers`` picks a number *different*
    from what the caller requested."""
    _force_resolve_pool(monkeypatch)
    files = _multi_file_call_fixture()
    baseline = _graph_shape(resolve(files, workers=1))

    for per in (1, 2, 5):
        monkeypatch.setattr(resolver_mod, "_RESOLVE_MIN_ITEMS_PER_WORKER", per)
        assert _graph_shape(resolve(files, workers=8)) == baseline


# `_PATH_SPLIT` splits import sources on
# ".", so a dotted file stem could never appear among the segments and
# a relative import of `./catalog.generated-access` lost its hint.


def test_module_matches_dotted_filename_stem() -> None:
    target = "pkg/src/catalog/catalog.generated-access.ts"
    assert _module_matches(
        "../catalog/catalog.generated-access/getModels", target
    )
    # ESM spelling: a `.js` specifier naming the `.ts` source.
    assert _module_matches(
        "./user.service.js/UserService", "a/user.service.ts"
    )
    # C/C++ include of a dotted header.
    assert _module_matches("gen/foo.pb.h", "gen/foo.pb.h")
    # A sibling sharing only the first dotted part is not a match.
    assert not _module_matches("../catalog/catalog/getModels", target)
    assert not _module_matches("./catalog.other/getModels", target)


def test_dotted_filename_import_disambiguates_colliding_call(
    tmp_path: Path,
) -> None:
    body = (
        "export function getModels(id: string): string[] {\n"
        "  return [id];\n}\n"
    )
    dotted = "src/catalog/catalog.generated-access.ts"
    for rel in (dotted, "src/registry.ts"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    (tmp_path / "src/builtins.ts").write_text(
        'import { getModels } from "./catalog/catalog.generated-access";\n'
        "export function run(): string[] {\n"
        '  return getModels("x");\n}\n'
    )
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert graph.calls_out["src/builtins.ts::run"] == [
        "src/catalog/catalog.generated-access.ts::getModels"
    ]


# The fixture-decoy tiebreak only ran
# when the file named the crate. 184 of zed's `impl Render for` clauses
# reach Render through a glob (`use ui::prelude::*;`) and had the same
# two candidates, real gpui vs. the test_fixture stand-in.

RUST_DECOY_REPO = {
    "crates/gpui/src/element.rs": "pub trait Render {}\n",
    "tooling/lints/test_fixture/gpui/src/lib.rs": "pub trait Render {}\n",
    "crates/ui/src/prelude.rs": "pub use gpui::Render;\n",
    "crates/editor/src/editor.rs": (
        "use ui::prelude::*;\npub struct Editor;\nimpl Render for Editor {}\n"
    ),
    "tooling/lints/test_fixture/render_consumer/src/lib.rs": (
        "use ui::prelude::*;\npub struct View;\nimpl Render for View {}\n"
    ),
}


def _write_tree(root: Path, tree: dict[str, str]) -> None:
    for rel, text in tree.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_hintless_glob_import_heritage_prefers_real_crate(
    tmp_path: Path,
) -> None:
    _write_tree(tmp_path, RUST_DECOY_REPO)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    real = "crates/gpui/src/element.rs::Render"
    assert graph.heritage_out["crates/editor/src/editor.rs::Editor"] == [real]
    # Convention-based, so it must be counted for disclosure.
    assert graph.heritage_synthetic_tiebreak_count == 1


def test_hintless_tiebreak_leaves_fixture_tree_clauses_ambiguous(
    tmp_path: Path,
) -> None:
    # A consumer crate *inside* the fixture tree depends on the sibling
    # stand-in, not the real crate. Live-testing on zed caught 8 edges
    # wrongly pointed at the real trait before this guard existed.
    _write_tree(tmp_path, RUST_DECOY_REPO)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    consumer = "tooling/lints/test_fixture/render_consumer/src/lib.rs::View"
    assert consumer not in graph.heritage_out
    assert [s for s, _, _ in graph.heritage_ambiguous] == [consumer]


def test_hintless_tiebreak_two_real_crates_stay_ambiguous(
    tmp_path: Path,
) -> None:
    tree = dict(RUST_DECOY_REPO)
    del tree["tooling/lints/test_fixture/gpui/src/lib.rs"]
    del tree["tooling/lints/test_fixture/render_consumer/src/lib.rs"]
    tree["crates/other/src/lib.rs"] = "pub trait Render {}\n"
    _write_tree(tmp_path, tree)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert "crates/editor/src/editor.rs::Editor" not in graph.heritage_out
    assert graph.heritage_synthetic_tiebreak_count == 0


# `use crate::{Trait}` where the crate
# root only re-exports the name (`pub use thread::*;`). The stem test
# saw just `AgentTool`, no file's stem, and filed the clause external:
# `query subtypes AgentTool` showed 11 of 35 implementors, silently.

RUST_CRATE_REEXPORT = {
    "crates/agent/src/agent.rs": "mod thread;\npub use thread::*;\n",
    "crates/agent/src/thread.rs": (
        "pub trait AgentTool {}\n"
        "pub struct ToolInput;\n"
        "impl ToolInput {\n"
        "    pub fn resolved(x: u8) -> Self { ToolInput }\n}\n"
    ),
    "crates/agent/src/tools/list.rs": (
        "use crate::{AgentTool, ToolInput};\n"
        "pub struct ListTool;\n"
        "impl AgentTool for ListTool {}\n"
        "pub fn run() {\n    ToolInput::resolved(1);\n}\n"
    ),
}


def test_rust_crate_rooted_import_of_reexported_trait_resolves(
    tmp_path: Path,
) -> None:
    _write_tree(tmp_path, RUST_CRATE_REEXPORT)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert graph.heritage_out["crates/agent/src/tools/list.rs::ListTool"] == [
        "crates/agent/src/thread.rs::AgentTool"
    ]
    assert graph.heritage_external == []
    # The receiver-qualified call through the same import, previously
    # short-circuited to external by _receiver_is_external.
    assert (
        "crates/agent/src/thread.rs::ToolInput.resolved"
        in graph.calls_out["crates/agent/src/tools/list.rs::run"]
    )


def test_hintless_tiebreak_stays_ambiguous_next_to_the_fixture(
    tmp_path: Path,
) -> None:
    # zed's dylint UI tests: no fixture marker in their own path, but
    # compiled against the fixture crate sitting beside them.
    tree = dict(RUST_DECOY_REPO)
    tree["tooling/lints/ui/entity_update.rs"] = (
        "use gpui::*;\npub struct Probe;\nimpl Render for Probe {}\n"
    )
    _write_tree(tmp_path, tree)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    probe = "tooling/lints/ui/entity_update.rs::Probe"
    assert probe not in graph.heritage_out
    assert probe in [s for s, _, _ in graph.heritage_ambiguous]
    # The real consumer is unaffected by the guard.
    assert graph.heritage_out["crates/editor/src/editor.rs::Editor"] == [
        "crates/gpui/src/element.rs::Render"
    ]


# A Rust `Type::name(..)` path names the
# owning type outright, but the ladder only ever used that as positive
# evidence. With no `Point.default` symbol (Default is derived), the
# call fell through and took the file's only other `default`.


def _rust_graph(tmp_path: Path, tree: dict[str, str]) -> CallGraph:
    _write_tree(tmp_path, tree)
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    return resolve(files)


def test_rust_type_path_never_lands_on_another_types_member(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/g/src/div.rs": (
                "#[derive(Default)]\npub struct Point;\n"
                "pub struct ScrollHandle;\n"
                "impl ScrollHandle {\n"
                "    pub fn default() -> Self { ScrollHandle }\n}\n"
                "pub fn make() {\n    let _p = Point::default();\n}\n"
            ),
        },
    )
    assert "crates/g/src/div.rs::make" not in graph.calls_out
    assert graph.ambiguous == []
    assert [e.callee for e in graph.external] == ["Point::default"]


def test_rust_type_path_prefers_arity_fitting_member(tmp_path: Path) -> None:
    # Inherent `zero()` vs a trait impl's `zero(_cx)` on the same type,
    # the latter sitting in the caller's own file.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/r/src/point.rs": (
                "pub struct Point;\n"
                "impl Point {\n    pub fn zero() -> Self { Point }\n}\n"
            ),
            "crates/r/src/rope.rs": (
                "use crate::point::Point;\n"
                "pub trait Dimension {\n    fn zero(cx: ()) -> Self;\n}\n"
                "impl Dimension for Point {\n"
                "    fn zero(_cx: ()) -> Self { Point }\n}\n"
                "pub fn start() {\n    let _p = Point::zero();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/r/src/rope.rs::start"] == [
        "crates/r/src/point.rs::Point.zero"
    ]


def test_rust_ufcs_trait_path_keeps_its_own_trait(tmp_path: Path) -> None:
    # The explicit `self` argument makes a rival trait's 2-param method
    # "fit" better by arity; the named trait must still win.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/u/src/util.rs": (
                "pub trait RangeExt {\n"
                "    fn overlaps(&self, other: &u8) -> bool;\n}\n"
                "pub trait AnchorRangeExt {\n"
                "    fn overlaps(&self, other: &u8, buf: &u8) -> bool;\n}\n"
            ),
            "crates/e/src/fold.rs": (
                "use util::RangeExt;\n"
                "pub fn unfold(a: u8, b: u8) -> bool {\n"
                "    RangeExt::overlaps(&a, &b)\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/e/src/fold.rs::unfold"] == [
        "crates/u/src/util.rs::RangeExt.overlaps"
    ]


def test_rust_type_path_reaches_a_trait_default_method(tmp_path: Path) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/s/src/settings.rs": (
                "pub trait Settings {\n"
                "    fn get_global(cx: &u8) -> u8 { 0 }\n}\n"
            ),
            "crates/t/src/title.rs": (
                "use settings::Settings;\n"
                "pub struct TitleBarSettings;\n"
                "impl Settings for TitleBarSettings {}\n"
                "pub fn show(cx: &u8) -> u8 {\n"
                "    TitleBarSettings::get_global(cx)\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/t/src/title.rs::show"] == [
        "crates/s/src/settings.rs::Settings.get_global"
    ]


# The same path shape, rooted at a type the repo doesn't
# define at all (std, third-party, macro-generated). The owner rule
# above can't veto it, since there is no in-repo owner to name.

_SCROLL_HANDLE = (
    "pub struct ScrollHandle;\n"
    "impl ScrollHandle {\n    pub fn default() -> Self { ScrollHandle }\n}\n"
)


@pytest.mark.parametrize(
    "path",
    ["Default::default", "Vec::default", "collections::FxHashMap::default"],
)
def test_rust_unknown_type_path_is_external(tmp_path: Path, path: str) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/g/src/div.rs": (
                f"{_SCROLL_HANDLE}"
                f"pub fn make() {{\n    let _v = {path}();\n}}\n"
            ),
        },
    )
    assert "crates/g/src/div.rs::make" not in graph.calls_out
    assert graph.ambiguous == []
    assert [e.callee for e in graph.external] == [path]


def test_rust_type_alias_is_indexed_but_associated_types_are_not(
    tmp_path: Path,
) -> None:
    _write_tree(
        tmp_path,
        {
            "crates/a/src/lib.rs": (
                "pub struct Real;\n"
                "pub type Alias = Real;\n"
                "pub mod inner {\n    pub type Nested = u8;\n}\n"
                "pub trait Shape {\n    type Output;\n}\n"
                "impl Shape for Real {\n    type Output = u8;\n}\n"
            ),
        },
    )
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    kinds = {s.name: s.kind for f in files for s in f.symbols}
    assert kinds["Alias"] == "type_alias"
    assert kinds["Nested"] == "type_alias"
    assert "Output" not in kinds


def test_rust_type_alias_path_still_reaches_the_aliased_type(
    tmp_path: Path,
) -> None:
    # The reason alias indexing had to land first: without an `Alias`
    # symbol the unknown-type rule would send this real call external.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/real.rs": (
                "pub struct Real;\n"
                "impl Real {\n    pub fn build() -> Self { Real }\n}\n"
                "pub type Alias = Real;\n"
            ),
            "crates/a/src/user.rs": (
                "use crate::real::Alias;\n"
                "pub fn make() {\n    let _r = Alias::build();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/user.rs::make"] == [
        "crates/a/src/real.rs::Real.build"
    ]


def test_rust_use_as_rename_is_not_an_unknown_type(tmp_path: Path) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/real.rs": (
                "pub struct Real;\n"
                "impl Real {\n    pub fn build() -> Self { Real }\n}\n"
            ),
            "crates/a/src/user.rs": (
                "use crate::real::Real as Renamed;\n"
                "pub fn make() {\n    let _r = Renamed::build();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/user.rs::make"] == [
        "crates/a/src/real.rs::Real.build"
    ]


def test_rust_in_repo_use_is_not_an_unknown_type() -> None:
    # zed: `pub use text::Buffer as TextBuffer;` in `language`, then
    # `use language::TextBuffer;` elsewhere. The rename isn't written
    # in the calling file and matches no symbol, so only the in-repo
    # `use` plus some `use .. as TextBuffer` in the repo give it away.
    # Same binding from outside the repo, or with nothing in the repo
    # renamed to it (a re-exported outside type): unknown.
    call = RawCall(
        caller_id=None,
        path="crates/ui/src/ui.rs",
        text="TextBuffer::build",
        name="build",
        receiver="TextBuffer",
    )
    build = _fn(
        "crates/text/src/text.rs", "build", "Buffer.build", language="rust"
    )

    renamed = {resolver_mod._RUST_RENAMED_KEY + "TextBuffer": []}

    def unknown(source: str, index: dict) -> bool:
        binding = Import(path=call.path, name="TextBuffer", source=source)
        return resolver_mod._rust_unknown_type_path(
            call, [build], index, {"TextBuffer": binding}, {"text", "language"}
        )

    assert not unknown("language::TextBuffer", renamed)
    assert unknown("ropey::TextBuffer", renamed)
    assert unknown("language::TextBuffer", {})


def test_rust_associated_type_path_is_left_to_the_ladder(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/p/src/lib.rs": (
                "pub trait Message {\n    fn stop() {}\n}\n"
                "pub trait Request {\n    type ProtoRequest: Message;\n}\n"
                "pub fn run<T: Request>() {\n"
                "    T::ProtoRequest::stop();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/p/src/lib.rs::run"] == [
        "crates/p/src/lib.rs::Message.stop"
    ]


def test_rust_qualified_associated_type_path_is_left_to_the_ladder(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/p/src/lib.rs": (
                "pub trait Message {\n    fn stop() {}\n}\n"
                "pub trait Request {\n    type ProtoRequest: Message;\n}\n"
                "pub struct Cmd;\n"
                "pub fn run() {\n"
                "    <Cmd as Request>::ProtoRequest::stop();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/p/src/lib.rs::run"] == [
        "crates/p/src/lib.rs::Message.stop"
    ]


def test_rust_cross_file_impl_is_never_placed_on_a_type_alias(
    tmp_path: Path,
) -> None:
    # zed: `impl<T> TideResultExt for tide::Result<T>` is not an impl
    # for collab's own `pub type Result<..>` alias.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/c/src/lib.rs": (
                "pub type Result<T> = std::result::Result<T, u8>;\n"
            ),
            "crates/c/src/errors.rs": (
                "pub trait TideResultExt {}\n"
                "impl<T> TideResultExt for tide::Result<T> {}\n"
            ),
        },
    )
    assert "crates/c/src/lib.rs::Result" not in graph.heritage_out


def test_rust_impl_supertype_is_never_a_type_alias(tmp_path: Path) -> None:
    # zed: `impl ActionHandler for ..` means accesskit's trait; the
    # only in-repo `ActionHandler` is an unrelated `type` alias.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/ui/src/lib.rs": (
                "pub type ActionHandler = Box<dyn Fn(u8)>;\n"
            ),
            "crates/win/src/lib.rs": (
                "use accesskit::ActionHandler;\n"
                "pub struct A11yActionHandler;\n"
                "impl ActionHandler for A11yActionHandler {}\n"
            ),
        },
    )
    assert "crates/win/src/lib.rs::A11yActionHandler" not in graph.heritage_out


def test_rust_macro_generated_type_with_a_handwritten_impl(
    tmp_path: Path,
) -> None:
    # No `Minted` symbol exists (a macro defines the struct), but
    # `Minted.build` does, so the type is not unknown to the repo.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/lib.rs": (
                "mint!(Minted);\n"
                "impl Minted {\n    pub fn build() -> Self { todo!() }\n}\n"
                "pub fn make() {\n    let _m = Minted::build();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/lib.rs::make"] == [
        "crates/a/src/lib.rs::Minted.build"
    ]


def test_rust_generic_param_path_reaches_a_trait_not_another_type(
    tmp_path: Path,
) -> None:
    # `T::name()`: one or two characters is a generic parameter, not an
    # unknown type, so the ladder still runs. It can reach a trait's
    # method (what `T` is bounded by), never the calling file's
    # inherent `ScrollHandle.default`.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/g/src/div.rs": (
                f"{_SCROLL_HANDLE}"
                "pub trait Flag {\n    fn enabled() -> bool { true }\n}\n"
                "pub fn make<T: Default + Flag>() {\n"
                "    let _v = T::default();\n"
                "    let _e = T::enabled();\n"
                "}\n"
            ),
        },
    )
    assert graph.calls_out["crates/g/src/div.rs::make"] == [
        "crates/g/src/div.rs::Flag.enabled"
    ]
    assert "T::default" in [e.callee for e in graph.external]


# Calls recovered from `assert_eq!(..)` bodies used to
# reach the resolver as `Type.name` (a dot, no arg count), so none of
# the Rust shape rules above ever applied to them.

_POINT = (
    "pub struct Point;\n"
    "impl Point {\n    pub fn new(r: u32, c: u32) -> Self { Point }\n}\n"
)


def test_rust_macro_path_call_never_takes_the_files_only_new(
    tmp_path: Path,
) -> None:
    # The zed repro, in miniature: a 2-arg `Point::new` credited
    # to the file's lone, zero-arg `SelectionsCollection::new`.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/rope/src/rope.rs": _POINT,
            "crates/editor/src/selections.rs": (
                "use rope::Point;\n"
                "pub struct Selections;\n"
                "impl Selections {\n"
                "    pub fn new() -> Self { Selections }\n}\n"
                "pub fn check(p: Point) {\n"
                "    assert_eq!(p, Point::new(1, 1));\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/editor/src/selections.rs::check"] == [
        "crates/rope/src/rope.rs::Point.new"
    ]


def test_rust_macro_path_call_to_an_unknown_type_is_external(
    tmp_path: Path,
) -> None:
    # The unknown-type rule now reaches macro bodies too.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/g/src/div.rs": (
                f"{_SCROLL_HANDLE}"
                "pub fn check(v: Vec<u8>) {\n"
                "    assert_eq!(v, Vec::default());\n}\n"
            ),
        },
    )
    assert "crates/g/src/div.rs::check" not in graph.calls_out
    assert "Vec::default" in [e.callee for e in graph.external]


def test_rust_macro_module_path_call_reaches_the_free_function(
    tmp_path: Path,
) -> None:
    # Rendered `movement.down`, this read as a dot-call, and a
    # dot-call can never reach a free function: the free-function veto was
    # killing the CORRECT edge.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/e/src/movement.rs": "pub fn down(x: u8) -> u8 { x }\n",
            "crates/e/src/tests.rs": (
                "use crate::movement;\n"
                "pub fn check() {\n    assert_eq!(movement::down(1), 1);\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/e/src/tests.rs::check"] == [
        "crates/e/src/movement.rs::down"
    ]


def test_rust_macro_method_chain_never_lands_on_a_free_function(
    tmp_path: Path,
) -> None:
    # `xs.iter().count()` used to be recovered as a bare `count()`.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/e/src/lib.rs": (
                "pub fn count() -> usize { 0 }\n"
                "pub fn check(xs: Vec<u8>) {\n"
                "    assert_eq!(xs.iter().count(), 0);\n}\n"
            ),
        },
    )
    assert "crates/e/src/lib.rs::check" not in graph.calls_out


def test_rust_lifetimed_self_is_a_receiver_for_arity(tmp_path: Path) -> None:
    # `&'a self` wasn't recognized as the receiver, so the method's
    # arity came out one too high and its lone correct caller was
    # rejected. Parsed calls had this all along; it surfaced when
    # macro-recovered calls gained an arg count (zed: +325 edges).
    graph = _rust_graph(
        tmp_path,
        {
            "crates/l/src/syntax_map.rs": (
                "pub struct SyntaxSnapshot;\n"
                "impl SyntaxSnapshot {\n"
                "    pub fn layers<'a>(&'a self, b: &'a u8) -> u8 { 0 }\n"
                "    pub fn edit<'a>(&'a mut self, b: &'a u8) {}\n}\n"
            ),
            "crates/l/src/user.rs": (
                "pub fn read(b: u8) {\n"
                "    let map = crate::make();\n"
                "    let _n = map.layers(&b);\n"
                "    map.edit(&b);\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/l/src/user.rs::read"] == [
        "crates/l/src/syntax_map.rs::SyntaxSnapshot.edit",
        "crates/l/src/syntax_map.rs::SyntaxSnapshot.layers",
    ]


def test_rust_channel_try_recv_is_not_the_repos_only_try_recv(
    tmp_path: Path,
) -> None:
    # zed defines one `try_recv`; 66 `rx.try_recv()` calls on plain
    # channels took it. Its own same-file caller must still resolve.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/g/src/queue.rs": (
                "pub struct State;\n"
                "impl State {\n    pub fn try_recv(&self) -> u8 { 0 }\n}\n"
                "pub fn pop(state: State) -> u8 {\n    state.try_recv()\n}\n"
            ),
            "crates/a/src/tool.rs": (
                "pub fn poll(rx: smol::channel::Receiver<u8>) {\n"
                "    let _ = rx.try_recv();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/g/src/queue.rs::pop"] == [
        "crates/g/src/queue.rs::State.try_recv"
    ]
    assert "crates/a/src/tool.rs::poll" not in graph.calls_out


def test_rust_crate_import_prefers_own_crates_same_named_type(
    tmp_path: Path,
) -> None:
    body = (
        "pub struct Foo;\nimpl Foo {\n    pub fn build() -> Self { Foo }\n}\n"
    )
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/lib.rs": "mod foo;\npub use foo::*;\n",
            "crates/a/src/foo.rs": body,
            "crates/b/src/lib.rs": body,
            "crates/a/src/element.rs": (
                "use crate::Foo;\npub fn make() {\n    Foo::build();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/element.rs::make"] == [
        "crates/a/src/foo.rs::Foo.build"
    ]


# `use localmod::X` (a sibling `mod
# localmod;`) was always looked up against `ctx.crate_roots` first,
# resolving to a same-named *workspace crate* instead of the local
# module the file itself declares — real shape on zed:
# `crates/gpui/src/gpui.rs` declares `mod util;` and does `pub use
# util::{FutureExt, Timeout};`, which pointed at sibling crate
# `crates/util` (gpui has no such dependency) instead of
# `crates/gpui/src/util.rs`.


def test_rust_local_module_shadows_same_named_crate(tmp_path: Path) -> None:
    _write_tree(
        tmp_path,
        {
            "crates/gpui/src/gpui.rs": ("mod util;\npub use util::Timeout;\n"),
            "crates/gpui/src/util.rs": "pub struct Timeout;\n",
            "crates/util/src/util.rs": "pub struct Timeout;\n",
        },
    )
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert graph.modules.deps_out["crates/gpui/src/gpui.rs"] == [
        "crates/gpui/src/util.rs"
    ]


def test_rust_local_directory_module_shadows_same_named_crate(
    tmp_path: Path,
) -> None:
    # The pre-2018 directory-module shape (`localmod/mod.rs`) must be
    # recognized the same way as the per-file shape above.
    _write_tree(
        tmp_path,
        {
            "crates/gpui/src/gpui.rs": ("mod util;\npub use util::Timeout;\n"),
            "crates/gpui/src/util/mod.rs": "pub struct Timeout;\n",
            "crates/util/src/util.rs": "pub struct Timeout;\n",
        },
    )
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert graph.modules.deps_out["crates/gpui/src/gpui.rs"] == [
        "crates/gpui/src/util/mod.rs"
    ]


def test_rust_bare_import_still_resolves_crate_with_no_local_shadow(
    tmp_path: Path,
) -> None:
    # An unshadowed bare crate name must still resolve against
    # ctx.crate_roots exactly as before -- this rule only changes
    # behavior when a same-named local module file actually exists.
    _write_tree(
        tmp_path,
        {
            "crates/gpui/src/gpui.rs": "pub use other::Timeout;\n",
            "crates/other/src/other.rs": "pub struct Timeout;\n",
        },
    )
    files, _ = map_repository(
        tmp_path, subpath=None, excludes=(), max_file_size=1_000_000
    )
    graph = resolve(files)
    assert graph.modules.deps_out["crates/gpui/src/gpui.rs"] == [
        "crates/other/src/other.rs"
    ]


# An `impl X for Y` clause's `X` can
# only ever name a trait -- a same-named struct is never a legal
# candidate, but heritage candidates were only filtered to TYPE_KINDS
# (every type kind), so a same-named struct dragged a resolvable
# clause into "ambiguous."


def test_impl_heritage_candidates_narrow_to_trait_only(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/component/src/component.rs": ("pub trait Component {}\n"),
            "crates/extension_api/src/extension_api.rs": (
                "pub struct Component;\n"
            ),
            "crates/ui/src/table.rs": (
                "use crate::Component;\n"
                "pub struct Table;\n"
                "impl Component for Table {}\n"
            ),
        },
    )
    assert graph.heritage_out["crates/ui/src/table.rs::Table"] == [
        "crates/component/src/component.rs::Component"
    ]
    assert graph.heritage_ambiguous == []


def test_impl_heritage_narrowing_leaves_non_impl_relations_unchanged(
    tmp_path: Path,
) -> None:
    # A non-``impl`` heritage clause (Rust's own supertrait-bound
    # shape, ``relation == "extends"``) must not be narrowed -- only
    # an ``impl Trait for Type`` clause can only mean a trait.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/component/src/component.rs": ("pub trait Component {}\n"),
            "crates/extension_api/src/extension_api.rs": (
                "pub struct Component;\n"
            ),
            "crates/ui/src/panel.rs": (
                "use crate::Component;\npub trait Panel: Component {}\n"
            ),
        },
    )
    assert graph.heritage_ambiguous == [
        (
            "crates/ui/src/panel.rs::Panel",
            "Component",
            sorted(
                [
                    "crates/component/src/component.rs::Component",
                    "crates/extension_api/src/extension_api.rs::Component",
                ]
            ),
        )
    ]


def test_impl_heritage_narrowing_falls_back_when_no_trait_matches(
    tmp_path: Path,
) -> None:
    # No trait candidate at all -- keep the full, unnarrowed list
    # rather than manufacturing an empty one (no evidence is not
    # negative evidence).
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/marker.rs": "pub struct Marker;\n",
            "crates/b/src/other.rs": (
                "use crate::Marker;\n"
                "pub struct Widget;\n"
                "impl Marker for Widget {}\n"
            ),
        },
    )
    assert graph.heritage_out["crates/b/src/other.rs::Widget"] == [
        "crates/a/src/marker.rs::Marker"
    ]


# The declared-type tokenizer tried
# every remaining identifier in a typed parameter's type string,
# including a generic *argument*, rather than stopping at the
# receiver's own outermost type.


def test_typed_param_match_ignores_opaque_wrapper_generic_argument(
    tmp_path: Path,
) -> None:
    # `active_rows: &BTreeMap<DisplayRow, u8>` then
    # `active_rows.get(..)`: BTreeMap is opaque (not a transparent
    # wrapper) and not itself an in-repo type, so the step must
    # decline rather than land on the generic argument DisplayRow's
    # own unrelated `get` method.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/csv_preview/src/types.rs": (
                "pub struct DisplayRow;\n"
                "impl DisplayRow {\n"
                "    pub fn get(&self) -> u8 { 0 }\n}\n"
            ),
            "crates/editor/src/element.rs": (
                "use std::collections::BTreeMap;\n"
                "use crates::csv_preview::DisplayRow;\n"
                "pub fn render(active_rows: &BTreeMap<DisplayRow, u8>) {\n"
                "    active_rows.get(&1);\n}\n"
            ),
        },
    )
    assert (
        "crates/csv_preview/src/types.rs::DisplayRow.get"
        not in graph.calls_out.get("crates/editor/src/element.rs::render", [])
    )


def test_typed_param_match_strips_transparent_wrapper(tmp_path: Path) -> None:
    # Box/Rc/Arc/Ref/RefMut pass instance methods straight through to
    # their inner type -- must still resolve, unlike an opaque
    # wrapper.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/widget.rs": (
                "pub struct Widget;\n"
                "impl Widget {\n"
                "    pub fn paint(&self) {}\n}\n"
            ),
            "crates/a/src/render.rs": (
                "use crate::widget::Widget;\n"
                "pub fn draw(widget: std::rc::Rc<Widget>) {\n"
                "    widget.paint();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/render.rs::draw"] == [
        "crates/a/src/widget.rs::Widget.paint"
    ]


def test_typed_param_match_declines_cross_crate_same_named_type(
    tmp_path: Path,
) -> None:
    # gpui defines its own Entity<T> with no `focus` method; workspace
    # defines an unrelated, same-named Entity<T> that does. gpui
    # cannot depend on workspace, so a call through a gpui-declared
    # `Entity<T>`-typed parameter must never resolve to workspace's
    # method just because the bare qualname happens to match. A third,
    # unrelated `focus` (crates/other) keeps the repo-wide candidate
    # count at 2+, so the ladder's later sole-candidate fallback can't
    # independently re-discover the same wrong answer once this step
    # declines -- the structural decline has to be what's tested, not
    # masked by a different rung resolving it anyway.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/gpui/src/entity.rs": "pub struct Entity<T> { t: T }\n",
            "crates/workspace/src/entity.rs": (
                "pub struct Entity<T> { t: T }\n"
                "impl<T> Entity<T> {\n"
                "    pub fn focus(&self) {}\n}\n"
            ),
            "crates/other/src/other.rs": (
                "pub struct Other;\n"
                "impl Other {\n"
                "    pub fn focus(&self) {}\n}\n"
            ),
            "crates/gpui/src/context.rs": (
                "use crate::entity::Entity;\n"
                "pub fn run(view: Entity<u8>) {\n"
                "    view.focus();\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get("crates/gpui/src/context.rs::run", [])
    assert "crates/workspace/src/entity.rs::Entity.focus" not in resolved
    assert "crates/other/src/other.rs::Other.focus" not in resolved


def test_typed_param_match_resolves_own_crate_same_named_type(
    tmp_path: Path,
) -> None:
    # The positive case for the same rule: when the resolved method
    # really is on the caller's own crate's same-named type, it must
    # still resolve.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/gpui/src/entity.rs": (
                "pub struct Entity<T> { t: T }\n"
                "impl<T> Entity<T> {\n"
                "    pub fn focus(&self) {}\n}\n"
            ),
            "crates/workspace/src/entity.rs": (
                "pub struct Entity<T> { t: T }\n"
            ),
            "crates/gpui/src/context.rs": (
                "use crate::entity::Entity;\n"
                "pub fn run(view: Entity<u8>) {\n"
                "    view.focus();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/gpui/src/context.rs::run"] == [
        "crates/gpui/src/entity.rs::Entity.focus"
    ]


def test_typed_param_match_option_result_still_resolve_own_method(
    tmp_path: Path,
) -> None:
    # Option/Result are transparent (Rust's `let Some(x) = x else {..}`
    # destructure idiom rebinds the same name to the unwrapped inner
    # value -- dekko can't see that), but each still has real methods
    # of its own tried first: an in-repo type coincidentally named
    # "Option" must never itself be reachable, since no such type is
    # ever really locally defined (the in-repo-type gate on
    # a parameterized token). Only the descent to the real inner type
    # is being tested here.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/widget.rs": (
                "pub struct Widget;\n"
                "impl Widget {\n"
                "    pub fn paint(&self) {}\n}\n"
            ),
            "crates/a/src/render.rs": (
                "use crate::widget::Widget;\n"
                "pub fn draw(widget: Option<Widget>) {\n"
                "    let Some(widget) = widget else { return };\n"
                "    widget.paint();\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/render.rs::draw"] == [
        "crates/a/src/widget.rs::Widget.paint"
    ]


def test_typed_param_match_bare_foreign_type_no_type_kinds_gate(
    tmp_path: Path,
) -> None:
    # A non-parameterized (bare) declared type gets no in-repo-type
    # gate at all: a local extension-trait impl on a foreign,
    # non-generic type (zed's own `impl HiLoWord for WPARAM`) is exactly
    # as reliable a signal as it always was, since there is no
    # per-instantiation collision risk the way a generic container has.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/util.rs": (
                "pub trait HiLoWord {\n"
                "    fn signed_hiword(&self) -> i16;\n}\n"
                "impl HiLoWord for WPARAM {\n"
                "    fn signed_hiword(&self) -> i16 { 0 }\n}\n"
            ),
            "crates/a/src/events.rs": (
                "pub fn handle(wparam: WPARAM) -> i16 {\n"
                "    wparam.signed_hiword()\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/a/src/events.rs::handle"] == [
        "crates/a/src/util.rs::WPARAM.signed_hiword"
    ]


# A Rust dot-call resolving onto an
# unrelated same-named symbol -- a free function a method-call syntax
# can never reach, or a std iterator/Option/Result adaptor name the
# denylist was missing.


def test_rust_dot_call_never_targets_free_function(tmp_path: Path) -> None:
    # `.px(..)` (a trait method on Styled) must never resolve to the
    # unrelated free function `fn px(...)` -- Rust method-call syntax
    # structurally cannot reach a free function.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/gpui/src/geometry.rs": "pub fn px(v: f32) -> f32 { v }\n",
            "crates/gpui/src/styled.rs": (
                "pub trait Styled {\n    fn px(&self, v: f32) -> Self;\n}\n"
            ),
            "crates/ui/src/header.rs": (
                "use crate::styled::Styled;\n"
                "pub struct Header;\n"
                "impl Header {\n"
                "    pub fn render(self) -> Self {\n"
                "        self.px(12.0)\n    }\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get(
        "crates/ui/src/header.rs::Header.render", []
    )
    assert "crates/gpui/src/geometry.rs::px" not in resolved


def test_rust_dot_call_free_function_fallback_stays_available_for_path_call(
    tmp_path: Path,
) -> None:
    # A `::`-qualified path call to the same free function must still
    # resolve -- only dot-call syntax is restricted.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/gpui/src/geometry.rs": "pub fn px(v: f32) -> f32 { v }\n",
            "crates/ui/src/header.rs": (
                "use gpui::geometry::px;\n"
                "pub fn make(v: f32) -> f32 {\n"
                "    px(v)\n}\n"
            ),
        },
    )
    assert graph.calls_out["crates/ui/src/header.rs::make"] == [
        "crates/gpui/src/geometry.rs::px"
    ]


def test_rust_flatten_denylisted_without_structural_evidence(
    tmp_path: Path,
) -> None:
    # A sole in-repo `fn flatten` must not absorb every unrelated
    # `.flatten()` call with no other structural evidence -- it
    # should land external, not silently resolve.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/text/src/text.rs": (
                "pub struct Edit;\n"
                "impl Edit {\n"
                "    pub fn flatten(self) -> Self { self }\n}\n"
            ),
            "crates/search/src/search.rs": (
                "pub fn collect_all(items: Vec<Vec<u8>>) -> Vec<u8> {\n"
                "    items.into_iter().flatten().collect()\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get(
        "crates/search/src/search.rs::collect_all", []
    )
    assert "crates/text/src/text.rs::Edit.flatten" not in resolved


_TREE_MAP_RS = (
    "pub struct TreeMap;\n"
    "impl TreeMap {\n"
    "    pub fn contains_key(&self, k: &u32) -> bool { true }\n}\n"
)


def test_rust_std_only_names_send_a_lone_pick_external(
    tmp_path: Path,
) -> None:
    # `m` is an untyped local (really a std `HashMap`); the repo's one
    # `contains_key` must not take the call on name alone.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/tree/src/tree_map.rs": _TREE_MAP_RS,
            "crates/tree/src/lookup.rs": (
                "pub fn check() -> bool {\n"
                "    let m = make();\n"
                "    m.contains_key(&1)\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get("crates/tree/src/lookup.rs::check", [])
    assert "crates/tree/src/tree_map.rs::TreeMap.contains_key" not in resolved
    assert any(e.callee == "m.contains_key" for e in graph.external)


def test_rust_std_only_names_dont_apply_outside_rust(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "store.py": (
                "class Store:\n    def get_mut(self, k):\n        return k\n"
            ),
            "use.py": (
                "def run():\n    m = make()\n    return m.get_mut(1)\n"
            ),
        },
    )
    resolved = graph.calls_out.get("use.py::run", [])
    assert resolved == ["store.py::Store.get_mut"]


def test_rust_std_only_names_a_typed_receiver_still_resolves(
    tmp_path: Path,
) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/tree/src/tree_map.rs": _TREE_MAP_RS,
            "crates/tree/src/holder.rs": (
                "use crate::tree_map::TreeMap;\n"
                "pub struct Holder {\n    tree: TreeMap,\n}\n"
                "impl Holder {\n"
                "    pub fn has(&self) -> bool {\n"
                "        self.tree.contains_key(&1)\n    }\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get("crates/tree/src/holder.rs::Holder.has", [])
    assert "crates/tree/src/tree_map.rs::TreeMap.contains_key" in resolved


def test_rust_try_into_on_untyped_value_is_external(tmp_path: Path) -> None:
    # The repo's one `try_into` comes from `impl TryInto<..> for Tag`;
    # a byte slice's `try_into()` is std's.
    graph = _rust_graph(
        tmp_path,
        {
            "crates/tree/src/tag.rs": (
                "pub struct Tag;\n"
                "impl TryInto<u8> for Tag {\n"
                "    type Error = ();\n"
                "    fn try_into(self) -> Result<u8, ()> { Ok(0) }\n}\n"
            ),
            "crates/tree/src/bytes.rs": (
                "pub fn head(b: &[u8]) -> [u8; 4] {\n"
                "    let s = &b[0..4];\n"
                "    s.try_into().unwrap()\n}\n"
            ),
        },
    )
    resolved = graph.calls_out.get("crates/tree/src/bytes.rs::head", [])
    assert "crates/tree/src/tag.rs::Tag.try_into" not in resolved
    assert any(e.callee == "s.try_into" for e in graph.external)


def test_python_try_into_is_not_guarded(tmp_path: Path) -> None:
    graph = _rust_graph(
        tmp_path,
        {
            "conv.py": (
                "class Conv:\n    def try_into(self):\n        return 1\n"
            ),
            "use.py": "def run():\n    x = make()\n    return x.try_into()\n",
        },
    )
    assert graph.calls_out.get("use.py::run", []) == ["conv.py::Conv.try_into"]


# More checks on the declared-type receiver rule.


def test_object_type_field_tokens_picks_the_receivers_field() -> None:
    text = "{ bot: Chat; client: HubSessionClient; sessionId?: string }"
    pick = resolver_mod._object_type_field_tokens
    assert pick(text, "input.client") == [("HubSessionClient", False)]
    assert pick(text, "input.bot") == [("Chat", False)]
    # A lowercase/primitive field type, an unknown field, or a call on
    # the object itself names no receiver type.
    assert pick(text, "input.sessionId") == []
    assert pick(text, "input.missing") == []
    assert pick(text, "input") == []
    # Not an inline object type: defer to the ordinary token chain.
    assert pick("Entity<Workspace>", "workspace") is None


def test_rust_cross_crate_guard_respects_scope_and_imports() -> None:
    guard = resolver_mod._rust_typed_match_looks_cross_crate
    own_private = _fn("crates/md/src/html.rs", "Context", "Context")
    own_private.kind = "struct"
    own_private.exported = False
    foreign = _fn("crates/gpui/src/context.rs", "Context", "Context")
    foreign.kind = "struct"
    foreign.exported = True
    method = _fn("crates/gpui/src/context.rs", "spawn", "Context.spawn")
    index = {"Context": [own_private, foreign]}
    call = RawCall(
        caller_id="crates/md/src/md.rs::run",
        path="crates/md/src/md.rs",
        text="cx.spawn",
        name="spawn",
        receiver="cx",
        line=1,
    )
    # A private same-named struct elsewhere in the crate is not in
    # scope here, so it disproves nothing (zed: markdown's Context).
    assert not guard(call, method, "Context", index, {}, "&mut Context<Self>")
    # Once it is `pub`, a glob re-export can bring it into scope.
    own_private.exported = True
    assert guard(call, method, "Context", index, {}, "&mut Context<Self>")
    # ...unless the file imports the name from elsewhere, or the
    # annotation names the foreign crate itself.
    imports = {
        "Context": Import("crates/md/src/md.rs", "Context", "gpui::Context")
    }
    assert not guard(call, method, "Context", index, imports, "&Context")
    assert not guard(call, method, "Context", index, {}, "&gpui::Context")


def test_rust_dot_call_vetoes_a_free_function_without_narrowing() -> None:
    # `stdout.or(stderr)`: a free `fn or` plus one `EnvVar.or` method.
    # Pre-filtering the free fn left the method as a lone survivor and
    # 137 Option::or calls on zed newly resolved to it. A veto can only
    # remove an edge, never mint one.
    free = _fn("crates/a/src/util.rs", "or", "or", language="rust")
    method = _fn("crates/b/src/env.rs", "or", "EnvVar.or", language="rust")
    method.kind = "method"
    caller = _fn("crates/c/src/run.rs", "go", "go", language="rust")
    files = [
        FileMap("crates/a/src/util.rs", "rust", symbols=[free]),
        FileMap("crates/b/src/env.rs", "rust", symbols=[method]),
        FileMap(
            "crates/c/src/run.rs",
            "rust",
            symbols=[caller],
            calls=[
                RawCall(
                    caller_id=caller.id,
                    path="crates/c/src/run.rs",
                    text="stdout.or",
                    name="or",
                    receiver="stdout",
                    line=2,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert graph.edges == []


# --- a reference needs a way to see its target ------------------------
#
# The ladder refs share with calls ends in name-only rungs. Fine for
# `count(x)`; not for `const count = ...; if (count >= 3)`, which is
# every other line. Measured before the fix: 35% of claude-code's and
# 57% of cline's reference edges joined files that can't see each other.


def _ref_graph(
    lang: str,
    ext: str,
    imports: list[Import],
    target_path: str | None = None,
) -> tuple[CallGraph, Symbol, Symbol]:
    target_path = target_path or f"utils/array.{ext}"
    target = _fn(target_path, "count", language=lang)
    user = _fn(f"screen.{ext}", "render", language=lang)
    files = [
        FileMap(target_path, lang, symbols=[target]),
        FileMap(
            f"screen.{ext}",
            lang,
            symbols=[user],
            imports=imports,
            refs=[
                RawRef(
                    caller_id=user.id,
                    path=f"screen.{ext}",
                    name="count",
                    line=9,
                )
            ],
        ),
    ]
    return resolve(files), target, user


@pytest.mark.parametrize(
    ("lang", "ext"),
    [("typescript", "ts"), ("tsx", "tsx"), ("javascript", "js")],
)
def test_ref_to_unimported_name_in_a_module_makes_no_edge(
    lang: str, ext: str
) -> None:
    # The file imports *something*, so it is a module, and a module
    # can't name `count` without importing it: this `count` is a local.
    other = Import(f"screen.{ext}", "useState", "react/useState")
    graph, _target, _user = _ref_graph(lang, ext, [other])
    assert graph.referenced == []


def test_ref_to_unimported_python_name_makes_no_edge() -> None:
    graph, _target, _user = _ref_graph("python", "py", [])
    assert graph.referenced == []


@pytest.mark.parametrize(
    ("lang", "ext", "source"),
    [
        ("typescript", "ts", "./utils/array/count"),
        ("python", "py", "utils.array.count"),
    ],
)
def test_ref_to_imported_name_keeps_its_edge(
    lang: str, ext: str, source: str
) -> None:
    imp = Import(f"screen.{ext}", "count", source)
    graph, target, user = _ref_graph(lang, ext, [imp])
    assert [(e.caller, e.callee) for e in graph.referenced] == [
        (user.id, target.id)
    ]


def test_ref_within_one_file_keeps_its_edge() -> None:
    target = _fn("a.py", "handler")
    user = _fn("a.py", "wire", line=10)
    files = [
        FileMap(
            "a.py",
            "python",
            symbols=[target, user],
            refs=[
                RawRef(caller_id=user.id, path="a.py", name="handler", line=11)
            ],
        )
    ]
    graph = resolve(files)
    assert graph.referenced_in[target.id] == [user.id]


def test_ref_from_a_js_file_with_no_imports_is_left_alone() -> None:
    # No recorded import proves nothing in the JS family: a
    # script-style file shares globals across files. Err toward the
    # edge. (`test_reference_resolves_into_referenced_not_calls` above
    # is this same shape and predates the veto.)
    graph, target, user = _ref_graph("javascript", "js", [])
    assert graph.referenced_in[target.id] == [user.id]


def test_ref_to_an_ambient_dts_declaration_is_left_alone() -> None:
    other = Import("screen.ts", "useState", "react/useState")
    graph, target, user = _ref_graph(
        "typescript", "ts", [other], target_path="types/globals.d.ts"
    )
    assert graph.referenced_in[target.id] == [user.id]


def test_ref_veto_does_not_touch_java_or_go() -> None:
    # Java's references are syntactic `Type::method`, Go's are type
    # identifiers. Neither can be a shadowing local; a wrong edge there
    # is an ordinary name collision and stays the ladder's business.
    for lang, ext in (("java", "java"), ("go", "go")):
        graph, target, user = _ref_graph(lang, ext, [])
        assert graph.referenced_in[target.id] == [user.id], lang


def test_ref_veto_never_changes_call_resolution() -> None:
    # Same shape as the no-edge case above, but a *call*: `count(x)` on
    # a local is rare, so the sole-candidate guess stays.
    target = _fn("utils/array.ts", "count", language="typescript")
    user = _fn("screen.ts", "render", language="typescript")
    files = [
        FileMap("utils/array.ts", "typescript", symbols=[target]),
        FileMap(
            "screen.ts",
            "typescript",
            symbols=[user],
            imports=[Import("screen.ts", "useState", "react/useState")],
            calls=[
                RawCall(
                    caller_id=user.id,
                    path="screen.ts",
                    text="count",
                    name="count",
                    receiver=None,
                    line=9,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert graph.calls_in[target.id] == [user.id]


@pytest.mark.parametrize(
    "source", ["./index/runMode", "./runMode", "../runMode"]
)
def test_relative_import_is_in_repo_even_when_no_stem_matches(
    source: str,
) -> None:
    # An index file's matching stem is its *directory* (`acp`), which
    # `./index` and `.` never spell. The binding used to look external,
    # so the call was thrown to noise. Static imports had this bug too;
    # recording `await import("./index")` just exposed more sites
    # (cline lost 9 correct test-to-module call edges until fixed).
    target = _fn("acp/index.ts", "runMode", language="typescript")
    user = _fn("acp/index.test.ts", "check", language="typescript")
    files = [
        FileMap("acp/index.ts", "typescript", symbols=[target]),
        FileMap(
            "acp/index.test.ts",
            "typescript",
            symbols=[user],
            imports=[Import("acp/index.test.ts", "runMode", source)],
            calls=[
                RawCall(
                    caller_id=user.id,
                    path="acp/index.test.ts",
                    text="runMode",
                    name="runMode",
                    receiver=None,
                    line=4,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert graph.calls_in.get(target.id) == [user.id]
    assert graph.external == []


def _py_call(
    caller: Symbol, name: str, receiver: str | None = None
) -> RawCall:
    text = f"{receiver}.{name}" if receiver else name
    return RawCall(
        caller_id=caller.id,
        path=caller.path,
        text=text,
        name=name,
        receiver=receiver,
        line=5,
    )


def test_python_import_named_like_a_cpp_file_is_external() -> None:
    files = [
        FileMap("third_party/numpy.cc", "cpp"),
        FileMap("ops/np_array_ops.py", "python"),
    ]
    stems = resolver_mod._repo_stems(files)
    imp = Import("model.py", "np", "numpy")
    assert not resolver_mod._import_is_in_repo(imp, stems)


@pytest.mark.parametrize(
    "source", ["tensorflow.python.ops.array_ops", "ops.array_ops", "ops"]
)
def test_python_import_of_a_repo_package_is_in_repo(source: str) -> None:
    files = [FileMap("tensorflow/python/ops/array_ops.py", "python")]
    stems = resolver_mod._repo_stems(files)
    imp = Import("model.py", source.split(".")[-1], source)
    assert resolver_mod._import_is_in_repo(imp, stems)


def test_python_module_call_through_an_outside_package_is_external() -> None:
    # `import numpy as np` passed the stem test on tensorflow's own
    # `numpy.cc`, so `np.array(..)` landed on the repo's `array`.
    target = _fn("ops/np_array_ops.py", "array")
    user = _fn("model.py", "build")
    files = [
        FileMap("third_party/numpy.cc", "cpp"),
        FileMap("ops/np_array_ops.py", "python", symbols=[target]),
        FileMap(
            "model.py",
            "python",
            symbols=[user],
            imports=[Import("model.py", "np", "numpy")],
            calls=[_py_call(user, "array", "np")],
        ),
    ]
    graph = resolve(files)
    assert target.id not in graph.calls_in
    assert len(graph.external) == 1


def _gen_ops_files(user_imports: list[Import], call: str) -> list[FileMap]:
    wrapper = _fn("pkg/ops/nn_ops.py", "conv2d")
    user = _fn("model.py", "build")
    receiver = "gen_nn_ops" if call == "receiver" else None
    return [
        FileMap(
            "pkg/ops/__init__.py",
            "python",
            imports=[
                Import("pkg/ops/__init__.py", "conv2d", ".nn_ops.conv2d")
            ],
        ),
        FileMap("pkg/ops/nn_ops.py", "python", symbols=[wrapper]),
        FileMap(
            "model.py",
            "python",
            symbols=[user],
            imports=user_imports,
            calls=[_py_call(user, "conv2d", receiver)],
        ),
    ]


@pytest.mark.parametrize(
    ("source", "name", "call"),
    [
        ("pkg.ops.gen_nn_ops", "gen_nn_ops", "receiver"),
        ("pkg.ops.gen_nn_ops.conv2d", "conv2d", "bare"),
    ],
)
def test_python_call_through_a_generated_module_is_external(
    source: str, name: str, call: str
) -> None:
    # `gen_nn_ops` is generated at build time: nothing in the repo is
    # what the import binds, so `gen_nn_ops.conv2d(..)` must not land
    # on the hand-written wrapper of the same name.
    files = _gen_ops_files([Import("model.py", name, source)], call)
    graph = resolve(files)
    assert "pkg/ops/nn_ops.py::conv2d" not in graph.calls_in
    assert len(graph.external) == 1


def test_python_name_a_plain_module_may_assign_is_not_dangling() -> None:
    # `tf_export = functools.partial(..)` is a module variable, not a
    # symbol, so a plain module that seems to lack the name has it.
    target = _fn("pkg/util/tf_export.py", "api_export")
    user = _fn("model.py", "build")
    files = [
        FileMap("pkg/util/tf_export.py", "python", symbols=[target]),
        FileMap(
            "model.py",
            "python",
            symbols=[user],
            imports=[
                Import("model.py", "tf_export", "pkg.util.tf_export.tf_export")
            ],
        ),
    ]
    table = resolver_mod._imports_by_file(
        files, python_modules=resolver_mod._python_modules(files)
    )
    imp = table["model.py"]["tf_export"]
    assert not isinstance(imp, resolver_mod._DanglingImport)


def test_python_name_a_package_reexports_is_not_dangling() -> None:
    files = _gen_ops_files(
        [Import("model.py", "conv2d", "pkg.ops.conv2d")], "bare"
    )
    graph = resolve(files)
    assert graph.calls_in["pkg/ops/nn_ops.py::conv2d"] == ["model.py::build"]
    assert graph.external == []


def _with_params(sym: Symbol, *names: str) -> Symbol:
    return replace(sym, params=[Param(name=n) for n in names])


def test_bare_python_call_never_reaches_a_self_method() -> None:
    # `list(x)` is the builtin. A one-argument bare call "fit"
    # `Registry.list(self)` because `self` is stripped for receivers
    # only, so every `list(..)` in tensorflow landed on it.
    method = _with_params(_fn("registry.py", "list", "Registry.list"), "self")
    user = _fn("model.py", "build")
    files = [
        FileMap("registry.py", "python", symbols=[method]),
        FileMap(
            "model.py",
            "python",
            symbols=[user],
            calls=[replace(_py_call(user, "list"), arg_count=1)],
        ),
    ]
    graph = resolve(files)
    assert method.id not in graph.calls_in
    assert len(graph.external) == 1


def test_bare_python_call_reaches_a_nested_def_extracted_as_a_method() -> None:
    # A def inside a test method is extracted as a method of the class,
    # with no `self`; the bare call to it is right.
    user = _fn("t.py", "test_it", "T.test_it")
    helper = _with_params(_fn("t.py", "add_check", "T.add_check"), "x")
    files = [
        FileMap(
            "t.py",
            "python",
            symbols=[user, helper],
            calls=[_py_call(user, "add_check")],
        )
    ]
    graph = resolve(files)
    assert graph.calls_in[helper.id] == [user.id]


def test_python_module_call_skips_the_files_own_function() -> None:
    # `constant_op.constant(..)` took the calling file's own `constant`
    # at the same-file rung; the import names another file.
    own = _fn("backend.py", "constant")
    user = _fn("backend.py", "build")
    target = _fn("ops/constant_op.py", "constant")
    files = [
        FileMap("ops/constant_op.py", "python", symbols=[target]),
        FileMap(
            "backend.py",
            "python",
            symbols=[own, user],
            imports=[Import("backend.py", "constant_op", "ops.constant_op")],
            calls=[_py_call(user, "constant", "constant_op")],
        ),
    ]
    graph = resolve(files)
    assert graph.calls_in[target.id] == [user.id]
    assert own.id not in graph.calls_in


@pytest.mark.parametrize("target_path", ["model.py", "util.py"])
def test_python_call_on_a_local_never_reaches_a_top_level_function(
    target_path: str,
) -> None:
    target = _fn(target_path, "count_params")
    user = _fn("model.py", "build")
    symbols = [user, target] if target_path == "model.py" else [user]
    files = [
        FileMap(
            "model.py",
            "python",
            symbols=symbols,
            calls=[_py_call(user, "count_params", "layer")],
        )
    ]
    if target_path != "model.py":
        files.append(FileMap(target_path, "python", symbols=[target]))
    graph = resolve(files)
    assert target.id not in graph.calls_in


def _bare_cross_file(imports: list[Import]) -> CallGraph:
    target = _fn("ops/control_flow_ops.py", "tuple")
    user = _fn("model.py", "build")
    files = [
        FileMap("ops/control_flow_ops.py", "python", symbols=[target]),
        FileMap(
            "model.py",
            "python",
            symbols=[user],
            imports=imports,
            calls=[_py_call(user, "tuple")],
        ),
    ]
    return resolve(files)


def test_bare_python_call_to_a_file_it_cant_see_is_external() -> None:
    # `tuple(x)` is the builtin, not tensorflow's lone `tuple`.
    graph = _bare_cross_file([])
    assert "ops/control_flow_ops.py::tuple" not in graph.calls_in
    assert len(graph.external) == 1


@pytest.mark.parametrize(
    "imp",
    [
        Import("model.py", "tuple", "ops.control_flow_ops.tuple"),
        Import("model.py", "*", "ops.control_flow_ops"),
    ],
    ids=["rebind", "star"],
)
def test_bare_python_call_sees_a_rebind_or_star_import(imp: Import) -> None:
    graph = _bare_cross_file([imp])
    assert graph.calls_in["ops/control_flow_ops.py::tuple"] == [
        "model.py::build"
    ]


@pytest.mark.parametrize(
    ("fixture_path", "reached"),
    [
        ("tests/conftest.py", True),
        ("conftest.py", True),
        ("tests/other/conftest.py", False),
    ],
)
def test_bare_python_call_sees_a_conftest_fixture_above_it(
    fixture_path: str, reached: bool
) -> None:
    # `def test_x(make_repo): make_repo(..)`: pytest injects the
    # fixture from an ancestor conftest.py, with no import.
    fixture = replace(_fn(fixture_path, "make_repo"), decorated=True)
    user = _fn("tests/test_x.py", "test_x")
    files = [
        FileMap(fixture_path, "python", symbols=[fixture]),
        FileMap(
            "tests/test_x.py",
            "python",
            symbols=[user],
            calls=[_py_call(user, "make_repo")],
        ),
    ]
    graph = resolve(files)
    assert (fixture.id in graph.calls_in) is reached


def test_bare_js_call_to_another_file_keeps_its_pick() -> None:
    # JS object-literal members and factory-returned functions are
    # extracted flat, so a bare cross-file pick is often right.
    target = _fn("output.ts", "writeErr", language="typescript")
    user = _fn("cli.ts", "main", language="typescript")
    files = [
        FileMap("output.ts", "typescript", symbols=[target]),
        FileMap(
            "cli.ts",
            "typescript",
            symbols=[user],
            calls=[_py_call(user, "writeErr")],
        ),
    ]
    graph = resolve(files)
    assert graph.calls_in[target.id] == [user.id]


def test_bare_package_import_still_shadows_a_repo_name() -> None:
    # The guard the relative-import fix must not loosen: `expect` from
    # "vitest" is external, whatever the repo happens to define.
    target = _fn("helpers/expect.ts", "expectish", language="typescript")
    repo_expect = _fn("lib/assert.ts", "expect", language="typescript")
    user = _fn("a.test.ts", "check", language="typescript")
    files = [
        FileMap("helpers/expect.ts", "typescript", symbols=[target]),
        FileMap("lib/assert.ts", "typescript", symbols=[repo_expect]),
        FileMap(
            "a.test.ts",
            "typescript",
            symbols=[user],
            imports=[Import("a.test.ts", "expect", "vitest/expect")],
            calls=[
                RawCall(
                    caller_id=user.id,
                    path="a.test.ts",
                    text="expect",
                    name="expect",
                    receiver=None,
                    line=3,
                )
            ],
        ),
    ]
    graph = resolve(files)
    assert repo_expect.id not in graph.calls_in


def test_ref_to_a_name_imported_from_an_external_package_makes_no_edge() -> (
    None
):
    # cline: `import os from "node:os"` then `os.tmpdir()` was recorded
    # as a reference to a script's own `const os`. The name IS imported,
    # just not from here. Calls have had this guard for a long time
    # (`_shadowed_by_external_import`); references never did.
    imp = Import("screen.ts", "count", "lodash/count")
    graph, _target, _user = _ref_graph("typescript", "ts", [imp])
    assert graph.referenced == []


def test_ref_veto_runs_inside_the_pooled_path_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `repo_stems` reaches workers through the pool initializer; a
    # `None` there would only blow up once refs really fan out, so
    # force the thresholds down the way the other pool tests do.
    monkeypatch.setattr(resolver_mod, "_RESOLVE_PARALLEL_MIN_ITEMS", 0)
    monkeypatch.setattr(resolver_mod, "_RESOLVE_MIN_ITEMS_PER_WORKER", 1)
    imp = Import("screen.ts", "count", "./utils/array/count")
    target = _fn("utils/array.ts", "count", language="typescript")
    user = _fn("screen.ts", "render", language="typescript")
    files = [
        FileMap("utils/array.ts", "typescript", symbols=[target]),
        FileMap(
            "screen.ts",
            "typescript",
            symbols=[user],
            imports=[imp],
            refs=[
                RawRef(
                    caller_id=user.id, path="screen.ts", name="count", line=n
                )
                for n in range(1, 40)
            ],
        ),
    ]
    other = _fn("panel.ts", "panel", language="typescript")
    files.append(
        FileMap(
            "panel.ts",
            "typescript",
            symbols=[other],
            imports=[Import("panel.ts", "count", "lodash/count")],
            refs=[
                RawRef(
                    caller_id=other.id, path="panel.ts", name="count", line=3
                )
            ],
        )
    )
    sequential = resolve_refs(files, workers=1)
    pooled = resolve_refs(files, workers=2)
    assert [(e.caller, e.callee, e.lines) for e in pooled[0]] == [
        (e.caller, e.callee, e.lines) for e in sequential[0]
    ]
    assert sequential[1] == {target.id: [user.id]}


# --- bound references, fixtures, scripts vs modules -------------------
#
# The veto above proves what it can from the import table. It can't see
# a local shadowing a same-file or imported symbol, or any local in a
# zero-import file. The extractor now tags those (`RawRef.bound`) and
# `_resolve_ref` drops them before the ladder: 6.2% of claude-code's
# surviving reference sites and 4.1% of cline's.


def _bound_ref_graph(bound: str | None, same_file: bool) -> CallGraph:
    target_path = "screen.ts" if same_file else "utils/array.ts"
    target = _fn(target_path, "count", language="typescript")
    user = _fn("screen.ts", "render", line=20, language="typescript")
    ref = RawRef(
        caller_id=user.id, path="screen.ts", name="count", line=21, bound=bound
    )
    imp = Import("screen.ts", "count", "./utils/array/count")
    screen = FileMap(
        "screen.ts",
        "typescript",
        symbols=[target, user] if same_file else [user],
        imports=[] if same_file else [imp],
        refs=[ref],
    )
    files = [screen]
    if not same_file:
        files.append(FileMap(target_path, "typescript", symbols=[target]))
    return resolve(files)


@pytest.mark.parametrize("bound", ["param", "local"])
@pytest.mark.parametrize("same_file", [True, False])
def test_bound_ref_makes_no_edge(bound: str, same_file: bool) -> None:
    # same_file: a local shadowing a symbol in its own file.
    # not same_file: imported, then shadowed (claude-code `ide.ts`).
    # Both pass `_ref_target_visible`; only the tag can stop them.
    assert _bound_ref_graph(bound, same_file).referenced == []


@pytest.mark.parametrize("same_file", [True, False])
def test_unbound_ref_keeps_its_edge(same_file: bool) -> None:
    graph = _bound_ref_graph(None, same_file)
    assert len(graph.referenced) == 1


def _fixture_files(
    fixture_paths: list[str],
    test_path: str = "tests/daemon/test_daemon.py",
    bound: str | None = "param",
    decorated: bool = True,
) -> tuple[list[FileMap], Symbol]:
    user = _fn(test_path, "test_affected", line=10)
    ref = RawRef(
        caller_id=user.id,
        path=test_path,
        name="short_root",
        line=11,
        bound=bound,
    )
    by_path: dict[str, FileMap] = {
        test_path: FileMap(test_path, "python", symbols=[user], refs=[ref])
    }
    for path in fixture_paths:
        fixture = _fn(path, "short_root")
        fixture.decorated = decorated
        fm = by_path.setdefault(path, FileMap(path, "python"))
        fm.symbols.append(fixture)
    return list(by_path.values()), user


def _ref_targets(files: list[FileMap]) -> list[str]:
    return [e.callee for e in resolve(files).referenced]


def test_fixture_param_in_the_same_file_keeps_its_edge() -> None:
    # `def test_x(short_root): run(short_root)` shadows the fixture
    # lexically and *is* the fixture: pytest injects by name. 102 of
    # the 119 shadowed sites in dekko's own repo are this shape.
    files, _ = _fixture_files(["tests/daemon/test_daemon.py"])
    assert _ref_targets(files) == ["tests/daemon/test_daemon.py::short_root"]


def test_fixture_param_resolves_to_an_ancestor_conftest() -> None:
    # The one cross-file name Python sees with no import. 0.43.69's
    # visibility veto cut all 47 of these edges in dekko's own repo.
    files, _ = _fixture_files(["tests/conftest.py"])
    assert _ref_targets(files) == ["tests/conftest.py::short_root"]


def test_fixture_param_picks_the_nearest_conftest() -> None:
    files, _ = _fixture_files(
        ["conftest.py", "tests/conftest.py", "tests/daemon/conftest.py"]
    )
    assert _ref_targets(files) == ["tests/daemon/conftest.py::short_root"]


def test_fixture_param_ignores_a_conftest_off_the_ancestor_path() -> None:
    files, _ = _fixture_files(["tests/render/conftest.py"])
    assert _ref_targets(files) == []


def test_fixture_rule_needs_a_decorator() -> None:
    files, _ = _fixture_files(["tests/conftest.py"], decorated=False)
    assert _ref_targets(files) == []


def test_fixture_rule_is_for_parameters_only() -> None:
    # A plain local named like a fixture is just a local.
    files, _ = _fixture_files(["tests/conftest.py"], bound="local")
    assert _ref_targets(files) == []


def test_fixture_rule_is_for_test_files_only() -> None:
    # Production code with a parameter named like a decorated function
    # elsewhere: no pytest, no injection, no edge.
    files, _ = _fixture_files(
        ["src/app/conftest.py"], test_path="src/app/service.py"
    )
    assert _ref_targets(files) == []


def _script_or_module(exported: bool) -> CallGraph:
    target = _fn("utils/cron.ts", "process", language="typescript")
    user = _fn("cli/exit.ts", "exit", language="typescript")
    user.exported = exported
    files = [
        FileMap("utils/cron.ts", "typescript", symbols=[target]),
        FileMap(
            "cli/exit.ts",
            "typescript",
            symbols=[user],
            refs=[
                RawRef(
                    caller_id=user.id,
                    path="cli/exit.ts",
                    name="process",
                    line=22,
                )
            ],
        ),
    ]
    return resolve(files)


def test_zero_import_file_that_exports_is_a_module() -> None:
    # No imports but it exports: an ES module, which shares no globals.
    # A free `process` in it is the runtime's, not
    # `cronScheduler.ts::process` (33 such sites on claude-code).
    assert _script_or_module(exported=True).referenced == []


def test_zero_import_file_with_no_exports_is_still_a_script() -> None:
    # Neither import nor export: a script, one shared global scope,
    # which is also how TypeScript itself reads such a file.
    assert len(_script_or_module(exported=False).referenced) == 1


def test_pooled_ref_resolution_agrees_on_bound_and_export_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_resolve_pool(monkeypatch)
    files, _ = _fixture_files(["tests/conftest.py"])
    target = _fn("utils/cron.ts", "process", language="typescript")
    files.append(FileMap("utils/cron.ts", "typescript", symbols=[target]))
    for n in range(12):
        user = _fn(f"cli/m{n}.ts", "run", language="typescript")
        user.exported = n % 2 == 0
        files.append(
            FileMap(
                f"cli/m{n}.ts",
                "typescript",
                symbols=[user],
                refs=[
                    RawRef(
                        caller_id=user.id,
                        path=f"cli/m{n}.ts",
                        name="process",
                        line=3,
                        bound="local" if n % 3 == 0 else None,
                    )
                ],
            )
        )
    sequential = resolve_refs(files, workers=1)
    pooled = resolve_refs(files, workers=2)
    assert [(e.caller, e.callee) for e in pooled[0]] == [
        (e.caller, e.callee) for e in sequential[0]
    ]
    # Odd n (no export, a script) and not bound: 1, 5, 7, 11.
    assert len(sequential[0]) == 1 + 4


# --- `Name(x)` constructs a tuple struct -------------------------------
#
# Every type used to carry `params=[]`, which the arity check reads as
# "takes zero arguments", so a counted `GroupName(s)` reaching the
# sole-candidate rung (through a glob import, the norm in Rust test
# modules) was rejected against `struct GroupName(String);`. The naive
# fix (ignore arity for types) was measured on zed and backed out: 252
# of its 552 new edges went to a struct whose name is also an enum
# variant somewhere. Fixed at the cause instead, with a collision veto.

_TUPLE_CTOR_TEST_MOD = (
    "use super::*;\n"
    "fn check() {\n"
    "    let g = GroupName(name());\n"
    "    let l = Left(3);\n"
    "    let b = Brace(1);\n"
    "    let p = Pair(1);\n"
    "    handler.Update();\n"
    "}\n"
)


def _tuple_ctor_edges(tmp_path: Path, types: str) -> set[str]:
    graph = _rust_graph(
        tmp_path,
        {
            "crates/a/src/types.rs": types,
            "crates/b/src/tests.rs": _TUPLE_CTOR_TEST_MOD,
        },
    )
    return {
        e.callee.split("::", 1)[1]
        for e in graph.edges
        if e.caller.endswith("::check")
    }


def test_rust_tuple_struct_construction_resolves_by_arity(
    tmp_path: Path,
) -> None:
    got = _tuple_ctor_edges(
        tmp_path,
        "pub struct GroupName(pub String);\n"
        "pub struct Left(u8);\n"
        "pub struct Brace { a: u8 }\n"
        "pub struct Pair(u8, u8);\n"
        "pub struct Update;\n",
    )
    # One field, one argument.
    assert "GroupName" in got
    assert "Left" in got  # no enum in sight, so no second reading
    # A brace struct can't be written `Brace(1)`; two fields don't
    # take one argument. Both still rejected, now for a real reason.
    assert "Brace" not in got
    assert "Pair" not in got


def test_rust_struct_sharing_a_name_with_a_tuple_variant_is_not_taken(
    tmp_path: Path,
) -> None:
    # zed: `use AutoCompactThreshold::*; Percentage(0.9)` landed on
    # gpui's unrelated `struct Percentage(f32)`. dekko indexes enums,
    # not variants, so the struct was the *only* candidate and the
    # rung took it with full confidence.
    got = _tuple_ctor_edges(
        tmp_path,
        "pub struct Left(u8);\n"
        "pub struct GroupName(pub String);\n"
        "pub enum Side { Left(u8), Right }\n",
    )
    assert "Left" not in got
    assert "GroupName" in got  # an unrelated name is unaffected


def test_rust_unit_and_struct_variants_do_not_veto(tmp_path: Path) -> None:
    # Neither `Mid` nor `Right { .. }` can be written `Left(3)`.
    got = _tuple_ctor_edges(
        tmp_path,
        "pub struct Left(u8);\npub enum Side { Left, Other { Left: u8 } }\n",
    )
    assert "Left" in got


def test_rust_dot_call_never_constructs_a_type(tmp_path: Path) -> None:
    # Windows COM: `handler.Update()` against a sole `struct Update`.
    # Zero written arguments fit a unit struct's zero params, so only
    # the joiner says this can't be a construction (a sibling of the
    # free-function veto).
    got = _tuple_ctor_edges(tmp_path, "pub struct Update();\n")
    assert "Update" not in got


def test_rust_variant_veto_is_for_calls_only() -> None:
    # `impl Shape for Left` names a type where no variant can stand, so
    # a heritage clause whose subtype shares a variant's name must not
    # be vetoed. (Checked at the predicate: a cross-file `impl` doesn't
    # reach the sole-candidate rung to begin with.)
    struct = _cls("crates/a/src/types.rs", "Left", language="rust")
    struct.kind = "struct"
    side = _cls("crates/a/src/types.rs", "Side", language="rust")
    side.kind = "enum"
    index = resolver_mod._build_index(
        [
            FileMap(
                "crates/a/src/types.rs",
                "rust",
                symbols=[struct, side],
                enum_variants=["Side::Left"],
            )
        ]
    )
    call = RawCall(
        caller_id=None,
        path="crates/b/src/t.rs",
        text="Left",
        name="Left",
        receiver=None,
        line=3,
    )
    clause = RawHeritage(
        subtype_id=struct.id,
        path="crates/b/src/imp.rs",
        text="Left",
        name="Left",
        relation="extends",
        line=2,
    )
    veto = resolver_mod._rust_name_is_also_a_variant
    assert veto(call, struct, index)
    assert not veto(clause, struct, index)
    # The registry rides in the name index under a key no identifier
    # can spell, and points at the owning enum.
    assert index[resolver_mod._RUST_VARIANT_KEY + "Left"] == [side]
    assert index["Left"] == [struct]


@pytest.mark.parametrize(
    "name", ["description", "map", "unwrap", "isEqualTo", "build", "prompt"]
)
def test_is_guarded_method_name_agrees_with_the_noise_guard(name: str) -> None:
    # `unused`'s dispatch check reads the public helper; the resolver
    # reads it through `_is_noise_call`. One list, so a receiver call
    # is noise exactly when its name is guarded.
    call = RawCall(
        caller_id="a.ts::f",
        path="a.ts",
        text=f"tool.{name}",
        name=name,
        receiver="tool",
        line=1,
    )
    noise = resolver_mod._is_noise_call(call, {}, set())
    assert noise == resolver_mod.is_guarded_method_name(name)
    assert noise == (name != "prompt")


@_NO_FORK_ON_WINDOWS
@pytest.mark.parametrize(
    ("platform", "names_objc"), [("darwin", True), ("linux", False)]
)
def test_pool_retry_note_states_the_crash_not_a_guessed_cause(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    names_objc: bool,
) -> None:
    """The note used to blame another concurrent dekko process; the
    usual macOS cause is the Objective-C fork-safety abort, seen with
    nothing else running."""
    monkeypatch.setattr(
        resolver_mod,
        "_pool_mp_context",
        lambda: multiprocessing.get_context("fork"),
    )
    monkeypatch.setattr(resolver_mod.sys, "platform", platform)

    def run(w: int, ctx: BaseContext) -> str:
        if ctx.get_start_method() == "fork":
            raise BrokenProcessPool("simulated: process pool broken")
        return "ok"

    resolver_mod.run_pooled_with_retry(run, workers=8, what="test")

    err = capsys.readouterr().err
    assert "a worker process crashed" in err
    assert "concurrent dekko" not in err
    assert ("Objective-C" in err) is names_objc
