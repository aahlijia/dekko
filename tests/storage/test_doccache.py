"""The per-doc parse cache round-trips and refuses what it can't trust."""

import shutil
import subprocess
from pathlib import Path

import pytest

from dekko.core.docs import parse_docs
from dekko.storage import cache as cache_mod
from dekko.storage import doccache


def _parsed(root: Path) -> dict:
    (root / ".dekko").mkdir(exist_ok=True)
    (root / "a.md").write_text("# A\n\nSee `main.py` and [[B#Top|b]].\n")
    (root / "b.md").write_text('---\npermalink: /b\n---\n<a id="t"></a>\n')
    return parse_docs(root, ["a.md", "b.md"], {})


def test_a_saved_parse_loads_back_equal(tmp_path: Path) -> None:
    parsed = _parsed(tmp_path)

    doccache.save(tmp_path / ".dekko", parsed)

    assert doccache.load(tmp_path / ".dekko") == parsed


def test_a_cache_from_another_parser_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doccache.save(tmp_path / ".dekko", _parsed(tmp_path))
    monkeypatch.setattr(doccache, "_PARSER_FINGERPRINT", "other")

    assert doccache.load(tmp_path / ".dekko") == {}


def test_a_corrupt_doc_cache_is_a_miss(tmp_path: Path) -> None:
    doccache.save(tmp_path / ".dekko", _parsed(tmp_path))
    path = tmp_path / ".dekko" / doccache.DOC_CACHE_FILE
    path.write_bytes(path.read_bytes()[:100])

    assert doccache.load(tmp_path / ".dekko") == {}


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_the_doc_cache_is_git_ignored(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    cache_dir = cache_mod.ensure_dir(tmp_path)
    doccache.save(cache_dir, _parsed(tmp_path))

    name = f".dekko/{doccache.DOC_CACHE_FILE}"
    ignored = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "-q", name],
        check=False,
    )

    assert ignored.returncode == 0
