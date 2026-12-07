"""A C/C++ class a source file defines is that file's own.

C++ names a class only in a translation unit that sees its definition,
and a class defined in a ``.cc`` file (with or without an unnamed
namespace) is seen by that file alone. A call in another file can't
land on it or its members; the defining file keeps its edges. A class
a header defines, and a base-typed call that dispatches to a local
implementor, are left alone.
"""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository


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


def _callees(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


_TENSOR_CLASS = (
    "class Tensor {\n public:\n  int elemKind() { return 1; }\n};\n"
)
_UNNAMED = "namespace {\n" + _TENSOR_CLASS + "}\n"
_OWN_USE = "int ownUse(Tensor t) { return t.elemKind(); }\n"
_OTHER_USE = (
    "int otherUse() {\n  auto x = fetch();\n  return x.elemKind();\n}\n"
)


def _own_callees(graph: CallGraph) -> set[str]:
    return {
        callee
        for caller, callee in ((e.caller, e.callee) for e in graph.edges)
        if caller.startswith("a.cc::") and caller.endswith("ownUse")
    }


def test_member_of_unnamed_namespace_class_is_not_called_elsewhere(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {"a.cc": _UNNAMED + _OWN_USE, "b.cc": _OTHER_USE},
    )
    assert _callees(graph, "b.cc::otherUse") == set()
    assert any(c.endswith("Tensor.elemKind") for c in _own_callees(graph))


def test_member_of_plain_source_class_is_not_called_elsewhere(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {"a.cc": _TENSOR_CLASS + _OWN_USE, "b.cc": _OTHER_USE},
    )
    assert _callees(graph, "b.cc::otherUse") == set()
    assert _own_callees(graph) == {"a.cc::Tensor.elemKind"}


def test_construction_of_another_source_files_class_is_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "a.cc": "class Gadget {\n public:\n  int v;\n};\n",
            "b.cc": "void build() { auto* g = new Gadget(); }\n",
        },
    )
    assert _callees(graph, "b.cc::build") == set()


def test_header_class_with_out_of_line_member_keeps_its_callers(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "a.h": "class Tensor {\n public:\n  int elemKind();\n};\n",
            "a.cc": '#include "a.h"\nint Tensor::elemKind() { return 1; }\n',
            "b.cc": '#include "a.h"\n' + _OTHER_USE,
        },
    )
    assert _callees(graph, "b.cc::otherUse") == {"a.cc::Tensor.elemKind"}


def test_class_defined_in_a_header_and_a_source_file_is_not_local(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "a.h": "class Tensor {\n public:\n  int v;\n};\n",
            "a.cc": _TENSOR_CLASS,
            "b.cc": _OTHER_USE,
        },
    )
    assert _callees(graph, "b.cc::otherUse") == {"a.cc::Tensor.elemKind"}


def test_base_pointer_call_reaches_a_local_implementor(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "queue.h": (
                "class WorkQueue {\n public:\n  virtual int drain() = 0;\n};\n"
            ),
            "a.cc": (
                '#include "queue.h"\n'
                "class LocalQueue : public WorkQueue {\n public:\n"
                "  int drain() override { return 1; }\n};\n"
            ),
            "b.cc": (
                '#include "queue.h"\n'
                "int flush(WorkQueue* q) { return q->drain(); }\n"
            ),
        },
    )
    assert _callees(graph, "b.cc::flush") == {"a.cc::LocalQueue.drain"}
