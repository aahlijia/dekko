"""What a JS/TS call with a receiver can and can't reach.

``entry.isDirectory()`` on a loop variable tied two unrelated top-level
``isDirectory`` functions; ``(x as Blob).text()`` and ``res.text()``
landed on the repo's one ``text`` method; and an aliased npm import
whose specifier ended in ``auth.js`` reached a method in the repo's
``auth.ts``.
"""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository


def _graph(root: Path, sources: dict[str, str]) -> CallGraph:
    (root / "package.json").write_text("{}")
    for rel, text in sources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    files, _ = map_repository(
        root, subpath=None, excludes=(), max_file_size=1_000_000
    )
    return resolve(files, root=root)


def _callees(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _ambiguous_names(graph: CallGraph, caller: str) -> set[str]:
    return {name for c, name, _ in graph.ambiguous if c == caller}


_FS = {
    "src/fsu.ts": (
        "export function zzIsDir(p: string): boolean { return !!p }\n"
    ),
    "src/other.ts": (
        "export function zzIsDir(p: string): boolean { return !p }\n"
    ),
}


def test_a_loop_local_reaches_no_plain_function(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            **_FS,
            "src/use.ts": (
                "export function walk(entries: string[]) {\n"
                "  for (const entry of entries) { entry.zzIsDir() }\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::walk") == set()
    assert _ambiguous_names(g, "src/use.ts::walk") == set()


def test_a_namespace_import_still_reaches_its_function(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            **_FS,
            "src/use.ts": (
                "import * as fsu from './fsu'\n"
                "export function walk(dir: string) { fsu.zzIsDir(dir) }\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::walk") == {"src/fsu.ts::zzIsDir"}


def test_a_required_module_still_reaches_its_function(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/c.js": "function zzLone() {}\nmodule.exports = { zzLone }\n",
            "src/b.js": (
                "function go() {\n"
                "  const m = require('./c')\n"
                "  m.zzLone()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/b.js::go") == {"src/c.js::zzLone"}


def test_a_function_handed_on_as_a_value_stays_reachable(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/d.ts": "export function zzTop() {}\n",
            "src/wire.ts": (
                "import { zzTop } from './d'\n"
                "export const handlers = { zzTop }\n"
            ),
            "src/e.ts": "export function use(o: any) { o.zzTop() }\n",
        },
    )
    assert _callees(g, "src/e.ts::use") == {"src/d.ts::zzTop"}


def test_a_test_mocking_a_function_does_not_hand_it_on(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/d.ts": "export function zzTop() {}\n",
            "src/d.test.ts": (
                "import { zzTop } from './d'\nexpect(zzTop).toBeDefined()\n"
            ),
            "src/e.ts": "export function use(o: any) { o.zzTop() }\n",
        },
    )
    assert _callees(g, "src/e.ts::use") == set()


def test_a_callback_parameter_may_hold_a_module(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/c.ts": "export function zzLone() {}\n",
            "src/b.ts": (
                "export function go() {\n"
                "  void import('./c.js').then(m => m.zzLone())\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/b.ts::go") == {"src/c.ts::zzLone"}


def test_a_property_of_a_local_is_read_as_before(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/d.ts": "export function zzTop() {}\n",
            "src/e.ts": "export function use(o: any) { o.api.zzTop() }\n",
        },
    )
    assert _callees(g, "src/e.ts::use") == {"src/d.ts::zzTop"}


_CURSOR = "export class Cursor { text(): string { return '' } }\n"


def test_a_cast_receiver_is_typed_by_its_cast(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/cursor.ts": _CURSOR.replace("text()", "zzText()"),
            "src/rg.ts": (
                "export async function run(proc: any) {\n"
                "  await (proc.stdout as unknown as Blob).zzText()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/rg.ts::run") == set()


def test_a_cast_to_a_repo_class_reaches_its_method(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/cursor.ts": (
                _CURSOR.replace("text()", "zzText()")
                + "export class Other { zzText(): string { return '' } }\n"
            ),
            "src/rg.ts": (
                "import { Cursor } from './cursor'\n"
                "export function run(x: unknown) { (x as Cursor).zzText() }\n"
            ),
        },
    )
    assert _callees(g, "src/rg.ts::run") == {"src/cursor.ts::Cursor.zzText"}


def test_body_readers_are_built_ins(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/cursor.ts": _CURSOR,
            "src/xaa.ts": (
                "import { Cursor } from './cursor'\n"
                "export async function get(fetchFn: any, c: Cursor) {\n"
                "  const res = await fetchFn('u')\n"
                "  await res.text()\n"
                "  c.text()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/xaa.ts::get") == {"src/cursor.ts::Cursor.text"}
    edge = next(e for e in g.edges if e.caller == "src/xaa.ts::get")
    assert edge.lines == [5]


def test_an_npm_alias_never_reaches_a_same_stem_repo_file(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "src/auth.ts": (
                "import { zzRefresh as sdkRefresh } from"
                " '@vendor/sdk/client/auth.js'\n"
                "export class Prov {\n"
                "  async zzRefresh(): Promise<void> {}\n"
                "  async doRefresh(): Promise<void> {\n"
                "    await sdkRefresh('x')\n"
                "  }\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/auth.ts::Prov.doRefresh") == set()
