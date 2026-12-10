"""A C++ function with internal linkage is its source file's own.

A ``static`` function, or one in an unnamed namespace, can't be named
by any other translation unit. A call in another file neither lands on
it nor lists it among an ambiguous row's candidates; its own file keeps
its edges. Functions a header declares or defines, an ``extern``
prototype in another ``.cc``, and C code are left alone.
"""

from pathlib import Path

from dekko.core.model import CallGraph, FileMap
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository


def _map(root: Path, sources: dict[str, str]) -> list[FileMap]:
    for rel, text in sources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    files, _ = map_repository(
        root,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    return files


def _graph(root: Path, sources: dict[str, str]) -> CallGraph:
    return resolve(_map(root, sources))


def _callees(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _rows(graph: CallGraph, caller: str) -> list[list[str]]:
    return [cands for who, _, cands in graph.ambiguous if who == caller]


_HELPERS = (
    "namespace {\n"
    "int lone(int x) { return x; }\n"
    "int success() { return 1; }\n"
    "int success(int t) { return t; }\n"
    "}  // namespace\n"
    "int own() { return lone(1) + success(); }\n"
)
_USER = "int use() { return lone(3) + success(); }\n"


def test_unnamed_namespace_function_is_not_called_elsewhere(
    tmp_path: Path,
) -> None:
    graph = _graph(tmp_path, {"a_test.cc": _HELPERS, "b.cc": _USER})
    assert _callees(graph, "b.cc::use") == set()
    assert _rows(graph, "b.cc::use") == []
    assert "a_test.cc::lone" in _callees(graph, "a_test.cc::own")


def test_static_function_is_not_called_elsewhere(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "a.cc": "static int lone(int x) { return x; }\n"
            "int own() { return lone(1); }\n",
            "b.cc": "int use() { return lone(3); }\n",
        },
    )
    assert _callees(graph, "b.cc::use") == set()
    assert _callees(graph, "a.cc::own") == {"a.cc::lone"}


def test_internal_linkage_marks_private(tmp_path: Path) -> None:
    files = _map(
        tmp_path,
        {
            "a.cc": "static int s() { return 1; }\n"
            "namespace { int anon() { return 1; } }\n"
            "namespace ns { int named() { return 1; } }\n"
            "class C {\n public:\n  static int member() { return 1; }\n};\n",
        },
    )
    visibility = {s.qualname: s.visibility for s in files[0].symbols}
    assert visibility["s"] == "private"
    assert visibility["anon"] == "private"
    assert visibility["ns.named"] is None
    assert visibility["C.member"] is None


def test_header_declared_function_keeps_callers(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "lib.h": "int shared(int x);\n",
            "lib.cc": '#include "lib.h"\nint shared(int x) { return x; }\n',
            "b.cc": '#include "lib.h"\nint use() { return shared(1); }\n',
        },
    )
    assert _callees(graph, "b.cc::use") == {"lib.cc::shared"}


def test_extern_prototype_in_another_source_keeps_callers(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "def.cc": "int ext_fn(int a) { return a; }\n",
            "b.cc": "int ext_fn(int a);\nint use() { return ext_fn(4); }\n",
        },
    )
    assert _callees(graph, "b.cc::use") == {"def.cc::ext_fn"}


def test_static_function_in_a_header_keeps_callers(tmp_path: Path) -> None:
    # Every file that includes the header gets its own copy.
    graph = _graph(
        tmp_path,
        {
            "util.h": "static inline int clamp(int x) { return x; }\n",
            "b.cc": '#include "util.h"\nint use() { return clamp(1); }\n',
        },
    )
    assert _callees(graph, "b.cc::use") == {"util.h::clamp"}


def test_c_static_function_is_left_alone(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "a.c": "static int cfun(int a) { return a; }\n",
            "b.c": "int cuse(void) { return cfun(1); }\n",
        },
    )
    assert _callees(graph, "b.c::cuse") == {"a.c::cfun"}


def test_a_class_is_not_tied_with_a_local_helper(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "shape.h": "class Shape {\n public:\n  Shape(int n);\n};\n",
            "a_test.cc": "namespace {\nint Shape(int n) { return n; }\n}\n",
            "b.cc": "void use() { Shape(3); }\n",
        },
    )
    assert _rows(graph, "b.cc::use") == []
    assert "a_test.cc::Shape" not in _callees(graph, "b.cc::use")


def test_lone_survivor_is_not_picked_on_its_name(tmp_path: Path) -> None:
    # Dropping the helper would leave ``helper`` in lib.cc as the only
    # candidate; the call stays as it was rather than land on it.
    graph = _graph(
        tmp_path,
        {
            "a.cc": "namespace {\nint helper() { return 1; }\n}\n",
            "lib.cc": "int helper() { return 2; }\n",
            "b.cc": "int use() { return helper(); }\n",
        },
    )
    assert "lib.cc::helper" not in _callees(graph, "b.cc::use")
    assert "a.cc::helper" not in _callees(graph, "b.cc::use")
