"""A member the receiver walk reaches, or an ambiguous call's
candidate, must live in a crate the caller's crate reaches.

A value of a type can only exist in a crate whose dependency graph
holds the type's crate, and a trait object can only dispatch to an
implementor its crate links, so a walked pick in a crate the caller
can't reach is dropped like a ladder pick is.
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
    return resolve(files, root=root)


def _pairs(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _externals(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.external if e.caller == caller}


def _ambiguous(graph: CallGraph, caller: str) -> dict[str, set[str]]:
    return {name: set(ids) for c, name, ids in graph.ambiguous if c == caller}


def _crate(name: str, body: str, deps: str = "") -> dict[str, str]:
    manifest = f'[package]\nname = "{name}"\n\n[lib]\npath = "src/{name}.rs"\n'
    if deps:
        manifest += "\n[dependencies]\n" + "".join(
            f'{dep} = {{ path = "../{dep}" }}\n' for dep in deps.split()
        )
    return {
        f"crates/{name}/Cargo.toml": manifest,
        f"crates/{name}/src/{name}.rs": body,
    }


_MAYBE = _crate(
    "defs",
    "pub enum Maybe<T> {\n"
    "    Some(T),\n"
    "    Nothing,\n"
    "}\n"
    "impl<T> Maybe<T> {\n"
    "    pub fn unwrap(self) -> u8 {\n"
    "        0\n"
    "    }\n"
    "}\n"
    "pub struct Gadget;\n"
    "impl Gadget {\n"
    "    pub fn paint(&self) -> u8 {\n"
    "        1\n"
    "    }\n"
    "}\n",
)

_POOL_BODY = (
    "pub struct Pool {\n"
    "    sender: Maybe<u8>,\n"
    "}\n"
    "impl Pool {\n"
    "    pub fn send(&self) -> u8 {\n"
    "        self.sender.as_ref().unwrap()\n"
    "    }\n"
    "}\n"
)


def test_walked_member_in_unreached_crate_is_external(
    tmp_path: Path,
) -> None:
    graph = _graph(tmp_path, _MAYBE | _crate("pool", _POOL_BODY))
    caller = "crates/pool/src/pool.rs::Pool.send"
    assert _pairs(graph, caller) == set()
    assert "self.sender.as_ref().unwrap" in _externals(graph, caller)


_DRAFT = _crate(
    "draft",
    "pub trait Stage {}\n"
    "pub struct Pending;\n"
    "impl Stage for Pending {}\n"
    "pub struct Article {\n"
    "    stage: Box<dyn Stage>,\n"
    "}\n"
    "impl Article {\n"
    "    pub fn show(&self) -> u8 {\n"
    "        self.stage.body()\n"
    "    }\n"
    "}\n",
)

_RELEASED = _crate(
    "released",
    "pub trait Stage {\n"
    "    fn body(&self) -> u8;\n"
    "}\n"
    "pub struct Released;\n"
    "impl Stage for Released {\n"
    "    fn body(&self) -> u8 {\n"
    "        1\n"
    "    }\n"
    "}\n",
)


def test_trait_object_never_dispatches_into_unreached_crate(
    tmp_path: Path,
) -> None:
    graph = _graph(tmp_path, _DRAFT | _RELEASED)
    caller = "crates/draft/src/draft.rs::Article.show"
    assert _pairs(graph, caller) == set()


def test_walked_member_in_dependency_keeps_edge(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        _MAYBE
        | _crate(
            "app",
            "pub struct Screen {\n"
            "    w: defs::Gadget,\n"
            "}\n"
            "impl Screen {\n"
            "    pub fn draw(&self) -> u8 {\n"
            "        self.w.paint()\n"
            "    }\n"
            "}\n",
            deps="defs",
        ),
    )
    caller = "crates/app/src/app.rs::Screen.draw"
    assert _pairs(graph, caller) == {"crates/defs/src/defs.rs::Gadget.paint"}


def test_file_under_no_crate_keeps_walked_pick(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "lib/defs.rs": _MAYBE["crates/defs/src/defs.rs"],
            "lib/pool.rs": "use crate::defs::Maybe;\n" + _POOL_BODY,
        },
    )
    caller = "lib/pool.rs::Pool.send"
    assert _pairs(graph, caller) == {"lib/defs.rs::Maybe.unwrap"}


def _writer(name: str) -> dict[str, str]:
    return _crate(
        name,
        "pub trait Write {\n"
        "    fn write_all(&mut self, buf: &[u8]) -> u8;\n"
        "}\n"
        "pub struct Sink;\n"
        "impl Write for Sink {\n"
        "    fn write_all(&mut self, buf: &[u8]) -> u8 {\n"
        "        0\n"
        "    }\n"
        "}\n",
    )


_HANDLE = (
    "use std::io::Write;\n"
    "use std::net::TcpStream;\n"
    "pub fn handle(mut stream: TcpStream) {\n"
    '    stream.write_all(b"ok").unwrap();\n'
    "}\n"
)

# No type on the receiver: only the candidates' crates can decide.
_HANDLE_UNTYPED = (
    "pub fn handle() {\n"
    '    let mut stream = std::net::TcpStream::connect("x").unwrap();\n'
    '    stream.write_all(b"ok").unwrap();\n'
    "}\n"
)


def test_tie_among_unreached_crates_is_external(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path, _writer("a") | _writer("b") | _crate("web", _HANDLE_UNTYPED)
    )
    caller = "crates/web/src/web.rs::handle"
    assert "write_all" not in _ambiguous(graph, caller)
    assert "stream.write_all" in _externals(graph, caller)


def test_tie_among_reached_crates_stays_ambiguous(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        _writer("a")
        | _writer("b")
        | _crate("web", _HANDLE_UNTYPED, deps="a b"),
    )
    caller = "crates/web/src/web.rs::handle"
    assert len(_ambiguous(graph, caller)["write_all"]) >= 2


def test_tie_in_file_under_no_crate_stays_ambiguous(tmp_path: Path) -> None:
    sources = {
        f"lib/{name}.rs": body
        for name in ("a", "b")
        for body in _writer(name).values()
        if body.startswith("pub trait")
    }
    graph = _graph(tmp_path, sources | {"lib/web.rs": _HANDLE_UNTYPED})
    assert len(_ambiguous(graph, "lib/web.rs::handle")["write_all"]) >= 2


_OWN_BUF = (
    "pub struct Buf;\n"
    "impl Buf {\n"
    "    pub fn write_all(&mut self, buf: &[u8]) -> u8 {\n"
    "        0\n"
    "    }\n"
    "}\n"
)


def test_unreached_trait_leaves_outside_parameter_outside(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        _writer("a") | _writer("b") | _crate("web", _HANDLE + _OWN_BUF),
    )
    caller = "crates/web/src/web.rs::handle"
    assert _pairs(graph, caller) == set()
    assert "write_all" not in _ambiguous(graph, caller)
    assert "stream.write_all" in _externals(graph, caller)


def test_reached_trait_can_still_bring_the_method(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        _writer("a") | _crate("web", _HANDLE + _OWN_BUF, deps="a"),
    )
    caller = "crates/web/src/web.rs::handle"
    assert "stream.write_all" not in _externals(graph, caller)
