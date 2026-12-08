"""Rust ``self`` and ``this`` receivers that are not the repo's types.

``self`` in an ``impl`` for a type written as a path, a prelude type
or a primitive can only call that outside type's methods. ``this`` is
an ordinary binding in Rust, so it gets no exemption from the
built-in-name guard.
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


_WATCHES = (
    "pub struct Watches;\n"
    "impl Watches {\n"
    "    pub fn get_mut(&mut self, k: u8) -> u8 {\n"
    "        k\n"
    "    }\n"
    "}\n"
)


def _self_call_in_impl_for(owner: str) -> str:
    return (
        "pub trait Tweak {\n"
        "    fn tweak(&mut self);\n"
        "}\n"
        f"impl Tweak for {owner} {{\n"
        "    fn tweak(&mut self) {\n"
        '        self.get_mut("k");\n'
        "    }\n"
        "}\n"
    )


def test_self_in_impl_for_written_path_is_external(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/watches.rs": _WATCHES,
            "src/tweak.rs": _self_call_in_impl_for("serde_json::Value"),
        },
    )
    caller = "src/tweak.rs::serde_json::Value.tweak"
    assert _pairs(graph, caller) == set()
    assert _externals(graph, caller) == {"self.get_mut"}


def test_self_in_impl_for_prelude_type_in_module_is_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/watches.rs": _WATCHES,
            "src/tweak.rs": "mod debug {\n"
            + _self_call_in_impl_for("Vec<u8>")
            + "}\n",
        },
    )
    caller = "src/tweak.rs::debug.Vec.tweak"
    assert _pairs(graph, caller) == set()
    assert _externals(graph, caller) == {"self.get_mut"}


def test_self_in_impl_for_aliased_outside_map_is_external(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/watches.rs": _WATCHES,
            "src/lib.rs": "pub use std::collections::HashMap;\n",
            "src/tweak.rs": "use crate::collections;\n"
            + _self_call_in_impl_for("collections::HashMap<u8, u8>"),
        },
    )
    caller = "src/tweak.rs::collections::HashMap.tweak"
    assert _pairs(graph, caller) == set()
    assert _externals(graph, caller) == {"self.get_mut"}


def test_self_keeps_edge_when_repo_trait_brings_name(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/merge.rs": (
                "pub trait Blend {\n"
                "    fn blend(&mut self);\n"
                "    fn mix_in(&mut self);\n"
                "}\n"
                "impl<T> Blend for Option<T> {\n"
                "    fn blend(&mut self) {\n"
                "        self.mix_in()\n"
                "    }\n"
                "    fn mix_in(&mut self) {}\n"
                "}\n"
            ),
        },
    )
    caller = "src/merge.rs::Option.blend"
    assert _pairs(graph, caller) == {"src/merge.rs::Option.mix_in"}


def test_self_in_impl_for_bare_owner_name_keeps_edge(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/drop.rs": (
                "pub struct Catcher;\n"
                "impl Catcher {\n"
                "    pub fn catch_it(&self) {}\n"
                "}\n"
                "impl Drop for Catcher_Impl {\n"
                "    fn drop(&mut self) {\n"
                "        self.catch_it();\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    caller = "src/drop.rs::Catcher_Impl.drop"
    assert _pairs(graph, caller) == {"src/drop.rs::Catcher.catch_it"}


def test_self_in_impl_for_repo_type_is_unchanged(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/watches.rs": _WATCHES
            + "impl Watches {\n"
            + "    pub fn poke(&mut self) {\n"
            + "        self.get_mut(1);\n"
            + "    }\n"
            + "}\n",
        },
    )
    caller = "src/watches.rs::Watches.poke"
    assert _pairs(graph, caller) == {"src/watches.rs::Watches.get_mut"}


def test_rust_this_binding_is_not_exempt(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/watches.rs": _WATCHES,
            "src/closure.rs": (
                "pub fn run_it(m: &mut u8) {\n"
                "    let f = |this: &mut u8| this.get_mut(1);\n"
                "    f(m);\n"
                "}\n"
            ),
        },
    )
    caller = "src/closure.rs::run_it"
    assert "src/watches.rs::Watches.get_mut" not in _pairs(graph, caller)


def test_ts_this_call_is_unchanged(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/holder.ts": (
                "export class Holder {\n"
                "  getMut(): number {\n"
                "    return 1;\n"
                "  }\n"
                "  poke(): number {\n"
                "    return this.getMut();\n"
                "  }\n"
                "}\n"
            ),
        },
    )
    caller = "src/holder.ts::Holder.poke"
    assert _pairs(graph, caller) == {"src/holder.ts::Holder.getMut"}
