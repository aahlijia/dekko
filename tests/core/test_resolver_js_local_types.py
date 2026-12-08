"""Calls on JS/TS variables follow the type their declaration names.

``const gate = new Gate<M>()`` then ``gate.zzEnqueue(..)`` among three
``zzEnqueue`` methods was ambiguous, and ``m.zzKeys()`` on a
``new Map()`` took the repo's one ``zzKeys``. The declared type now
decides, the same way a typed parameter does: a repo type reaches its
method, an outside type sends the call external, and a type the walk
can't read leaves the old ladder in charge.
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


_QUEUES = (
    "export class Gate<T> { zzEnqueue(x: T): void {} }\n"
    "export class Pump { zzEnqueue(x: number): void {} }\n"
    "export class Pipe { zzEnqueue(x: number): void {} }\n"
)

_CACHE = (
    "export class Cache {\n"
    "  zzKeys(): string[] { return [] }\n"
    "  zzText(): string { return '' }\n"
    "  zzAbort(): void {}\n"
    "}\n"
)


def test_a_constructed_local_reaches_its_class(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/q.ts": _QUEUES,
            "src/use.ts": (
                "import { Gate } from './q'\n"
                "export function run(): void {\n"
                "  const gate = new Gate<string>()\n"
                "  gate.zzEnqueue('a')\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == {
        "src/q.ts::Gate",
        "src/q.ts::Gate.zzEnqueue",
    }


def test_outside_typed_variables_send_calls_external(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/cache.ts": _CACHE,
            "src/use.ts": (
                "const shared = new Map<string, number>()\n"
                "let ctl: AbortController | undefined\n"
                "export async function run(u: string): Promise<void> {\n"
                "  const m = new Map()\n"
                "  m.zzKeys()\n"
                "  shared.zzKeys()\n"
                "  const r = await fetch(u)\n"
                "  r.zzText()\n"
                "  ctl!.zzAbort()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == set()


def test_an_unimported_type_in_a_script_file_abstains(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/cache.ts": (
                "class Cache { zzKeys(): string[] { return [] } }\n"
            ),
            "src/use.ts": (
                "function run(): void {\n"
                "  const c = new Cache()\n"
                "  c.zzKeys()\n"
                "}\n"
            ),
        },
    )
    assert "src/cache.ts::Cache.zzKeys" in _callees(g, "src/use.ts::run")
