"""A stale map built from a clean tree serves as the old side of a diff.

Exporting and re-mapping the map's own commit costs about a full
``dekko map``, and a map built at that commit from a clean tree already
holds the result. These tests pin that the shortcut gives the same
answer as the export, and that it is never taken for a map that can't
be proven equal to the commit.
"""

import dataclasses
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dekko import repo_ops
from dekko.analysis import affected
from dekko.analysis import diff
from dekko.integrations import cli
from dekko.render import mapfile
from dekko.storage import revcache

BASE = {
    "a.py": "def f() -> int:\n    return 1\n",
    "b.py": "from a import f\n\n\ndef g() -> int:\n    return f()\n",
    "tests/test_b.py": (
        "from b import g\n\n\ndef test_g() -> None:\n    assert g() == 1\n"
    ),
}


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "-m",
        message,
    )


def _map(root: Path) -> None:
    assert cli.main(["map", str(root), "--quiet"]) == 0


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A committed repo whose ``.dekko/`` git ignores."""
    _git(tmp_path, "init", "-q")
    for name, text in BASE.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (tmp_path / ".gitignore").write_text(".dekko/\n")
    _commit(tmp_path, "base")
    return tmp_path


def _exports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = diff.export_rev

    def spy(root: Path, rev: str, dest: Path) -> None:
        calls.append(rev)
        real(root, rev, dest)

    monkeypatch.setattr(diff, "export_rev", spy)
    return calls


def _pair(root: Path) -> tuple[diff.Snapshot, diff.Snapshot]:
    current = repo_ops.load_current_side(root)
    rev = current.provenance.get("git_commit") or "HEAD"
    pair = diff.snapshot_pair(root, rev, current)
    assert pair is not None
    return pair


def _exported_pair(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[diff.Snapshot, diff.Snapshot]:
    with monkeypatch.context() as m:
        m.setattr(diff, "_old_side_from_map", lambda *a: None)
        return _pair(root)


def _clear_rev_cache(root: Path) -> None:
    for entry in (root / ".dekko" / "rev-cache").glob("*.json"):
        entry.unlink()


def _assert_same(a: diff.Snapshot, b: diff.Snapshot) -> None:
    assert dataclasses.asdict(a) == dataclasses.asdict(b)


def test_a_clean_map_is_recorded_clean(repo: Path) -> None:
    _map(repo)
    assert mapfile.load_provenance(repo)["git_clean"] is True


def test_a_tracked_edit_is_recorded_dirty(repo: Path) -> None:
    (repo / "a.py").write_text("def f() -> int:\n    return 2\n")
    _map(repo)
    assert mapfile.load_provenance(repo)["git_clean"] is False


def test_a_clean_map_is_the_old_side(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(repo)
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    (repo / "c.py").write_text("def h() -> None:\n    pass\n")
    (repo / "b.py").unlink()
    exports = _exports(monkeypatch)

    old, new = _pair(repo)

    assert exports == []
    _clear_rev_cache(repo)
    exported_old, exported_new = _exported_pair(repo, monkeypatch)
    assert len(exports) == 1
    _assert_same(old, exported_old)
    _assert_same(new, exported_new)


def test_the_map_old_side_is_saved_to_the_rev_cache(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _map(repo)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    exports = _exports(monkeypatch)

    assert diff.run(repo, None, False, 10) == 1
    assert affected.run(repo, None, False, 10) == 1

    assert exports == []
    assert revcache.has_entry(repo, sha)


def test_an_edit_after_a_commit_diffs_against_the_map_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(repo)
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    _commit(repo, "edit a")
    (repo / "b.py").write_text(
        BASE["b.py"] + "\n\ndef k() -> None:\n    g()\n"
    )
    exports = _exports(monkeypatch)

    old, new = _pair(repo)

    assert exports == []
    _clear_rev_cache(repo)
    exported_old, _ = _exported_pair(repo, monkeypatch)
    _assert_same(old, exported_old)
    result = diff.compare("rev", old, new)
    assert {d.symbol.name for d in result.changed} == {"f"}
    assert {d.symbol.name for d in result.added} == {"k"}


def test_a_map_of_a_dirty_tree_is_never_the_old_side(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "a.py").write_text("def f() -> int:\n    return 2\n")
    _map(repo)
    (repo / "b.py").write_text(
        BASE["b.py"] + "\n\ndef k() -> None:\n    g()\n"
    )
    exports = _exports(monkeypatch)

    old, new = _pair(repo)

    assert len(exports) == 1
    result = diff.compare("rev", old, new)
    # Both edits show: the map's own edit to f is not taken as the commit.
    assert {d.symbol.name for d in result.changed} == {"f"}
    assert {d.symbol.name for d in result.added} == {"k"}


def test_an_untracked_mapped_file_is_never_the_old_side(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "c.py").write_text("def h() -> None:\n    pass\n")
    _map(repo)
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    exports = _exports(monkeypatch)

    old, _ = _pair(repo)

    assert len(exports) == 1
    assert not any(s.name == "h" for s in old.symbols.values())


def test_an_untracked_doc_does_not_block_the_map_old_side(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "notes.md").write_text("# Notes\n\nSee `f` in a.py.\n")
    _map(repo)
    assert "notes.md" in mapfile.load_provenance(repo)["doc_files"]
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    (repo / "notes.md").write_text("# Notes\n\nNow about `g`.\n")
    exports = _exports(monkeypatch)

    old, _ = _pair(repo)

    assert exports == []
    _clear_rev_cache(repo)
    exported_old, _ = _exported_pair(repo, monkeypatch)
    _assert_same(old, exported_old)


def test_a_recorded_hash_off_the_commit_is_never_the_old_side(
    repo: Path,
) -> None:
    _map(repo)
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    current = repo_ops.load_current_side(repo)
    prov = dict(current.provenance)
    prov["files"] = {**prov["files"], "a.py": "0" * 16}
    doctored = dataclasses.replace(current, provenance=prov)

    assert diff._old_side_from_map(repo, prov["git_commit"], doctored) is None


def test_another_rev_is_not_served_from_the_map(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    first = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    _commit(repo, "edit a")
    _map(repo)
    (repo / "b.py").write_text(BASE["b.py"] + "\n# edit\n")
    exports = _exports(monkeypatch)

    assert diff.run(repo, first, False, 10) == 1

    assert exports == [first]


def test_a_rev_cache_entry_wins_over_the_map(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(repo)
    (repo / "a.py").write_text("def f() -> int:\n    return 7\n")
    _pair(repo)
    loads: list[Any] = []
    monkeypatch.setattr(mapfile, "load_map", lambda root: loads.append(root))

    _pair(repo)

    assert loads == []
