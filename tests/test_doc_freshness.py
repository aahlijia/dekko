"""Doc files count toward map freshness, like the code they describe."""

import json
import os
from pathlib import Path

import pytest
from conftest import RepoFactory

from dekko.core import walker
from dekko.integrations import cli
from dekko.render import mapfile

SOURCES = {
    "app.py": "def run_app():\n    return 1\n",
    "README.md": "# App\n\nCall `run_app`.\n",
}


def _freshness(root: Path) -> mapfile.Freshness:
    index = mapfile.load_map(root)
    assert index is not None
    return mapfile.check_freshness(root, index)


def _bump(path: Path, text: str) -> None:
    """Rewrite ``path`` with a different size and a later mtime."""
    path.write_text(text)
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))


def test_a_fresh_map_records_doc_hashes(make_mapped_repo: RepoFactory) -> None:
    root = make_mapped_repo(SOURCES)

    prov = mapfile.load_map(root).provenance

    assert set(prov["doc_files"]) == {"README.md"}
    assert set(prov["doc_stat"]) == {"README.md"}
    assert "README.md" not in prov["files"]
    assert _freshness(root).fresh


def test_editing_a_doc_stales_the_map(make_mapped_repo: RepoFactory) -> None:
    root = make_mapped_repo(SOURCES)

    _bump(root / "README.md", "# App\n\nCall `run_app` twice.\n")

    fresh = _freshness(root)
    assert not fresh.fresh
    assert fresh.changed == ["README.md"]


def test_adding_and_removing_docs_stales_the_map(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(SOURCES)

    (root / "GUIDE.md").write_text("# Guide\n")
    assert _freshness(root).added == ["GUIDE.md"]

    (root / "GUIDE.md").unlink()
    (root / "README.md").unlink()
    assert _freshness(root).removed == ["README.md"]


def test_an_excluded_doc_never_stales_the_map(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(SOURCES)
    assert (
        cli.main(["map", str(root), "--quiet", "--exclude", "drafts/*"]) == 0
    )

    (root / "drafts").mkdir()
    (root / "drafts" / "plan.md").write_text("# Plan\n")

    assert _freshness(root).fresh


def test_a_map_without_doc_hashes_is_stale_once(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(SOURCES)
    for name in ("map.json", "provenance.json"):
        path = root / ".dekko" / name
        if not path.exists():
            continue
        doc = json.loads(path.read_text())
        prov = doc.get("provenance", doc)
        prov.pop("doc_files", None)
        prov.pop("doc_stat", None)
        path.write_text(json.dumps(doc))

    assert _freshness(root).added == ["README.md"]

    assert cli.main(["map", str(root), "--quiet"]) == 0
    assert _freshness(root).fresh


def test_a_doc_only_edit_is_not_an_unchanged_map_run(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_mapped_repo(SOURCES)
    _bump(root / "README.md", "# App\n\nNow `run_app` and more.\n")

    assert cli.main(["map", str(root)]) == 0

    assert "nothing written" not in capsys.readouterr().out
    index = mapfile.load_map(root)
    assert index.doc_links[0].text == "run_app"
    assert _freshness(root).fresh


def _map_doc(root: Path) -> dict:
    """``map.json`` without what differs between two builds of a tree."""
    doc = json.loads((root / ".dekko" / "map.json").read_text())
    doc.pop("generated_at")
    for key in ("stat", "doc_stat"):
        doc["provenance"].pop(key)
    return doc


def test_a_doc_only_edit_rewrites_only_the_doc_half(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_mapped_repo(SOURCES)
    page = root / ".dekko" / "MAP.md"
    before = page.stat().st_mtime_ns
    _bump(root / "README.md", "# App\n\nSee `run_app` and [g](GUIDE.md).\n")
    (root / "GUIDE.md").write_text("# Guide\n\nAlso `run_app`.\n")

    assert cli.main(["map", str(root)]) == 0

    out = capsys.readouterr().out
    assert "wrote map.json" in out and "MAP.md" not in out
    assert page.stat().st_mtime_ns == before
    assert _freshness(root).fresh
    refreshed = _map_doc(root)
    assert cli.main(["map", str(root), "--full", "--quiet"]) == 0
    assert refreshed == _map_doc(root)


def test_a_doc_edit_aimed_elsewhere_renders_in_full(
    make_mapped_repo: RepoFactory, tmp_path: Path
) -> None:
    root = make_mapped_repo(SOURCES)
    _bump(root / "README.md", "# App\n\nNow `run_app` and more.\n")
    out = tmp_path / "elsewhere"
    out.mkdir()

    assert cli.main(["map", str(root), "--quiet", "--output", str(out)]) == 0

    assert (out / "MAP.md").exists() and (out / "map.json").exists()


def test_doc_parses_are_kept_beside_the_map_they_feed(
    make_mapped_repo: RepoFactory, tmp_path: Path
) -> None:
    root = make_mapped_repo(SOURCES)
    out = tmp_path / "elsewhere"
    out.mkdir()
    (root / ".dekko" / "parsed-docs.json").unlink()
    _bump(root / "README.md", "# App\n\nNow `run_app` again.\n")

    assert cli.main(["map", str(root), "--quiet", "--output", str(out)]) == 0

    assert (out / "parsed-docs.json").exists()
    assert not (root / ".dekko" / "parsed-docs.json").exists()


def test_freshness_lists_the_repo_files_once(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The code and doc scans share one `git ls-files`: on a large repo
    # each listing costs hundreds of milliseconds per read command.
    root = make_mapped_repo(SOURCES)
    index = mapfile.load_map(root)
    assert index is not None
    calls: list[Path] = []
    real = walker._git_files

    def counting(where: Path) -> list[str] | None:
        calls.append(where)
        return real(where)

    monkeypatch.setattr(walker, "_git_files", counting)

    assert mapfile.check_freshness(root, index).fresh
    assert len(calls) == 1
