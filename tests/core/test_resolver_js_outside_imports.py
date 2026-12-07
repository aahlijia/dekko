"""A JS/TS import whose specifier reaches no repo file is outside.

``import { context } from "@opentelemetry/api"`` read as in-repo
whenever the repo had a file named ``api``, so ``context.active()``
landed on the repo's one ``active``. A non-relative specifier the
module graph can't reach, and that no tsconfig/jsconfig ``paths`` key
could name, now sends its receiver's calls external.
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


_GATE = (
    "export class Gate {\n"
    "  zzActive(): boolean { return true }\n"
    "  zzWriteFile(p: string): void {}\n"
    "}\n"
)


def test_a_scoped_package_import_is_external(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/api.ts": "export const zzApi = 1\n",
            "src/gate.ts": _GATE,
            "src/use.ts": (
                "import { context as ctx } from '@opentelemetry/api'\n"
                "import { trace } from '@opentelemetry/api'\n"
                "export function run(): void {\n"
                "  ctx.zzActive()\n"
                "  trace.zzActive()\n"
                "}\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == set()


def test_a_package_subpath_import_is_external(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "src/promises.ts": "export const zzP = 1\n",
            "src/gate.ts": _GATE,
            "src/use.ts": (
                "import fs from 'fs/promises'\n"
                "export function run(): void { fs.zzWriteFile('a') }\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == set()


def test_an_alias_from_a_referenced_config_keeps_its_edge(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "web/tsconfig.json": (
                '{ "files": [], "references": '
                '[{ "path": "./tsconfig.app.json" }] }\n'
            ),
            "web/tsconfig.app.json": (
                '{ "compilerOptions": { "baseUrl": ".", '
                '"paths": { "@shared/*": ["../shared/*"] } } }\n'
            ),
            "shared/gate.ts": _GATE,
            "web/use.ts": (
                "import { gate } from '@shared/gate'\n"
                "export function run(): void { gate.zzActive() }\n"
            ),
        },
    )
    assert _callees(g, "web/use.ts::run") == {"shared/gate.ts::Gate.zzActive"}


def test_a_resolving_root_alias_keeps_its_edge(tmp_path: Path) -> None:
    g = _graph(
        tmp_path,
        {
            "tsconfig.json": (
                '{ "compilerOptions": { "baseUrl": ".", '
                '"paths": { "@lib/*": ["src/lib/*"] } } }\n'
            ),
            "src/lib/gate.ts": _GATE + "export const gate = new Gate()\n",
            "src/use.ts": (
                "import { gate } from '@lib/gate'\n"
                "export function run(): void { gate.zzActive() }\n"
            ),
        },
    )
    assert _callees(g, "src/use.ts::run") == {"src/lib/gate.ts::Gate.zzActive"}


def test_relative_and_workspace_imports_keep_their_edges(
    tmp_path: Path,
) -> None:
    g = _graph(
        tmp_path,
        {
            "package.json": '{ "workspaces": ["packages/*"] }\n',
            "packages/core/package.json": (
                '{ "name": "@acme/core", "main": "src/index.ts" }\n'
            ),
            "packages/core/src/index.ts": _GATE
            + "export const gate = new Gate()\n",
            "packages/app/src/gate.ts": _GATE
            + "export const local = new Gate()\n",
            "packages/app/src/use.ts": (
                "import { gate } from '@acme/core'\n"
                "import { local } from './gate'\n"
                "export function a(): void { gate.zzActive() }\n"
                "export function b(): void { local.zzActive() }\n"
            ),
        },
    )
    assert _callees(g, "packages/app/src/use.ts::a")
    assert _callees(g, "packages/app/src/use.ts::b")
