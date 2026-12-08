"""An untyped one-parameter Java lambda passed last to a method, right
after ``X.class``, has the declared type ``X``
(``isInstanceOfSatisfying(Foo.class, (f) -> f.bar())``)."""

from pathlib import Path

from dekko.core import languages
from dekko.core.extractor import extract_file
from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository

_APP = "src/main/java/app"
_GO = f"{_APP}/User.java::User.go"


def _bar_receiver_type(tmp_path: Path, body: str) -> str | None:
    spec = languages.spec_for_path("M.java")
    assert spec is not None
    (tmp_path / "M.java").write_text(
        f"class M {{\n  void run(Object x) {{\n    {body}\n  }}\n}}\n"
    )
    fm = extract_file(tmp_path, "M.java", spec)
    (bar,) = [c for c in fm.calls if c.name == "bar"]
    return bar.receiver_type


def test_the_lambda_after_a_class_literal_takes_its_type(
    tmp_path: Path,
) -> None:
    body = "assertThat(x).isInstanceOfSatisfying(Foo.class, (f) -> f.bar());"
    assert _bar_receiver_type(tmp_path, body) == "Foo"


def test_a_bare_parameter_lambda_takes_the_type_too(tmp_path: Path) -> None:
    body = "register(Foo.class, f -> f.bar());"
    assert _bar_receiver_type(tmp_path, body) == "Foo"


def test_a_constructor_argument_lambda_stays_untyped(tmp_path: Path) -> None:
    body = "new Holder(Foo.class, (f) -> f.bar());"
    assert _bar_receiver_type(tmp_path, body) is None


def test_a_lambda_that_is_not_last_stays_untyped(tmp_path: Path) -> None:
    body = "m(Foo.class, (f) -> f.bar(), x);"
    assert _bar_receiver_type(tmp_path, body) is None


def test_a_two_parameter_lambda_stays_untyped(tmp_path: Path) -> None:
    body = "m(Foo.class, (a, b) -> a.bar());"
    assert _bar_receiver_type(tmp_path, body) is None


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


def _bar_class(name: str) -> str:
    return f"package app;\nclass {name} {{\n    void bar() {{ }}\n}}\n"


def _user(imports: str) -> str:
    return (
        f"package app;\n{imports}class User {{\n"
        "    void go(Object x) {\n"
        "        check(x).isInstanceOfSatisfying(Foo.class, (f) -> f.bar());\n"
        "    }\n}\n"
    )


def test_an_outside_lambda_type_makes_the_call_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Retry.java": _bar_class("Retry"),
            f"{_APP}/User.java": _user("import org.outside.Foo;\n"),
        },
    )
    assert not any(e.callee.endswith(".bar") for e in graph.edges)
    assert any(
        e.caller == _GO and e.callee.endswith("bar") for e in graph.external
    )


def test_an_in_repo_lambda_type_picks_its_member(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Foo.java": _bar_class("Foo"),
            f"{_APP}/Retry.java": _bar_class("Retry"),
            f"{_APP}/Pool.java": _bar_class("Pool"),
            f"{_APP}/User.java": _user(""),
        },
    )
    bars = {e.callee for e in graph.edges if e.callee.endswith(".bar")}
    assert bars == {f"{_APP}/Foo.java::Foo.bar"}
