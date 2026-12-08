"""C++ classes defined with a qualified head (``class Op::Dataset {..}``).

A class declared inside another and defined later outside it is named
by the written path, under the enclosing namespaces, the qualname it
would have if defined inline. Its members, fields and base classes
hang off that path the same way an unqualified head's do.
"""

from pathlib import Path

from dekko.core import languages
from dekko.core.extractor import extract_file
from dekko.core.model import FileMap
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository


def _extract(tmp_path: Path, source: str) -> FileMap:
    spec = languages.spec_for_path("op.cc")
    assert spec is not None
    (tmp_path / "op.cc").write_text(source)
    fm = extract_file(tmp_path, "op.cc", spec)
    assert fm.error is None
    return fm


def _kinds(fm: FileMap) -> dict[str, str]:
    return {s.qualname: s.kind for s in fm.symbols}


def _bases(fm: FileMap) -> set[tuple[str, str]]:
    return {(h.subtype_id, h.name) for h in fm.heritage}


def test_qualified_head_is_a_class_owning_its_members(
    tmp_path: Path,
) -> None:
    fm = _extract(
        tmp_path,
        "namespace ns {\n"
        "class Outer { public: class Inner; };\n"
        "class Outer::Inner : public Base {\n"
        " public:\n"
        "  Inner(int x) {}\n"
        "  int Foo() const { return 1; }\n"
        "};\n"
        "}\n",
    )
    kinds = _kinds(fm)
    assert kinds["ns.Outer.Inner"] == "class"
    assert kinds["ns.Outer.Inner.Inner"] == "method"
    assert kinds["ns.Outer.Inner.Foo"] == "method"
    assert not any("::" in q for q in kinds)
    assert _bases(fm) == {("op.cc::ns.Outer.Inner", "Base")}


def test_qualified_head_gets_its_fields(tmp_path: Path) -> None:
    fm = _extract(
        tmp_path,
        "class Op::Dataset : public B {\n"
        "  int64_t start_;\n"
        "  const B* input_;\n"
        "};\n",
    )
    (dataset,) = [s for s in fm.symbols if s.qualname == "Op.Dataset"]
    assert [f.name for f in dataset.fields] == ["start_", "input_"]


def test_qualified_struct_head_with_several_bases(tmp_path: Path) -> None:
    fm = _extract(
        tmp_path,
        "struct Op::Params final : Base2, private Base3 { int n; };\n",
    )
    assert _kinds(fm)["Op.Params"] == "struct"
    assert _bases(fm) == {
        ("op.cc::Op.Params", "Base2"),
        ("op.cc::Op.Params", "Base3"),
    }


def test_template_scope_drops_its_arguments(tmp_path: Path) -> None:
    fm = _extract(
        tmp_path,
        "template <typename T>\n"
        "class Outer<T>::Inner : public Base4 { void g() {} };\n",
    )
    kinds = _kinds(fm)
    assert kinds["Outer.Inner"] == "class"
    assert kinds["Outer.Inner.g"] == "method"
    assert "Outer.g" not in kinds


def test_three_segment_head(tmp_path: Path) -> None:
    fm = _extract(tmp_path, "namespace ns {\nclass A::B::C { int x; };\n}\n")
    assert _kinds(fm)["ns.A.B.C"] == "class"


def test_class_nested_in_a_qualified_head(tmp_path: Path) -> None:
    fm = _extract(
        tmp_path,
        "class Op::Dataset {\n"
        "  class Iterator : public DatasetIterator<Dataset> {\n"
        "    int Next() { return 0; }\n"
        "  };\n"
        "};\n",
    )
    kinds = _kinds(fm)
    assert kinds["Op.Dataset.Iterator"] == "class"
    assert kinds["Op.Dataset.Iterator.Next"] == "method"
    assert ("op.cc::Op.Dataset.Iterator", "DatasetIterator") in _bases(fm)


def test_out_of_line_member_keeps_its_id(tmp_path: Path) -> None:
    fm = _extract(
        tmp_path,
        "namespace d {\n"
        "class Op::Dataset { int Get() const { return 0; } };\n"
        "int Op::Dataset::Helper() const { return 1; }\n"
        "}\n",
    )
    ids = {s.id for s in fm.symbols}
    assert "op.cc::d.Op.Dataset.Helper" in ids
    assert "op.cc::d.Op.Dataset.Get" in ids


def test_specialization_and_forward_declaration_make_no_class(
    tmp_path: Path,
) -> None:
    fm = _extract(
        tmp_path,
        "class ::lib::traits<int> { int v; };\nclass Op::Fwd;\n",
    )
    assert fm.symbols == []
    assert fm.heritage == []


def test_construction_reaches_an_out_of_line_class(tmp_path: Path) -> None:
    sources = {
        "range.h": (
            "namespace d {\n"
            "class RangeOp {\n"
            "  class Dataset;\n"
            "  int Make();\n"
            "};\n"
            "}\n"
        ),
        "range.cc": (
            '#include "range.h"\n'
            "namespace d {\n"
            "class RangeOp::Dataset : public DatasetBase {\n"
            "  int Get() const;\n"
            "};\n"
            "int RangeOp::Make() { new Dataset(1); return 0; }\n"
            "}\n"
        ),
    }
    for rel, text in sources.items():
        (tmp_path / rel).write_text(text)
    files, _ = map_repository(
        tmp_path,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    graph = resolve(files, root=tmp_path)
    callees = {
        e.callee for e in graph.edges if e.caller == "range.cc::d.RangeOp.Make"
    }
    assert "range.cc::d.RangeOp.Dataset" in callees
    subtypes = {
        h.subtype_id
        for f in files
        for h in f.heritage
        if h.name == "DatasetBase"
    }
    assert subtypes == {"range.cc::d.RangeOp.Dataset"}


def test_nested_namespace_definition_is_one_segment_each(
    tmp_path: Path,
) -> None:
    fm = _extract(
        tmp_path,
        "namespace outer::inner {\n"
        "class Gadget : public Base5 { int Spin() const { return 1; } };\n"
        "}\n",
    )
    kinds = _kinds(fm)
    assert kinds["outer.inner.Gadget"] == "class"
    assert kinds["outer.inner.Gadget.Spin"] == "method"
    assert not any("::" in q for q in kinds)


def test_three_level_nested_namespace(tmp_path: Path) -> None:
    fm = _extract(tmp_path, "namespace p::q::r { class Sprocket {}; }\n")
    assert _kinds(fm)["p.q.r.Sprocket"] == "class"


def test_call_reaches_a_function_in_a_nested_namespace(
    tmp_path: Path,
) -> None:
    (tmp_path / "ns.cc").write_text(
        "namespace outer::inner { void Whirl(); }\n"
        "void outer::inner::Whirl() {}\n"
        "namespace outer { void Crank() { inner::Whirl(); } }\n"
    )
    files, _ = map_repository(
        tmp_path,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    qualnames = {s.qualname for f in files for s in f.symbols}
    assert "outer.inner.Whirl" in qualnames
    graph = resolve(files, root=tmp_path)
    callees = {
        e.callee for e in graph.edges if e.caller == "ns.cc::outer.Crank"
    }
    assert callees == {"ns.cc::outer.inner.Whirl"}
