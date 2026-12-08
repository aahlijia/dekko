"""A TS ``private`` method is not reached through another file's local.

TypeScript rejects a call to a ``private`` member from outside its
class, yet ``request.zzReject(..)`` on an untyped local in another
file landed on the repo's one ``private zzReject``. Such a call is now
external. The class's own calls, a test file's (which reach privates
through ``as any``) and a call through a parameter (often a callback
bag wired to the private method) keep their edges.
"""

from pathlib import Path

from dekko.core.extractor import extract_file
from dekko.core.languages import spec_for_path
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


_LISTENER = (
    "export class Listener {\n"
    "  private zzReject(e: unknown): void {}\n"
    "  zzOpen(e: unknown): void {}\n"
    "  public zzPlain(e: unknown): void {}\n"
    "  #zzHidden(): void {}\n"
    "  start(): void { this.zzReject(1) }\n"
    "}\n"
    "export function same(m: Map<string, unknown>): void {\n"
    "  const r = m.get('a')\n"
    "  r.zzReject(1)\n"
    "}\n"
)

_REJECT = "src/listener.ts::Listener.zzReject"


def test_only_ts_private_methods_get_the_visibility(tmp_path: Path) -> None:
    (tmp_path / "l.ts").write_text(_LISTENER)
    fm = extract_file(tmp_path, "l.ts", spec_for_path("l.ts"))
    seen = {s.name: s.visibility for s in fm.symbols if s.kind == "method"}
    assert seen["zzReject"] == "private"
    assert seen["zzOpen"] is None
    assert seen["zzPlain"] is None
    assert seen["#zzHidden"] is None


def test_another_files_local_does_not_reach_it(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/listener.ts": _LISTENER,
            "src/use.ts": (
                "export function run(m: Map<string, unknown>): void {\n"
                "  const request = m.get('a')\n"
                "  request.zzReject(1)\n"
                "  request.zzOpen(1)\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == {
        "src/listener.ts::Listener.zzOpen"
    }


def test_own_class_same_file_tests_and_params_keep_it(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/listener.ts": _LISTENER,
            "src/use.ts": (
                "export function viaParam(ctx): void { ctx.zzReject(1) }\n"
            ),
            "src/listener.test.ts": (
                "export function check(m: Map<string, unknown>): void {\n"
                "  const x = m.get('a')\n"
                "  ;(x as any).zzReject(1)\n"
                "  x.zzReject(2)\n"
                "}\n"
            ),
        },
    )
    assert _REJECT in _callees(g, "src/listener.ts::Listener.start")
    assert _REJECT in _callees(g, "src/listener.ts::same")
    assert _REJECT in _callees(g, "src/use.ts::viaParam")
    assert _REJECT in _callees(g, "src/listener.test.ts::check")
