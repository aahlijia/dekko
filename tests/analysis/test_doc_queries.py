"""Doc queries: which docs name a symbol, what a doc refers to, rot."""

import json
import shutil
from pathlib import Path

import pytest

from dekko.analysis import docs as docs_mod
from dekko.integrations import cli

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "docs"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(FIXTURE, root)
    assert cli.main(["map", str(root), "--quiet"]) == 0
    return root


def _run(
    capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, str, str]:
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


# --- query docs -----------------------------------------------------------


def test_docs_for_a_symbol(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys, "query", "docs", "Registry.load", "--root", str(repo)
    )

    assert code == 0
    assert "README.md:1  App  [EXTRACTED]" in out
    assert "docs/guide.rst:5  Loading  [EXTRACTED]" in out
    assert "Building" not in out


def test_docs_rank_extracted_before_inferred(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(capsys, "query", "docs", "scan_tree", "--root", str(repo))

    rows = [line for line in out.splitlines() if "  [" in line]
    assert rows[0].startswith("README.md:5  Layout  [EXTRACTED]")
    assert any("[INFERRED]" in r for r in rows[1:])


def test_docs_list_an_ambiguous_mention(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys,
        "query",
        "docs",
        "src/app/other.py:Settings.save",
        "--root",
        str(repo),
    )

    assert "README.md:5  Layout  [AMBIGUOUS]" in out
    assert "1 of 2" in out


def test_docs_for_a_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys, "query", "docs", "src/app/walker.py", "--root", str(repo)
    )

    assert code == 0
    assert "README.md:5  Layout" in out
    assert "CHANGELOG.md:3  0.2.0" in out
    assert out.index("README.md") < out.index("CHANGELOG.md")


def test_docs_json(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, out, _ = _run(
        capsys, "query", "docs", "Registry.load", "--root", str(repo), "--json"
    )

    doc = json.loads(out)
    assert doc["target"] == "src/app/index.py::Registry.load"
    first = doc["sections"][0]
    assert set(first) >= {"path", "line", "heading", "tier", "refs"}


def test_docs_without_tests_drops_test_docs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, with_tests, _ = _run(
        capsys, "query", "docs", "tests/helpers.py", "--root", str(repo)
    )
    code, _, err = _run(
        capsys,
        "query",
        "docs",
        "tests/helpers.py",
        "--root",
        str(repo),
        "--no-tests",
    )

    assert "tests/README.md" in with_tests
    assert code != 0 or "no doc section" in err


def test_docs_for_a_symbol_no_doc_names(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(
        capsys, "query", "docs", "helper_only_in_code", "--root", str(repo)
    )

    assert code == 0
    assert "no doc section names" in err
    assert "[" not in out


def test_docs_unknown_target(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = _run(
        capsys, "query", "docs", "NoSuchThing", "--root", str(repo)
    )

    assert code == 3


def test_docs_on_a_map_without_a_doc_index(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = repo / ".dekko" / "map.json"
    doc = json.loads(path.read_text())
    for key in ("doc_sections", "doc_links", "doc_dangling"):
        del doc[key]
    path.write_text(json.dumps(doc))

    code, _, err = _run(
        capsys, "query", "docs", "scan_tree", "--root", str(repo), "--no-regen"
    )

    assert code == 1
    assert "predates the doc index" in err


def test_docs_budget_trims_rows(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys,
        "query",
        "docs",
        "scan_tree",
        "--root",
        str(repo),
        "--limit",
        "1",
    )

    assert len([line for line in out.splitlines() if "  [" in line]) == 1


# --- query refs -----------------------------------------------------------


def test_refs_of_a_doc(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(
        capsys, "query", "refs", "README.md", "--root", str(repo)
    )

    assert code == 0
    assert "App (README.md:1)" in out
    assert (
        "Registry.load -> src/app/index.py::Registry.load  [EXTRACTED]" in out
    )
    assert "Settings.save -> ?" in out
    assert "src/app/index.py::Settings.save" in out


def test_refs_of_one_section_by_heading_or_slug(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, by_text, _ = _run(
        capsys, "query", "refs", "docs/guide.rst#building", "--root", str(repo)
    )
    _, by_slug, _ = _run(
        capsys, "query", "refs", "guide.rst#Building", "--root", str(repo)
    )

    assert "Registry.build" in by_text
    assert "Registry.load" not in by_text
    assert by_text == by_slug


def test_refs_show_stale_references(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "query", "refs", "CHANGELOG.md", "--root", str(repo)
    )

    assert "stale: src/app/old_walker.py (missing)" in out


def test_refs_of_an_unknown_doc(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "refs", "READ.md", "--root", str(repo)
    )

    assert code == 3
    assert "not an indexed doc" in err
    assert "README.md" in err


# --- docs --stale ---------------------------------------------------------


def _plant(root: Path) -> None:
    (root / "docs" / "rot.md").write_text(
        "# Rot\n\n"
        "See [gone](../src/app/gone.py) and `src/app/walker.py:400`.\n"
        "Call `Registry.lod` or [Registry.build](../src/app/index.py#L8).\n"
    )
    assert cli.main(["map", str(root), "--quiet"]) == 0


def test_stale_says_so_on_a_clean_tree(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 0
    assert out == "dekko: no stale references in 3 docs\n"
    assert "1 in changelogs" in err


def test_stale_reports_each_kind_of_rot(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    code, out, _ = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 1
    assert out.splitlines()[0] == (
        "dekko: 4 stale references in 1 of 4 docs (1 missing, 1 moved, "
        "1 no such member, 1 past end of file)"
    )
    assert "docs/rot.md" in out
    assert "../src/app/gone.py  (missing)" in out
    assert "src/app/walker.py:400  (past end of file)" in out
    assert "Registry.lod  (no such member)" in out
    assert "../src/app/index.py:8  (moved: now src/app/index.py:10)" in out
    assert "CHANGELOG" not in out


def test_stale_all_includes_changelogs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys, "docs", "--stale", "--all", "--root", str(repo)
    )

    assert code == 1
    assert "CHANGELOG.md" in out
    assert "src/app/old_walker.py  (missing)" in out


def test_stale_skips_release_note_folders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = tmp_path / "tests" / "Release notes"
    notes.mkdir(parents=True)
    (notes / "v1.md").write_text("# v1\n\nSee [old](./gone.md).\n")
    assert cli.main(["map", str(tmp_path), "--quiet"]) == 0

    code, out, err = _run(capsys, "docs", "--stale", "--root", str(tmp_path))
    assert code == 0
    assert out.startswith("dekko: no stale references")
    assert "1 in changelogs" in err

    code, out, _ = _run(
        capsys, "docs", "--stale", "--all", "--root", str(tmp_path)
    )
    assert code == 1
    assert "tests/Release notes/v1.md" in out


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("CHANGELOG.md", True),
        ("docs/Release notes/v1.md", True),
        ("releases/2024.md", True),
        ("docs/guide.md", False),
        ("notes/releasing.md", False),
    ],
)
def test_is_changelog_by_file_or_folder(path: str, expected: bool) -> None:
    assert docs_mod.is_changelog(path) is expected


def test_stale_narrows_to_paths(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    code, out, _ = _run(
        capsys, "docs", "--stale", "README.md", "--root", str(repo)
    )

    assert code == 0
    assert out == "dekko: no stale references in 1 doc\n"


def test_stale_json(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _plant(repo)

    code, out, _ = _run(
        capsys, "docs", "--stale", "--json", "--root", str(repo)
    )

    doc = json.loads(out)
    assert code == 1
    assert doc["count"] == 4
    assert {r["why"] for r in doc["stale"]} == {
        "missing",
        "past-end",
        "no-member",
        "moved",
    }
    assert {"path", "line", "heading", "text", "why", "now"} <= set(
        doc["stale"][0]
    )
    assert doc["docs"] == 4
    assert doc["by_kind"] == {
        "missing": 1,
        "moved": 1,
        "no-member": 1,
        "past-end": 1,
    }
    assert doc["changelogs"] == 1
    assert doc["meta"]["truncated_by"] is None


def test_stale_json_caps_only_when_asked(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    _, out, _ = _run(
        capsys,
        "docs",
        "--stale",
        "--json",
        "--limit",
        "1",
        "--root",
        str(repo),
    )

    doc = json.loads(out)
    assert len(doc["stale"]) == 1
    assert doc["count"] == 4
    assert doc["meta"]["truncated_by"] == "limit"


def test_stale_limit_zero_prints_counts_only(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    code, out, _ = _run(
        capsys, "docs", "--stale", "--limit", "0", "--root", str(repo)
    )

    lines = out.splitlines()
    assert code == 1
    assert len(lines) == 2
    assert lines[0].startswith("dekko: 4 stale references")
    assert "4 of 4 omitted" in lines[1]
    assert "raise --limit" in lines[1]


def test_stale_budget_caps_text_and_keeps_doc_lines(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    code, out, _ = _run(
        capsys, "docs", "--stale", "--budget", "30", "--root", str(repo)
    )

    lines = out.splitlines()
    assert code == 1
    assert lines[1] == "docs/rot.md"
    assert lines[2].startswith("  ")
    assert len(lines) == 4
    assert "raise --budget" in lines[-1]


def test_stale_kind_filters_rows_counts_and_exit(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)

    code, out, _ = _run(
        capsys,
        "docs",
        "--stale",
        "--kind",
        "past-end",
        "--root",
        str(repo),
    )
    assert code == 1
    assert "(1 past end of file)" in out
    assert "gone.py" not in out

    code, out, _ = _run(
        capsys,
        "docs",
        "--stale",
        "--kind",
        "no-heading",
        "--root",
        str(repo),
    )
    assert code == 0
    assert out.startswith("dekko: no stale references")

    with pytest.raises(SystemExit) as exc:
        cli.main(["docs", "--stale", "--kind", "bogus", "--root", str(repo)])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "missing, no-heading, no-member, past-end, moved" in err


def _silence(root: Path, *globs: str) -> None:
    (root / ".dekko" / ".staleignore").write_text("\n".join(globs) + "\n")


def test_staleignore_silences_by_doc(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "docs/rot.md")

    code, out, err = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 0
    assert out.startswith("dekko: no stale references")
    assert "4 silenced by .dekko/.staleignore" in err


def test_staleignore_silences_by_target(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "gone.py")

    code, out, _ = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 1
    assert out.startswith("dekko: 3 stale references")
    assert "gone.py" not in out


def test_staleignore_reinclude(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "docs/", "!docs/rot.md")

    code, out, _ = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 1
    assert out.startswith("dekko: 4 stale references")


def test_stale_all_shows_silenced_rows(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "docs/rot.md")

    code, out, err = _run(
        capsys, "docs", "--stale", "--all", "--root", str(repo)
    )

    assert code == 1
    assert out.startswith("dekko: 5 stale references")
    assert "CHANGELOG.md" in out
    assert "silenced" not in err


def test_staleignore_names_a_glob_that_silences_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "gone.py", "docs/rott.md")

    code, out, err = _run(capsys, "docs", "--stale", "--root", str(repo))
    assert code == 1
    assert out.startswith("dekko: 3 stale references")
    assert "silences nothing: docs/rott.md" in err

    _, _, err = _run(
        capsys, "docs", "--stale", "README.md", "--root", str(repo)
    )
    assert "silences nothing: docs/rott.md\n" in err


def test_staleignore_bad_glob_cannot_tell(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "\\")

    code, _, err = _run(capsys, "docs", "--stale", "--root", str(repo))

    assert code == 2
    assert ".dekko/.staleignore" in err


def test_staleignore_json_counts_silenced(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant(repo)
    _silence(repo, "docs/rot.md")

    code, out, _ = _run(
        capsys, "docs", "--stale", "--json", "--root", str(repo)
    )

    doc = json.loads(out)
    assert code == 0
    assert doc["silenced"] == 4
    assert doc["count"] == 0


def test_docs_needs_an_action(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "docs", "--root", str(repo))

    assert code == 2
    assert "--stale" in err


def test_docs_is_routed_through_the_daemon() -> None:
    from dekko.daemon import daemon

    assert "docs" in daemon._DAEMON_ELIGIBLE


# --- docs: lines in symbol cards and context packs --------------------------


def test_symbol_card_lists_doc_sections(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "query", "symbol", "Registry.load", "--root", str(repo)
    )

    assert "  docs: README.md:1 App, docs/guide.rst:5 Loading" in out


def test_symbol_card_docs_in_json(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys,
        "query",
        "symbol",
        "Registry.load",
        "--root",
        str(repo),
        "--json",
    )

    docs = json.loads(out)["docs"]
    assert docs[0] == {
        "path": "README.md",
        "line": 1,
        "heading": "App",
        "tier": "EXTRACTED",
    }


def test_symbol_card_has_no_docs_line_without_docs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "query", "symbol", "helper_only_in_code", "--root", str(repo)
    )

    assert "docs:" not in out


def test_symbol_card_caps_doc_sections(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = "".join(f"\n## Part {i}\n\nUse `scan_tree`.\n" for i in range(4))
    (repo / "docs" / "more.md").write_text("# More\n" + extra)
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    _, out, _ = _run(
        capsys, "query", "symbol", "scan_tree", "--root", str(repo)
    )

    (line,) = [x for x in out.splitlines() if x.startswith("  docs:")]
    assert line.count(",") == 2
    assert line.endswith("more")


def test_symbol_card_skips_an_ambiguous_only_mention(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys,
        "query",
        "symbol",
        "src/app/other.py:Settings.save",
        "--root",
        str(repo),
    )

    assert "docs:" not in out


def test_symbol_card_marks_an_inferred_section(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "query", "symbol", "scan_tree", "--root", str(repo)
    )

    (line,) = [x for x in out.splitlines() if x.startswith("  docs:")]
    assert "README.md:5 Layout," in line
    assert "README.md:1 App (inferred)" in line


def test_docs_rows_list_only_refs_of_their_tier(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "docs" / "tiers.md").write_text(
        "# Tiers\n\nSee `src/app/walker.py` and `walker.py`.\n"
    )
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    _, out, _ = _run(
        capsys, "query", "docs", "src/app/walker.py", "--root", str(repo)
    )

    (row,) = [x for x in out.splitlines() if x.startswith("docs/tiers.md")]
    assert row.endswith("[EXTRACTED]  src/app/walker.py")


def test_docs_in_a_hidden_folder_rank_after_others(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "# Notes\n\nSee `src/app/walker.py`.\n"
    (repo / ".agents").mkdir()
    (repo / ".agents" / "notes.md").write_text(text)
    (repo / "docs" / "notes.md").write_text(text)
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    _, out, _ = _run(
        capsys, "query", "docs", "src/app/walker.py", "--root", str(repo)
    )

    assert out.index("docs/notes.md") < out.index(".agents/notes.md")


def test_context_pack_lists_doc_sections(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(capsys, "context", "Registry.load", "--root", str(repo))

    assert "  docs: README.md:1 App, docs/guide.rst:5 Loading" in out


def test_context_pack_docs_in_json(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "context", "Registry.load", "--root", str(repo), "--json"
    )

    assert json.loads(out)["docs"] == [
        "README.md:1 App",
        "docs/guide.rst:5 Loading",
    ]


def test_a_tight_budget_drops_docs_before_neighbors(repo: Path) -> None:
    from dekko.analysis import contextpack
    from dekko.render.mapfile import load_map

    index = load_map(repo)
    (sym,) = index.symbols_by_qualname["Registry.load"]
    pack = contextpack.build_pack(index, sym, hops=1, all_imports=True)
    pack.entries = [
        contextpack.PackEntry(
            index.symbols_by_qualname["scan_tree"][0], 1, "caller"
        )
    ]
    docs, pack.docs = pack.docs, []
    budget = contextpack._estimate_tokens(pack)
    pack.docs = docs

    contextpack.trim_to_budget(index, pack, budget)

    assert pack.docs == []
    assert len(pack.entries) == 1


def test_workset_pack_lists_doc_sections(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, out, _ = _run(
        capsys, "workset", "--symbol", "Registry.load", "--root", str(repo)
    )

    assert "docs: README.md:1 App" in out


def test_mcp_query_symbol_carries_docs(repo: Path) -> None:
    from dekko.integrations import server

    ctx = server.Context(default_root=repo, no_regen=False)
    text = server._relation_tool(ctx, "symbol", {"symbol": "Registry.load"})

    assert "docs: README.md:1 App" in text


def test_stale_without_a_map_cannot_tell(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = _run(
        capsys, "docs", "--stale", "--root", str(tmp_path), "--no-regen"
    )

    assert code == 2


# --- doc targets ------------------------------------------------------------


def test_refs_find_a_heading_by_its_text_after_an_emoji(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "NOTES.md").write_text(
        "# Notes\n\n## 📜 License\n\nSee `scan_tree`.\n", encoding="utf-8"
    )
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    code, out, _ = _run(
        capsys, "query", "refs", "NOTES.md#license", "--root", str(repo)
    )

    assert code == 0
    assert "scan_tree" in out


def test_refs_of_a_missing_heading_list_the_headings(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "refs", "README.md#nope", "--root", str(repo)
    )

    assert code == 3
    assert "  headings: App, Layout" in err


def test_docs_on_a_doc_name_without_its_extension_points_at_the_doc(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "docs", "CHANGELOG", "--root", str(repo)
    )

    assert code == 3
    assert "  a doc has that name: CHANGELOG.md" in err


def test_docs_on_a_folder_list_what_names_its_files(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys, "query", "docs", "src/app", "--root", str(repo)
    )

    assert code == 0
    assert "README.md:5  Layout" in out


def test_file_on_a_doc_points_at_the_doc_commands(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "file", "README.md", "--root", str(repo)
    )

    assert code == 3
    assert "'README.md' is a doc, not a code file" in err


def test_refs_with_no_code_names_its_doc_links(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "NOTES.md").write_text("# Notes\n\nSee [the readme](README.md).\n")
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    code, _, err = _run(
        capsys, "query", "refs", "NOTES.md", "--root", str(repo)
    )

    assert code == 0
    assert "no code references in NOTES.md (1 link to other docs" in err


def test_refs_rows_name_two_candidates_and_count_the_rest() -> None:
    from dekko.analysis import query

    assert query._candidates_text(["a", "b"]) == "? (a | b)"
    assert (
        query._candidates_text(["a", "b", "c", "d"]) == "? (a | b | +2 more)"
    )


# --- doc command targets ----------------------------------------------------


def test_stale_reads_a_path_as_outline_does(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for spelled in (str(repo / "docs") + "/", "docs//guide.rst", "./docs"):
        code, out, _ = _run(
            capsys, "docs", "--stale", spelled, "--root", str(repo)
        )
        assert code == 0
        assert out == "dekko: no stale references in 1 doc\n", spelled


def test_stale_on_a_path_with_no_doc_cannot_pass(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(
        capsys, "docs", "--stale", "dcos", "--root", str(repo)
    )
    assert (code, out) == (3, "")
    assert "no indexed doc at or under 'dcos'" in err

    code, out, err = _run(
        capsys, "docs", "--stale", "/etc", "--root", str(repo)
    )
    assert (code, out) == (3, "")
    assert "'/etc' is outside the repository" in err


def test_refs_of_a_path_outside_the_repo_says_so(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "refs", "/etc/passwd", "--root", str(repo)
    )

    assert code == 3
    assert "not an indexed doc (outside the repository at" in err
    assert "did you mean" not in err


def test_docs_find_a_heading_by_its_id_or_emoji_slug(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "NOTES.md").write_text(
        "# Notes\n\n## New Threads {#new-thread}\n\n## 🚀 Quick Start\n",
        encoding="utf-8",
    )
    (repo / "LINKS.md").write_text(
        "# Links\n\n[n](NOTES.md#new-thread) [q](NOTES.md#-quick-start)\n",
        encoding="utf-8",
    )
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    for target in ("NOTES.md#new-thread", "NOTES.md#quick-start"):
        code, out, _ = _run(
            capsys, "query", "docs", target, "--root", str(repo)
        )
        assert code == 0, target
        assert "LINKS.md:1  Links" in out


def test_docs_on_a_docs_folder_lists_links_from_outside_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "docs" / "more.md").write_text(
        "# More\n\nSee the [guide](guide.rst).\n"
    )
    (repo / "NOTES.md").write_text("# Notes\n\nRead [more](docs/more.md).\n")
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    for target in ("docs/", "docs"):
        code, out, _ = _run(
            capsys, "query", "docs", target, "--root", str(repo)
        )
        assert code == 0, target
        assert out.startswith(
            "docs/: 1 section outside it links into its 2 docs\n"
        )
        assert "NOTES.md:1  Notes  → docs/more.md" in out
        assert "docs/more.md:1" not in out

    code, out, _ = _run(
        capsys, "query", "docs", "docs/", "--json", "--root", str(repo)
    )
    assert code == 0
    assert json.loads(out)["linked_from"] == [
        {
            "path": "NOTES.md",
            "line": 1,
            "heading": "Notes",
            "links": ["docs/more.md"],
        }
    ]


def test_docs_on_a_name_that_is_a_symbol_and_a_folder_keeps_the_symbol(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "src" / "app" / "app.py").write_text(
        "def docs() -> None:\n    pass\n"
    )
    assert cli.main(["map", str(repo), "--quiet"]) == 0

    code, _, err = _run(capsys, "query", "docs", "docs", "--root", str(repo))

    assert code == 0
    assert "no doc section names 'src/app/app.py::docs'" in err
    assert "also a folder: docs/ (dekko query docs docs/)" in err


def test_docs_on_a_bare_heading_points_at_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "query", "docs", "Layout", "--root", str(repo))

    assert code == 3
    assert "a doc heading has that text: README.md#layout" in err


def test_stale_kind_takes_the_word_a_row_prints() -> None:
    assert cli._stale_kinds("heading,member") == {"no-heading", "no-member"}
    assert cli._stale_kinds("anchor") == {"no-heading"}


def test_callers_of_a_doc_names_the_doc_commands(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(
        capsys, "query", "callers", "README.md", "--root", str(repo)
    )

    assert code == 3
    assert "'README.md' is a doc, not a symbol" in err
    assert "dekko query refs README.md" in err
    assert "closest matches" not in err
