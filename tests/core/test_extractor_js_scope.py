"""``Symbol.scope``: the block a nested JS/TS function is declared in.

Nested functions are flattened to file-level ids, so the resolver
needs the declaring block's lines to tell which of two sibling
``poll`` helpers a bare ``poll()`` names.
"""

import json
from pathlib import Path

from dekko.core.extractor import extract_file
from dekko.core.languages import spec_for_path
from dekko.render.mapfile import _symbol_from_dict
from dekko.render.render_json import _symbol_row

SOURCE = """\
export function top() {
  function poll() {}
  const helper = () => 1
  let later = () => 2
  return { member() {} }
}
const outer = () => 3
"""


def _scopes(tmp_path: Path) -> dict:
    (tmp_path / "s.ts").write_text(SOURCE)
    fm = extract_file(tmp_path, "s.ts", spec_for_path("s.ts"))
    return {s.qualname: s for s in fm.symbols}


def test_nested_const_and_function_declarations_get_a_scope(
    tmp_path: Path,
) -> None:
    syms = _scopes(tmp_path)
    assert syms["poll"].scope == (1, 6)
    assert syms["helper"].scope == (1, 6)


def test_module_level_let_and_literal_members_get_none(
    tmp_path: Path,
) -> None:
    syms = _scopes(tmp_path)
    assert syms["top"].scope is None
    assert syms["outer"].scope is None
    assert syms["later"].scope is None
    member = next(s for q, s in syms.items() if s.name == "member")
    assert member.scope is None


def test_the_map_row_omits_none_and_loads_back(tmp_path: Path) -> None:
    syms = _scopes(tmp_path)
    assert "scope" not in _symbol_row(syms["top"])
    row = json.loads(json.dumps(_symbol_row(syms["poll"])))
    assert _symbol_from_dict(row).scope == (1, 6)
    assert _symbol_from_dict(_symbol_row(syms["top"])).scope is None
