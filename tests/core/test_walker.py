"""File discovery tests."""

import subprocess
from pathlib import Path

import pytest

from dekko.core.walker import (
    discover,
    discover_docs,
    find_config_files,
    git_owns,
)


def _touch(path: Path, content: str = "x = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 as dekko writes it: a MAP.md heading holds a non-ASCII dash,
    # which Windows' default encoding would turn into other bytes.
    path.write_text(content, encoding="utf-8")


def test_discover_filters(tmp_path: Path) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "core.rs")
    _touch(tmp_path / "node_modules" / "pkg" / "x.py")
    _touch(tmp_path / "notes.txt")
    _touch(tmp_path / "gen" / "schema_pb2.py")
    _touch(tmp_path / "big.py", "x = 1\n" * 100)

    files, skipped = discover(tmp_path, max_file_size=50)
    assert files == ["src/app.py", "src/core.rs"]
    reasons = dict(skipped)
    assert reasons["gen/schema_pb2.py"] == "generated"
    assert reasons["big.py"] == "too large"


def test_discover_reports_known_unsupported_language(tmp_path: Path) -> None:
    # .astro has no parser at all (not even a Tier-2 attempt): unlike
    # ordinary non-code files (notes.txt), it must be surfaced in
    # ``skipped`` rather than silently dropped, so a caller can warn
    # that map coverage is incomplete (on one real repo a whole Astro
    # site was mapped with zero warning).
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "Card.astro", "---\nconst x = 1;\n---\n")
    _touch(tmp_path / "notes.txt")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert reasons["src/Card.astro"] == "no parser (astro)"
    assert "notes.txt" not in reasons


def test_discover_reports_build_scripts_and_groovy_apart(
    tmp_path: Path,
) -> None:
    # A Gradle script and a Groovy source file are both recognized and
    # both skipped, under different reasons: one is configuration dekko
    # leaves out by design, the other a language with no usable parser.
    _touch(tmp_path / "src" / "App.java", "class App {}\n")
    _touch(tmp_path / "build.gradle", 'plugins { id "java" }\n')
    _touch(tmp_path / "sub" / "settings.gradle", "include 'a'\n")
    _touch(tmp_path / "src" / "AppSpec.groovy", "class AppSpec {}\n")
    _touch(tmp_path / "build.gradle.kts", "val x = 1\n")

    files, skipped = discover(tmp_path)
    assert files == ["build.gradle.kts", "src/App.java"]
    assert dict(skipped) == {
        "build.gradle": "build script (gradle)",
        "sub/settings.gradle": "build script (gradle)",
        "src/AppSpec.groovy": "no parser (groovy)",
    }


def test_discover_build_script_respects_excludes(tmp_path: Path) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "build.gradle", 'plugins { id "java" }\n')

    _, skipped = discover(tmp_path, excludes=("*.gradle",))
    assert dict(skipped)["build.gradle"] == "excluded"


def test_discover_unsupported_language_respects_subpath(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "other" / "Card.astro", "---\n---\n")

    files, skipped = discover(tmp_path, subpath="src")
    assert files == ["src/app.py"]
    assert not any(path == "other/Card.astro" for path, _ in skipped)


def test_discover_unsupported_language_respects_excludes(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "Card.astro", "---\n---\n")

    files, skipped = discover(tmp_path, excludes=("*.astro",))
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert reasons["src/Card.astro"] == "excluded"


def test_discover_subpath_and_excludes(tmp_path: Path) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "skip_me.py")
    _touch(tmp_path / "other" / "b.py")

    files, skipped = discover(
        tmp_path,
        subpath="src",
        excludes=("skip_*.py",),
    )
    assert files == ["src/app.py"]
    assert ("src/skip_me.py", "excluded") in skipped


def _write_dekkoignore(root: Path, text: str) -> None:
    ignore_dir = root / ".dekko"
    ignore_dir.mkdir(parents=True, exist_ok=True)
    (ignore_dir / ".dekkoignore").write_text(text)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True
    )


def _init_git_repo(root: Path) -> None:
    _git(root, "init", "-q")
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
        "base",
    )


def test_discover_dekkoignore_present_uses_ignored_reason(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "widget.astro", "---\n---\n")
    _write_dekkoignore(tmp_path, "*.astro\n")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert reasons["src/widget.astro"] == "ignored"
    assert reasons["src/widget.astro"] != "excluded"


def test_discover_no_dekkoignore_unchanged_behavior(tmp_path: Path) -> None:
    # Regression guard: no .dekko/.dekkoignore present at all — the new
    # code path must be a no-op.
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "core.rs")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py", "src/core.rs"]
    assert skipped == []


@pytest.mark.parametrize("pattern", ["gen/", "gen/*"])
def test_discover_dekkoignore_directory_patterns_prune_nested(
    tmp_path: Path, pattern: str
) -> None:
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "gen" / "out.py")
    _touch(tmp_path / "gen" / "sub" / "nested.py")
    _write_dekkoignore(tmp_path, pattern + "\n")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert reasons["gen/out.py"] == "ignored"
    assert reasons["gen/sub/nested.py"] == "ignored"


def test_exclude_vs_dekkoignore_diverge_on_extension_filtered_dirs(
    tmp_path: Path,
) -> None:
    # Pins the documented fnmatch/gitwildmatch divergence: a bare
    # --exclude 'gen/*.py' reaches into a nested file today (fnmatch
    # is not slash-aware), but the identical string written to
    # .dekkoignore and parsed with gitwildmatch only prunes the direct
    # child, not the nested file — because the wildcard doesn't also
    # match (and thus prune) the intermediate subdirectory.
    _touch(tmp_path / "gen" / "out.py")
    _touch(tmp_path / "gen" / "sub" / "nested.py")

    files, skipped = discover(tmp_path, excludes=("gen/*.py",))
    reasons = dict(skipped)
    assert reasons["gen/out.py"] == "excluded"
    assert reasons["gen/sub/nested.py"] == "excluded"

    _write_dekkoignore(tmp_path, "gen/*.py\n")
    files, skipped = discover(tmp_path)
    reasons = dict(skipped)
    assert reasons["gen/out.py"] == "ignored"
    assert "gen/sub/nested.py" not in reasons
    assert files == ["gen/sub/nested.py"]


def test_discover_dekkoignore_negation(tmp_path: Path) -> None:
    _touch(tmp_path / "gen" / "out.py")
    _touch(tmp_path / "gen" / "keep.py")
    _write_dekkoignore(tmp_path, "gen/*\n!gen/keep.py\n")

    files, skipped = discover(tmp_path)
    assert files == ["gen/keep.py"]
    reasons = dict(skipped)
    assert reasons["gen/out.py"] == "ignored"


def test_discover_dekkoignore_parity_git_and_walk(tmp_path: Path) -> None:
    # The .dekkoignore filter must apply identically whether discovery
    # went through `git ls-files` or the manual os.walk fallback — the
    # one thing this design guarantees isn't asymmetric between the two
    # candidate sources (unlike the root .gitignore handling).
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "src" / "widget.astro", "---\n---\n")
    _write_dekkoignore(tmp_path, "*.astro\n")

    files_no_git, skipped_no_git = discover(tmp_path)

    _init_git_repo(tmp_path)
    files_git, skipped_git = discover(tmp_path)

    assert files_no_git == files_git == ["src/app.py"]
    assert dict(skipped_no_git)["src/widget.astro"] == "ignored"
    assert dict(skipped_git)["src/widget.astro"] == "ignored"


def test_discover_vendored_dir_reason_parity_git_and_walk(
    tmp_path: Path,
) -> None:
    # Regression guard: the manual os.walk fallback (used when there's
    # no .git/) must not prune vendored dirs out of the walk before
    # _classify ever sees them — that would silently reintroduce the
    # "no signal at all" gap for any non-git checkout, defeating the
    # whole point of the vendored-dir coverage note.
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "third_party" / "xla" / "lib.py")

    files_no_git, skipped_no_git = discover(tmp_path)
    assert files_no_git == ["src/app.py"]
    assert (
        dict(skipped_no_git)["third_party/xla/lib.py"]
        == "vendored (third_party)"
    )

    _init_git_repo(tmp_path)
    files_git, skipped_git = discover(tmp_path)
    assert files_git == ["src/app.py"]
    assert (
        dict(skipped_git)["third_party/xla/lib.py"] == "vendored (third_party)"
    )


def test_discover_reports_vendored_directory_with_reason(
    tmp_path: Path,
) -> None:
    # A default-excluded dir that occasionally holds
    # first-party code (tensorflow's third_party/xla is the motivating
    # case) must be recorded with a distinguishable reason, not
    # silently dropped like a VCS/cache dir.
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / "third_party" / "xla" / "lib.py")
    _touch(tmp_path / "vendor" / "pkg" / "mod.go", "package pkg\n")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert reasons["third_party/xla/lib.py"] == "vendored (third_party)"
    assert reasons["vendor/pkg/mod.go"] == "vendored (vendor)"


def test_discover_java_package_named_build_is_not_vendored(
    tmp_path: Path,
) -> None:
    # Regression guard for a spring-boot shape: JVM
    # package-naming conventions can legitimately produce a directory
    # literally named "build" beneath a src/main/java source root
    # (Spring Boot's own org.springframework.boot.build package lives
    # at buildSrc/src/main/java/.../build/...). That must be mapped as
    # ordinary first-party source, not silently dropped as vendored
    # build output.
    java_src = (
        "package org.springframework.boot.build;\n\n"
        "public class BuildProperties {\n"
        "    public void run() {}\n"
        "}\n"
    )
    _touch(
        tmp_path
        / "buildSrc"
        / "src"
        / "main"
        / "java"
        / "org"
        / "springframework"
        / "boot"
        / "build"
        / "BuildProperties.java",
        java_src,
    )
    # A genuine Gradle build-output dir must still be excluded, even in
    # the same repo — only the src/main|test/<lang> subtree is exempt.
    _touch(tmp_path / "buildSrc" / "build" / "classes" / "Foo.class")

    files, skipped = discover(tmp_path)
    assert files == [
        "buildSrc/src/main/java/org/springframework/boot/build/"
        "BuildProperties.java"
    ]
    reasons = dict(skipped)
    assert reasons["buildSrc/build/classes/Foo.class"] == "vendored (build)"


def test_discover_noise_dirs_stay_silent_not_vendored(
    tmp_path: Path,
) -> None:
    # VCS metadata / tool caches are genuinely never worth a coverage
    # note (a warning about .git/ would be pure noise) — distinct from
    # the vendored-dir case above, which does get recorded.
    _touch(tmp_path / "src" / "app.py")
    _touch(tmp_path / ".git" / "objects" / "pack.py")
    _touch(tmp_path / "__pycache__" / "app.cpython-311.pyc.py")

    files, skipped = discover(tmp_path)
    assert files == ["src/app.py"]
    reasons = dict(skipped)
    assert ".git/objects/pack.py" not in reasons
    assert "__pycache__/app.cpython-311.pyc.py" not in reasons


def test_discover_flags_minified_content_without_min_filename(
    tmp_path: Path,
) -> None:
    # zed's junk suggestions came from a vendored
    # book.js/highlight.js bundle with no ".min." filename convention
    # — filename-pattern matching alone misses it, so a content-based
    # average-line-length heuristic must catch it.
    _touch(tmp_path / "src" / "app.py")
    minified = "x" * 5000 + "\n"
    _touch(tmp_path / "docs" / "theme" / "book.js", minified * 5)
    normal_long_lines = "\n".join(f"const line_{i} = {i};" for i in range(60))
    _touch(tmp_path / "src" / "generated_but_normal.js", normal_long_lines)

    files, skipped = discover(tmp_path)
    assert "src/app.py" in files
    assert "src/generated_but_normal.js" in files
    reasons = dict(skipped)
    assert reasons["docs/theme/book.js"] == "generated"


def test_discover_minified_check_ignores_unreadable_file(
    tmp_path: Path,
) -> None:
    # A file that can't be read for the heuristic (e.g. removed
    # between stat and read, or binary content that still passes
    # every other gate) must fail safe: never override another gate's
    # verdict by raising, only ever add a skip when the check succeeds.
    path = tmp_path / "weird.py"
    path.write_bytes(b"\xff\xfe" * 10)

    files, _skipped = discover(tmp_path)
    # Short garbled content decodes fine under errors="replace" and
    # falls well under the average-line-length threshold, so the file
    # still maps — the point of this test is that discover() never
    # raises on it.
    assert files == ["weird.py"]


# ---------------------------------------------------------------------
# symlinked files (phantom duplicate symbols)


def test_discover_skips_tree_sitter_query_files_with_their_reason(
    tmp_path: Path,
) -> None:
    # tree-sitter names its query files ``.scm``. Read as Scheme, every
    # pattern in one is a call to ``identifier`` or ``comment``.
    _touch(
        tmp_path / "queries" / "highlights.scm",
        '(identifier) @variable\n(comment)+ @comment\n["if" "else"] @kw\n',
    )
    _touch(
        tmp_path / "queries" / "injections.scm",
        '((comment) @injection.content\n (#set! injection.language "x"))\n',
    )
    _touch(tmp_path / "lib" / "shapes.scm", "(define (area r) (* r r))\n")

    files, skipped = discover(tmp_path)
    assert files == ["lib/shapes.scm"]
    assert dict(skipped) == {
        "queries/highlights.scm": "tree-sitter query",
        "queries/injections.scm": "tree-sitter query",
    }


def test_discover_keeps_scheme_that_only_looks_like_a_query(
    tmp_path: Path,
) -> None:
    # A capture-shaped string inside real Scheme: the ``define`` wins.
    _touch(
        tmp_path / "gen.scm",
        '(define (emit)\n  (display "(identifier) @name"))\n',
    )
    # No capture at all: a script of top-level calls is still Scheme.
    _touch(tmp_path / "run.scm", '(display "hello")\n(newline)\n')
    # Only ``.scm`` is ever a query file.
    _touch(tmp_path / "notes.rkt", '(list "a") @b\n')

    files, skipped = discover(tmp_path)
    assert files == ["gen.scm", "notes.rkt", "run.scm"]
    assert skipped == []


def test_discover_skips_symlinked_file_by_default(tmp_path: Path) -> None:
    _touch(tmp_path / "src" / "real.py")
    (tmp_path / "src" / "alias.py").symlink_to(tmp_path / "src" / "real.py")

    files, skipped = discover(tmp_path)
    assert files == ["src/real.py"]
    assert dict(skipped)["src/alias.py"] == "symlink"


def test_discover_symlink_in_vendored_dir_keeps_vendored_reason(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "real.py")
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "alias.py").symlink_to(tmp_path / "src" / "real.py")

    files, skipped = discover(tmp_path)
    assert files == ["src/real.py"]
    assert dict(skipped)["vendor/alias.py"] == "vendored (vendor)"


def test_discover_skips_broken_symlink_with_symlink_reason(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "dangling.py").symlink_to(tmp_path / "src" / "gone.py")

    files, skipped = discover(tmp_path)
    assert files == []
    assert dict(skipped)["src/dangling.py"] == "symlink"


def test_discover_follow_symlinks_restores_indexing_walk_fallback(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "real.py")
    (tmp_path / "src" / "alias.py").symlink_to(tmp_path / "src" / "real.py")

    files, skipped = discover(tmp_path, follow_symlinks=True)
    assert files == ["src/alias.py", "src/real.py"]
    assert "src/alias.py" not in dict(skipped)


def test_discover_follow_symlinks_restores_indexing_git(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "src" / "real.py")
    (tmp_path / "src" / "alias.py").symlink_to(tmp_path / "src" / "real.py")
    _init_git_repo(tmp_path)

    files, skipped = discover(tmp_path, follow_symlinks=True)
    assert files == ["src/alias.py", "src/real.py"]
    assert "src/alias.py" not in dict(skipped)


# ---------------------------------------------------------------------
# find_config_files (tsconfig/jsconfig path-alias resolution)


def test_find_config_files_discovers_monorepo_configs_not_vendored(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / "tsconfig.json", "{}")
    _touch(tmp_path / "packages" / "foo" / "tsconfig.json", "{}")
    _touch(tmp_path / "packages" / "foo" / "jsconfig.json", "{}")
    _touch(tmp_path / "node_modules" / "pkg" / "tsconfig.json", "{}")
    # Non-canonical basenames aren't discovered in v1.
    _touch(tmp_path / "tsconfig.build.json", "{}")

    found = find_config_files(
        tmp_path, frozenset({"tsconfig.json", "jsconfig.json"})
    )
    assert found == [
        "packages/foo/jsconfig.json",
        "packages/foo/tsconfig.json",
        "tsconfig.json",
    ]


def test_find_config_files_no_matches_returns_empty(tmp_path: Path) -> None:
    _touch(tmp_path / "src" / "app.py")

    found = find_config_files(
        tmp_path, frozenset({"tsconfig.json", "jsconfig.json"})
    )
    assert found == []


def test_discover_docs_finds_markdown_and_rst(tmp_path: Path) -> None:
    for name in ("README.md", "docs/guide.MD", "docs/page.mdx", "a.rst"):
        _touch(tmp_path / name, "# Title\n")
    _touch(tmp_path / "notes.txt", "plain\n")
    _touch(tmp_path / "app.py")

    assert discover_docs(tmp_path) == [
        "README.md",
        "a.rst",
        "docs/guide.MD",
        "docs/page.mdx",
    ]


def test_discover_docs_uses_the_code_path_rules(tmp_path: Path) -> None:
    _touch(tmp_path / "README.md", "# Top\n")
    _touch(tmp_path / "node_modules/pkg/README.md", "# Vendored\n")
    _touch(tmp_path / ".venv/lib/README.md", "# Noise\n")
    _touch(tmp_path / "drafts/plan.md", "# Excluded\n")
    _touch(tmp_path / "private/secret.md", "# Ignored\n")
    _write_dekkoignore(tmp_path, "private/\n")

    found = discover_docs(tmp_path, excludes=("drafts/*",))

    assert found == ["README.md"]


def test_discover_docs_honors_subpath_and_size_cap(tmp_path: Path) -> None:
    _touch(tmp_path / "docs/small.md", "# Small\n")
    _touch(tmp_path / "docs/big.md", "# Big\n" + "x" * 2000)
    _touch(tmp_path / "other/out.md", "# Out\n")

    found = discover_docs(tmp_path, subpath="docs", max_file_size=1000)

    assert found == ["docs/small.md"]


def test_discover_docs_skips_symlinks_unless_followed(tmp_path: Path) -> None:
    _touch(tmp_path / "real.md", "# Real\n")
    (tmp_path / "link.md").symlink_to(tmp_path / "real.md")

    assert discover_docs(tmp_path) == ["real.md"]
    assert discover_docs(tmp_path, follow_symlinks=True) == [
        "link.md",
        "real.md",
    ]


def test_discover_ignores_docs(tmp_path: Path) -> None:
    _touch(tmp_path / "README.md", "# Title\n")
    _touch(tmp_path / "app.py")

    assert discover(tmp_path) == (["app.py"], [])


def test_discover_docs_skips_dekkos_own_map_pages(tmp_path: Path) -> None:
    _touch(tmp_path / "README.md", "# Top\n")
    _touch(tmp_path / ".dekko/MAP.md", "# Map\n")
    _touch(tmp_path / ".dekko/map/src.md", "# Page\n")

    assert discover_docs(tmp_path) == ["README.md"]


def test_discover_docs_skips_maps_written_elsewhere(tmp_path: Path) -> None:
    _touch(tmp_path / "docs/guide.md", "# Guide\n")
    _touch(tmp_path / "docs/MAP.md", "# Code Map — repo\n\nGenerated.\n")
    _touch(tmp_path / "docs/map/src.md", "# `src/`\n")
    _touch(tmp_path / "pkg/.dekko/MAP.md", "# Code Map — pkg\n")
    _touch(tmp_path / "notes/MAP.md", "# Treasure map\n")

    assert discover_docs(tmp_path) == ["docs/guide.md", "notes/MAP.md"]


def test_a_folder_its_parent_repo_ignores_is_walked(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("sub/\n")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.py").write_text("def f():\n    pass\n")
    files, _ = discover(sub)
    assert files == ["a.py"]


def test_the_walk_skips_dekkos_own_output(tmp_path: Path) -> None:
    # No git here, so the filesystem walk lists the files.
    _touch(tmp_path / "a.py")
    _touch(tmp_path / ".dekko/MAP.md", "# Code Map — repo\n" + "x" * 200)
    _touch(tmp_path / ".dekko/map/src.md", "# `src/`\n" + "x" * 200)

    assert discover(tmp_path, max_file_size=100) == (["a.py"], [])


def test_git_owns_only_folders_a_readable_repo_tracks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    _touch(repo / "pkg" / "a.py")
    _touch(repo / ".gitignore", "ignored/\n")
    (repo / "ignored" / ".git").mkdir(parents=True)
    _git(repo, "init", "-q")

    assert git_owns(repo)
    assert git_owns(repo / "pkg")
    assert not git_owns(outside)
    # An empty `.git` is no repository, so git answers for the parent,
    # which ignores the folder.
    assert not git_owns(repo / "ignored")
