"""Tests for repo_ops.py's shared discover/extract/resolve/render
pipeline -- currently just the process-pool retry behavior on
``_extract_misses``. No existing test exercised this function or a
broken process pool directly before this pass.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as PoolTimeoutError
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest

from dekko import repo_ops, selfcheck
from dekko.core import languages
from dekko.core import resolver
from dekko.render import mapfile

from conftest import RepoFactory

FIXTURES = Path(__file__).parent / "fixtures"


def _flaky_pool_factory(fail_times: int) -> type:
    """Build a ``ProcessPoolExecutor``-shaped fake that raises
    ``BrokenProcessPool`` on construction for its first ``fail_times``
    constructions (counted across every instance built from this one
    factory call), then delegates to ``ThreadPoolExecutor`` -- same
    ``submit``/``shutdown`` interface, but in-process, so
    ``extract_one`` needs no pickling across a real subprocess just to
    prove the retry wiring. See ``tests/core/test_resolver.py``'s
    identical helper (kept as a separate copy rather than a shared
    test util, since it's small and each module's real pool site has
    its own call shape).

    ``_extract_misses`` now owns its pool via
    ``pool = ProcessPoolExecutor(...)`` / ``try``/``finally:
    resolver.close_pool(pool)`` instead of ``with ProcessPoolExecutor(
    ...) as pool:`` (see ``resolver._run_pool_bounded``'s docstring
    for why) -- so the failure trigger point moves from ``__enter__``
    to ``__init__``, and ``submit``/``shutdown`` delegate straight to
    the real ``ThreadPoolExecutor`` instead of relying on
    context-manager protocol.
    """
    state = {"calls": 0}

    class _FlakyPool:
        def __init__(
            self,
            max_workers: int | None = None,
            mp_context: object = None,
        ) -> None:
            state["calls"] += 1
            if state["calls"] <= fail_times:
                raise BrokenProcessPool("simulated: process pool broken")
            self._real = ThreadPoolExecutor(max_workers=max_workers)
            # Read by ``close_pool``; a thread pool has neither.
            self._executor_manager_thread = None
            self._processes = None

        def submit(self, fn: object, *args: object) -> object:
            return self._real.submit(fn, *args)

        def shutdown(
            self, wait: bool = True, *, cancel_futures: bool = False
        ) -> None:
            self._real.shutdown(wait=wait, cancel_futures=cancel_futures)

    return _FlakyPool


def test_extract_misses_retries_once_on_broken_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repo_ops, "_PARALLEL_MIN", 0)
    monkeypatch.setattr(
        repo_ops, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    root = FIXTURES / "python"
    misses = ["main.py", "util.py"]

    result = repo_ops._extract_misses(root, misses, workers=4)

    assert set(result) == set(misses)
    assert all(fm is not None for fm in result.values())


def test_extract_misses_prints_disclosure_note_on_retry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(repo_ops, "_PARALLEL_MIN", 0)
    monkeypatch.setattr(
        repo_ops, "ProcessPoolExecutor", _flaky_pool_factory(1)
    )
    root = FIXTURES / "python"
    misses = ["main.py", "util.py"]

    repo_ops._extract_misses(root, misses, workers=4)

    err = capsys.readouterr().err
    assert "note:" in err
    assert "file extraction" in err


def test_extract_misses_propagates_when_retry_also_broken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repo_ops, "_PARALLEL_MIN", 0)
    monkeypatch.setattr(
        repo_ops, "ProcessPoolExecutor", _flaky_pool_factory(99)
    )
    root = FIXTURES / "python"
    misses = ["main.py", "util.py"]

    with pytest.raises(BrokenProcessPool):
        repo_ops._extract_misses(root, misses, workers=4)


# Seen on cline: a spawned extraction worker
# hanging indefinitely at 0% CPU (a worker that resolved a completely
# different Python interpreter than its own parent and never came
# up). ``_extract_misses`` now submits each file individually and
# bounds each future's ``.result()`` with
# ``resolver.POOL_RESULT_TIMEOUT_S``, so a worker that never returns a
# result surfaces as ``resolver.PoolStalledError`` instead of hanging
# forever -- see ``tests/core/test_resolver.py``'s equivalent coverage
# for ``resolve()``'s own pool call sites.


def test_extract_misses_raises_pool_stalled_error_on_stalled_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StalledFuture:
        def result(self, timeout: float | None = None) -> object:
            raise PoolTimeoutError("simulated: worker never returned")

    class _StalledPool:
        def __init__(
            self,
            max_workers: int | None = None,
            mp_context: object = None,
        ) -> None:
            # ``_run_pool_bounded`` reads the private
            # ``_processes`` attribute (dict of pid -> Process) to
            # force-kill any still-wedged worker after a timeout --
            # empty here since this fake never launches a real
            # subprocess.
            self._processes: dict = {}
            # Read by ``close_pool``; nothing ever started one.
            self._executor_manager_thread = None

        def __enter__(self) -> "_StalledPool":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            return False

        def submit(self, fn: object, *args: object) -> _StalledFuture:
            return _StalledFuture()

        def shutdown(
            self, wait: bool = True, *, cancel_futures: bool = False
        ) -> None:
            pass

    monkeypatch.setattr(repo_ops, "_PARALLEL_MIN", 0)
    monkeypatch.setattr(repo_ops, "ProcessPoolExecutor", _StalledPool)
    root = FIXTURES / "python"
    misses = ["main.py", "util.py"]

    with pytest.raises(resolver.PoolStalledError):
        repo_ops._extract_misses(root, misses, workers=4)


# ``_resolve_header_spec``: the C/C++ ``.h`` dispatch decision itself,
# in isolation from a full ``extract_one``/``map_repository`` run --
# see ``tests/core/test_languages.py::
# test_cpp_header_dispatch_by_content_not_extension`` for the
# end-to-end pipeline coverage of the same fix, and
# ``tests/core/test_extractor_cpp_header_dispatch.py`` for the
# underlying ``looks_like_cpp_header`` heuristic's own unit tests.


def test_resolve_header_spec_cpp_content_swaps_to_cpp_spec(
    tmp_path: Path,
) -> None:
    (tmp_path / "widget.h").write_text(
        "namespace demo {\nclass Widget {};\n}\n"
    )
    resolved = repo_ops._resolve_header_spec(tmp_path, "widget.h", languages.C)
    assert resolved is languages.CPP


def test_resolve_header_spec_plain_c_content_keeps_c_spec(
    tmp_path: Path,
) -> None:
    (tmp_path / "plain.h").write_text(
        "struct Point {\n  int x;\n  int y;\n};\n"
    )
    resolved = repo_ops._resolve_header_spec(tmp_path, "plain.h", languages.C)
    assert resolved is languages.C


def test_resolve_header_spec_dot_c_files_never_content_sniffed(
    tmp_path: Path,
) -> None:
    # `.c` also resolves to the C spec (languages.EXTENSION_MAP), but
    # is never ambiguous the way `.h` is -- a `.c` file must not be
    # reclassified even if its content happens to contain what would
    # otherwise read as a C++ construct.
    (tmp_path / "odd.c").write_text("namespace demo {\nclass Widget {};\n}\n")
    resolved = repo_ops._resolve_header_spec(tmp_path, "odd.c", languages.C)
    assert resolved is languages.C


def test_resolve_header_spec_non_c_spec_passes_through_unchanged(
    tmp_path: Path,
) -> None:
    # Only a `.h` file resolved to the C spec is ever a candidate for
    # this dispatch -- any other spec (e.g. a `.py` file's resolved
    # Python spec) must be returned untouched.
    py_spec = languages.SPEC_BY_NAME["python"]
    resolved = repo_ops._resolve_header_spec(tmp_path, "mod.py", py_spec)
    assert resolved is py_spec


def test_resolve_header_spec_unreadable_header_keeps_original_spec(
    tmp_path: Path,
) -> None:
    # No such file: the read raises OSError, which this function must
    # swallow and return the original spec unchanged -- extract_file's
    # own read right after this call will surface the same failure
    # through the normal FileMap.error path.
    resolved = repo_ops._resolve_header_spec(
        tmp_path, "missing.h", languages.C
    )
    assert resolved is languages.C


def test_extract_misses_below_parallel_min_never_touches_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sequential path (the default for a small miss list) must not
    construct a pool at all -- unchanged baseline behavior."""

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("pool should not be constructed")

    monkeypatch.setattr(repo_ops, "ProcessPoolExecutor", _boom)
    root = FIXTURES / "python"
    misses = ["main.py", "util.py"]

    result = repo_ops._extract_misses(root, misses, workers=4)

    assert set(result) == set(misses)


# --- provenance: standing ambiguous-rate stamp ----------------------------


def test_map_run_stamps_ambiguous_rate_into_provenance(
    make_mapped_repo: RepoFactory,
) -> None:
    """End-to-end ``dekko map`` stamps ``provenance.ambiguous_rate`` /
    ``ambiguous_sites`` at write time, and ``load_provenance()`` -- the
    cheap sidecar-only path ``dekko doctor`` uses -- surfaces both
    without needing a full ``load_map()``.
    """
    files = {
        "a.py": "def target() -> int:\n    return 1\n",
        "b.py": "def target() -> int:\n    return 2\n",
        "c.py": "def caller() -> int:\n    return target()\n",
    }
    root = make_mapped_repo(files)

    doc = json.loads((root / ".dekko" / "map.json").read_text())
    prov = doc["provenance"]
    assert prov["ambiguous_sites"] == 1
    assert prov["ambiguous_rate"] == 1.0

    loaded = mapfile.load_provenance(root)
    assert loaded is not None
    assert loaded["ambiguous_sites"] == 1
    assert loaded["ambiguous_rate"] == 1.0


# --- follow_symlinks threading --------------------------------------------


def test_map_repository_threads_follow_symlinks_to_discover(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real.py").write_text(
        "def f() -> int:\n    return 1\n"
    )
    (tmp_path / "src" / "alias.py").symlink_to(tmp_path / "src" / "real.py")

    files, skipped = repo_ops.map_repository(
        tmp_path,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    assert {fm.path for fm in files} == {"src/real.py"}
    assert dict(skipped)["src/alias.py"] == "symlink"

    files, skipped = repo_ops.map_repository(
        tmp_path,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
        follow_symlinks=True,
    )
    assert {fm.path for fm in files} == {"src/real.py", "src/alias.py"}
    assert "src/alias.py" not in dict(skipped)


# --- load_or_regen says so before a long regen ------------------------


def test_regen_of_a_large_stale_map_is_announced(
    make_mapped_repo: RepoFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """On a big repo an auto-regen is a multi-second silence that looks
    like a hang, so it gets a note before it starts."""
    monkeypatch.setattr(repo_ops, "_REGEN_DISCLOSURE_THRESHOLD", 1)
    root = make_mapped_repo({"a.py": "def f() -> int:\n    return 1\n"})
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")
    capsys.readouterr()

    index, code = repo_ops.load_or_regen(root, no_regen=False)

    assert index is not None and code == 0
    assert (
        "note: map is stale; regenerating 1 mapped file before answering"
        in capsys.readouterr().err
    )


def test_regen_of_a_small_stale_map_stays_quiet(
    make_mapped_repo: RepoFactory, capsys: pytest.CaptureFixture
) -> None:
    root = make_mapped_repo({"a.py": "def f() -> int:\n    return 1\n"})
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")
    capsys.readouterr()

    repo_ops.load_or_regen(root, no_regen=False)

    assert "regenerating" not in capsys.readouterr().err


def test_a_slow_stale_regen_reports_its_time(
    make_mapped_repo: RepoFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A regen below the announce cut can still stall a read for
    seconds, so a slow one says how long it took once it's done."""
    monkeypatch.setattr(repo_ops, "_REGEN_TIME_NOTE_SECONDS", 0.0)
    root = make_mapped_repo({"a.py": "def f() -> int:\n    return 1\n"})
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")
    capsys.readouterr()

    index, code = repo_ops.load_or_regen(root, no_regen=False)

    assert index is not None and code == 0
    err = capsys.readouterr().err
    assert "note: the stale map took " in err and "s to regenerate" in err


def test_a_fresh_map_read_reports_no_regen_time(
    make_mapped_repo: RepoFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setattr(repo_ops, "_REGEN_TIME_NOTE_SECONDS", 0.0)
    root = make_mapped_repo({"a.py": "def f() -> int:\n    return 1\n"})
    capsys.readouterr()

    repo_ops.load_or_regen(root, no_regen=False)

    assert "to regenerate" not in capsys.readouterr().err


def test_building_a_missing_map_is_announced(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A first build is a cold map at any size (minutes on the largest
    repos), and happens once, so it's always announced."""
    (tmp_path / "a.py").write_text("def f() -> int:\n    return 1\n")

    index, code = repo_ops.load_or_regen(tmp_path, no_regen=False)

    assert index is not None and code == 0
    assert "note: no usable map" in capsys.readouterr().err


# ---------------------------------------------------------------------
# load_current_side: judge the map from its provenance sidecar, parse
# map.json only when it is fresh.
# ---------------------------------------------------------------------


_SIDE_SRC = {"a.py": "def f() -> int:\n    return 1\n"}


def _refuse_load_map(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(root: Path) -> None:
        raise AssertionError("load_map must not run on a stale map")

    monkeypatch.setattr(mapfile, "load_map", refuse)


def test_load_current_side_loads_a_fresh_map(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(_SIDE_SRC)

    side = repo_ops.load_current_side(root)

    assert side.fresh
    assert side.index is not None
    assert "a.py" in side.index.symbols_by_path
    assert side.provenance["files"]


def test_load_current_side_never_parses_a_stale_map(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsing map.json only to reject it cost 5.7 s per stale call on
    tensorflow; the sidecar answers the freshness question alone."""
    root = make_mapped_repo(_SIDE_SRC)
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")
    _refuse_load_map(monkeypatch)

    side = repo_ops.load_current_side(root)

    assert not side.fresh
    assert side.index is None
    assert side.freshness is not None
    assert side.freshness.changed == ["a.py"]
    assert side.provenance["files"]


def test_load_current_side_falls_back_without_a_sidecar(
    make_mapped_repo: RepoFactory,
) -> None:
    """An older map (or a partial write) has no usable sidecar: parse
    map.json once and judge the index instead."""
    root = make_mapped_repo(_SIDE_SRC)
    (root / ".dekko" / "provenance.json").unlink()
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")

    side = repo_ops.load_current_side(root)

    assert not side.fresh
    assert side.index is None
    assert side.freshness is not None
    assert side.freshness.changed == ["a.py"]
    assert side.provenance["files"]


def test_load_current_side_without_a_map(tmp_path: Path) -> None:
    side = repo_ops.load_current_side(tmp_path)

    assert not side.fresh
    assert side.index is None
    assert side.provenance == {}
    assert side.freshness is None


def test_load_current_side_takes_a_daemon_cache_hit(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_mapped_repo(_SIDE_SRC)
    warm = mapfile.load_map(root)
    assert warm is not None
    _refuse_load_map(monkeypatch)
    monkeypatch.setattr(repo_ops, "_daemon_cache_get", lambda r: warm)
    monkeypatch.setattr(repo_ops, "_daemon_cache_put", None)

    side = repo_ops.load_current_side(root)

    assert side.fresh
    assert side.index is warm


def test_load_current_side_warms_the_daemon_cache_only_when_fresh(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_mapped_repo(_SIDE_SRC)
    put: list[object] = []
    monkeypatch.setattr(repo_ops, "_daemon_cache_get", lambda r: None)
    monkeypatch.setattr(
        repo_ops, "_daemon_cache_put", lambda r, i: put.append(i)
    )

    repo_ops.load_current_side(root)
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")
    repo_ops.load_current_side(root)

    assert len(put) == 1


def test_current_side_from_index_drops_a_stale_index(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(_SIDE_SRC)
    index = mapfile.load_map(root)
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")

    side = repo_ops.current_side_from_index(root, index)

    assert not side.fresh
    assert side.index is None
    assert side.provenance["files"]


# --- a stale read parses map.json once --------------------------------
#
# A read on a stale map used to parse map.json three times: once to
# learn it was stale, once in ``regen_map`` for four provenance fields,
# once for the map it just wrote. The first two now read the sidecar.

_STALE_SRC = {"a.py": "def f() -> int:\n    return 1\n"}


def _count_loads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    real = mapfile.load_map

    def counting(root: Path, *args: object, **kwargs: object) -> object:
        calls.append(root)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(mapfile, "load_map", counting)
    return calls


def _edit(root: Path) -> None:
    (root / "a.py").write_text("def f() -> int:\n    return 2\n")


def test_stale_map_with_a_sidecar_parses_map_json_once(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    _edit(root)
    calls = _count_loads(monkeypatch)

    index, code = repo_ops.load_or_regen(root, no_regen=False)

    assert code == 0
    assert index is not None
    assert mapfile.check_freshness(root, index).fresh
    assert len(calls) == 1


def test_stale_map_without_a_sidecar_still_regenerates(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    (root / ".dekko" / "provenance.json").unlink()
    _edit(root)

    index, code = repo_ops.load_or_regen(root, no_regen=False)

    assert code == 0
    assert index is not None
    assert mapfile.check_freshness(root, index).fresh


def test_a_desynced_sidecar_falls_back_to_parsing_the_map(
    make_mapped_repo: RepoFactory,
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    sidecar = root / ".dekko" / "provenance.json"
    doc = json.loads(sidecar.read_text())
    doc["map_stat"] = [0, 0]
    sidecar.write_text(json.dumps(doc))
    assert mapfile.load_sidecar_provenance(root) is None

    index, code = repo_ops.load_or_regen(root, no_regen=True)

    assert code == 0
    assert index is not None


def test_a_fresh_map_is_served_without_a_regen(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    calls = _count_loads(monkeypatch)

    index, code = repo_ops.load_or_regen(root, no_regen=True)

    assert (code, len(calls)) == (0, 1)
    assert index is not None


def test_regen_map_keeps_the_recorded_subpath_and_excludes(
    make_mapped_repo: RepoFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    sidecar = root / ".dekko" / "provenance.json"
    doc = json.loads(sidecar.read_text())
    doc["provenance"]["subpath"] = "pkg"
    doc["provenance"]["excludes"] = ["*_gen.py"]
    sidecar.write_text(json.dumps(doc))
    seen: dict[str, object] = {}

    def fake_run_map(args: object, **_kwargs: object) -> int:
        seen["subpath"] = args.subpath
        seen["exclude"] = args.exclude
        return 0

    monkeypatch.setattr(repo_ops, "run_map", fake_run_map)
    calls = _count_loads(monkeypatch)

    assert repo_ops.regen_map(root) == 0
    assert seen == {"subpath": "pkg", "exclude": ["*_gen.py"]}
    assert calls == []


def test_outdated_process_still_serves_the_old_map_when_regen_fails(
    make_mapped_repo: RepoFactory,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    root = make_mapped_repo(_STALE_SRC)
    map_path = root / ".dekko" / "map.json"
    doc = json.loads(map_path.read_text())
    doc["provenance"]["spec_hash"] = "deadbeef"
    map_path.write_text(json.dumps(doc))
    mapfile.write_provenance_sidecar(root, doc["provenance"])
    assert mapfile.load_sidecar_provenance(root) is not None
    selfcheck.mark_long_lived()
    monkeypatch.setattr(
        selfcheck,
        "_ask_child",
        lambda: (selfcheck.loaded_version(), "deadbeef"),
    )
    monkeypatch.setattr(repo_ops, "_locked_regen", lambda _root: (None, 9))
    _edit(root)

    index, code = repo_ops.load_or_regen(root, no_regen=False)

    assert code == 0
    assert index is not None
    assert "serving the existing map" in capsys.readouterr().err


def test_map_output_dir_leaves_the_tree_untouched(tmp_path: Path) -> None:
    from dekko.integrations import cli

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text(
        "def f():\n    return g()\n\n\ndef g():\n    pass\n"
    )
    out = tmp_path / "out"
    assert cli.main(["map", str(root), "--output", f"{out}/", "--quiet"]) == 0
    # The doc parse cache follows map.json; nothing lands in the tree.
    assert sorted(p.name for p in out.iterdir()) == [
        "MAP.md",
        "map.json",
        "parsed-docs.json",
    ]
    assert not (root / ".dekko").exists()


def test_map_output_dir_is_written_when_the_tree_map_is_fresh(
    tmp_path: Path,
) -> None:
    from dekko.integrations import cli

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def f():\n    pass\n")
    assert cli.main(["map", str(root), "--quiet"]) == 0
    before = {
        p.name: p.stat().st_mtime_ns for p in (root / ".dekko").iterdir()
    }

    out = tmp_path / "out"
    assert cli.main(["map", str(root), "--output", f"{out}/", "--quiet"]) == 0

    assert (out / "map.json").is_file()
    after = {p.name: p.stat().st_mtime_ns for p in (root / ".dekko").iterdir()}
    assert after == before
