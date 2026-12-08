"""Literal arguments split one Java class's same-count method overloads.

When every in-repo method of a name is one class's and two or more
take the written count, an argument that visibly can't be passed to
a parameter (a ``String`` literal for ``Class<?>``, a lambda for
``Object``) rules that overload out. When every one is ruled out, the
count's set stands.
"""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository

_MAIN = "src/main/java/app"
_GO = f"{_MAIN}/User.java::User.go"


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


def _callees(graph: CallGraph) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == _GO}


def _rows(graph: CallGraph, name: str) -> list[list[str]]:
    return [sorted(cands) for _, n, cands in graph.ambiguous if n == name]


_CHECKS = (
    "package app;\nclass Checks {\n"
    "    void holds(Class<?> type) { }\n"
    "    void holds(String name) { }\n"
    "}\n"
)
_HOLDS = f"{_MAIN}/Checks.java::Checks.holds"


def _user(body: str) -> str:
    return (
        "package app;\nclass User {\n"
        f"    void go(String name) {{\n        var t = make();\n{body}"
        "    }\n}\n"
    )


def _checked(tmp_path: Path, body: str) -> CallGraph:
    return _graph(
        tmp_path,
        {f"{_MAIN}/Checks.java": _CHECKS, f"{_MAIN}/User.java": _user(body)},
    )


def test_a_class_literal_picks_the_class_overload(tmp_path: Path) -> None:
    graph = _checked(tmp_path, "        t.holds(User.class);\n")
    assert _callees(graph) == {_HOLDS}


def test_a_string_literal_picks_the_string_overload(tmp_path: Path) -> None:
    graph = _checked(tmp_path, '        t.holds("n");\n')
    assert _callees(graph) == {f"{_HOLDS}#2"}


def test_a_string_parameter_picks_the_string_overload(
    tmp_path: Path,
) -> None:
    graph = _checked(tmp_path, "        t.holds(name);\n")
    assert _callees(graph) == {f"{_HOLDS}#2"}


def test_a_call_result_leaves_both_overloads(tmp_path: Path) -> None:
    graph = _checked(tmp_path, "        t.holds(make());\n")
    assert _rows(graph, "holds") == [[_HOLDS, f"{_HOLDS}#2"]]


def test_every_overload_ruled_out_keeps_the_count_set(
    tmp_path: Path,
) -> None:
    graph = _checked(tmp_path, "        t.holds(1);\n")
    assert _rows(graph, "holds") == [[_HOLDS, f"{_HOLDS}#2"]]
    assert not any("holds" in e.callee for e in graph.external)


_BEANS = (
    "package app;\nimport java.util.function.Supplier;\nclass Beans {\n"
    "    <T> void stash(Class<T> type, Object... args) { }\n"
    "    <T> void stash(Class<T> type, Supplier<T> make) { }\n"
    "}\n"
)
_STASH = f"{_MAIN}/Beans.java::Beans.stash"


def test_a_lambda_is_never_an_object_argument(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_MAIN}/Beans.java": _BEANS,
            f"{_MAIN}/User.java": _user(
                "        t.stash(User.class, () -> name);\n"
            ),
        },
    )
    assert _callees(graph) == {f"{_STASH}#2"}


def test_a_string_goes_to_the_varargs_overload(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_MAIN}/Beans.java": _BEANS,
            f"{_MAIN}/User.java": _user('        t.stash(User.class, "a");\n'),
        },
    )
    assert _callees(graph) == {_STASH}


def test_overloads_in_two_classes_are_not_split(tmp_path: Path) -> None:
    probe = "package app;\nclass Probe {\n    void holds(String name) { }\n}\n"
    graph = _graph(
        tmp_path,
        {
            f"{_MAIN}/Checks.java": _CHECKS,
            f"{_MAIN}/Probe.java": probe,
            f"{_MAIN}/User.java": _user('        t.holds("n");\n'),
        },
    )
    assert _callees(graph) == set()
