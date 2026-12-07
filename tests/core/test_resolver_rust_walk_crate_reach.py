"""A member the receiver walk reaches must live in a crate the caller's
crate reaches.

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


def _crate(name: str, body: str, deps: str = "") -> dict[str, str]:
    manifest = f'[package]\nname = "{name}"\n\n[lib]\npath = "src/{name}.rs"\n'
    if deps:
        manifest += f'\n[dependencies]\n{deps} = {{ path = "../{deps}" }}\n'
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
