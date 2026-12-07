"""Java calls on an inline construction: ``new X(..).m()`` is walked as
``X``. An outside ``X`` sends the call external; an in-repo one narrows
it to ``X``'s own and inherited members."""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository

_APP = "src/main/java/app"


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


def _external(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.external if e.caller == caller}


_META = (
    "package app;\nclass Meta {\n"
    "    Meta withProperty(String k, String v) { return this; }\n"
    "    boolean add(Object o) { return true; }\n}\n"
)
_CALLER = f"{_APP}/User.java::User.go"


def _user(body: str, imports: str = "") -> str:
    return (
        f"package app;\n{imports}class User {{\n"
        f"    void go(Object x) {{\n{body}    }}\n}}\n"
    )


def test_an_outside_construction_sends_the_call_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Meta.java": _META,
            f"{_APP}/User.java": _user(
                "        new java.util.ArrayList<>().add(x);\n"
                '        new Env().withProperty("a", "b");\n',
                "import org.outside.Env;\n",
            ),
        },
    )
    assert _callees(graph, _CALLER) == set()
    assert {"add", "withProperty"} <= {
        c.rpartition(".")[2] for c in _external(graph, _CALLER)
    }


def test_an_in_repo_construction_reaches_an_inherited_member(
    tmp_path: Path,
) -> None:
    base = (
        "package app;\nabstract class AbstractRunner {\n"
        "    AbstractRunner withConfig(Object c) { return this; }\n}\n"
    )
    runner = "package app;\nclass Runner extends AbstractRunner { }\n"
    other = (
        "package app;\nclass Loader {\n"
        "    Loader withConfig(Object c) { return this; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/AbstractRunner.java": base,
            f"{_APP}/Runner.java": runner,
            f"{_APP}/Loader.java": other,
            f"{_APP}/User.java": _user(
                "        new Runner().withConfig(x);\n"
            ),
        },
    )
    assert _callees(graph, _CALLER) == {
        f"{_APP}/Runner.java::Runner",
        f"{_APP}/AbstractRunner.java::AbstractRunner.withConfig",
    }


def test_a_chain_on_a_construction_is_not_read_as_the_constructed_type(
    tmp_path: Path,
) -> None:
    props = (
        "package app;\nclass Props {\n    Pool getPool() { return null; }\n}\n"
    )
    pool = "package app;\nclass Pool {\n    int getMax() { return 1; }\n}\n"
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Props.java": props,
            f"{_APP}/Pool.java": pool,
            f"{_APP}/User.java": _user(
                "        new Props().getPool().getMax();\n"
            ),
        },
    )
    assert f"{_APP}/Pool.java::Pool.getMax" in _callees(graph, _CALLER)


def test_a_call_on_an_anonymous_class_body_is_left_alone(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Meta.java": _META,
            f"{_APP}/User.java": _user(
                '        new Thread() { }.withProperty("a", "b");\n'
            ),
        },
    )
    assert _callees(graph, _CALLER) == {f"{_APP}/Meta.java::Meta.withProperty"}
