"""Typed paths: absolute and untidy spellings, the root boundary, and
which map a read from a subdirectory uses."""

import subprocess
from pathlib import Path

import pytest

from dekko.integrations import cli, server
from dekko.source import repo_path

from conftest import RepoFactory

FILES = {
    "server/state.py": "def load():\n    return 1\n",
    "server/index.py": "def main():\n    return 0\n",
    "cli/pick.py": (
        "from server.state import load\n\n\ndef pick():\n    return load()\n"
    ),
    "cli/index.py": "def main():\n    return 1\n",
}


def _outline(root: Path, target: str, capsys: pytest.CaptureFixture) -> str:
    code = cli.main(["outline", target, "--root", str(root)])
    out, err = capsys.readouterr()
    return f"{code}\n{out}{err}"


@pytest.mark.parametrize(
    ("typed", "want"),
    [
        ("server/state.py", "server/state.py"),
        ("./server/state.py", "server/state.py"),
        ("server//state.py", "server/state.py"),
        ("server/./state.py", "server/state.py"),
        ("cli/../server/state.py", "server/state.py"),
        ("state.py", "state.py"),
        ("./", "."),
    ],
)
def test_repo_path_tidies_relative_spellings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: str, want: str
) -> None:
    monkeypatch.chdir(tmp_path)
    assert repo_path(tmp_path, typed) == want


def test_repo_path_strips_the_root_from_an_absolute_path(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    assert repo_path(root, f"{root}/server/state.py") == "server/state.py"
    assert repo_path(root, str(root)) == "."


def test_repo_path_leaves_a_path_outside_the_root_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert repo_path(tmp_path, "/etc/passwd") == "/etc/passwd"
    assert repo_path(tmp_path, "../x.py") == "../x.py"
    assert repo_path(tmp_path, "a/../../x.py") == "../x.py"


def test_an_absolute_in_root_path_names_the_file(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture
) -> None:
    root = make_mapped_repo(FILES).resolve()
    assert "outline: server/state.py" in _outline(
        root, f"{root}/server/state.py", capsys
    )
    assert "outline: server/state.py" in _outline(
        root, "server//state.py", capsys
    )
    folder = _outline(root, f"{root}/server", capsys)
    assert "outline: server " in folder
    assert "2 files" in folder
    target = f"{root}/server/state.py:load"
    assert cli.main(["query", "callers", target, "--root", str(root)]) == 0
    assert "cli/pick.py" in capsys.readouterr().out
    file_target = f"{root}/cli/pick.py"
    assert cli.main(["query", "file", file_target, "--root", str(root)]) == 0


@pytest.mark.parametrize(
    "outside", ["/etc/passwd", "/etc/no-such-file", "../../../../etc/passwd"]
)
def test_a_path_outside_the_root_gets_no_existence_answer(
    make_mapped_repo: RepoFactory,
    capsys: pytest.CaptureFixture,
    outside: str,
) -> None:
    root = make_mapped_repo(FILES)
    text = _outline(root, outside, capsys)
    assert text.startswith("3\n")
    assert "outside the repository" in text
    assert "exists" not in text


def test_a_link_out_of_the_root_gets_no_existence_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x\n")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def f():\n    pass\n")
    (root / "out").symlink_to(outside)
    assert cli.main(["map", str(root), "--quiet"]) == 0
    for target in ("out/secret.txt", "out/missing.txt", "out"):
        text = _outline(root, target, capsys)
        assert text.startswith("3\n")
        assert "exists" not in text


def test_mcp_outline_takes_an_absolute_path_and_refuses_outside(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(FILES).resolve()
    ctx = server.Context(default_root=root, no_regen=True)
    text = server.tool_outline(ctx, {"target": f"{root}/server/state.py"})
    assert "outline: server/state.py" in text
    with pytest.raises(server.ToolError) as caught:
        server.tool_outline(ctx, {"target": "/etc/passwd"})
    assert "exists" not in str(caught.value)


def _git_repo(root: Path) -> None:
    subprocess.run(
        ["git", "-C", str(root), "init", "-q"], check=True, capture_output=True
    )


def test_a_read_from_a_subdirectory_uses_the_repo_map(
    make_mapped_repo: RepoFactory,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = make_mapped_repo(FILES)
    monkeypatch.chdir(root / "server")
    assert cli.main(["query", "callers", "load"]) == 0
    assert "cli/pick.py" in capsys.readouterr().out
    # Shell spellings count from the working directory.
    assert cli.main(["outline", "./index.py"]) == 0
    assert "outline: server/index.py" in capsys.readouterr().out
    assert cli.main(["outline", "../cli/pick.py"]) == 0
    assert "outline: cli/pick.py" in capsys.readouterr().out
    assert not (root / "server" / ".dekko").exists()


def test_a_subdirectory_root_uses_the_repo_map(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture
) -> None:
    root = make_mapped_repo(FILES)
    sub = str(root / "cli")
    assert cli.main(["query", "callers", "load", "--root", sub]) == 0
    assert "cli/pick.py" in capsys.readouterr().out
    ctx = server.Context(default_root=root, no_regen=True)
    assert "cli/pick.py" in server.tool_get_callers(
        ctx, {"symbol": "load", "root": sub}
    )
    assert not (root / "cli" / ".dekko").exists()


def test_a_nested_git_repo_stays_its_own_root(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture
) -> None:
    root = make_mapped_repo(FILES)
    nested = root / "vendor_repo"
    nested.mkdir()
    (nested / "v.py").write_text("def v():\n    return 2\n")
    _git_repo(nested)
    assert cli.main(["query", "symbol", "v", "--root", str(nested)]) == 0
    assert (nested / ".dekko" / "map.json").exists()


@pytest.mark.parametrize("command", [["summary"], ["status"], ["diff"]])
def test_a_missing_root_gets_one_message(
    tmp_path: Path, capsys: pytest.CaptureFixture, command: list[str]
) -> None:
    missing = tmp_path / "nope"
    assert cli.main([*command, "--root", str(missing)]) == 2
    assert (
        capsys.readouterr().err == f"dekko: root '{missing}' does not exist\n"
    )
