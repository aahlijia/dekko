"""The type a JS/TS variable's declaration gives a call's receiver.

Nothing typed a JS/TS local or module-level variable, so
``const gate = new Gate<M>()`` then ``gate.enqueue(..)`` ran the
by-name ladder over every ``enqueue`` in the repo, and a ``new Map()``
local's ``.keys()`` took the repo's one ``keys``. The extractor now
records the annotation or what the initializer names as
``RawCall.receiver_type`` for the declaration in force at the call.
"""

from pathlib import Path

from dekko.core.extractor import extract_file
from dekko.core.languages import spec_for_path


def _types(tmp_path: Path, source: str, name: str = "m.ts") -> dict:
    (tmp_path / name).write_text(source)
    fm = extract_file(tmp_path, name, spec_for_path(name))
    return {c.text: c.receiver_type for c in fm.calls if c.receiver}


def test_declarations_type_their_receivers(tmp_path: Path) -> None:
    got = _types(
        tmp_path,
        "let ctl: AbortController | undefined\n"
        "export async function run(u: string, y: unknown) {\n"
        "  const gate = new ZzGate<Msg>()\n"
        "  gate.zzEnqueue(1)\n"
        "  const resp = await fetch(u)\n"
        "  resp.zzText()\n"
        "  const box = y as ZzBox\n"
        "  box.zzOpen()\n"
        "  ctl!.zzAbort()\n"
        "}\n",
    )
    assert got["gate.zzEnqueue"] == "ZzGate<Msg>"
    assert got["resp.zzText"] == "Response"
    assert got["box.zzOpen"] == "ZzBox"
    assert got["ctl!.zzAbort"] == "AbortController | undefined"


def test_an_untyped_initializer_gives_none(tmp_path: Path) -> None:
    got = _types(
        tmp_path,
        "export function run() {\n"
        "  const x = make()\n"
        "  x.zzGo()\n"
        "  const y = z as any\n"
        "  y.zzGo2()\n"
        "}\n",
    )
    assert got["x.zzGo"] is None
    assert got["y.zzGo2"] is None


def test_an_inner_name_shadows_a_typed_outer_one(tmp_path: Path) -> None:
    got = _types(
        tmp_path,
        "const gate = new ZzGate()\n"
        "export function loop(items: ZzGate[]) {\n"
        "  for (const gate of items) { gate.zzA() }\n"
        "}\n"
        "export function param(gate) { gate.zzB() }\n"
        "export function inner() {\n"
        "  const gate = make()\n"
        "  gate.zzC()\n"
        "}\n"
        "export function outer() {\n"
        "  const g = new ZzGate()\n"
        "  if (g) {\n"
        "    const g = make()\n"
        "    g.zzD()\n"
        "  }\n"
        "  g.zzE()\n"
        "}\n",
    )
    assert got["gate.zzA"] is None
    assert got["gate.zzB"] is None
    assert got["gate.zzC"] is None
    assert got["g.zzD"] is None
    assert got["g.zzE"] == "ZzGate"


def test_a_fetch_the_file_defines_is_not_the_global(tmp_path: Path) -> None:
    got = _types(
        tmp_path,
        "async function fetch(u: string) { return u }\n"
        "export async function run() {\n"
        "  const r = await fetch('x')\n"
        "  r.zzText()\n"
        "}\n",
    )
    imported = _types(
        tmp_path,
        "import fetch from 'node-fetch'\n"
        "export async function run() {\n"
        "  const r = await fetch('x')\n"
        "  r.zzText()\n"
        "}\n",
        "n.js",
    )
    assert got["r.zzText"] is None
    assert imported["r.zzText"] is None
