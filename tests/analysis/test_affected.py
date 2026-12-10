"""The affected subcommand: impacted test selection and exit codes."""

import json
import subprocess
from pathlib import Path

import pytest

from dekko.analysis import affected, diff
from dekko.integrations import cli
from dekko.render import mapfile
from dekko.integrations import server
from dekko.core.model import Import, Symbol

# core() is called directly by one test, transitively (via wrapper) by
# another, only imported by a third, and unrelated to a fourth.
BASE = {
    "src/app.py": (
        "def core() -> int:\n"
        "    return 1\n"
        "\n"
        "\n"
        "def wrapper() -> int:\n"
        "    return core()\n"
    ),
    "src/other.py": "def helper() -> int:\n    return 9\n",
    "tests/test_direct.py": (
        "from src.app import core\n"
        "\n"
        "\n"
        "def test_core():\n"
        "    assert core() == 1\n"
    ),
    "tests/test_transitive.py": (
        "from src.app import wrapper\n"
        "\n"
        "\n"
        "def test_wrapper():\n"
        "    assert wrapper() == 1\n"
    ),
    "tests/test_import_only.py": (
        "from src.app import core\n"
        "\n"
        "\n"
        "REF = core\n"
        "\n"
        "\n"
        "def test_ref():\n"
        "    assert REF is not None\n"
    ),
    "tests/test_unrelated.py": (
        "from src.other import helper\n"
        "\n"
        "\n"
        "def test_helper():\n"
        "    assert helper() == 9\n"
    ),
}


# A repo-local ``server/path.ts`` collides by stem with Node's builtin
# ``path`` module -- five unrelated files merely do ``import { join }
# from "path"`` (Node's core module), and one genuinely imports the
# repo's own ``path.ts`` via a relative specifier.
NODE_BUILTIN_COLLISION = {
    "server/path.ts": (
        "export function resolvePath(): number {\n    return 1;\n}\n"
    ),
    "server/path.test.ts": (
        'import { resolvePath } from "./path";\n\nconst ref = resolvePath;\n'
    ),
    "server/a.test.ts": 'import { join } from "path";\n\nconst ref = join;\n',
    "server/b.test.ts": 'import { join } from "path";\n\nconst ref = join;\n',
    "server/c.test.ts": 'import { join } from "path";\n\nconst ref = join;\n',
    "server/d.test.ts": 'import { join } from "path";\n\nconst ref = join;\n',
    "server/e.test.ts": 'import { join } from "path";\n\nconst ref = join;\n',
}


# core() is called only from a helper under a test-*support* directory
# (``testing/``: mocks, matchers, generators), which one real test file
# exercises. The helper is test code (hidden by --no-tests, never a
# dead-code candidate) but not a test: no runner discovers tests under
# that directory name. ``affected`` must reach the test file *through*
# the helper and never list the helper itself.
TEST_SUPPORT_DIR = {
    "src/app.py": "def core() -> int:\n    return 1\n",
    "testing/helpers.py": (
        "from src.app import core\n"
        "\n"
        "\n"
        "def run_core() -> int:\n"
        "    return core()\n"
    ),
    "tests/test_via_helper.py": (
        "from testing.helpers import run_core\n"
        "\n"
        "\n"
        "def test_run_core():\n"
        "    assert run_core() == 1\n"
    ),
}


def _change_resolve_path(root: Path) -> None:
    (root / "server/path.ts").write_text(
        "export function resolvePath(): number {\n    return 2;\n}\n"
    )


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True
    )


def _commit_all(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-m",
        message,
    )


def _repo(root: Path, files: dict[str, str]) -> Path:
    _git(root, "init", "-q")
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _commit_all(root, "base")
    assert cli.main(["map", str(root), "--quiet"]) == 0
    return root


def _change_core(root: Path) -> None:
    (root / "src/app.py").write_text(
        "def core() -> int:\n"
        "    return 2\n"
        "\n"
        "\n"
        "def wrapper() -> int:\n"
        "    return core()\n"
    )


def test_clean_tree_has_no_impact(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    assert cli.main(["affected", "--root", str(root)]) == 0
    assert "no impacted tests" in capsys.readouterr().out


def test_tiers_direct_transitive_import(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)

    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "[direct] tests/test_direct.py" in out
    assert "[transitive] tests/test_transitive.py" in out
    assert "[import] tests/test_import_only.py" in out
    assert "test_unrelated.py" not in out


def _kotlin_extensions(value: int) -> str:
    return (
        "package boot\n\nfun runApplication(vararg args: String): Int {\n"
        f"    return {value}\n}}\n"
    )


def test_kotlin_change_impacts_the_kotlin_test_calling_it(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    ext = "core/src/main/kotlin/boot/SpringApplicationExtensions.kt"
    root = _repo(
        tmp_path,
        {
            ext: _kotlin_extensions(1),
            "core/src/test/kotlin/boot/ExtensionsTests.kt": (
                "package boot\n\nclass ExtensionsTests {\n"
                "    @Test\n"
                "    fun `runs the application`() {\n"
                "        runApplication()\n    }\n}\n"
            ),
            "core/src/test/kotlin/boot/OtherTests.kt": (
                "package boot\n\nclass OtherTests {\n"
                "    @Test\n    fun other() {}\n}\n"
            ),
        },
    )
    (root / ext).write_text(_kotlin_extensions(2))

    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "[direct] core/src/test/kotlin/boot/ExtensionsTests.kt" in out
    assert "OtherTests.kt" not in out


def test_node_builtin_module_name_collision_not_falsely_impacted(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    # A long-standing correctness gap: a change to a repo-local
    # ``server/path.ts`` must impact only the file that genuinely
    # imports it (``./path``), not every unrelated file that happens
    # to import Node's builtin ``path`` module by its bare specifier.
    root = _repo(tmp_path, NODE_BUILTIN_COLLISION)
    _change_resolve_path(root)

    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "server/path.test.ts" in out
    assert "server/a.test.ts" not in out
    assert "server/b.test.ts" not in out
    assert "server/c.test.ts" not in out
    assert "server/d.test.ts" not in out
    assert "server/e.test.ts" not in out


def test_test_support_file_is_walked_through_but_not_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, TEST_SUPPORT_DIR)
    (root / "src/app.py").write_text("def core() -> int:\n    return 2\n")

    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "[transitive] tests/test_via_helper.py" in out
    assert "testing/helpers.py" not in out

    # workset's symbol seed shares the walk (impacts_from_symbol) and
    # must agree; the helper legitimately appears in the bundle as a
    # caller, so check the impacted-tests list specifically.
    argv = [
        "workset",
        "--root",
        str(root),
        "--symbol",
        "src/app.py:core",
        "--json",
    ]
    assert cli.main(argv) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [t["path"] for t in doc["impacted_tests"]] == [
        "tests/test_via_helper.py"
    ]
    assert doc["impacted_tests_total"] == 1


def test_affected_rev_cache_hit_skips_reexport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second ``affected`` call against the same rev
    must reuse the cached old-side snapshot (``diff.old_snapshot``)
    instead of re-exporting and re-parsing the rev from scratch."""
    # A clean map would serve as the old side; this pins the export.
    monkeypatch.setattr(diff, "_old_side_from_map", lambda *a: None)
    root = _repo(tmp_path, BASE)
    _change_core(root)

    calls: list[str] = []
    real_export_rev = diff.export_rev

    def spy(root_arg: Path, rev: str, dest: Path) -> None:
        calls.append(rev)
        return real_export_rev(root_arg, rev, dest)

    monkeypatch.setattr(diff, "export_rev", spy)

    assert cli.main(["affected", "--root", str(root)]) == 1
    assert len(calls) == 1  # cache miss: real export

    assert cli.main(["affected", "--root", str(root)]) == 1
    assert len(calls) == 1  # cache hit: no second export


def test_affected_shares_rev_cache_with_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``diff`` and ``affected`` hit the same disk-backed rev-cache
    (both call ``diff.old_snapshot``) — a ``diff`` call against a rev
    should warm the cache for a later ``affected`` call against the
    identical rev, and vice versa."""
    # A clean map would serve as the old side; this pins the export.
    monkeypatch.setattr(diff, "_old_side_from_map", lambda *a: None)
    root = _repo(tmp_path, BASE)
    _change_core(root)

    calls: list[str] = []
    real_export_rev = diff.export_rev

    def spy(root_arg: Path, rev: str, dest: Path) -> None:
        calls.append(rev)
        return real_export_rev(root_arg, rev, dest)

    monkeypatch.setattr(diff, "export_rev", spy)

    assert cli.main(["diff", "--root", str(root)]) == 1
    assert len(calls) == 1

    assert cli.main(["affected", "--root", str(root)]) == 1
    assert len(calls) == 1  # affected reused diff's cached snapshot


def test_pytest_hint_lists_impacted_files(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)

    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    hint = next(ln for ln in out.splitlines() if ln.startswith("pytest "))
    assert "tests/test_direct.py" in hint
    assert "tests/test_import_only.py" in hint
    assert "tests/test_unrelated.py" not in hint


def test_pytest_hint_caps_a_large_impact_set(tmp_path: Path) -> None:
    # tensorflow's bug (B6): a real ~1,500-impact repo embedded every
    # path in this one line, blowing a workset budget 3.6x over its
    # stated cap. The hint must truncate like every other list in the
    # tool instead of enumerating every path unconditionally.
    impacts = [
        affected.TestImpact(path=f"tests/test_{i}.py", tier="direct")
        for i in range(50)
    ]
    hint = affected._test_hint(impacts, tmp_path)
    shown = hint.split("#")[0].split()
    assert len(shown) == 1 + affected._MAX_HINT_PATHS  # "pytest" + paths
    assert "+30 more impacted test files not shown" in hint
    assert hint.endswith("--budget 0 lists all")


def _many(ext: str, n: int = 50) -> list[affected.TestImpact]:
    return [
        affected.TestImpact(path=f"tests/test_{i:02d}{ext}", tier="direct")
        for i in range(n)
    ]


def test_uncapped_pytest_hint_lists_every_path(tmp_path: Path) -> None:
    hint = affected._test_hint(_many(".py"), tmp_path, max_paths=None)
    assert "#" not in hint
    assert len(hint.split()) == 1 + 50


def test_named_hint_tail_points_at_budget_zero(tmp_path: Path) -> None:
    hint = affected._test_hint(_many(".rs"), tmp_path)
    assert hint.endswith("+30 more (--budget 0 lists all)")


def test_uncapped_named_hint_lists_every_path(tmp_path: Path) -> None:
    hint = affected._test_hint(_many(".rs"), tmp_path, max_paths=None)
    assert "more" not in hint
    assert hint.count(".rs") == 50


def test_hint_path_cap_is_lifted_only_by_budget_zero() -> None:
    assert affected.hint_path_cap(0) is None
    assert affected.hint_path_cap(None) == affected._MAX_HINT_PATHS
    assert affected.hint_path_cap(6000) == affected._MAX_HINT_PATHS


def _hint_line(out: str) -> str:
    return next(ln for ln in out.splitlines() if ln.startswith("pytest "))


@pytest.mark.parametrize(("budget", "shown"), [(0, 50), (6000, 20)])
def test_render_text_runner_line_follows_budget(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    budget: int,
    shown: int,
) -> None:
    affected.render(_many(".py"), "abc", False, 8, tmp_path, budget=budget)
    line = _hint_line(capsys.readouterr().out)
    assert len(line.split("#")[0].split()) == 1 + shown


@pytest.mark.parametrize(("budget", "shown"), [(0, 50), (6000, 20)])
def test_render_json_command_follows_budget(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    budget: int,
    shown: int,
) -> None:
    affected.render(_many(".py"), "abc", True, 8, tmp_path, budget=budget)
    command = json.loads(capsys.readouterr().out)["command"]
    assert len(command.split("#")[0].split()) == 1 + shown


def test_json_shape(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)

    assert cli.main(["affected", "--root", str(root), "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    by_path = {i["path"]: i for i in doc["impacted"]}
    assert by_path["tests/test_direct.py"]["tier"] == "direct"
    assert by_path["tests/test_transitive.py"]["tier"] == "transitive"
    assert by_path["tests/test_import_only.py"]["tier"] == "import"
    assert by_path["tests/test_direct.py"]["symbols"][0]["id"] == (
        "tests/test_direct.py::test_core"
    )
    assert doc["command"].startswith("pytest ")


def test_editing_a_test_marks_it_direct(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    (root / "tests/test_direct.py").write_text(
        "from src.app import core\n"
        "\n"
        "\n"
        "def test_core():\n"
        "    assert core() == 1  # tweaked\n"
    )
    assert cli.main(["affected", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "[direct] tests/test_direct.py" in out
    # Nothing else changed, so no other test file is impacted.
    assert "test_transitive.py" not in out
    assert "test_import_only.py" not in out


def test_bad_rev(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    root = _repo(tmp_path, BASE)
    assert cli.main(["affected", "nope-not-a-rev", "--root", str(root)]) == 2
    assert "unknown git rev 'nope-not-a-rev'" in capsys.readouterr().err


VENDORED_ONLY = {
    **BASE,
    "third_party/lib.py": "def helper() -> int:\n    return 1\n",
}


def test_no_impact_on_vendored_only_change_carries_coverage_note(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    # A diff that only
    # touches vendored-excluded files (e.g. tensorflow's
    # ``third_party/xla``) is invisible to the diff pipeline entirely
    # (the walker never mapped it, so it produces no symbol delta), so
    # "no impacted tests" would otherwise read identically to a
    # genuinely safe change. The report must carry the same coverage
    # caveat ``query``'s not-found replies already have.
    root = _repo(tmp_path, VENDORED_ONLY)
    (root / "third_party/lib.py").write_text(
        "def helper() -> int:\n    return 2\n"
    )
    assert cli.main(["affected", "--root", str(root)]) == 0
    out = capsys.readouterr()
    assert "no impacted tests" in out.out
    assert "third_party" in out.err
    assert "default-excluded directories" in out.err
    assert "this answer may be incomplete" in out.err


def test_json_no_impact_on_vendored_only_change_has_coverage_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, VENDORED_ONLY)
    (root / "third_party/lib.py").write_text(
        "def helper() -> int:\n    return 2\n"
    )
    assert cli.main(["affected", "--root", str(root), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert "third_party" in doc["coverage_warning"]


def test_mcp_impacted_tests(tmp_path: Path) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)
    ctx = server.Context(default_root=root, no_regen=False)
    msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "impacted_tests", "arguments": {}},
    }
    result = server.handle(ctx, msg)["result"]
    assert not result["isError"]
    text = result["content"][0]["text"]
    assert "tests/test_direct.py" in text


def test_impacted_tests_in_tool_list() -> None:
    names = {t["name"] for t in server.TOOLS}
    assert "impacted_tests" in names


# --- 1.3: language-aware test hints -----------------------------------


def test_test_hint_python_only_matches_historical_pytest_format(
    tmp_path: Path,
) -> None:
    """Regression guard: a Python-only impact set must render byte-
    identical to the old hardcoded ``pytest ...`` behavior."""
    impacts = [
        affected.TestImpact(path="tests/test_a.py", tier="direct"),
        affected.TestImpact(path="tests/test_b.py", tier="import"),
    ]
    hint = affected._test_hint(impacts, tmp_path)
    assert hint == "pytest tests/test_a.py tests/test_b.py"


def test_test_hint_rust_has_no_hardcoded_pytest(tmp_path: Path) -> None:
    impacts = [affected.TestImpact(path="src/lib_test.rs", tier="direct")]
    hint = affected._test_hint(impacts, tmp_path)
    assert hint.startswith("cargo test")
    assert "pytest" not in hint
    assert "src/lib_test.rs" in hint


def test_test_hint_go_has_no_hardcoded_pytest(tmp_path: Path) -> None:
    impacts = [affected.TestImpact(path="pkg/foo_test.go", tier="direct")]
    hint = affected._test_hint(impacts, tmp_path)
    assert hint.startswith("go test ./...")
    assert "pytest" not in hint


def test_test_hint_js_reads_declared_bun_script(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {"test": "bun test"}}')
    (tmp_path / "bun.lock").write_text("")
    impacts = [affected.TestImpact(path="src/foo.test.ts", tier="direct")]
    hint = affected._test_hint(impacts, tmp_path)
    assert hint == "bun run test"


def test_test_hint_js_defaults_to_npm_without_a_lockfile_signal(
    tmp_path: Path,
) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {"test": "vitest"}}')
    impacts = [affected.TestImpact(path="src/foo.test.ts", tier="direct")]
    assert affected._test_hint(impacts, tmp_path) == "npm test"


def test_test_hint_js_omitted_without_a_declared_test_script(
    tmp_path: Path,
) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {}}')
    impacts = [affected.TestImpact(path="src/foo.test.ts", tier="direct")]
    assert affected._test_hint(impacts, tmp_path) == ""


def test_test_hint_jvm_prefers_gradle_over_maven(tmp_path: Path) -> None:
    (tmp_path / "gradlew").write_text("")
    (tmp_path / "pom.xml").write_text("<project/>")
    impacts = [
        affected.TestImpact(path="src/test/FooTest.java", tier="direct")
    ]
    assert affected._test_hint(impacts, tmp_path) == "./gradlew test"


def test_test_hint_unmapped_language_is_omitted(tmp_path: Path) -> None:
    impacts = [affected.TestImpact(path="test/foo_test.rb", tier="direct")]
    assert affected._test_hint(impacts, tmp_path) == ""


def test_test_hint_groups_mixed_languages_into_separate_lines(
    tmp_path: Path,
) -> None:
    impacts = [
        affected.TestImpact(path="tests/test_a.py", tier="direct"),
        affected.TestImpact(path="pkg/foo_test.go", tier="import"),
    ]
    hint = affected._test_hint(impacts, tmp_path)
    lines = hint.splitlines()
    assert any(ln.startswith("pytest ") for ln in lines)
    assert any(ln.startswith("go test ./...") for ln in lines)


def test_test_hint_ts_and_tsx_share_one_js_runner_line(
    tmp_path: Path,
) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {"test": "bun test"}}')
    (tmp_path / "bun.lock").write_text("")
    impacts = [
        affected.TestImpact(path="src/a.test.ts", tier="direct"),
        affected.TestImpact(path="src/b.test.tsx", tier="direct"),
        affected.TestImpact(path="src/c.test.js", tier="import"),
    ]
    assert affected._test_hint(impacts, tmp_path) == "bun run test"


def test_test_hint_java_and_kotlin_share_one_gradle_line(
    tmp_path: Path,
) -> None:
    (tmp_path / "gradlew").write_text("")
    impacts = [
        affected.TestImpact(path="src/test/FooTest.java", tier="direct"),
        affected.TestImpact(path="src/test/BarTest.kt", tier="direct"),
    ]
    assert affected._test_hint(impacts, tmp_path) == "./gradlew test"


def test_test_hint_keeps_first_seen_family_order(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}')
    impacts = [
        affected.TestImpact(path="tests/test_a.py", tier="direct"),
        affected.TestImpact(path="web/a.test.ts", tier="direct"),
        affected.TestImpact(path="tests/test_b.py", tier="import"),
        affected.TestImpact(path="web/b.test.tsx", tier="import"),
    ]
    hint = affected._test_hint(impacts, tmp_path)
    assert hint.splitlines() == [
        "pytest tests/test_a.py tests/test_b.py",
        "npm test",
    ]


# --- 1.5-remainder: import-tier fallback for a symbol seed -------------


def _sym(path: str, name: str) -> Symbol:
    return Symbol(
        id=f"{path}::{name}",
        name=name,
        qualname=name,
        kind="function",
        path=path,
        language="cpp",
        start_line=1,
        end_line=2,
    )


def test_impacts_from_symbol_falls_back_to_import_tier() -> None:
    """A C++-style
    cross-file call that the resolver drops as ``ambiguous`` never
    reaches ``calls_in``, so a pure call-edge walk sees zero impacted
    tests despite a real, direct test call. ``impacts_from_symbol``
    must fall back to import evidence (a test file that ``#include``s
    the seed's own file) the same way ``analyze()``'s diff path
    already does.
    """
    seed = _sym("rewrite_utils.cc", "GetGrapplerItem")
    test_sym = _sym("rewrite_utils_test.cc", "TEST")
    test_sym.test = True
    index = mapfile.MapIndex(root_label="repo")
    index.symbols_by_id[seed.id] = seed
    index.symbols_by_id[test_sym.id] = test_sym
    # No calls_in entry for seed.id: the call was dropped as ambiguous,
    # exactly like the resolver does for C++ same-named candidates.
    index.imports_by_path["rewrite_utils_test.cc"] = [
        Import(
            path="rewrite_utils_test.cc",
            name="",
            source="rewrite_utils.h",
        )
    ]

    impacts = affected.impacts_from_symbol(index, {seed.id})

    assert [i.path for i in impacts] == ["rewrite_utils_test.cc"]
    assert impacts[0].tier == "import"


def test_impacts_from_symbol_still_finds_direct_call_edges() -> None:
    """The new import-tier fallback must not shadow a real call edge —
    a direct caller still wins the stronger ``direct``/``transitive``
    tier over any coincidental import match."""
    seed = _sym("a.py", "helper")
    caller = _sym("tests/test_a.py", "test_helper")
    caller.test = True
    index = mapfile.MapIndex(root_label="repo")
    index.symbols_by_id[seed.id] = seed
    index.symbols_by_id[caller.id] = caller
    index.calls_in[seed.id] = [caller.id]

    impacts = affected.impacts_from_symbol(index, {seed.id})

    assert [i.path for i in impacts] == ["tests/test_a.py"]
    assert impacts[0].tier == "direct"


def test_changes_default_index_still_loads_current_tree(
    tmp_path: Path,
) -> None:
    """2.4: ``affected.changes()``'s new ``index`` parameter defaults
    to ``None`` and must behave exactly as before for callers with no
    index to hand in (``affected.run``'s own call site) — it loads the
    current-tree index itself."""
    root = _repo(tmp_path, BASE)
    _change_core(root)

    outcome = affected.changes(root, None)
    assert outcome is not None
    impacts, _result, _new, _target_rev, prov = outcome
    assert prov  # provenance was loaded from the current-tree map
    assert {i.path for i in impacts} == {
        "tests/test_direct.py",
        "tests/test_transitive.py",
        "tests/test_import_only.py",
    }


def test_changes_reuses_provided_index_no_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.4 primary fix: when a caller already has a loaded index (as
    ``workset.seed_from_rev`` does), ``affected.changes()`` must reuse
    it outright rather than paying a second, redundant
    ``mapfile.load_map`` for the same map.json."""
    # A clean map would serve as the old side; this pins the export.
    monkeypatch.setattr(diff, "_old_side_from_map", lambda *a: None)
    root = _repo(tmp_path, BASE)
    _change_core(root)
    index = mapfile.load_map(root)
    assert index is not None

    calls: list[Path] = []
    real_load_map = mapfile.load_map

    def spy(root_arg: Path) -> mapfile.MapIndex | None:
        calls.append(root_arg)
        return real_load_map(root_arg)

    monkeypatch.setattr(mapfile, "load_map", spy)
    outcome = affected.changes(root, None, index=index)
    assert outcome is not None
    assert calls == []  # no reload -- the provided index was reused


def test_affected_jobs_flag_reaches_old_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``dekko affected`` shares
    ``diff``'s rev-cache-miss old-side re-parse/resolve path
    (``diff.old_snapshot``), which used to always run single-threaded
    regardless of core count because ``dekko affected`` never had a
    ``--jobs`` flag to pass through. ``dekko affected --jobs N`` must
    now reach ``diff.old_snapshot`` with the resolved worker count."""
    # A clean map would serve as the old side; this pins the export.
    monkeypatch.setattr(diff, "_old_side_from_map", lambda *a: None)
    root = _repo(tmp_path, BASE)
    _change_core(root)

    seen_jobs: list[int] = []
    real_old_snapshot = diff.old_snapshot

    def spy(*args: object, **kwargs: object) -> diff.Snapshot | None:
        seen_jobs.append(kwargs["jobs"])
        return real_old_snapshot(*args, **kwargs)

    monkeypatch.setattr(diff, "old_snapshot", spy)
    assert cli.main(["affected", "--root", str(root), "--jobs", "2"]) in (
        0,
        1,
    )
    assert seen_jobs == [2]


# ---------------------------------------------------------------------
# Clean tree at the target rev: both sides are the working tree, so the
# old-side export is skipped.
# ---------------------------------------------------------------------


def _forbid_old_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("old_snapshot should have been skipped")

    monkeypatch.setattr(diff, "old_snapshot", _fail)


def _count_old_snapshot(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = diff.old_snapshot

    def spy(*args: object, **kwargs: object) -> diff.Snapshot | None:
        calls.append(str(args[1]))
        return real(*args, **kwargs)

    monkeypatch.setattr(diff, "old_snapshot", spy)
    return calls


def test_clean_tree_at_head_skips_the_old_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only untracked entry is the map's own ``.dekko/`` dir, which
    doesn't count as a change."""
    root = _repo(tmp_path, BASE)
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status.strip() == "?? .dekko/"
    _forbid_old_snapshot(monkeypatch)

    outcome = affected.changes(root, None)

    assert outcome is not None
    impacts, result, *_ = outcome
    assert impacts == []
    assert result.empty()
    assert not (root / ".dekko" / "rev-cache").exists()


def test_modified_tracked_file_builds_the_old_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)
    assert cli.main(["map", str(root), "--quiet"]) == 0
    calls = _count_old_snapshot(monkeypatch)

    outcome = affected.changes(root, None)

    assert outcome is not None
    assert len(calls) == 1
    assert not outcome[1].empty()


def test_untracked_source_file_builds_the_old_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, BASE)
    (root / "src/extra.py").write_text("def extra() -> int:\n    return 3\n")
    assert cli.main(["map", str(root), "--quiet"]) == 0
    calls = _count_old_snapshot(monkeypatch)

    outcome = affected.changes(root, None)

    assert outcome is not None
    assert len(calls) == 1
    assert [d.symbol.name for d in outcome[1].added] == ["extra"]


def test_explicit_older_rev_on_a_clean_tree_builds_the_old_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)
    _commit_all(root, "second")
    assert cli.main(["map", str(root), "--quiet"]) == 0
    calls = _count_old_snapshot(monkeypatch)

    outcome = affected.changes(root, "HEAD~1")

    assert outcome is not None
    assert calls == ["HEAD~1"]
    assert [d.symbol.name for d in outcome[1].changed] == ["core"]


def test_stale_map_on_a_clean_tree_builds_the_old_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit after mapping leaves the tree clean but the map stale;
    the shortcut needs a fresh index, so it isn't taken."""
    root = _repo(tmp_path, BASE)
    _change_core(root)
    _commit_all(root, "second")
    calls = _count_old_snapshot(monkeypatch)

    outcome = affected.changes(root, "HEAD")

    assert outcome is not None
    assert calls == ["HEAD"]
    assert outcome[1].empty()


def test_diff_head_on_a_clean_tree_skips_the_old_side(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    root = _repo(tmp_path, BASE)
    _forbid_old_snapshot(monkeypatch)

    code = cli.main(["diff", "HEAD", "--root", str(root), "--json"])

    assert code == diff.EXIT_SAME
    doc = json.loads(capsys.readouterr().out)
    assert doc["added"] == doc["removed"] == doc["changed"] == []


# --- Rust code compiled only under `cargo test` holds impacted tests ------

# core() is called by an inline `#[cfg(test)] mod tests` in its own file,
# by an out-of-line `#[cfg(test)] mod lib_tests;` file, and by ordinary
# production code in app.rs. Neither test file is a test *path*, so
# before, `affected` reported nothing.
RUST_TEST_MODULES = {
    "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
    "src/lib.rs": (
        "pub mod app;\n"
        "\n"
        "pub fn core() -> i32 {\n"
        "    1\n"
        "}\n"
        "\n"
        "#[cfg(test)]\n"
        "mod lib_tests;\n"
        "\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n"
        "\n"
        "    #[test]\n"
        "    fn core_is_one() {\n"
        "        let value = core();\n"
        "        assert_eq!(value, 1);\n"
        "    }\n"
        "}\n"
    ),
    "src/lib_tests.rs": (
        "use super::*;\n"
        "\n"
        "#[test]\n"
        "fn core_again() {\n"
        "    let value = core();\n"
        "    assert_eq!(value, 1);\n"
        "}\n"
    ),
    "src/app.rs": (
        "use crate::core;\n\npub fn run() -> i32 {\n    core()\n}\n"
    ),
}


def _change_rust_core(root: Path) -> None:
    text = (root / "src/lib.rs").read_text()
    (root / "src/lib.rs").write_text(text.replace("    1\n}", "    2\n}", 1))


def test_rust_cfg_test_modules_are_impacted_test_files(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, RUST_TEST_MODULES)
    _change_rust_core(root)

    assert cli.main(["affected", "--root", str(root), "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    by_path = {i["path"]: i for i in doc["impacted"]}
    assert set(by_path) == {"src/lib.rs", "src/lib_tests.rs"}
    assert by_path["src/lib.rs"]["tier"] == "direct"
    assert [s["id"] for s in by_path["src/lib.rs"]["symbols"]] == [
        "src/lib.rs::tests.core_is_one"
    ]
    assert doc["command"].startswith("cargo test")


# --- tests past an unresolved call are disclosed, not merged --------------

# convert() is called by AHandler.createMessage. The test calls
# `handler.createMessage()` on a value of unknown type, and two classes
# define createMessage, so the call stays ambiguous and the resolved walk
# never reaches the test.
AMBIGUOUS_HOP = {
    "src/format.ts": "export function convert(): number {\n    return 1;\n}\n",
    "src/a.ts": (
        'import { convert } from "./format";\n'
        "\n"
        "export class AHandler {\n"
        "    createMessage(): number {\n"
        "        return convert();\n"
        "    }\n"
        "}\n"
    ),
    "src/b.ts": (
        "export class BHandler {\n"
        "    createMessage(): number {\n"
        "        return 2;\n"
        "    }\n"
        "}\n"
    ),
    "src/handler.test.ts": (
        "declare const handler: { createMessage(): number };\n"
        "\n"
        "handler.createMessage();\n"
    ),
}


def _change_convert(root: Path) -> None:
    (root / "src/format.ts").write_text(
        "export function convert(): number {\n    return 3;\n}\n"
    )


def test_ambiguous_test_caller_is_a_note_not_an_impact(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, AMBIGUOUS_HOP)
    _change_convert(root)

    # Possible impacts never change the exit status.
    assert cli.main(["affected", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "no certain impacted tests vs " in out
    assert "; 1 possible ('--possible' lists them)" in out
    assert "note: 1 more test file(s) call changed code" in out
    assert "src/handler.test.ts -> createMessage, 2 candidates" in out
    assert "--possible lists them" in out


def test_possible_flag_lists_ambiguous_test_callers(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, AMBIGUOUS_HOP)
    _change_convert(root)

    argv = ["affected", "--root", str(root), "--possible"]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "possible: 1 test file(s)" in out
    assert "  src/handler.test.ts  via createMessage (2 candidates)" in out

    assert cli.main([*argv, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["impacted"] == []
    assert doc["possible_total"] == 1
    assert doc["possible"] == [
        {
            "path": "src/handler.test.ts",
            "via": "createMessage",
            "candidates": 2,
            "shared_dirs": 1,
            "callers": ["src/handler.test.ts::<module>"],
        }
    ]


def test_json_counts_possible_without_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, AMBIGUOUS_HOP)
    _change_convert(root)

    assert cli.main(["affected", "--root", str(root), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["possible_total"] == 1
    assert doc["possible_example"]["path"] == "src/handler.test.ts"
    assert "possible" not in doc


def test_no_possible_note_when_nothing_is_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    _change_core(root)
    assert cli.main(["affected", "--root", str(root)]) == 1
    assert "more test file(s) call changed code" not in capsys.readouterr().out


def test_fallback_snapshot_carries_the_same_ambiguous_calls_as_the_index(
    tmp_path: Path,
) -> None:
    # The working tree's snapshot comes from the map index when it is
    # fresh and from a re-parse when it isn't; possible impacts must not
    # depend on which.
    root = _repo(tmp_path, AMBIGUOUS_HOP)
    index = mapfile.load_map(root)
    from_index = diff.snapshot_from_index(index, root)
    reparsed = diff.snapshot(root, None, (), 1_000_000)
    assert from_index.ambiguous_in
    assert reparsed.ambiguous_in == from_index.ambiguous_in


def test_affected_help_states_the_exit_status(
    capsys: pytest.CaptureFixture,
) -> None:
    for command in ("affected", "diff"):
        with pytest.raises(SystemExit):
            cli.main([command, "--help"])
        out = " ".join(capsys.readouterr().out.split())
        assert "Exit status: 0 no" in out
        assert "1 impacted tests found" in out or "1 changes found" in out


def test_possible_ranks_the_test_beside_the_code_first() -> None:
    # A colocated test behind a 9-way ambiguous call outranks a distant
    # one behind a 4-way call: tests usually sit beside what they test.
    near = affected.PossibleImpact(
        path="apps/lm/handler.test.ts", name="create", candidates=9
    )
    near.shared_dirs = affected._shared_dirs(near.path, "apps/lm/handler.ts")
    far = affected.PossibleImpact(
        path="sdk/core/runtime.test.ts", name="get", candidates=4
    )
    far.shared_dirs = affected._shared_dirs(far.path, "apps/lm/handler.ts")
    assert (near.shared_dirs, far.shared_dirs) == (2, 0)
    assert sorted([far, near], key=affected.PossibleImpact.rank) == [
        near,
        far,
    ]


def test_a_comment_only_edit_says_a_file_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    app = root / "src/app.py"
    app.write_text(app.read_text() + "# a note\n")
    assert cli.main(["affected", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "no impacted tests vs " in out
    assert "; 1 file changed, no symbol in it changed" in out


def test_a_clean_tree_mentions_no_change(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    assert cli.main(["affected", "--root", str(root)]) == 0
    assert "changed" not in capsys.readouterr().out


def test_affected_json_counts_changed_files_and_symbols(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, BASE)
    app = root / "src/app.py"
    app.write_text(app.read_text() + "# a note\n")
    cli.main(["affected", "--root", str(root), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["changed_files"] == 1
    assert doc["changed_symbols"] == 0


@pytest.mark.parametrize("command", ["diff", "workset", "affected"])
def test_a_doc_only_edit_names_the_doc_and_its_stale_check(
    tmp_path: Path, capsys: pytest.CaptureFixture, command: str
) -> None:
    root = _repo(tmp_path, {**BASE, "docs/Read me.md": "# Title\n"})
    (root / "docs/Read me.md").write_text("# Title\n\nmore\n")
    cli.main([command, "--root", str(root)])
    out = capsys.readouterr().out
    assert (
        "1 doc changed: docs/Read me.md "
        "(`dekko docs --stale 'docs/Read me.md'`)" in out
    )


@pytest.mark.parametrize("command", ["diff", "workset"])
def test_diff_and_workset_say_a_comment_only_edit_changed_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture, command: str
) -> None:
    root = _repo(tmp_path, BASE)
    app = root / "src/app.py"
    app.write_text(app.read_text() + "# a note\n")
    cli.main([command, "--root", str(root)])
    assert "1 file changed, no symbol in it changed" in capsys.readouterr().out


def test_a_code_change_keeps_its_headline_and_lists_docs_in_json(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    root = _repo(tmp_path, {**BASE, "README.md": "# Title\n"})
    _change_core(root)
    (root / "README.md").write_text("# Title\n\nmore\n")
    assert cli.main(["diff", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("dekko: 1 changed, 0 added, 0 removed vs ")
    assert "doc changed" not in out
    cli.main(["diff", "--root", str(root), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert (doc["changed_files"], doc["changed_docs"]) == (1, ["README.md"])
    cli.main(["workset", "--root", str(root), "--json"])
    seed = json.loads(capsys.readouterr().out)["seed"]
    assert seed["changed_docs"] == ["README.md"]


def test_the_note_caps_the_doc_list_and_checks_every_doc() -> None:
    docs = [f"d{i}.md" for i in range(5)]
    note = diff.unchanged_note(2, docs)
    assert note == (
        "2 files changed, no symbol in them changed (comments, whitespace,"
        " or top-level code); 5 docs changed: d0.md, d1.md, d2.md, +2 more"
        " (`dekko docs --stale`)"
    )
    assert diff.unchanged_note(0, []) is None
