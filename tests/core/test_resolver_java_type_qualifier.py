"""Java calls through a type's name: ``Ids.of(..)`` is walked as ``Ids``.

A one-segment receiver that names an in-repo type (declared in the
file, imported by a single-type import, or in the file's package)
narrows the call to that type's own and inherited members; an
interface's implementors never count, since the call is static.
"""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository

_ROOT = "src/main/java"
_APP = f"{_ROOT}/app"
_USE = f"{_ROOT}/use"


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


def _rows(graph: CallGraph, name: str) -> list[list[str]]:
    return [sorted(cands) for _, n, cands in graph.ambiguous if n == name]


def _static_of(name: str, package: str = "app") -> str:
    return (
        f"package {package};\n"
        f"class {name} {{\n"
        f"    static {name} of(String s) {{ return null; }}\n"
        "}\n"
    )


_IDS = (
    "package app;\n"
    "public class Ids {\n"
    "    public static Ids of(String s) { return null; }\n"
    "    public static Ids of(Object o, String s) { return null; }\n"
    "}\n"
)
_OTHERS = {
    f"{_APP}/{name}.java": _static_of(name)
    for name in ("Alpha", "Beta", "Gamma")
}


def _user(body: str, imports: str = "import app.Ids;\n") -> str:
    return (
        f"package use;\n{imports}class User {{\n"
        f"    void go(Object o) {{\n{body}    }}\n}}\n"
    )


def test_an_imported_type_name_picks_its_overload_by_count(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Ids.java": _IDS,
            **_OTHERS,
            f"{_USE}/User.java": _user(
                '        Ids.of("x");\n        Ids.of(o, "x");\n'
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert f"{_APP}/Ids.java::Ids.of" in callees
    assert f"{_APP}/Ids.java::Ids.of#2" in callees
    assert not any("Alpha" in c or "Beta" in c for c in callees)


def test_a_same_package_type_name_needs_no_import(tmp_path: Path) -> None:
    user = 'package app;\nclass User {\n    void go() { Ids.of("x"); }\n}\n'
    graph = _graph(
        tmp_path,
        {f"{_APP}/Ids.java": _IDS, **_OTHERS, f"{_APP}/User.java": user},
    )
    callees = _callees(graph, f"{_APP}/User.java::User.go")
    assert callees == {f"{_APP}/Ids.java::Ids.of"}


def test_a_nested_type_imported_by_its_path_names_the_nested_type(
    tmp_path: Path,
) -> None:
    outer = (
        "package app;\n"
        "public class Outer {\n"
        "    public static class Inner {\n"
        "        public static Inner of(String s) { return null; }\n"
        "        public static Inner of(String s, int n) { return null; }\n"
        "    }\n"
        "}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Outer.java": outer,
            **_OTHERS,
            f"{_USE}/User.java": _user(
                '        Inner.of("x");\n', "import app.Outer.Inner;\n"
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert callees == {f"{_APP}/Outer.java::Outer.Inner.of"}


def test_a_static_inherited_from_the_named_types_superclass(
    tmp_path: Path,
) -> None:
    base = (
        "package app;\npublic class Base {\n"
        "    public static void helper() { }\n}\n"
    )
    sub = "package app;\npublic class Sub extends Base { }\n"
    helper = "package app;\nclass Tool {\n    void helper() { }\n}\n"
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Base.java": base,
            f"{_APP}/Sub.java": sub,
            f"{_APP}/Tool.java": helper,
            f"{_USE}/User.java": _user(
                "        Sub.helper();\n", "import app.Sub;\n"
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert callees == {f"{_APP}/Base.java::Base.helper"}


def test_an_interfaces_static_is_never_its_implementors_method(
    tmp_path: Path,
) -> None:
    shape = (
        "package app;\npublic interface Shape {\n"
        "    static Shape of(String s) { return null; }\n}\n"
    )
    square = (
        "package app;\npublic class Square implements Shape {\n"
        "    public Shape of(String s) { return this; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Shape.java": shape,
            f"{_APP}/Square.java": square,
            f"{_USE}/User.java": _user(
                '        Shape.of("x");\n', "import app.Shape;\n"
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert callees == {f"{_APP}/Shape.java::Shape.of"}


def test_an_unimported_java_lang_name_is_not_a_nested_repo_type(
    tmp_path: Path,
) -> None:
    metrics = (
        "package app;\npublic class Metrics {\n"
        "    public static class System {\n"
        "        public String getProperty(String k) { return k; }\n"
        "    }\n}\n"
    )
    config = (
        "package app;\nclass Config {\n"
        "    String getProperty(String k) { return k; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Metrics.java": metrics,
            f"{_APP}/Config.java": config,
            f"{_USE}/User.java": _user(
                '        System.getProperty("x");\n', ""
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert f"{_APP}/Metrics.java::Metrics.System.getProperty" not in callees


def test_a_parameter_named_like_the_type_is_read_as_the_parameter(
    tmp_path: Path,
) -> None:
    pool = (
        "package app;\npublic class Pool {\n"
        "    public Pool of(String s) { return this; }\n}\n"
    )
    user = (
        "package use;\nimport app.Ids;\nimport app.Pool;\nclass User {\n"
        '    void go(Pool Ids) { Ids.of("x"); }\n}\n'
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Ids.java": _IDS,
            f"{_APP}/Pool.java": pool,
            f"{_USE}/User.java": user,
        },
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert callees == {f"{_APP}/Pool.java::Pool.of"}


def test_a_compiler_written_enum_method_is_external(tmp_path: Path) -> None:
    color = "package app;\npublic enum Color { RED, BLUE }\n"
    parser = (
        "package app;\nclass Parser {\n"
        "    static Parser valueOf(String s) { return null; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Color.java": color,
            f"{_APP}/Parser.java": parser,
            f"{_USE}/User.java": _user(
                '        Color.valueOf("RED");\n', "import app.Color;\n"
            ),
        },
    )
    caller = f"{_USE}/User.java::User.go"
    assert _callees(graph, caller) == set()
    assert any(
        e.caller == caller and "valueOf" in e.callee for e in graph.external
    )


def test_same_count_overloads_tie_only_among_the_named_type(
    tmp_path: Path,
) -> None:
    paths = (
        "package app;\nimport java.nio.file.Path;\npublic class Paths2 {\n"
        "    public static Paths2 of(String s) { return null; }\n"
        "    public static Paths2 of(Path p) { return null; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Paths2.java": paths,
            **_OTHERS,
            f"{_USE}/User.java": _user(
                "        Paths2.of(make());\n", "import app.Paths2;\n"
            ).replace(
                "    void go",
                "    Object make() { return null; }\n    void go",
            ),
        },
    )
    assert _rows(graph, "of") == [
        [f"{_APP}/Paths2.java::Paths2.of", f"{_APP}/Paths2.java::Paths2.of#2"]
    ]


_CMD = (
    "package app;\npublic class Cmd {\n"
    "    Cmd(Options o) { }\n"
    "    public static class Options {\n"
    "        static Options none() { return null; }\n"
    "    }\n}\n"
)
_HELP = (
    "package use;\nimport app.Cmd;\nclass Help extends Cmd {\n"
    "    Help() { super(Options.none()); }\n}\n"
)
_STRAY_OPTIONS = (
    "package use;\nclass Options {\n"
    "    static Options none() { return null; }\n}\n"
)


def test_a_qualifier_inherited_from_the_superclass_is_its_nested_type(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Cmd.java": _CMD,
            f"{_USE}/Help.java": _HELP,
            f"{_ROOT}/other/Options.java": _STRAY_OPTIONS.replace(
                "package use", "package other"
            ),
        },
    )
    callees = _callees(graph, f"{_USE}/Help.java::Help.Help")
    assert f"{_APP}/Cmd.java::Cmd.Options.none" in callees
    assert not any("other/Options" in c for c in callees)


def test_two_supertypes_with_the_nested_name_leave_it_to_the_ladder(
    tmp_path: Path,
) -> None:
    flags = (
        "package app;\npublic interface Flags {\n"
        "    class Options {\n"
        "        static Options none() { return null; }\n"
        "    }\n}\n"
    )
    help_ = (
        "package use;\nimport app.Cmd;\nimport app.Flags;\n"
        "class Help extends Cmd implements Flags {\n"
        "    Help() { super(Options.none()); }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {
            f"{_APP}/Cmd.java": _CMD,
            f"{_APP}/Flags.java": flags,
            f"{_USE}/Help.java": help_,
        },
    )
    callees = _callees(graph, f"{_USE}/Help.java::Help.Help")
    assert f"{_APP}/Cmd.java::Cmd.Options.none" not in callees
    assert f"{_APP}/Flags.java::Flags.Options.none" not in callees


def test_an_enclosing_classes_nested_type_beats_one_elsewhere(
    tmp_path: Path,
) -> None:
    outer = (
        "package app;\npublic class Outer {\n"
        "    static class Inner {\n"
        "        static Inner of(String s) { return null; }\n"
        "    }\n"
        '    void go() { Inner.of("x"); }\n}\n'
    )
    stray = (
        "package app;\nclass Inner {\n"
        "    static Inner of(String s) { return null; }\n}\n"
    )
    graph = _graph(
        tmp_path,
        {f"{_APP}/Outer.java": outer, f"{_APP}/Inner.java": stray},
    )
    callees = _callees(graph, f"{_APP}/Outer.java::Outer.go")
    assert callees == {f"{_APP}/Outer.java::Outer.Inner.of"}


def test_an_outside_superclass_still_reads_the_import(tmp_path: Path) -> None:
    user = (
        "package use;\nimport app.Ids;\nimport java.util.ArrayList;\n"
        "class User extends ArrayList<String> {\n"
        '    void go() { Ids.of("x"); }\n}\n'
    )
    graph = _graph(
        tmp_path,
        {f"{_APP}/Ids.java": _IDS, **_OTHERS, f"{_USE}/User.java": user},
    )
    callees = _callees(graph, f"{_USE}/User.java::User.go")
    assert callees == {f"{_APP}/Ids.java::Ids.of"}
