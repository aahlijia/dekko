"""A bare JS/TS call names what its lexical scope binds.

Two sibling closures each declaring ``function zzPoll()`` gave two
file-level symbols, and each call went ambiguous between them; a
nested recursive ``zzWalk`` fell through to every other file's
``zzWalk``. The innermost nested function whose block holds the call
now takes it, else the file's one top-level function of the name.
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


def _callees(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _refs(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.referenced if e.caller == caller}


def _ambiguous_names(graph: CallGraph) -> set[str]:
    return {name for (_, name) in graph.ambiguous}


def test_sibling_closures_each_reach_their_own_helper(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/pub.js": (
                "(function () {\n"
                "  function zzPoll() { return 1 }\n"
                "  zzPoll()\n"
                "})();\n"
                "(function () {\n"
                "  function zzPoll() { return 2 }\n"
                "  zzPoll()\n"
                "  requestAnimationFrame(zzPoll)\n"
                "})();\n"
            ),
        },
    )
    edges = {(e.caller, e.callee) for e in g.edges}
    assert ("src/pub.js::<module>", "src/pub.js::zzPoll") in edges
    assert ("src/pub.js::<module>", "src/pub.js::zzPoll#2") in edges
    assert _refs(g, "src/pub.js::<module>") == {"src/pub.js::zzPoll#2"}
    assert "zzPoll" not in _ambiguous_names(g)


def test_a_recursive_walk_is_not_sent_elsewhere(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/a.ts": "export function zzWalk(d: string) { return d }\n",
            "src/b.ts": "export function zzWalk(d: string) { return d }\n",
            "src/apply.ts": (
                "export function run(root: string) {\n"
                "  function zzWalk(d: string) { zzWalk(d) }\n"
                "  zzWalk(root)\n"
                "}\n"
            ),
            "src/top.ts": (
                "function zzWalk(d: string) { zzWalk(d) }\n"
                "export function go() { zzWalk('x') }\n"
            ),
        },
    )
    assert _callees(g, "src/apply.ts::zzWalk") == set()
    assert _callees(g, "src/apply.ts::run") == {"src/apply.ts::zzWalk"}
    assert _callees(g, "src/top.ts::zzWalk") == set()
    assert _callees(g, "src/top.ts::go") == {"src/top.ts::zzWalk"}
    assert "zzWalk" not in _ambiguous_names(g)


def test_a_const_helper_is_scoped_and_a_let_one_is_not(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/other.ts": (
                "export function zzHelp() {}\nexport function zzStop() {}\n"
            ),
            "src/use.ts": (
                "export function a() {\n"
                "  const zzHelp = () => 1\n"
                "  zzHelp()\n"
                "}\n"
                "export function b() {\n"
                "  let zzStop = () => {}\n"
                "  zzStop()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::a") == {"src/use.ts::zzHelp"}
    assert _callees(g, "src/use.ts::b") == {"src/use.ts::zzStop"}


def test_a_destructured_member_keeps_its_edge(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/once.ts": (
                "export function make() {\n"
                "  return { zzClaim() { return 1 } }\n"
                "}\n"
            ),
            "src/use.ts": (
                "import { make } from './once'\n"
                "export function run() {\n"
                "  const { zzClaim } = make()\n"
                "  zzClaim()\n"
                "}\n"
            ),
        },
    )
    assert "src/once.ts::zzClaim" in _callees(g, "src/use.ts::run")


def test_a_parameter_named_like_a_nested_function_is_untouched(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/use.ts": (
                "export function outer() {\n"
                "  function zzCb() {}\n"
                "  function inner(zzCb: () => void) { zzCb() }\n"
                "  inner(zzCb)\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::inner") == set()
