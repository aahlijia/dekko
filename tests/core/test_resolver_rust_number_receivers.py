"""A Rust call on a receiver that is visibly a number is std's.

``(x - 1.0).abs()`` can't reach the repo's one ``Pixels.abs``. A repo
trait implemented for a number type still takes the call.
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


_PIXELS = (
    "pub struct Pixels(f32);\n"
    "impl Pixels {\n"
    "    pub fn abs(&self) -> Pixels {\n"
    "        Pixels(self.0)\n"
    "    }\n"
    "}\n"
)


def test_number_receiver_is_external(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/pixels.rs": _PIXELS,
            "src/ruler.rs": "pub fn gap(x: f32) -> f32 {\n"
            "    (x - 1.0).abs()\n"
            "}\n",
        },
    )
    caller = "src/ruler.rs::gap"
    assert _pairs(graph, caller) == set()
    assert _externals(graph, caller) == {"(…).abs"}


def test_typed_field_receiver_keeps_edge(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/pixels.rs": _PIXELS,
            "src/ruler.rs": "use crate::pixels::Pixels;\n"
            "pub struct Ruler {\n"
            "    p: Pixels,\n"
            "}\n"
            "impl Ruler {\n"
            "    pub fn span(&self) -> Pixels {\n"
            "        self.p.abs()\n"
            "    }\n"
            "}\n",
        },
    )
    caller = "src/ruler.rs::Ruler.span"
    assert _pairs(graph, caller) == {"src/pixels.rs::Pixels.abs"}


def test_repo_trait_on_number_keeps_edge(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "src/lerp.rs": "pub trait Lerp {\n"
            "    fn lerp(self, t: f32) -> f32;\n"
            "}\n"
            "impl Lerp for f32 {\n"
            "    fn lerp(self, t: f32) -> f32 {\n"
            "        self * t\n"
            "    }\n"
            "}\n",
            "src/ruler.rs": "use crate::lerp::Lerp;\n"
            "pub fn ease(x: f32) -> f32 {\n"
            "    (x - 1.0).lerp(0.5)\n"
            "}\n",
        },
    )
    caller = "src/ruler.rs::ease"
    reached = _pairs(graph, caller) | {
        cand for c, _, ids in graph.ambiguous if c == caller for cand in ids
    }
    assert _externals(graph, caller) == set()
    assert "src/lerp.rs::f32.lerp" in reached
