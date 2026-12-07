"""dekko: programmatically map a repository into MAP.md/map.json.

Walks the repo, parses every supported source file with tree-sitter,
extracts functions/parameters/types, resolves call relationships, and
writes a human-readable MAP.md plus a machine-readable map.json.
"""

import argparse
import dataclasses
import difflib
import errno
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from importlib.metadata import version as _pkg_version
from importlib.resources import files as _pkg_files
from pathlib import Path
from typing import Any

from dekko import repo_ops
from dekko.analysis import affected
from dekko.analysis import ambiguous
from dekko.storage import cache as cache_mod
from dekko.integrations import policy_md as policy_md_mod
from dekko.integrations import cline as cline_mod
from dekko.integrations import cursor as cursor_mod
from dekko.analysis import contextpack
from dekko.daemon import daemon as daemon_mod
from dekko.analysis import deps
from dekko.analysis import diff
from dekko.integrations import doctor as doctor_mod
from dekko.render import export
from dekko.integrations import hooks as hooks_mod
from dekko.storage import ledger as ledger_mod
from dekko.render import mapfile
from dekko.storage import notes as notes_mod
from dekko.integrations import orient as orient_mod
from dekko.analysis import outline as outline_mod
from dekko.core import languages
from dekko.analysis import query
from dekko.analysis import relevance
from dekko.analysis import sanity as sanity_mod
from dekko.render import render_html
from dekko.render import render_lean
from dekko.render import render_md
from dekko.analysis import search
from dekko.integrations import server
from dekko.analysis import stats
from dekko.analysis import communities
from dekko.analysis import summary
from dekko.core.model import Symbol
from dekko.analysis import trace
from dekko.analysis import docs as docs_mod
from dekko.analysis import unused
from dekko.core import tier2, walker
from dekko.analysis import workset as workset_mod


SUBCOMMANDS = (
    "map",
    "query",
    "outline",
    "lean",
    "context",
    "trace",
    "diff",
    "affected",
    "workset",
    "search",
    "status",
    "doctor",
    "sanity",
    "ledger",
    "install",
    "uninstall",
    "hooks",
    "daemon",
    "serve",
    "unused",
    "docs",
    "stats",
    "ambiguous",
    "summary",
    "communities",
    "orient",
    "note",
    "export",
    "deps",
)

# Every language a map can hold, Tier 1 and Tier 2, from the registries
# (not hardcoded) so a new grammar is a valid --lang value with no CLI
# change.
_QUERY_LANGS = frozenset(languages.SPEC_BY_NAME) | frozenset(tier2.TIER2_SPECS)


def _lang_name(value: str) -> str:
    """Parse ``query --lang``: any language a map can hold.

    Not argparse ``choices``: the full list is fifty-odd names, too long
    for ``--help`` and the usage line, so it is printed only on a miss.

    Args:
        value: The raw command-line value.

    Returns:
        The language name.

    Raises:
        argparse.ArgumentTypeError: For a name no grammar uses.
    """
    if value in _QUERY_LANGS:
        return value
    raise argparse.ArgumentTypeError(
        f"unknown language {value!r} (one of: "
        f"{', '.join(sorted(_QUERY_LANGS))})"
    )


class _DeprecatedScopeAction(argparse.Action):
    """``--scope``: a deprecated, hidden alias for ``--granularity``.

    Sets the shared ``scope`` destination exactly like the primary
    flag and prints a one-line stderr notice at parse time. A parse-
    time action (rather than a ``sys.argv`` scan in ``run_export``) is
    used because ``main`` threads an explicit ``argv`` list through
    the parser rather than always reading ``sys.argv`` (see its
    ``--no-daemon`` handling), so a raw ``sys.argv`` check would miss
    both direct ``main(argv)`` callers and tests.
    """

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        print(
            "dekko: --scope is deprecated, use --granularity "
            "instead (still works, will be removed in a future "
            "release)",
            file=sys.stderr,
        )


def build_legacy_parser() -> argparse.ArgumentParser:
    """Construct the legacy flag-based parser (v0.2 aliases)."""
    parser = argparse.ArgumentParser(
        prog="dekko",
        description="Generate MAP.md and map.json for a repository.",
    )
    parser.add_argument(
        "subpath",
        nargs="?",
        default=None,
        help="optional repo-relative subtree to map (with --map)",
    )
    parser.add_argument(
        "--map",
        dest="map_dir",
        nargs="?",
        const=".",
        default=None,
        metavar="DIR",
        help="map DIR (default: the current directory)",
    )
    parser.add_argument(
        "--claude-install",
        action="store_true",
        help="alias of 'dekko install claude'",
    )
    parser.add_argument(
        "--claude-uninstall",
        action="store_true",
        help="alias of 'dekko uninstall claude'",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with --claude-install/--claude-uninstall/--mcp-install/"
        "--mcp-uninstall, print the command(s) that would run instead "
        "of running them (alias of 'dekko install claude --dry-run')",
    )
    parser.add_argument(
        "--claude-md-install",
        action="store_true",
        help="alias of 'dekko install claude-md'",
    )
    parser.add_argument(
        "--claude-md-uninstall",
        action="store_true",
        help="alias of 'dekko uninstall claude-md'",
    )
    parser.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose CLAUDE.md to edit, with "
        "--claude-md-install/--claude-md-uninstall (default: cwd; "
        "alias of 'dekko install claude-md --root')",
    )
    parser.add_argument(
        "--mcp-install",
        action="store_true",
        help="alias of 'dekko install claude --mcp-only'",
    )
    parser.add_argument(
        "--mcp-uninstall",
        action="store_true",
        help="alias of 'dekko uninstall claude --mcp-only'",
    )
    parser.add_argument(
        "--cline-install",
        action="store_true",
        help="alias of 'dekko install cline'",
    )
    parser.add_argument(
        "--cline-uninstall",
        action="store_true",
        help="alias of 'dekko uninstall cline'",
    )
    parser.add_argument(
        "--cline-scope",
        choices=cline_mod.SCOPES,
        default="vscode",
        help="alias of 'dekko install cline --scope'",
    )
    parser.add_argument(
        "--cline-config",
        default=None,
        metavar="PATH",
        help="alias of 'dekko install cline --config'",
    )
    parser.add_argument(
        "--cline-force",
        action="store_true",
        help="alias of 'dekko install cline --force'",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"dekko {_pkg_version('dekko')}",
    )
    _add_map_options(parser)
    return parser


def _add_map_options(parser: argparse.ArgumentParser) -> None:
    """Attach the mapping output/filter options shared by both parsers."""
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="markdown output file, or a directory to receive "
        "MAP.md and map.json (default: a .dekko/ dir under the "
        "mapped directory). An explicit file path forces --shard "
        "never; a directory shards into <dir>/map/ when sharding "
        "applies",
    )
    parser.add_argument(
        "--shard",
        choices=render_md.SHARD_MODES,
        default="auto",
        help="split MAP.md into per-directory map/ pages: auto "
        "(shard large maps; the default), always, or never",
    )
    parser.add_argument(
        "--order",
        choices=render_md.ORDER_MODES,
        default="path",
        help="order file sections by path (default), name, or fan-in "
        "(most depended-on first; also orders symbols within a file)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        default=None,
        metavar="PATH",
        help="JSON output path (default: alongside the markdown)",
    )
    parser.add_argument(
        "--no-json", action="store_true", help="skip writing map.json"
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="extra glob pattern to skip (repeatable); also persisted to "
        ".dekko/.dekkoignore for future bare runs — note that patterns "
        "there are matched with gitignore (not fnmatch) semantics, so "
        "e.g. 'dir/*.py' stops matching nested files once persisted",
    )
    parser.add_argument(
        "--max-file-size",
        type=int,
        default=walker.DEFAULT_MAX_FILE_SIZE,
        metavar="BYTES",
        help="skip files larger than this (default: 1000000)",
    )
    parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="index symlinked source files under their own path instead "
        "of skipping them (default: skip, to avoid double-indexing the "
        "symlink target's symbols under two paths)",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="suppress the summary on stdout"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing full-repo map with a subpath-"
        "scoped one at the default .dekko/ location, instead of "
        "refusing (see the subpath-narrowing guard this bypasses)",
    )
    parser.add_argument(
        "--force-new-root",
        action="store_true",
        help="map DIR as its own independent repo root even though it "
        "is a subdirectory of an already-mapped repo, instead of "
        "refusing (see the orphan-root guard this bypasses — the "
        "one-positional-arg form 'dekko map SUBDIR' usually means "
        "'re-map just this subtree', which is 'dekko map ROOT SUBDIR')",
    )


def _add_read_options(
    parser: argparse.ArgumentParser,
    no_tests_note: str = "",
    *,
    no_tests: bool = True,
) -> None:
    """Attach the options shared by map-reading subcommands.

    Args:
        parser: The subcommand parser.
        no_tests_note: Appended to ``--no-tests``' help, for a
            subcommand whose default differs from its MCP counterpart.
        no_tests: Offer ``--no-tests``; off for a subcommand that
            leaves tests out by default.
    """
    parser.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    parser.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    if not no_tests:
        return
    parser.add_argument(
        "--no-tests",
        action="store_true",
        help="exclude test files' symbols and edges from results"
        + no_tests_note,
    )


def _add_task_option(parser: argparse.ArgumentParser) -> None:
    """Attach the ``--task`` relevance flag."""
    parser.add_argument(
        "--task",
        default=None,
        metavar="TEXT",
        help="rank output by relevance to this task description, blended "
        "with structural centrality and the working diff",
    )


def _token_budget(value: str) -> int:
    """``--budget`` values: a token count, where ``0`` means no cap.

    ``0`` stays an explicit ``0`` rather than becoming ``None``:
    ``None`` means "use this command's default" in several places
    (``context``'s pack budget, ``query``'s relation budget), and an
    explicit budget also lifts row-count defaults
    (``query.effective_limit``). ``textutil.fit_to_budget`` and the
    few direct comparisons read ``0`` as uncapped. On the commands
    with a default budget (``affected``, ``workset``, ``search``,
    ``summary``, ``orient``) it is the only way to ask for the whole
    result.

    Args:
        value: The raw command-line value.

    Returns:
        The budget; ``0`` for no cap.

    Raises:
        argparse.ArgumentTypeError: For a negative or non-integer value.
    """
    try:
        budget = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid token budget {value!r}: expected an integer"
        ) from None
    if budget < 0:
        raise argparse.ArgumentTypeError(
            f"invalid token budget {budget}: must be 0 (no cap) or more"
        )

    return budget


def _count_at_least(value: str, minimum: int) -> int:
    """Parse a count flag, rejecting non-integers and values below
    ``minimum``.

    A negative row count used to reach a ``rows[:limit]`` slice and
    drop rows off the end instead of capping anything.

    Args:
        value: The raw command-line value.
        minimum: The smallest accepted count.

    Returns:
        The count.

    Raises:
        argparse.ArgumentTypeError: For a non-integer value or one
            below ``minimum``.
    """
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid count {value!r}: expected an integer"
        ) from None
    if count < minimum:
        raise argparse.ArgumentTypeError(
            f"invalid count {count}: must be {minimum} or more"
        )

    return count


def _row_count(value: str) -> int:
    """``--limit``/``--top``/``--hops``/``--packs`` values: 0 or more.

    ``0`` is the counts-only call: the header and an "N of N omitted"
    footer, no rows.
    """
    return _count_at_least(value, 0)


def _stale_kinds(value: str) -> frozenset[str]:
    """``docs --kind``: a comma list of ``docs_mod.STALE_KINDS``."""
    kinds = search.parse_kinds(value) or frozenset()
    unknown = sorted(kinds - set(docs_mod.STALE_KINDS))
    if unknown or not kinds:
        raise argparse.ArgumentTypeError(
            f"invalid kind {', '.join(unknown) or value!r}: expected "
            f"{', '.join(docs_mod.STALE_KINDS)}"
        )

    return kinds


def _positive_count(value: str) -> int:
    """``trace --max-paths``: 1 or more, since zero paths answers no
    question and used to print a false "no call path"."""
    return _count_at_least(value, 1)


def build_subcommand_parser() -> argparse.ArgumentParser:
    """Construct the subcommand parser (map/query/context/status)."""
    parser = argparse.ArgumentParser(
        prog="dekko",
        description=("Generate and query MAP.md/map.json for a repository."),
        epilog=(
            "note: 'map' takes DIR positionally; every other command "
            "uses --root DIR\n"
            "\n"
            "legacy aliases:\n"
            "  dekko --map [DIR] [SUBPATH]    dekko map [DIR] [SUBPATH]\n"
            "  dekko --claude-install         dekko install claude\n"
            "  dekko --mcp-install            "
            "dekko install claude --mcp-only\n"
            "  dekko --cline-install          dekko install cline\n"
            "  dekko --claude-md-install      dekko install claude-md\n"
            "  (each --*-install has a --*-uninstall twin: "
            "dekko uninstall TARGET)\n"
            "  dekko --version"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(
        dest="command", required=True, metavar="COMMAND"
    )

    # Argument-parsing shape rubric -- pick deliberately when adding a new
    # subcommand rather than copying whichever neighbor you scrolled past
    # first:
    #
    #   A. Real `add_subparsers` verbs (note/hooks/daemon): use when
    #      the verbs genuinely take different arguments -- a single
    #      positional couldn't express "add TARGET TEXT" vs. "rm
    #      TARGET [INDEX]" without inventing a mini-language.
    #   B. Single bare positional, no verb (outline/context/sanity/
    #      trace/diff/affected/workset): use when the command has
    #      exactly one target concept and exactly one behavior --
    #      there's nothing to dispatch on, so there's no verb to place.
    #   C. `choices=`-constrained positional dispatching to N read-only
    #      views sharing one large flag surface (query only): use only
    #      when N is large enough (query: 14 actions) that N real
    #      subparsers would mean copying the shared flag block N times
    #      for zero behavior change. Not a pattern to reach for by
    #      default -- it costs discoverability (the dispatch value
    #      isn't a real subparser, so it won't tab-complete like one).
    #   D. Flag-selected optional views, no positional (deps/ambiguous/
    #      unused/stats): use when a command offers several mutually
    #      exclusive optional views with a sensible zero-flag default.
    #      If exactly one of those views is "look up this one target"
    #      (as `deps --file` is), give it a positional alias too --
    #      see `deps`'s `file_positional` for the pattern.
    #
    # This is documentation, not enforcement -- no linter checks "did
    # you pick the right shape."

    p_map = sub.add_parser("map", help="generate MAP.md and map.json")
    p_map.add_argument(
        "dir",
        nargs="?",
        default=".",
        metavar="DIR",
        help="directory to map (default: cwd)",
    )
    p_map.add_argument(
        "subpath",
        nargs="?",
        default=None,
        help="optional repo-relative subtree to map",
    )
    p_map.add_argument(
        "--if-stale",
        action="store_true",
        help="skip regeneration when the existing map is fresh",
    )
    p_map.add_argument(
        "--full",
        action="store_true",
        help="ignore the .dekko cache and re-parse every file",
    )
    p_map.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help="parallel extraction/resolution workers (0 = all cores, "
        "1 = sequential; default: 0)",
    )
    _add_map_options(p_map)
    p_map.set_defaults(func=_cmd_map)

    p_query = sub.add_parser("query", help="query the call graph")
    p_query.add_argument("action", choices=query.ACTIONS)
    p_query.add_argument(
        "target",
        nargs="?",
        default=None,
        help="symbol (name, Class.method, file.py:func), file path, or "
        "(for uses) an external base identifier, or (for type/"
        "supertypes/subtypes) a type/class/struct/interface name, or "
        "(for catches) a raised type name (e.g. ConfigError, "
        "ValueError), or (for env) a literal env-var name (e.g. "
        "DATABASE_URL); 'throws' takes a function/method symbol like "
        "callers/callees; 'cohesion' takes a file path like 'file'; "
        "'docs' takes a symbol or a file path and lists the doc sections "
        "that name it (given a doc, the sections of other docs that link "
        "to it); 'refs' takes a doc path, optionally with "
        "'#heading' (README.md#install), and lists the code it names. "
        "Append ':LINE' (file.py:Class.method:LINE) "
        "to pick one candidate out of an overload set the "
        "ambiguous-candidate error reports. Required for every action "
        "except 'env --list'",
    )
    p_query.add_argument(
        "--limit",
        type=_row_count,
        default=None,
        help=(
            "max text result lines (default: 50; with --budget and no "
            "--limit, the budget alone governs)"
        ),
    )
    p_query.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget; drops lowest-relevance rows",
    )
    p_query.add_argument(
        "--sites",
        action="store_true",
        help="for callers/callees: one row per call site (path:line of "
        "each call expression) instead of one per definition",
    )
    p_query.add_argument(
        "--notes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="show notes anchored to the symbol (default: on)",
    )
    p_query.add_argument(
        "--exact",
        action="store_true",
        help="for 'type': match the type text exactly (no generic/"
        "pointer/optional wrapper stripping) — default loosely matches "
        "the type name as a bare identifier inside the raw annotation "
        "text; for 'importers': match the import source string exactly "
        "instead of a substring",
    )
    p_query.add_argument(
        "--transitive",
        action="store_true",
        help="for 'supertypes'/'subtypes': walk the full ancestor/"
        "descendant DAG instead of one hop; for 'throws': walk the call "
        "graph up to --depth hops instead of just the target's own body",
    )
    p_query.add_argument(
        "--depth",
        type=int,
        default=None,
        metavar="N",
        help="for 'throws --transitive': call-graph walk depth cap "
        f"(default: {query.DEFAULT_THROWS_DEPTH})",
    )
    p_query.add_argument(
        "--relation",
        choices=query.HERITAGE_RELATIONS,
        default=None,
        help="for 'supertypes'/'subtypes': restrict to one heritage "
        "relation kind ('impl'/'embeds' are Rust/Go only and never "
        "appear in Python/JS/TS/Java output)",
    )
    p_query.add_argument(
        "--min-shared",
        type=int,
        default=query.DEFAULT_MIN_SHARED,
        metavar="N",
        help="for 'peers': minimum shared callees to count as a peer "
        f"(default: {query.DEFAULT_MIN_SHARED}) — small/sparse repos "
        "often need to lower this to 1 to find any peers at all",
    )
    p_query.add_argument(
        "--list",
        dest="env_list",
        action="store_true",
        help="for 'env': every distinct env-var key read anywhere in "
        "the repo, ranked by read-site count, instead of looking up "
        "one TARGET key — TARGET may be omitted with this flag",
    )
    p_query.add_argument(
        "--lang",
        type=_lang_name,
        default=None,
        metavar="LANG",
        help="keep only LANG symbols (e.g. 'python') when a target name "
        "matches several; for 'catches'/'throws', also restrict the "
        "results to LANG — cuts cross-language noise on a "
        "multi-language repo",
    )
    _add_read_options(
        p_query,
        no_tests_note=" (this CLI includes tests by default; the MCP "
        "get_callers and get_subtypes tools exclude them by default)",
    )
    p_query.set_defaults(func=run_query)

    p_outline = sub.add_parser(
        "outline",
        help="a file's (or directory's) structure: signatures, no bodies",
    )
    p_outline.add_argument(
        "target", help="mapped file path or directory (default: whole repo)"
    )
    p_outline.add_argument(
        "--limit",
        type=_row_count,
        default=None,
        help=f"max symbol rows (default: {outline_mod.DEFAULT_LIMIT}, "
        "or no row cap when --budget is given)",
    )
    p_outline.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget for the outline",
    )
    _add_read_options(p_outline)
    p_outline.set_defaults(func=run_outline)

    p_ctx = sub.add_parser(
        "context", help="emit a context pack for a symbol or file"
    )
    p_ctx.add_argument(
        "target", help="symbol (name, file.py:func) or file path"
    )
    p_ctx.add_argument(
        "--hops",
        type=_row_count,
        default=1,
        help="neighborhood radius (default: 1)",
    )
    p_ctx.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget for the pack",
    )
    p_ctx.add_argument(
        "--with-source",
        action="store_true",
        help="inline the target's source body and hop-1 call-site "
        "lines (counts against --budget)",
    )
    p_ctx.add_argument(
        "--all-imports",
        action="store_true",
        help="include every import in the target's file, skipping "
        "the relevance filter that normally drops imports whose "
        "name isn't referenced in the target's or its neighbors' "
        "signatures (has no effect in file mode, which never "
        "filters imports)",
    )
    p_ctx.add_argument(
        "--notes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="include notes anchored to the target (default: on)",
    )
    _add_task_option(p_ctx)
    _add_read_options(p_ctx)
    p_ctx.set_defaults(func=run_context)

    p_trace = sub.add_parser(
        "trace",
        help="shortest call path(s) between two symbols, or link path(s) "
        "between two docs",
    )
    p_trace.add_argument(
        "frm",
        metavar="FROM",
        help="source symbol (name, Class.method, file.py:func) or doc",
    )
    p_trace.add_argument(
        "to",
        metavar="TO",
        help="destination symbol (name, Class.method, file.py:func) or doc",
    )
    p_trace.add_argument(
        "--max-paths",
        type=_positive_count,
        default=3,
        help="max distinct shortest paths to report (default: 3)",
    )
    _add_read_options(p_trace)
    p_trace.set_defaults(func=run_trace)

    p_diff = sub.add_parser(
        "diff",
        help="changed symbols since a git rev, with callers",
        description="Changed symbols since a git rev, with callers. "
        "Exit status: 0 no changes, 1 changes found (normal output, "
        "--json included), 2 unknown rev or not a git repo.",
    )
    p_diff.add_argument(
        "rev",
        nargs="?",
        default=None,
        help="git rev to compare against (default: the commit the map "
        "was generated at, else HEAD)",
    )
    p_diff.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_diff.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_diff.add_argument(
        "--limit",
        type=_row_count,
        default=8,
        help="max impacted callers shown per symbol (default: 8)",
    )
    p_diff.add_argument(
        "--budget",
        type=_token_budget,
        default=diff.DEFAULT_BUDGET,
        metavar="TOKENS",
        help="approximate token budget for the symbol rows; changed "
        f"symbols are kept first (default: {diff.DEFAULT_BUDGET}; 0 for "
        "no cap)",
    )
    p_diff.add_argument(
        "--no-regen",
        action="store_true",
        help="answer a stale map from an in-memory re-map and leave the "
        "map on disk as it is (by default the re-map is also written "
        "as the map, so the next call is fast)",
    )
    p_diff.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help="parallel workers for a rev-cache-miss old-side re-parse/"
        "resolve (0 = all cores, 1 = sequential; default: 0)",
    )
    p_diff.set_defaults(func=run_diff)

    p_affected = sub.add_parser(
        "affected",
        help="test files impacted by changes since a git rev",
        description="Test files impacted by changes since a git rev. "
        "Exit status: 0 no impacted tests, 1 impacted tests found "
        "(normal output, --json included), 2 unknown rev or not a git "
        "repo. Possible impacts (see --possible) never change it.",
    )
    p_affected.add_argument(
        "rev",
        nargs="?",
        default=None,
        help="git rev to compare against (default: the commit the map "
        "was generated at, else HEAD)",
    )
    p_affected.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_affected.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_affected.add_argument(
        "--limit",
        type=_row_count,
        default=8,
        help="max impacted symbols shown per test file (default: 8)",
    )
    p_affected.add_argument(
        "--budget",
        type=_token_budget,
        default=affected.DEFAULT_BUDGET,
        metavar="TOKENS",
        help="approximate token budget; drops weakest-tier files first "
        f"(default: {affected.DEFAULT_BUDGET}; 0 = no cap, including "
        "the runner line's path list)",
    )
    p_affected.add_argument(
        "--no-regen",
        action="store_true",
        help="answer a stale map from an in-memory re-map and leave the "
        "map on disk as it is (by default the re-map is also written "
        "as the map, so the next call is fast)",
    )
    p_affected.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help="parallel workers for a rev-cache-miss old-side re-parse/"
        "resolve (0 = all cores, 1 = sequential; default: 0)",
    )
    p_affected.add_argument(
        "--possible",
        dest="show_possible",
        action="store_true",
        help="also list test files that call changed code only through "
        "a call dekko couldn't resolve to one target (e.g. "
        "handler.createMessage() with several same-named definitions), "
        "nearest the changed code first. They are always counted in a "
        "note; "
        "they never join the impacted list, the runner hint or the "
        "exit status",
    )
    p_affected.set_defaults(func=run_affected)

    p_workset = sub.add_parser(
        "workset",
        help="one budgeted bundle for a change: impacts, outlines, packs",
    )
    p_workset.add_argument(
        "rev",
        nargs="?",
        default=None,
        help="git rev to compare against (default: the commit the map "
        "was generated at, else HEAD); omit when using --symbol",
    )
    p_workset.add_argument(
        "--symbol",
        default=None,
        metavar="NAME",
        help="seed from a symbol instead of a diff (name, Class.method, "
        "file.py:name); mutually exclusive with REV",
    )
    p_workset.add_argument(
        "--type-impact",
        action="store_true",
        help="when the target is a class/interface/struct/trait: also "
        "union in every type-usage site (query type) and every "
        "implementor (query subtypes --transitive) into the touched "
        "set, not just direct callers — the full blast radius of "
        "changing a shared type's shape; requires --symbol, no-op "
        "(not an error) on a non-type symbol",
    )
    p_workset.add_argument(
        "--budget",
        type=_token_budget,
        default=workset_mod.DEFAULT_BUDGET,
        metavar="TOKENS",
        help=f"shared token budget for the bundle "
        f"(default: {workset_mod.DEFAULT_BUDGET}; 0 = no cap, including "
        "the runner line's path list)",
    )
    p_workset.add_argument(
        "--packs",
        type=_row_count,
        default=workset_mod.DEFAULT_PACKS,
        help=f"top-centrality touched symbols to deep-pack "
        f"(default: {workset_mod.DEFAULT_PACKS})",
    )
    p_workset.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_workset.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_workset.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_workset.add_argument(
        "--jobs",
        type=int,
        default=0,
        metavar="N",
        help="parallel workers for a rev-cache-miss old-side re-parse/"
        "resolve on a rev seed (0 = all cores, 1 = sequential; "
        "default: 0); no effect on a --symbol seed",
    )
    _add_task_option(p_workset)
    p_workset.set_defaults(func=run_workset)

    p_search = sub.add_parser(
        "search",
        help="free-text relevance search over every symbol in the map",
    )
    p_search.add_argument(
        "query",
        nargs="+",
        help="free-text description of the code you're looking for "
        "(quoting is optional; unquoted words are joined with spaces)",
    )
    p_search.add_argument(
        "--limit",
        type=_row_count,
        default=search.DEFAULT_LIMIT,
        help=f"max hits to return (default: {search.DEFAULT_LIMIT})",
    )
    p_search.add_argument(
        "--budget",
        type=_token_budget,
        default=search.DEFAULT_BUDGET,
        metavar="TOKENS",
        help="approximate token budget for the rendered output "
        f"(default: {search.DEFAULT_BUDGET}; 0 = no cap)",
    )
    p_search.add_argument(
        "--kind",
        default=None,
        metavar="KIND[,KIND...]",
        help="restrict to these comma-separated symbol kinds "
        "(function, method, class, ...; default: all kinds)",
    )
    p_search.add_argument(
        "--include-tests",
        action="store_true",
        help="include test-path symbols (default: excluded)",
    )
    p_search.add_argument(
        "--scorer",
        choices=list(search.SCORER_CHOICES),
        default=search.DEFAULT_SCORER,
        help="relevance scorer: 'lexical' (default, BM25, always "
        "available), 'embedding' (hashing-trick embedding, "
        "requires `pip install dekko[search]`), or 'both' ("
        "fuses lexical + embedding rankings via reciprocal rank "
        "fusion, requires `pip install dekko[search]`)",
    )
    p_search.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_search.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_search.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_search.set_defaults(func=run_search)

    p_status = sub.add_parser(
        "status", help="report whether map.json is fresh"
    )
    p_status.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_status.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_status.set_defaults(func=run_status)

    p_doctor = sub.add_parser(
        "doctor",
        help="diagnose install/environment issues (PATH shadowing, "
        "map freshness, MCP/plugin/hooks/CLAUDE.md install state)",
    )
    p_doctor.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root to diagnose (default: cwd)",
    )
    p_doctor.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_doctor.set_defaults(func=run_doctor)

    _add_install_parsers(sub)

    p_sanity = sub.add_parser(
        "sanity",
        help="cross-check a callers/uses result against a targeted "
        "grep sweep before trusting a low/zero count",
    )
    p_sanity.add_argument(
        "target",
        nargs="?",
        default=None,
        help="symbol target (callers mode) or bare external base "
        "identifier (--usages mode); not required when --unused is "
        "given",
    )
    p_sanity.add_argument(
        "--usages",
        action="store_true",
        help="check 'uses <target>' instead of 'callers <target>' — "
        "target is the bare external base identifier (e.g. 'get' for "
        "requests.get)",
    )
    p_sanity.add_argument(
        "--all",
        action="store_true",
        help="sweep every in-repo symbol with nonzero fan-in instead "
        "of one target (callers mode only; incompatible with --usages/"
        "--unused)",
    )
    p_sanity.add_argument(
        "--jobs",
        type=int,
        default=sanity_mod._ALL_JOBS_DEFAULT,
        metavar="N",
        help="parallel grep sweeps for --all (1 = sequential, 0 = all "
        f"cores; ignored without --all) (default: "
        f"{sanity_mod._ALL_JOBS_DEFAULT})",
    )
    p_sanity.add_argument(
        "--max-names",
        type=int,
        default=sanity_mod._MAX_SWEEP_NAMES,
        metavar="N",
        help="safety cap on unique bare names swept under --all "
        f"(default: {sanity_mod._MAX_SWEEP_NAMES})",
    )
    p_sanity.add_argument(
        "--fail-on-unexplained",
        action="store_true",
        help="with --all, exit nonzero if the sweep's aggregate "
        "unexplained-cause count is nonzero (for CI use)",
    )
    p_sanity.add_argument(
        "--unused",
        metavar="NAME",
        default=None,
        help="check whether a symbol 'dekko unused' flagged dead has "
        "grep-visible reference evidence outside its own definition/"
        "import/comment — NAME resolves the same way callers mode's "
        "target does (bare name, qualname, path:qualname, or "
        "#N-disambiguated). Mutually exclusive with --usages. Always "
        "advisory (exits 0)",
    )
    p_sanity.add_argument(
        "--roots",
        action="append",
        default=[],
        metavar="GLOB",
        help="with --unused: the same extra root globs you passed to "
        "'dekko unused --roots', so both agree on what was flagged "
        "(repeatable)",
    )
    p_sanity.add_argument(
        "--include-tests",
        action="store_true",
        help="include test files in the dekko-side query (default: "
        "excluded, matching the get_callers/find_usages MCP tools' "
        "own default)",
    )
    p_sanity.add_argument(
        "--limit",
        type=_row_count,
        default=sanity_mod.DEFAULT_REPORT_LIMIT,
        help="max rendered rows per bucket (matches/dekko-only/"
        f"grep-only) (default: {sanity_mod.DEFAULT_REPORT_LIMIT})",
    )
    p_sanity.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget, applied independently to each "
        "report bucket",
    )
    p_sanity.add_argument(
        "--group-by-file",
        action="store_true",
        help="roll up the grep-only bucket by file (count and cause "
        "breakdown per file) instead of listing individual match "
        "rows — surfaces clustering that a flat, --limit-truncated "
        "list can hide (single-target, text mode only)",
    )
    p_sanity.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_sanity.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_sanity.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_sanity.set_defaults(func=run_sanity)

    p_ledger = sub.add_parser(
        "ledger",
        help="what this session has put in context (from the transcript)",
    )
    p_ledger.add_argument(
        "--transcript",
        default=None,
        metavar="PATH",
        help="session JSONL to read (default: latest for this repo under "
        "~/.claude)",
    )
    p_ledger.add_argument(
        "--session",
        default=None,
        metavar="ID",
        help="resolve a specific session id when discovering a transcript",
    )
    p_ledger.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="report remaining tokens against this session budget",
    )
    p_ledger.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_ledger.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_ledger.set_defaults(func=run_ledger)

    p_hooks = sub.add_parser(
        "hooks",
        help="manage opt-in Claude Code / Codex push hooks (orientation, "
        "task pointers, read advisories)",
    )
    hooks_sub = p_hooks.add_subparsers(
        dest="hooks_action", required=True, metavar="ACTION"
    )
    p_hooks_install = hooks_sub.add_parser(
        "install",
        help="enable dekko hooks in .claude/settings.json, "
        ".codex/hooks.json with --agent codex, or .cursor/hooks.json "
        "with --agent cursor (opt-in)",
    )
    p_hooks_install.add_argument(
        "--enable",
        action="append",
        choices=list(hooks_mod.EVENTS),
        default=None,
        metavar="EVENT",
        help="hook event(s) to enable; repeatable (default: "
        "session-start; pre-read is not available for Codex)",
    )
    p_hooks_install.add_argument(
        "--strict",
        action="store_true",
        help="escalate pre-bash's matches to 'deny' (from 'ask' on "
        "Claude and Cursor, from an advisory on Codex; opt-in-on-opt-in; "
        "only affects pre-bash, requires --enable pre-bash)",
    )
    p_hooks_install.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose hook file to edit (default: cwd)",
    )
    _add_hooks_agent_flag(p_hooks_install)
    p_hooks_install.set_defaults(func=run_hooks_install)
    p_hooks_uninstall = hooks_sub.add_parser(
        "uninstall",
        help="remove all dekko hooks from .claude/settings.json, "
        ".codex/hooks.json with --agent codex, or .cursor/hooks.json "
        "with --agent cursor",
    )
    p_hooks_uninstall.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose hook file to edit (default: cwd)",
    )
    _add_hooks_agent_flag(p_hooks_uninstall)
    p_hooks_uninstall.set_defaults(func=run_hooks_uninstall)
    p_hooks_run = hooks_sub.add_parser(
        "run", help="execute a hook handler (reads event JSON on stdin)"
    )
    p_hooks_run.add_argument("event", choices=list(hooks_mod.EVENTS))
    p_hooks_run.add_argument(
        "--strict",
        action="store_true",
        help="pre-bash only: escalate a match to 'deny'",
    )
    _add_hooks_agent_flag(p_hooks_run)
    p_hooks_run.set_defaults(func=run_hooks_run)

    p_daemon = sub.add_parser(
        "daemon",
        help="manage the per-repo warm-cache daemon (start/stop/status)",
    )
    daemon_sub = p_daemon.add_subparsers(
        dest="daemon_action", required=True, metavar="ACTION"
    )
    p_daemon_start = daemon_sub.add_parser(
        "start", help="start the daemon for this repo root"
    )
    p_daemon_start.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root to serve (default: cwd)",
    )
    p_daemon_start.add_argument(
        "--idle-timeout",
        type=float,
        default=daemon_mod.DEFAULT_IDLE_TIMEOUT,
        metavar="SECONDS",
        help="self-shutdown after this many idle seconds "
        f"(default: {daemon_mod.DEFAULT_IDLE_TIMEOUT:.0f})",
    )
    p_daemon_start.set_defaults(func=run_daemon_start)

    p_daemon_stop = daemon_sub.add_parser(
        "stop", help="stop the daemon for this repo root"
    )
    p_daemon_stop.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose daemon to stop (default: cwd)",
    )
    p_daemon_stop.set_defaults(func=run_daemon_stop)

    p_daemon_status = daemon_sub.add_parser(
        "status",
        help="report whether a daemon is running for this repo root",
    )
    p_daemon_status.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root to check (default: cwd)",
    )
    p_daemon_status.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON",
    )
    p_daemon_status.set_defaults(func=run_daemon_status)

    p_daemon_serve = daemon_sub.add_parser("_serve", help=argparse.SUPPRESS)
    p_daemon_serve.add_argument("--root", default=".", metavar="DIR")
    p_daemon_serve.add_argument(
        "--idle-timeout",
        type=float,
        default=daemon_mod.DEFAULT_IDLE_TIMEOUT,
        metavar="SECONDS",
    )
    p_daemon_serve.set_defaults(func=run_daemon_serve)

    p_serve = sub.add_parser("serve", help="run the MCP server over stdio")
    p_serve.add_argument(
        "--mcp",
        action="store_true",
        help="speak the Model Context Protocol (the only transport)",
    )
    p_serve.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="default repo root for tool calls (default: cwd)",
    )
    p_serve.add_argument(
        "--no-regen",
        action="store_true",
        help="fail instead of regenerating a stale map on reads",
    )
    p_serve.set_defaults(func=run_serve)

    p_unused = sub.add_parser(
        "unused", help="symbols with no inbound calls (dead-code leads)"
    )
    p_unused.add_argument(
        "--roots",
        action="append",
        default=[],
        metavar="GLOB",
        help="extra path glob whose symbols are always roots (repeatable)",
    )
    p_unused.add_argument(
        "--limit",
        type=_row_count,
        default=None,
        help="max result rows (default: 50); when given, also the row "
        "cap for the --suspect and --dispatch sections (default: 20 "
        "each)",
    )
    p_unused.add_argument(
        "--top",
        dest="limit",
        type=_row_count,
        default=argparse.SUPPRESS,
        help="alias for --limit, kept for cross-command habit "
        "(stats/ambiguous/deps all use --top for a ranked-list size; "
        "unused has no separate ranked-summary view, so --top and "
        "--limit mean the same thing here)",
    )
    p_unused.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget for the result rows",
    )
    p_unused.add_argument(
        "--kinds",
        choices=unused.KINDS_CHOICES,
        default="callables",
        help="which symbols to scan for dead-code detection: "
        "'callables' (default -- every symbol kind is scanned; call/"
        "reference evidence always applies, and any type-kind symbol "
        "found is also credited with heritage + type-usage evidence), "
        "'types' (scan restricted to classes/interfaces/enums/structs/"
        "records/traits), or 'all' (every symbol kind scanned, same as "
        "'callables')",
    )
    p_unused.add_argument(
        "--suspect",
        action="store_true",
        help="also flag excluded symbols whose bare name is a proven "
        "collider in `dekko ambiguous` (2+ repo-defined candidates "
        "elsewhere in the repo) -- a lead that their inbound fan-in "
        "may be misattributed, not a verdict. Off by default; adds a "
        "'suspects' section (text) or key (JSON) without changing the "
        "existing unused-list output",
    )
    p_unused.add_argument(
        "--dispatch",
        action="store_true",
        help="also list unused-flagged symbols that dynamic dispatch "
        "might reach: this.method()/self.method() through a base class, "
        "or a receiver call through an interface/trait-typed value "
        "(tool.prompt()), when 2+ same-named implementations leave the "
        "call unresolved. Also counts receiver calls to names the "
        "resolver never resolves (built-in method names like "
        "description/parse) when 2+ repo symbols define that name. A "
        "lead, not a verdict that it's dead. Off by default; adds a "
        "'dispatch_candidates' section (text) or key (JSON) with a check "
        "command per row. Regardless of this flag, such rows are marked "
        '[dispatch?] (text) or "dispatch_candidate": true (JSON) in the '
        "main list, with an advisory count",
    )
    _add_read_options(p_unused)
    p_unused.set_defaults(func=run_unused)

    p_docs = sub.add_parser(
        "docs",
        help="doc rot: references in Markdown/RST that no longer point "
        "at code (--stale)",
    )
    p_docs.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="only docs at or under these repo-relative paths",
    )
    p_docs.add_argument(
        "--stale",
        action="store_true",
        help="list doc references to missing paths or docs, headings "
        "no doc has, lines past a file's end, missing members of known "
        "types, and line links whose symbol moved; exits 1 when any are "
        "found, 0 when clean",
    )
    p_docs.add_argument(
        "--all",
        action="store_true",
        help="include changelogs and release notes, which cite removed "
        "names on purpose, and rows .dekko/.staleignore silences; both "
        "are skipped by default",
    )
    p_docs.add_argument(
        "--kind",
        type=_stale_kinds,
        default=None,
        metavar="KIND[,KIND...]",
        help="only these comma-separated reasons: "
        f"{', '.join(docs_mod.STALE_KINDS)} (default: all)",
    )
    p_docs.add_argument(
        "--limit",
        type=_row_count,
        default=None,
        help="list at most N references (0: the counts only)",
    )
    p_docs.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token cap on the listing (default: "
        f"{docs_mod.STALE_BUDGET} for text, none for --json; 0 = no cap)",
    )
    _add_read_options(p_docs)
    p_docs.set_defaults(func=run_docs)

    p_stats = sub.add_parser(
        "stats", help="hotspots, largest files, language mix"
    )
    p_stats.add_argument(
        "--top",
        type=_row_count,
        default=10,
        help="entries per ranked list (default: 10)",
    )
    _add_read_options(p_stats)
    p_stats.set_defaults(func=run_stats)

    p_ambig = sub.add_parser(
        "ambiguous",
        help="resolver-trust report: where call resolution was "
        "ambiguous (name collided with 2+ candidates)",
    )
    p_ambig.add_argument(
        "--by",
        choices=("name", "file"),
        default=None,
        help="group the full list by colliding name or by caller file "
        "instead of the default top-N summary",
    )
    p_ambig.add_argument(
        "--name",
        default=None,
        metavar="NAME",
        help="drill down: every caller site and full candidate set for "
        "one ambiguous name",
    )
    p_ambig.add_argument(
        "--top",
        type=_row_count,
        default=10,
        help="entries to keep in each ranked list (default: 10)",
    )
    p_ambig.add_argument(
        "--limit",
        type=_row_count,
        default=100,
        help="max text result rows for --by/--name views (default: 100)",
    )
    p_ambig.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget for the result rows",
    )
    _add_read_options(p_ambig)
    p_ambig.set_defaults(func=run_ambiguous)

    p_deps = sub.add_parser(
        "deps",
        help="module-level dependency graph: file-to-file resolved "
        "imports, plus circular-import detection",
    )
    p_deps.add_argument(
        "file_positional",
        nargs="?",
        default=None,
        metavar="FILE",
        help="alias for --file: one file's resolved imports/importers/"
        "external sources instead of the default repo-wide summary "
        "(mutually exclusive with --file/--cycles/--export)",
    )
    p_deps.add_argument(
        "--file",
        default=None,
        metavar="PATH",
        help="one file's resolved imports/importers/external sources "
        "instead of the default repo-wide summary",
    )
    p_deps.add_argument(
        "--cycles",
        action="store_true",
        help="every detected circular-import cluster instead of the "
        "default summary",
    )
    p_deps.add_argument(
        "--top",
        type=_row_count,
        default=10,
        help="entries in the most-depended-on ranking (default: 10)",
    )
    p_deps.add_argument(
        "--limit",
        type=_row_count,
        default=100,
        help="max text result rows for --file/--cycles (default: 100)",
    )
    p_deps.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="approximate token budget for the result rows",
    )
    p_deps.add_argument(
        "--export",
        dest="export_fmt",
        choices=export.FORMATS[:2],
        default=None,
        help="emit the module graph as mermaid or dot instead of a "
        "report view (reuses `dekko export`'s renderers)",
    )
    p_deps.add_argument(
        "--max-nodes",
        type=int,
        default=export.DEFAULT_MAX_NODES,
        help="refuse to render more --export nodes than this "
        f"(default: {export.DEFAULT_MAX_NODES})",
    )
    p_deps.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="write --export output to this file (default: stdout)",
    )
    _add_read_options(p_deps)
    p_deps.set_defaults(func=run_deps)

    p_summary = sub.add_parser(
        "summary", help="compact repo digest (dirs, hotspots, entrypoints)"
    )
    p_summary.add_argument(
        "--budget",
        type=_token_budget,
        default=summary.DEFAULT_BUDGET,
        metavar="TOKENS",
        help="approximate token cap; trailing sections are shed to fit "
        f"(default: {summary.DEFAULT_BUDGET}; 0 = no cap)",
    )
    p_summary.add_argument(
        "--docs",
        action="store_true",
        help="add the docs section (doc counts by directory, most linked, "
        "entry and orphan docs); shown without it when docs outnumber "
        "code files",
    )
    _add_read_options(p_summary)
    p_summary.set_defaults(func=run_summary)

    p_comm = sub.add_parser(
        "communities",
        help="files grouped by how much they use each other: the "
        "subsystems, including ones that cut across directories",
    )
    p_comm.add_argument(
        "target",
        nargs="?",
        metavar="FILE_OR_SYMBOL",
        help="show this file's (or symbol's file's) community and its "
        "links to the other communities",
    )
    p_comm.add_argument(
        "--tests",
        action="store_true",
        help="include test files (default: left out, since shared test "
        "helpers tie every subsystem together)",
    )
    p_comm.add_argument(
        "--limit",
        type=_row_count,
        default=None,
        metavar="N",
        help="list at most N communities",
    )
    p_comm.add_argument(
        "--budget",
        type=_token_budget,
        default=summary.DEFAULT_BUDGET,
        metavar="TOKENS",
        help="approximate token cap; directory mismatches, then bridges, "
        f"then communities are shed to fit (default: "
        f"{summary.DEFAULT_BUDGET}; 0 = no cap)",
    )
    p_comm.add_argument(
        "--docs",
        action="store_true",
        help="group docs by the links between them instead of code files; "
        "a doc as FILE_OR_SYMBOL does the same",
    )
    _add_read_options(p_comm, no_tests=False)
    p_comm.set_defaults(func=run_communities)

    p_lean = sub.add_parser(
        "lean",
        help="budget-capped navigation map: files, symbols, module edges",
    )
    _add_read_options(p_lean)
    p_lean.add_argument(
        "--budget",
        type=_token_budget,
        default=None,
        metavar="TOKENS",
        help="hard token cap (default or 0: scales with repo size; never "
        "below the file-backbone floor)",
    )
    p_lean.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="write the map to PATH (e.g. .dekko/LEAN.md) instead of "
        "printing it",
    )
    p_lean.add_argument(
        "--dense",
        action="store_true",
        help="terser skin: signatures only on the most-central symbols, "
        "names for the rest",
    )
    _add_task_option(p_lean)
    p_lean.set_defaults(func=run_lean)

    p_orient = sub.add_parser(
        "orient",
        help="opt-in orientation: a steering digest, or a pre-read nudge",
    )
    p_orient.add_argument(
        "--read",
        dest="read_path",
        default=None,
        metavar="PATH",
        help="advisory mode: nudge to outline PATH first when it is "
        "large (silent for small/unmapped files; never blocks)",
    )
    p_orient.add_argument(
        "--budget",
        type=_token_budget,
        default=orient_mod.DEFAULT_BUDGET,
        metavar="TOKENS",
        help=f"session digest token budget "
        f"(default: {orient_mod.DEFAULT_BUDGET}; 0 = no cap)",
    )
    p_orient.add_argument(
        "--threshold",
        type=int,
        default=orient_mod.DEFAULT_THRESHOLD,
        metavar="TOKENS",
        help=f"--read advises only when the file reaches this many "
        f"tokens (default: {orient_mod.DEFAULT_THRESHOLD})",
    )
    p_orient.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_orient.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit structured JSON (session mode)",
    )
    p_orient.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_orient.set_defaults(func=run_orient)

    p_note = sub.add_parser(
        "note", help="add, list, or remove symbol-anchored notes"
    )
    note_sub = p_note.add_subparsers(
        dest="note_action", required=True, metavar="ACTION"
    )
    p_note_add = note_sub.add_parser("add", help="anchor a note to a symbol")
    p_note_add.add_argument(
        "target", help="symbol (name, Class.method, file.py:func)"
    )
    p_note_add.add_argument("text", help="the note text")
    p_note_list = note_sub.add_parser(
        "list", help="list notes (all, or for one symbol)"
    )
    p_note_list.add_argument(
        "target",
        nargs="?",
        default=None,
        help="symbol to list notes for (default: all)",
    )
    p_note_list.add_argument(
        "--orphaned",
        action="store_true",
        help="only notes whose symbol is no longer in the map",
    )
    p_note_rm = note_sub.add_parser(
        "rm", aliases=["remove"], help="remove a note from a symbol"
    )
    p_note_rm.add_argument(
        "target", help="symbol (name, Class.method, file.py:func)"
    )
    p_note_rm.add_argument(
        "index",
        nargs="?",
        type=int,
        default=None,
        help="1-based note index to remove (default: all for the symbol)",
    )
    for sp in (p_note_add, p_note_list, p_note_rm):
        sp.add_argument(
            "--root",
            default=".",
            metavar="DIR",
            help="repo root containing map.json (default: cwd)",
        )
        sp.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            help="emit structured JSON",
        )
    p_note_list.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_note.set_defaults(func=run_note)

    p_export = sub.add_parser(
        "export", help="render the call graph as mermaid or dot"
    )
    p_export.add_argument(
        "--format",
        dest="fmt",
        choices=export.FORMATS,
        required=True,
        help="output graph format",
    )
    p_export.add_argument(
        "--granularity",
        dest="scope",
        choices=export.SCOPES,
        default="symbol",
        help="node granularity for the whole rendered graph -- symbol "
        "or file (default: symbol); does not scope the graph to a "
        "single symbol's neighborhood, use 'dekko context' for that",
    )
    p_export.add_argument(
        "--scope",
        dest="scope",
        choices=export.SCOPES,
        default=argparse.SUPPRESS,
        action=_DeprecatedScopeAction,
        help=argparse.SUPPRESS,  # deprecated alias for --granularity
    )
    p_export.add_argument(
        "--max-nodes",
        type=int,
        default=export.DEFAULT_MAX_NODES,
        help="refuse to render more nodes than this (default: 300); "
        "ignored for html",
    )
    p_export.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="write to this file (default: stdout for mermaid/dot, "
        ".dekko/map.html for html)",
    )
    p_export.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root containing map.json (default: cwd)",
    )
    p_export.add_argument(
        "--no-regen",
        action="store_true",
        help="fail (exit 5) instead of regenerating a stale map",
    )
    p_export.set_defaults(func=run_export)
    return parser


def _run_subprocess(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a CLI command, capturing its output as text."""
    return subprocess.run(cmd, capture_output=True, text=True)


def _claude_exe() -> str | None:
    """Resolve the ``claude`` CLI to its full path, or warn and None.

    Returns the absolute path so callers invoke the resolved executable
    rather than the bare name. On Windows ``subprocess.run`` will not
    launch a ``claude.cmd`` shim found only by name; the full path that
    ``shutil.which`` returns does work.
    """
    exe = shutil.which("claude")
    if exe is None:
        print(
            "dekko: 'claude' CLI not found on PATH. Install Claude Code "
            "first: https://claude.com/claude-code",
            file=sys.stderr,
        )
    return exe


def claude_install(dry_run: bool = False) -> int:
    """Register the bundled plugin with the Claude Code CLI.

    Args:
        dry_run: Print the command(s) that would run instead of running
            them; leaves Claude Code's config untouched.

    Returns:
        Process exit code.
    """
    exe = _claude_exe()
    if exe is None:
        return 1

    plugin_dir = Path(str(_pkg_files("dekko"))) / "_plugin"
    if not (plugin_dir / ".claude-plugin").is_dir():
        print(
            f"dekko: bundled plugin not found at {plugin_dir}",
            file=sys.stderr,
        )
        return 1

    if dry_run:
        print("dekko: --dry-run, would run:")
        print(f"  {exe} plugin marketplace add {plugin_dir}")
        print(f"  {exe} plugin install dekko@dekko")
        return 0

    added = _run_subprocess(
        [exe, "plugin", "marketplace", "add", str(plugin_dir)]
    )
    if added.returncode != 0:
        # Likely already registered (e.g. a previous install or a dev
        # checkout): refresh it instead.
        updated = _run_subprocess(
            [exe, "plugin", "marketplace", "update", "dekko"]
        )
        if updated.returncode != 0:
            print(added.stderr.strip(), file=sys.stderr)
            print(updated.stderr.strip(), file=sys.stderr)
            return 1

    installed = _run_subprocess([exe, "plugin", "install", "dekko@dekko"])
    if installed.returncode != 0:
        print(installed.stderr.strip(), file=sys.stderr)
        return 1

    print(
        "dekko: plugin installed. Restart Claude Code to activate "
        "/map, /doctor, /sanity, the dekko MCP tools, and the bundled "
        "skills."
    )
    return 0


def claude_uninstall(dry_run: bool = False) -> int:
    """Remove the bundled plugin from the Claude Code CLI.

    Reverses :func:`claude_install`: uninstalls the ``dekko`` plugin and
    drops its marketplace registration. A step that reports the plugin or
    marketplace is already absent is surfaced as a warning rather than a
    failure, so the command is safe to run on a partial install.

    Args:
        dry_run: Print the command(s) that would run instead of running
            them; leaves Claude Code's config untouched.

    Returns:
        Process exit code (``1`` only when the ``claude`` CLI is missing).
    """
    exe = _claude_exe()
    if exe is None:
        return 1

    if dry_run:
        print("dekko: --dry-run, would run:")
        for cmd in (
            [exe, "plugin", "uninstall", "dekko@dekko"],
            [exe, "plugin", "marketplace", "remove", "dekko"],
        ):
            print(f"  {' '.join(cmd)}")
        return 0

    for cmd in (
        [exe, "plugin", "uninstall", "dekko@dekko"],
        [exe, "plugin", "marketplace", "remove", "dekko"],
    ):
        result = _run_subprocess(cmd)
        if result.returncode != 0:
            print(
                f"dekko: '{' '.join(cmd)}' failed (already removed?): "
                f"{result.stderr.strip()}",
                file=sys.stderr,
            )

    print(
        "dekko: plugin removed. Restart Claude Code to drop its "
        "commands, MCP tools, and skills."
    )
    return 0


def mcp_install(dry_run: bool = False) -> int:
    """Register the MCP server with Claude Code via ``claude mcp add``.

    Args:
        dry_run: Print the command that would run instead of running
            it; leaves Claude Code's config untouched.

    Returns:
        Process exit code.
    """
    exe = _claude_exe()
    if exe is None:
        return 1

    cmd = [exe, "mcp", "add", "dekko", "--", "dekko", "serve", "--mcp"]
    if dry_run:
        print("dekko: --dry-run, would run:")
        print(f"  {' '.join(cmd)}")
        return 0

    added = _run_subprocess(cmd)
    if added.returncode != 0:
        print(added.stderr.strip(), file=sys.stderr)
        return 1

    print("dekko: MCP server registered as 'dekko'. Restart Claude Code.")
    return 0


def mcp_uninstall(dry_run: bool = False) -> int:
    """Remove the standalone MCP server via ``claude mcp remove``.

    Reverses :func:`mcp_install`. A "not found" report (the server was
    never registered, or only via the plugin's bundled ``.mcp.json``) is
    surfaced as a warning rather than a failure.

    Args:
        dry_run: Print the command that would run instead of running
            it; leaves Claude Code's config untouched.

    Returns:
        Process exit code (``1`` only when the ``claude`` CLI is missing).
    """
    exe = _claude_exe()
    if exe is None:
        return 1

    cmd = [exe, "mcp", "remove", "dekko"]
    if dry_run:
        print("dekko: --dry-run, would run:")
        print(f"  {' '.join(cmd)}")
        return 0

    removed = _run_subprocess(cmd)
    if removed.returncode != 0:
        print(
            "dekko: 'claude mcp remove dekko' failed (already removed?): "
            f"{removed.stderr.strip()}",
            file=sys.stderr,
        )
        return 0

    print("dekko: MCP server 'dekko' removed. Restart Claude Code.")
    return 0


def _codex_exe() -> str | None:
    """Resolve the ``codex`` CLI to its full path, or warn and None.

    Same reasoning as :func:`_claude_exe`: on Windows ``subprocess.run``
    will not launch a ``codex.cmd`` shim found only by name, while the
    full path ``shutil.which`` returns does work.
    """
    exe = shutil.which("codex")
    if exe is None:
        print(
            "dekko: 'codex' CLI not found on PATH. Install OpenAI Codex "
            "first: https://github.com/openai/codex",
            file=sys.stderr,
        )
    return exe


def _print_dry_run(cmds: list[list[str]]) -> None:
    """Print the command lines a ``--dry-run`` would have run."""
    print("dekko: --dry-run, would run:")
    for cmd in cmds:
        print(f"  {' '.join(cmd)}")


def _warn_failed_removals(cmds: list[list[str]]) -> None:
    """Run removal commands, warning (not failing) on each that fails.

    A removal fails when the thing is already gone, which is the state
    the person asked for, so it's surfaced and the run carries on.
    """
    for cmd in cmds:
        result = _run_subprocess(cmd)
        if result.returncode != 0:
            print(
                f"dekko: '{' '.join(cmd)}' failed (already removed?): "
                f"{result.stderr.strip()}",
                file=sys.stderr,
            )


def codex_install(dry_run: bool = False) -> int:
    """Register the bundled plugin with the OpenAI Codex CLI.

    Codex reads the same bundle Claude Code does, through its own
    ``.codex-plugin/plugin.json``. It copies the plugin into its cache
    at install and refreshes the copy whenever the bundle's version
    changes, so re-running this after an upgrade is enough.

    Args:
        dry_run: Print the command(s) that would run instead of running
            them; leaves Codex's config untouched.

    Returns:
        Process exit code.
    """
    exe = _codex_exe()
    if exe is None:
        return 1

    plugin_dir = Path(str(_pkg_files("dekko"))) / "_plugin"
    if not (plugin_dir / ".codex-plugin").is_dir():
        print(
            f"dekko: bundled Codex plugin not found at {plugin_dir}",
            file=sys.stderr,
        )
        return 1

    add = [exe, "plugin", "marketplace", "add", str(plugin_dir)]
    install = [exe, "plugin", "add", "dekko@dekko"]
    if dry_run:
        _print_dry_run([add, install])
        return 0

    added = _run_subprocess(add)
    if added.returncode != 0:
        # Likely already registered (a previous install): refresh it.
        upgraded = _run_subprocess(
            [exe, "plugin", "marketplace", "upgrade", "dekko"]
        )
        if upgraded.returncode != 0:
            print(added.stderr.strip(), file=sys.stderr)
            print(upgraded.stderr.strip(), file=sys.stderr)
            return 1

    installed = _run_subprocess(install)
    if installed.returncode != 0:
        print(installed.stderr.strip(), file=sys.stderr)
        return 1

    print(
        "dekko: plugin installed. Restart Codex to load the dekko MCP "
        "tools and skills; invoke a skill as $dekko:<skill> (e.g. "
        "$dekko:dekko-orient)."
    )
    return 0


def codex_uninstall(dry_run: bool = False) -> int:
    """Remove the bundled plugin from the OpenAI Codex CLI.

    Reverses :func:`codex_install`. A step that reports the plugin or
    marketplace is already absent is a warning, not a failure.

    Args:
        dry_run: Print the command(s) that would run instead of running
            them; leaves Codex's config untouched.

    Returns:
        Process exit code (``1`` only when the ``codex`` CLI is missing).
    """
    exe = _codex_exe()
    if exe is None:
        return 1

    cmds = [
        [exe, "plugin", "remove", "dekko@dekko"],
        [exe, "plugin", "marketplace", "remove", "dekko"],
    ]
    if dry_run:
        _print_dry_run(cmds)
        return 0

    _warn_failed_removals(cmds)
    print("dekko: plugin removed. Restart Codex to drop its tools and skills.")
    return 0


def codex_mcp_install(dry_run: bool = False) -> int:
    """Register the MCP server with Codex via ``codex mcp add``.

    Args:
        dry_run: Print the command that would run instead of running
            it; leaves Codex's config untouched.

    Returns:
        Process exit code.
    """
    exe = _codex_exe()
    if exe is None:
        return 1

    cmd = [exe, "mcp", "add", "dekko", "--", "dekko", "serve", "--mcp"]
    if dry_run:
        _print_dry_run([cmd])
        return 0

    added = _run_subprocess(cmd)
    if added.returncode != 0:
        print(added.stderr.strip(), file=sys.stderr)
        return 1

    print("dekko: MCP server registered as 'dekko'. Restart Codex.")
    return 0


def codex_mcp_uninstall(dry_run: bool = False) -> int:
    """Remove the standalone MCP server via ``codex mcp remove``.

    Reverses :func:`codex_mcp_install`; a "not found" report is a
    warning, not a failure.

    Args:
        dry_run: Print the command that would run instead of running
            it; leaves Codex's config untouched.

    Returns:
        Process exit code (``1`` only when the ``codex`` CLI is missing).
    """
    exe = _codex_exe()
    if exe is None:
        return 1

    cmd = [exe, "mcp", "remove", "dekko"]
    if dry_run:
        _print_dry_run([cmd])
        return 0

    _warn_failed_removals([cmd])
    print("dekko: MCP server 'dekko' removed from Codex. Restart Codex.")
    return 0


# --- `dekko install` / `dekko uninstall` targets ----------------------


def _add_claude_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``claude`` target's options."""
    parser.add_argument(
        "--mcp-only",
        action="store_true",
        help="register (or remove) only the MCP server, via 'claude mcp "
        "add'/'claude mcp remove', without the plugin's skills and "
        "slash commands",
    )


def _add_codex_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``codex`` target's options."""
    parser.add_argument(
        "--mcp-only",
        action="store_true",
        help="register (or remove) only the MCP server, via 'codex mcp "
        "add'/'codex mcp remove', without the plugin's skills",
    )


def _add_cursor_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``cursor`` target's options."""
    parser.add_argument(
        "--mcp-only",
        action="store_true",
        help="register (or remove) only the MCP server, in a project's "
        ".cursor/mcp.json, without the plugin's skills",
    )
    parser.add_argument(
        "--root",
        default=None,
        metavar="DIR",
        help="with --mcp-only: the project whose .cursor/mcp.json to "
        "edit (default: cwd)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --mcp-only: replace a malformed .cursor/mcp.json "
        "instead of aborting",
    )


def _add_cline_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``cline`` target's options."""
    parser.add_argument(
        "--scope",
        choices=cline_mod.SCOPES,
        default="vscode",
        help="Cline install to target: the VS Code extension "
        "(default) or a standalone cline CLI's global config",
    )
    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="explicit cline_mcp_settings.json path, overriding "
        "--scope auto-detection",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="reset a malformed cline_mcp_settings.json instead of aborting",
    )


def _add_claude_md_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``claude-md`` target's options."""
    parser.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose CLAUDE.md to edit (default: cwd)",
    )


def _install_claude(args: argparse.Namespace) -> int:
    """Handle ``dekko install claude [--mcp-only]``."""
    if args.mcp_only:
        return mcp_install(dry_run=args.dry_run)

    return claude_install(dry_run=args.dry_run)


def _uninstall_claude(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall claude [--mcp-only]``."""
    if args.mcp_only:
        return mcp_uninstall(dry_run=args.dry_run)

    return claude_uninstall(dry_run=args.dry_run)


def _install_codex(args: argparse.Namespace) -> int:
    """Handle ``dekko install codex [--mcp-only]``."""
    if args.mcp_only:
        return codex_mcp_install(dry_run=args.dry_run)

    return codex_install(dry_run=args.dry_run)


def _uninstall_codex(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall codex [--mcp-only]``."""
    if args.mcp_only:
        return codex_mcp_uninstall(dry_run=args.dry_run)

    return codex_uninstall(dry_run=args.dry_run)


def _cursor_mcp_flags_misused(args: argparse.Namespace) -> bool:
    """Refuse ``--root``/``--force`` given without ``--mcp-only``.

    Both only mean something for the project ``mcp.json``; silently
    ignoring them on a plugin install would hide a mistyped command.
    """
    if args.mcp_only or (args.root is None and not args.force):
        return False

    print(
        "dekko: --root and --force only apply with --mcp-only",
        file=sys.stderr,
    )
    return True


def _cursor_root(args: argparse.Namespace) -> Path:
    """The project a ``cursor --mcp-only`` target edits."""
    return Path(args.root or ".").resolve()


def _install_cursor(args: argparse.Namespace) -> int:
    """Handle ``dekko install cursor [--mcp-only]``."""
    if _cursor_mcp_flags_misused(args):
        return 2

    if args.mcp_only:
        return cursor_mod.install_mcp(_cursor_root(args), force=args.force)

    return cursor_mod.install_plugin(
        Path(str(_pkg_files("dekko"))) / "_plugin",
    )


def _uninstall_cursor(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall cursor [--mcp-only]``."""
    if _cursor_mcp_flags_misused(args):
        return 2

    if args.mcp_only:
        return cursor_mod.uninstall_mcp(_cursor_root(args), force=args.force)

    return cursor_mod.uninstall_plugin()


def _cline_config(args: argparse.Namespace) -> Path | None:
    """The explicit ``--config`` path of a ``cline`` target, or None."""
    return Path(args.config) if args.config else None


def _install_cline(args: argparse.Namespace) -> int:
    """Handle ``dekko install cline``."""
    return cline_mod.install(_cline_config(args), args.scope, force=args.force)


def _uninstall_cline(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall cline``."""
    return cline_mod.uninstall(
        _cline_config(args), args.scope, force=args.force
    )


def _install_claude_md(args: argparse.Namespace) -> int:
    """Handle ``dekko install claude-md``."""
    return policy_md_mod.install(Path(args.root).resolve(), "claude")


def _uninstall_claude_md(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall claude-md``."""
    return policy_md_mod.uninstall(Path(args.root).resolve(), "claude")


def _add_agents_md_target_args(parser: argparse.ArgumentParser) -> None:
    """Attach the ``agents-md`` target's options."""
    parser.add_argument(
        "--root",
        default=".",
        metavar="DIR",
        help="repo root whose AGENTS.md to edit (default: cwd)",
    )


def _install_agents_md(args: argparse.Namespace) -> int:
    """Handle ``dekko install agents-md``."""
    return policy_md_mod.install(Path(args.root).resolve(), "agents")


def _uninstall_agents_md(args: argparse.Namespace) -> int:
    """Handle ``dekko uninstall agents-md``."""
    return policy_md_mod.uninstall(Path(args.root).resolve(), "agents")


@dataclasses.dataclass(frozen=True)
class InstallTarget:
    """One thing ``dekko install`` / ``dekko uninstall`` can wire up.

    Attributes:
        name: The target word, as in ``dekko install <name>``.
        summary: What the target is, as a noun phrase; the parsers
            prefix it with "install" or "remove" for ``--help``.
        add_args: Attaches the target's own options to its parser.
        install: Handler for ``dekko install <name>``.
        uninstall: Handler for ``dekko uninstall <name>``.
        previewable: Whether ``--dry-run`` is honored. True only for a
            target that shells out to a client CLI, where the preview
            is the command line; a file-editing target has none.
    """

    name: str
    summary: str
    add_args: Callable[[argparse.ArgumentParser], None]
    install: Callable[[argparse.Namespace], int]
    uninstall: Callable[[argparse.Namespace], int]
    previewable: bool


INSTALL_TARGETS: tuple[InstallTarget, ...] = (
    InstallTarget(
        name="claude",
        summary="the Claude Code plugin (MCP server, skills, slash "
        "commands), or with --mcp-only just the MCP server",
        add_args=_add_claude_target_args,
        install=_install_claude,
        uninstall=_uninstall_claude,
        previewable=True,
    ),
    InstallTarget(
        name="codex",
        summary="the OpenAI Codex plugin (MCP server, skills), or with "
        "--mcp-only just the MCP server",
        add_args=_add_codex_target_args,
        install=_install_codex,
        uninstall=_uninstall_codex,
        previewable=True,
    ),
    InstallTarget(
        name="cursor",
        summary="the Cursor plugin (MCP server, skills) in "
        "~/.cursor/plugins/local, or with --mcp-only just the MCP server "
        "in this repo's .cursor/mcp.json",
        add_args=_add_cursor_target_args,
        install=_install_cursor,
        uninstall=_uninstall_cursor,
        previewable=False,
    ),
    InstallTarget(
        name="cline",
        summary="the MCP server entry in Cline's cline_mcp_settings.json",
        add_args=_add_cline_target_args,
        install=_install_cline,
        uninstall=_uninstall_cline,
        previewable=False,
    ),
    InstallTarget(
        name="claude-md",
        summary="the dekko usage-policy block in this repo's CLAUDE.md",
        add_args=_add_claude_md_target_args,
        install=_install_claude_md,
        uninstall=_uninstall_claude_md,
        previewable=False,
    ),
    InstallTarget(
        name="agents-md",
        summary="the dekko usage-policy block in this repo's AGENTS.md "
        "(read by Codex and other agents)",
        add_args=_add_agents_md_target_args,
        install=_install_agents_md,
        uninstall=_uninstall_agents_md,
        previewable=False,
    ),
)

_INSTALL_VERBS = (
    ("install", "install", "wire dekko into a client or file"),
    ("uninstall", "remove", "remove what 'dekko install' wired up"),
)


def _add_install_parsers(sub: argparse._SubParsersAction) -> None:
    """Attach ``install`` and ``uninstall``, one sub-parser per target.

    Every target gets ``--dry-run``. A target that can't preview hides
    it from ``--help`` but still parses it, so ``run_install_target``
    can refuse it by name instead of argparse's bare "unrecognized
    arguments".
    """
    for verb, action, about in _INSTALL_VERBS:
        p_verb = sub.add_parser(verb, help=about, description=about)
        targets = p_verb.add_subparsers(
            dest="target", required=True, title="targets"
        )
        for target in INSTALL_TARGETS:
            text = f"{action} {target.summary}"
            p_target = targets.add_parser(
                target.name, help=text, description=text
            )
            target.add_args(p_target)
            p_target.add_argument(
                "--dry-run",
                action="store_true",
                help=(
                    "print the command(s) that would run instead of "
                    "running them"
                    if target.previewable
                    else argparse.SUPPRESS
                ),
            )
            p_target.set_defaults(func=run_install_target, verb=verb)


def run_install_target(args: argparse.Namespace) -> int:
    """Handle ``dekko install <target>`` and ``dekko uninstall <target>``.

    Args:
        args: Parsed arguments; ``verb`` and ``target`` name the action.

    Returns:
        The handler's exit code, or ``2`` for ``--dry-run`` on a target
        with no preview.
    """
    target = next(t for t in INSTALL_TARGETS if t.name == args.target)
    if args.dry_run and not target.previewable:
        names = ", ".join(
            f"'{t.name}'" for t in INSTALL_TARGETS if t.previewable
        )
        print(
            f"dekko: --dry-run works with {names} only; "
            f"'{target.name}' edits a file and has no preview",
            file=sys.stderr,
        )
        return 2

    if args.verb == "install":
        return target.install(args)

    return target.uninstall(args)


def _find_ancestor_map_root(path: Path) -> Path | None:
    """Nearest ancestor directory (at or above ``path``) already
    holding a ``.dekko/`` map, or ``None``.

    Checks for an existing map *before* checking for a ``.git``
    boundary at each level, not after -- the directory holding the map
    is almost always also the git root (an ordinary top-level
    ``dekko map .``), so checking ``.git`` first would immediately
    short-circuit the walk right at the one directory this function
    exists to find, defeating the check in the overwhelmingly common
    case. A ``.git`` found at a level with no map of its own still
    stops the walk (return ``None``) -- that boundary marks a distinct,
    nested git repository (e.g. a submodule) between ``path`` and
    whatever might be further up, not a subtree of the same repo.
    Mapping a nested git repo as its own root is a legitimate,
    intentional use case, not the footgun this function exists to
    catch -- ``path`` itself is checked first (not just its ancestors)
    so that mapping a submodule directory directly is never flagged,
    regardless of what sits above it, and a directory that already has
    its own map is never reported as its own "ancestor" (re-mapping a
    directory in place is not the orphan-root surprise). A submodule's
    ``.git`` is often a file (pointing at ``.git/modules/<name>``)
    rather than a directory in modern git -- ``Path.exists()`` is true
    for either, so no special-casing needed.
    """
    target = path.resolve()
    current = target
    while True:
        has_map = (current / ".dekko" / "map.json").exists() or (
            current / ".dekko" / "provenance.json"
        ).exists()
        if has_map:
            return current if current != target else None
        if (current / ".git").exists():
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _reject_orphan_root(
    directory: str, subpath: str | None, force_new_root: bool
) -> int | None:
    """Detect ``dekko map <subdir-of-an-already-mapped-repo>`` given as
    a single positional argument.

    ``dekko map``'s ``[DIR] [SUBPATH]`` positional order means a
    one-arg invocation intending "re-map just this subtree" (the
    natural reading if the argument order isn't memorized) is instead
    read as "treat this directory as a brand-new repo root", silently
    forking a second, independent ``.dekko/`` tree nested inside the
    subdirectory (only noticeable via ``git status`` surfacing the
    untracked nested directory).

    Only fires when no ``subpath`` was given (a real two-arg
    ``dekko map ROOT SUBPATH`` is never ambiguous this way) and
    ``directory`` isn't ``"."`` (mapping the cwd is never a
    subdirectory surprise). ``force_new_root`` is the escape hatch for
    the legitimate case — a vendored subproject deliberately mapped in
    isolation without its own git submodule boundary.

    Args:
        directory: The raw ``DIR`` argument as the user typed it (used
            verbatim in the suggested-command message).
        subpath: The parsed ``SUBPATH`` positional, if any.
        force_new_root: Whether ``--force-new-root`` was passed.

    Returns:
        ``2`` (caller should return without mapping) when the
        orphan-root pattern is detected; ``None`` to let the run
        proceed.
    """
    if subpath is not None or directory == "." or force_new_root:
        return None
    resolved = Path(directory).resolve()
    ancestor = _find_ancestor_map_root(resolved)
    if ancestor is None:
        return None
    rel = resolved.relative_to(ancestor)
    print(
        f"dekko: '{directory}' is a subdirectory of an already-mapped "
        f"repo at '{ancestor}' -- did you mean 'dekko map {ancestor} "
        f"{rel}'? Pass --force-new-root to map '{directory}' as its "
        "own independent repo root anyway.",
        file=sys.stderr,
    )
    return 2


def _cmd_map(args: argparse.Namespace) -> int:
    """Adapter: ``dekko map DIR`` → ``run_map`` namespace."""
    code = _reject_orphan_root(
        args.dir, args.subpath, getattr(args, "force_new_root", False)
    )
    if code is not None:
        return code
    args.map_dir = args.dir
    return repo_ops.run_map(args)


def _read_index(
    args: argparse.Namespace,
) -> tuple[mapfile.MapIndex | None, int]:
    """Load (auto-regen) the index for a read command, applying filters.

    Args:
        args: Parsed namespace carrying ``root``, ``no_regen``, and
            ``no_tests``.

    Returns:
        ``(index, exit_code)`` — index is ``None`` on failure.
    """
    root = Path(args.root).resolve()
    index, code = repo_ops.load_or_regen(root, args.no_regen)
    if index is None:
        return None, code
    if getattr(args, "no_tests", False):
        index = index.without_tests()
    return index, 0


def _lang_has_no_exception_data(action: str, lang: str | None) -> bool:
    """Reject ``throws``/``catches --lang L`` for a language with no data.

    Those actions read ``--lang`` as a result filter, and a language
    whose throws and catches dekko never extracts (Rust, Go) would
    answer with an always-empty list instead of saying it can't.

    Returns:
        ``True`` (with the reason printed) when the call should exit 2.
    """
    if action not in ("throws", "catches") or lang is None:
        return False
    if languages.exception_handling_supported(lang):
        return False
    supported = sorted(
        name
        for name in languages.SPEC_BY_NAME
        if languages.exception_handling_supported(name)
    )
    print(
        f"dekko: '{action}' has no {lang} data (throws and catches are "
        f"extracted for {', '.join(supported)} only)",
        file=sys.stderr,
    )

    return True


def _note_ignored_walk_flags(args: argparse.Namespace) -> None:
    """Say so when ``--transitive``/``--depth`` ride on an action that
    doesn't walk, instead of answering one hop as if they'd been read."""
    if args.action in ("supertypes", "subtypes", "throws"):
        return
    if not args.transitive and args.depth is None:
        return
    print(
        f"dekko: note: --transitive/--depth doesn't apply to "
        f"'{args.action}'; it walks supertypes, subtypes and throws. For "
        "call chains use 'dekko trace' or 'dekko workset'",
        file=sys.stderr,
    )


def run_query(args: argparse.Namespace) -> int:
    """Handle ``dekko query``.

    ``target`` is an optional positional at the argparse level (see
    ``build_subcommand_parser``) purely so ``env --list`` can omit it
    — every other action still requires it, enforced here rather than
    by argparse, since argparse's own "required" plumbing can't
    express "required unless this other flag is set" (mirrors
    ``run_workset``'s ``--symbol``/``REV`` mutual-exclusion check).
    """
    if args.target is None and not (args.action == "env" and args.env_list):
        print(
            f"dekko: '{args.action}' requires TARGET "
            "(only 'env --list' can omit it)",
            file=sys.stderr,
        )
        return query.EXIT_USAGE_ERROR
    if _lang_has_no_exception_data(args.action, args.lang):
        return query.EXIT_USAGE_ERROR
    _note_ignored_walk_flags(args)
    index, code = _read_index(args)
    if index is None:
        return code
    return query.run(
        index,
        args.action,
        args.target or "",
        as_json=args.as_json,
        limit=query.effective_limit(args.limit, args.budget),
        sites=args.sites,
        notes=args.notes,
        budget=args.budget,
        exact=args.exact,
        transitive=args.transitive,
        relation=args.relation,
        min_shared=args.min_shared,
        depth=(
            query.DEFAULT_THROWS_DEPTH if args.depth is None else args.depth
        ),
        env_list=args.env_list,
        lang=args.lang,
    )


def run_outline(args: argparse.Namespace) -> int:
    """Handle ``dekko outline <path>``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return outline_mod.run(
        index,
        args.target,
        root=Path(args.root).resolve(),
        budget=args.budget,
        limit=outline_mod.effective_limit(args.limit, args.budget),
        as_json=args.as_json,
    )


def run_context(args: argparse.Namespace) -> int:
    """Handle ``dekko context``."""
    index, code = _read_index(args)
    if index is None:
        return code
    root = Path(args.root).resolve()
    task = relevance.task_context(args.task, root) if args.task else None
    return contextpack.run(
        index,
        args.target,
        hops=args.hops,
        budget=args.budget,
        as_json=args.as_json,
        root=root,
        with_source=args.with_source,
        notes=args.notes,
        task=task,
        all_imports=args.all_imports,
    )


def run_trace(args: argparse.Namespace) -> int:
    """Handle ``dekko trace <from> <to>``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return trace.run(
        index,
        args.frm,
        args.to,
        max_paths=args.max_paths,
        as_json=args.as_json,
    )


def run_diff(args: argparse.Namespace) -> int:
    """Handle ``dekko diff [REV]``."""
    root = Path(args.root).resolve()
    return diff.run(
        root,
        args.rev,
        as_json=args.as_json,
        limit=args.limit,
        jobs=repo_ops.resolve_workers(getattr(args, "jobs", 0)),
        budget=getattr(args, "budget", diff.DEFAULT_BUDGET),
        no_regen=getattr(args, "no_regen", False),
    )


def run_affected(args: argparse.Namespace) -> int:
    """Handle ``dekko affected [REV]``."""
    root = Path(args.root).resolve()
    return affected.run(
        root,
        args.rev,
        as_json=args.as_json,
        limit=args.limit,
        budget=args.budget,
        jobs=repo_ops.resolve_workers(getattr(args, "jobs", 0)),
        show_possible=getattr(args, "show_possible", False),
        no_regen=getattr(args, "no_regen", False),
    )


def run_workset(args: argparse.Namespace) -> int:
    """Handle ``dekko workset [REV] | --symbol NAME [--type-impact]``."""
    if args.symbol is not None and args.rev is not None:
        print("dekko: give a REV or --symbol, not both", file=sys.stderr)
        return workset_mod.EXIT_ERROR
    if args.type_impact and args.symbol is None:
        print(
            "dekko: --type-impact requires --symbol (a rev diff has no "
            "single target type)",
            file=sys.stderr,
        )
        return workset_mod.EXIT_ERROR
    root = Path(args.root).resolve()
    task = relevance.task_context(args.task, root) if args.task else None
    return workset_mod.run(
        root,
        args.rev,
        args.symbol,
        budget=args.budget,
        packs=args.packs,
        as_json=args.as_json,
        no_regen=args.no_regen,
        task=task,
        jobs=repo_ops.resolve_workers(getattr(args, "jobs", 0)),
        type_impact=args.type_impact,
    )


def run_search(args: argparse.Namespace) -> int:
    """Handle ``dekko search "<query>"``.

    Unlike the other read commands, ``search`` defaults to *excluding*
    test-path symbols (opt in with ``--include-tests``) rather than
    the ``--no-tests`` opt-out convention every other read command
    uses — a relevance-ranked result competing for a rank slot
    shouldn't default to including test noise the way an exhaustive
    caller list should default to completeness (deliberate
    deviation).
    """
    query_text = " ".join(args.query)
    root = Path(args.root).resolve()
    index, code = repo_ops.load_or_regen(root, args.no_regen)
    if index is None:
        return code
    excluded_test_count = 0
    if not args.include_tests:
        filtered = index.without_tests()
        excluded_test_count = len(index.symbols_by_id) - len(
            filtered.symbols_by_id
        )
        index = filtered
    kinds = search.parse_kinds(args.kind)
    return search.run(
        index,
        query_text,
        kinds=kinds,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
        root=root,
        scorer_name=args.scorer,
        excluded_test_count=excluded_test_count,
    )


def run_docs(args: argparse.Namespace) -> int:
    """Handle ``dekko docs``."""
    if not args.stale:
        print(
            "dekko docs: nothing to do; pass --stale to list doc rot",
            file=sys.stderr,
        )
        return 2
    index, _ = _read_index(args)
    if index is None:
        # Exit 1 means "stale docs found"; without a map there is no
        # answer, and CI must not read that as rot.
        return docs_mod.EXIT_CANNOT_TELL
    return docs_mod.run_stale(
        index,
        Path(args.root).resolve(),
        args.paths,
        include_all=args.all,
        kinds=args.kind,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
    )


def run_unused(args: argparse.Namespace) -> int:
    """Handle ``dekko unused``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return unused.run(
        index,
        tuple(args.roots),
        as_json=args.as_json,
        limit=args.limit,
        budget=args.budget,
        kinds=args.kinds,
        suspect=args.suspect,
        dispatch=args.dispatch,
    )


def run_stats(args: argparse.Namespace) -> int:
    """Handle ``dekko stats``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return stats.run(index, args.top, as_json=args.as_json)


def run_ambiguous(args: argparse.Namespace) -> int:
    """Handle ``dekko ambiguous``."""
    if args.name is not None and args.by is not None:
        print("dekko: give --by or --name, not both", file=sys.stderr)
        return ambiguous.EXIT_ERROR
    index, code = _read_index(args)
    if index is None:
        return code
    return ambiguous.run(
        index,
        by=args.by,
        name=args.name,
        top=args.top,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
    )


def run_deps(args: argparse.Namespace) -> int:
    """Handle ``dekko deps``."""
    if args.file_positional is not None and args.file is not None:
        print(
            "dekko: give FILE or --file, not both",
            file=sys.stderr,
        )
        return deps.EXIT_ERROR
    file_arg = args.file if args.file is not None else args.file_positional
    given = sum(
        (
            file_arg is not None,
            bool(args.cycles),
            args.export_fmt is not None,
        )
    )
    if given > 1:
        print(
            "dekko: give one of FILE, --cycles, --export, not several",
            file=sys.stderr,
        )
        return deps.EXIT_ERROR
    index, code = _read_index(args)
    if index is None:
        return code
    out = Path(args.output) if args.output else None
    return deps.run(
        index,
        file=file_arg,
        cycles=args.cycles,
        top=args.top,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
        export_fmt=args.export_fmt,
        max_nodes=args.max_nodes,
        out_path=out,
        root=Path(args.root).resolve(),
    )


def run_summary(args: argparse.Namespace) -> int:
    """Handle ``dekko summary``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return summary.run(
        index, as_json=args.as_json, budget=args.budget, docs=args.docs
    )


def run_communities(args: argparse.Namespace) -> int:
    """Handle ``dekko communities``."""
    index, code = _read_index(args)
    if index is None:
        return code
    return communities.run(
        index,
        args.target,
        tests=args.tests,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
        docs=args.docs,
    )


def run_lean(args: argparse.Namespace) -> int:
    """Handle ``dekko lean``."""
    index, code = _read_index(args)
    if index is None:
        return code
    out = Path(args.output).resolve() if args.output else None
    root = Path(args.root).resolve()
    task = relevance.task_context(args.task, root) if args.task else None
    return render_lean.run(
        index,
        root,
        budget=args.budget,
        as_json=args.as_json,
        out_path=out,
        task=task,
        dense=args.dense,
    )


def run_ledger(args: argparse.Namespace) -> int:
    """Handle ``dekko ledger``."""
    transcript = Path(args.transcript).resolve() if args.transcript else None
    return ledger_mod.run(
        Path(args.root).resolve(),
        transcript,
        args.session,
        args.budget,
        as_json=args.as_json,
    )


def _add_hooks_agent_flag(parser: argparse.ArgumentParser) -> None:
    """Add the ``--agent`` choice shared by every ``hooks`` action."""
    parser.add_argument(
        "--agent",
        choices=hooks_mod.AGENTS,
        default="claude",
        help="which agent's hooks: claude (.claude/settings.json), "
        "codex (.codex/hooks.json) or cursor (.cursor/hooks.json) "
        "(default: claude)",
    )


def run_hooks_install(args: argparse.Namespace) -> int:
    """Handle ``dekko hooks install``."""
    events = args.enable or ["session-start"]
    return hooks_mod.install(
        Path(args.root).resolve(),
        events,
        strict=args.strict,
        agent=args.agent,
    )


def run_hooks_uninstall(args: argparse.Namespace) -> int:
    """Handle ``dekko hooks uninstall``."""
    return hooks_mod.uninstall(Path(args.root).resolve(), args.agent)


def run_hooks_run(args: argparse.Namespace) -> int:
    """Handle ``dekko hooks run <event>`` (reads JSON on stdin)."""
    return hooks_mod.dispatch(
        args.event,
        sys.stdin.read(),
        strict=args.strict,
        agent=args.agent,
    )


def run_daemon_start(args: argparse.Namespace) -> int:
    """Handle ``dekko daemon start``."""
    return daemon_mod.start(Path(args.root).resolve(), args.idle_timeout)


def run_daemon_stop(args: argparse.Namespace) -> int:
    """Handle ``dekko daemon stop``."""
    return daemon_mod.stop(Path(args.root).resolve())


def run_daemon_status(args: argparse.Namespace) -> int:
    """Handle ``dekko daemon status``."""
    return daemon_mod.status(Path(args.root).resolve(), args.as_json)


def run_daemon_serve(args: argparse.Namespace) -> int:
    """Handle ``dekko daemon _serve`` (internal daemon process entry).

    Not meant to be invoked directly by a human -- this is the
    command ``daemon.start()`` spawns as a detached background
    process; it blocks in ``serve_daemon``'s accept loop until an
    explicit ``dekko daemon stop`` or the idle timeout fires.
    """
    return daemon_mod.serve_daemon(
        Path(args.root).resolve(), args.idle_timeout
    )


def run_orient(args: argparse.Namespace) -> int:
    """Handle ``dekko orient [--read PATH]``."""
    return orient_mod.run(
        Path(args.root).resolve(),
        args.read_path,
        budget=args.budget,
        threshold=args.threshold,
        as_json=args.as_json,
        no_regen=args.no_regen,
    )


def run_note(args: argparse.Namespace) -> int:
    """Handle ``dekko note add|list|rm``."""
    if args.note_action == "add":
        return _note_add(args)
    if args.note_action in ("rm", "remove"):
        return _note_rm(args)
    return _note_list(args)


def _resolve_for_note(root: Path, target: str) -> tuple[Symbol | None, int]:
    """Resolve a note target to a symbol (no map regeneration).

    Returns the full ``Symbol``, not just its id — ``note add``/``note
    rm`` echo the symbol's line alongside its id so that a ``:LINE``-
    qualified target used to disambiguate an overload set (see
    ``query``'s module docstring) stays visibly disambiguated in the
    command's own output, not just in ``Symbol.id``'s ``#N`` suffix
    (the id-only echo doesn't visibly show *which* overload was
    picked, even though the id itself already anchors each overload
    to a distinct notes-file key).
    """
    index = mapfile.load_map(root)
    if index is None:
        print(f"dekko: no map under {root} (run `dekko map`)", file=sys.stderr)
        return None, 5
    sym, candidates = query.resolve_target(index, target)
    if sym is None:
        return None, query.report_unresolved(target, candidates, index)
    return sym, 0


def _note_add(args: argparse.Namespace) -> int:
    """Anchor a note to a resolved symbol."""
    root = Path(args.root).resolve()
    sym, code = _resolve_for_note(root, args.target)
    if sym is None:
        return code
    notes_mod.add(root, sym.id, args.text)
    if args.as_json:
        print(
            json.dumps(
                {
                    "symbol": sym.id,
                    "path": sym.path,
                    "line": sym.start_line,
                    "text": args.text,
                }
            )
        )
    else:
        print(f"dekko: noted {sym.id} ({sym.path}:{sym.start_line})")
    return 0


def _note_rm(args: argparse.Namespace) -> int:
    """Remove one note (or all) from a resolved symbol."""
    root = Path(args.root).resolve()
    sym, code = _resolve_for_note(root, args.target)
    if sym is None:
        return code
    removed = notes_mod.remove(root, sym.id, args.index)
    if args.as_json:
        print(
            json.dumps(
                {
                    "symbol": sym.id,
                    "path": sym.path,
                    "line": sym.start_line,
                    "removed": removed,
                }
            )
        )
    else:
        print(
            f"dekko: removed {removed} note(s) from "
            f"{sym.id} ({sym.path}:{sym.start_line})"
        )
    return 0


def _note_list(args: argparse.Namespace) -> int:
    """List notes: all, orphaned, or for a single symbol."""
    root = Path(args.root).resolve()
    if args.orphaned:
        index, code = repo_ops.load_or_regen(root, args.no_regen)
        if index is None:
            return code
        data = notes_mod.orphaned(root, set(index.symbols_by_id))
    elif args.target is not None:
        sym, code = _resolve_for_note(root, args.target)
        if sym is None:
            return code
        all_notes = notes_mod.load(root)
        data = {sym.id: all_notes.get(sym.id, [])}
    else:
        data = notes_mod.load(root)
    if args.as_json:
        print(json.dumps(data, indent=2))
        return 0
    if not any(data.values()):
        print("dekko: no notes")
        return 0
    for sym_id, records in sorted(data.items()):
        for record in records:
            print(f"{sym_id}: {record.get('text', '')}")
    return 0


def run_export(args: argparse.Namespace) -> int:
    """Handle ``dekko export``."""
    root = Path(args.root).resolve()
    index, code = repo_ops.load_or_regen(root, args.no_regen)
    if index is None:
        return code
    if args.fmt == "html":
        out = (
            Path(args.output)
            if args.output
            else root / cache_mod.CACHE_DIR / "map.html"
        )
        return render_html.run(index, out)
    out = Path(args.output) if args.output else None
    return export.run(index, args.fmt, args.scope, args.max_nodes, out)


def run_serve(args: argparse.Namespace) -> int:
    """Handle ``dekko serve --mcp``."""
    if not args.mcp:
        print(
            "dekko: serve requires --mcp (the only transport)",
            file=sys.stderr,
        )
        return 2
    return server.serve(Path(args.root), no_regen=args.no_regen)


def run_status(args: argparse.Namespace) -> int:
    """Handle ``dekko status`` (never regenerates).

    Reads only the small provenance sidecar (``mapfile.
    load_provenance``) rather than the full ``map.json`` — this
    command only ever needs the freshness stamp, not the parsed
    symbol/call graph other read commands pay to build. Falls back to
    a full ``mapfile.load_map`` for maps written before the sidecar
    existed (or with a missing/corrupt one), matching its prior
    behavior exactly.
    """
    root = Path(args.root).resolve()
    prov = mapfile.load_provenance(root)
    if prov is not None:
        fresh = mapfile.check_freshness_provenance(root, prov)
    else:
        index = mapfile.load_map(root)
        if index is None:
            if args.as_json:
                print(json.dumps({"status": "missing"}))
            else:
                print(
                    f"dekko: no map.json under {root} - run `dekko map`",
                    file=sys.stderr,
                )
            return 1
        fresh = mapfile.check_freshness(root, index)
        prov = index.provenance

    unsupported = (prov or {}).get("unsupported")
    build_scripts = (prov or {}).get("build_scripts")
    too_large = (prov or {}).get("too_large")
    if args.as_json:
        doc = {
            "status": "fresh" if fresh.fresh else "stale",
            "reason": fresh.reason,
            "added": fresh.added,
            "removed": fresh.removed,
            "changed": fresh.changed,
            "unsupported": unsupported,
            "build_scripts": build_scripts,
            "too_large": too_large,
        }
        if fresh.reason == "version":
            # Distinguish a genuine tool_version bump
            # (reinstall fixes it) from a spec_hash-only drift on a
            # long-lived process (only a restart fixes it) — gated
            # behind reason == "version" so the common-case JSON shape
            # (content/missing/fresh) is unchanged for existing
            # consumers.
            doc["version_stale"] = fresh.version_stale
            doc["spec_stale"] = fresh.spec_stale
            doc["built_version"] = fresh.built_version
            doc["running_version"] = fresh.running_version
            doc["built_spec_hash"] = fresh.built_spec_hash
            doc["running_spec_hash"] = fresh.running_spec_hash
        print(json.dumps(doc, indent=2))
        return 0 if fresh.fresh else 1

    if fresh.fresh:
        _print_fresh_status(prov)
        return 0

    _print_stale_status(fresh, prov)
    return 1


def _print_fresh_status(provenance: dict | None) -> None:
    """Print the one-line ``dekko status`` message for a fresh map."""
    prov = provenance or {}
    commit = (prov.get("git_commit") or "no git")[:12]
    n = len(prov.get("files", {}))
    print(f"dekko: map fresh ({n} files, commit {commit})")
    _print_skip_notes(prov)


def _print_skip_notes(provenance: dict | None) -> None:
    """Print what the map left out: coverage gaps, then build scripts."""
    note = mapfile.format_unsupported(provenance)
    if note:
        print(f"  {note}")

    scripts = mapfile.format_build_scripts(provenance)
    if scripts:
        print(f"  build scripts: {scripts}")


def _print_stale_status(
    fresh: mapfile.Freshness, provenance: dict | None
) -> None:
    """Print the ``dekko status`` message for a stale map.

    A ``reason="version"`` verdict has no added/removed/changed lists
    to show (``check_freshness`` returns immediately on a version
    mismatch, before diffing file content) — print the actionable
    built-vs-running note instead.
    """
    print("dekko: map is stale")
    if fresh.reason == "version":
        print(f"  {_version_stale_note(fresh)}")
        return
    _print_skip_notes(provenance)
    for title, items in (
        ("added", fresh.added),
        ("changed", fresh.changed),
        ("removed", fresh.removed),
    ):
        for path in items[:10]:
            print(f"  {title}: {path}")
        if len(items) > 10:
            print(f"  ... and {len(items) - 10} more {title}")


def _version_stale_note(fresh: mapfile.Freshness) -> str:
    """One-line explanation for a ``reason="version"`` freshness verdict.

    ``dekko status``/``dekko doctor`` used to build this
    string straight from raw ``provenance``/``_pkg_version`` values,
    which only ever named a ``tool_version`` mismatch — a long-lived
    process stale on ``spec_hash`` alone (identical ``tool_version`` on
    both sides) read as a self-contradictory "built by dekko X,
    running X" with no explanation. This now shares the same
    signal-naming logic the MCP ``map_status`` tool already used
    (``mapfile.describe_version_stale``), so both surfaces name the
    same differentiator the same way.
    """
    return f"{mapfile.describe_version_stale(fresh)} — run `dekko map`"


def run_doctor(args: argparse.Namespace) -> int:
    """Handle ``dekko doctor`` (never regenerates, never auto-fixes).

    Diagnoses PATH shadowing, map freshness, and every opt-in layer's
    install state (MCP registration, plugin, hooks, the CLAUDE.md
    policy block) in one composed report — see
    ``dekko.integrations.doctor`` for the individual checks. Exits
    ``2`` only for a genuinely broken invocation (``--root`` pointing
    at something that isn't a directory at all); every other gap it
    finds is advisory and still exits ``0``, matching ``dekko
    orient``'s contract — an uninstalled opt-in layer is not a broken
    invocation.
    """
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"dekko: not a directory: {root}", file=sys.stderr)
        return 2
    return doctor_mod.run(root, args.as_json)


def run_sanity(args: argparse.Namespace) -> int:
    """Handle ``dekko sanity`` — automates the ``dekko-verify`` skill.

    Loads the map unfiltered (``sanity.run`` applies its own test-
    inclusion default rather than the generic ``--no-tests`` every
    other read command uses — see ``sanity``'s module docstring for
    why the default needed to differ here).

    ``--unused NAME`` selects a query mode the same way ``--usages``
    does, so the two are mutually exclusive; ``NAME`` stands in for
    the positional ``target`` in that mode, which is why ``target``
    itself is optional at the parser level (``nargs="?"``) but exactly
    one of ``target``/``--all``/``--unused`` must supply the name (or
    select the sweep) to resolve.

    ``--all`` selects a fourth, sweep mode (``sanity_mod.run_all``)
    that dispenses with a single target entirely — it's validated
    first and dispatched separately, since it's callers-mode only and
    mutually exclusive with both ``--usages`` and ``--unused`` (see
    ``run_all``'s own docstring).
    """
    if args.all:
        if args.usages:
            print(
                "dekko: --all sweeps callers only; it doesn't support "
                "--usages mode",
                file=sys.stderr,
            )
            return 2
        if args.unused:
            print(
                "dekko: --all sweeps callers only; it doesn't support "
                "--unused mode",
                file=sys.stderr,
            )
            return 2
        if args.target:
            print("dekko: give a target or --all, not both", file=sys.stderr)
            return 2
        root = Path(args.root).resolve()
        index, code = repo_ops.load_or_regen(root, args.no_regen)
        if index is None:
            return code
        return sanity_mod.run_all(
            index,
            root,
            include_tests=args.include_tests,
            jobs=args.jobs,
            max_names=args.max_names,
            fail_on_unexplained=args.fail_on_unexplained,
            limit=args.limit,
            budget=args.budget,
            as_json=args.as_json,
        )

    if args.usages and args.unused:
        print("dekko: give --usages or --unused, not both", file=sys.stderr)
        return 2
    target = args.unused if args.unused else args.target
    if target is None:
        print(
            "dekko: sanity requires a target (or --all, or --unused NAME)",
            file=sys.stderr,
        )
        return 2
    root = Path(args.root).resolve()
    index, code = repo_ops.load_or_regen(root, args.no_regen)
    if index is None:
        return code
    return sanity_mod.run(
        index,
        target,
        root,
        usages=args.usages,
        unused=bool(args.unused),
        include_tests=args.include_tests,
        limit=args.limit,
        budget=args.budget,
        as_json=args.as_json,
        group_by_file=args.group_by_file,
        root_globs=tuple(getattr(args, "roots", None) or ()),
    )


def _legacy_main(args_list: list[str]) -> int:
    """Parse and dispatch the legacy flag-based invocation."""
    parser = build_legacy_parser()
    args = parser.parse_args(args_list)
    _reject_stray_dry_run(parser, args)

    if args.claude_install:
        return claude_install(dry_run=args.dry_run)

    if args.claude_uninstall:
        return claude_uninstall(dry_run=args.dry_run)

    if args.claude_md_install:
        return policy_md_mod.install(Path(args.root).resolve(), "claude")

    if args.claude_md_uninstall:
        return policy_md_mod.uninstall(Path(args.root).resolve(), "claude")

    if args.mcp_install:
        return mcp_install(dry_run=args.dry_run)

    if args.mcp_uninstall:
        return mcp_uninstall(dry_run=args.dry_run)

    if args.cline_install:
        config = Path(args.cline_config) if args.cline_config else None
        return cline_mod.install(
            config, args.cline_scope, force=args.cline_force
        )

    if args.cline_uninstall:
        config = Path(args.cline_config) if args.cline_config else None
        return cline_mod.uninstall(
            config, args.cline_scope, force=args.cline_force
        )

    return _legacy_map_dispatch(args)


def _reject_stray_dry_run(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Exit 2 when ``--dry-run`` rides on an action that can't honor it.

    Only the four ``claude`` CLI actions have a preview; every other
    action would ignore the flag and write for real, the opposite of
    what the person asked for.
    """
    previewable = (
        args.claude_install
        or args.claude_uninstall
        or args.mcp_install
        or args.mcp_uninstall
    )
    if args.dry_run and not previewable:
        parser.error(
            "--dry-run works with --claude-install, --claude-uninstall, "
            "--mcp-install and --mcp-uninstall only (or 'dekko install "
            "claude --dry-run')"
        )


def _unknown_command(word: str) -> int:
    """Reject a bare word that isn't a subcommand, and exit 2.

    The legacy parser takes one bare positional (``--map DIR SUBPATH``),
    so a mistyped command (``dekko serach``) used to land there and
    print the help with exit 0, which reads as success to a script.

    Args:
        word: The word as typed.

    Returns:
        ``2``.
    """
    print(f"dekko: unknown command '{word}'", file=sys.stderr)
    close = difflib.get_close_matches(word, SUBCOMMANDS, n=1, cutoff=0.6)
    if close:
        print(f"  did you mean '{close[0]}'?", file=sys.stderr)
    elif Path(word).is_dir():
        print(f"  to map it: dekko map {word}", file=sys.stderr)
    print("  commands: dekko --help", file=sys.stderr)

    return 2


def _legacy_map_dispatch(args: argparse.Namespace) -> int:
    """``_legacy_main``'s tail: the ``--map``/bare-map dispatch.

    Split out purely to keep ``_legacy_main`` under this repo's
    Ruff-enforced cyclomatic-complexity cap -- unrelated to the
    preceding install/uninstall dispatch chain otherwise.
    """
    if args.map_dir is None and args.subpath is not None:
        return _unknown_command(args.subpath)
    if args.map_dir is None:
        build_subcommand_parser().print_help()
        return 0

    code = _reject_orphan_root(
        args.map_dir, args.subpath, getattr(args, "force_new_root", False)
    )
    if code is not None:
        return code

    args.if_stale = False
    return repo_ops.run_map(args)


def _jobs_flag_explicit(args_list: list[str]) -> bool:
    """Whether the raw CLI args explicitly named ``--jobs``.

    argparse can't distinguish "the user passed --jobs 1" from "the
    user passed nothing and got argparse's own default of 1" once
    parsing is done, so this inspects the pre-parse argument list
    directly. Used to gate ``daemon.try_daemon``'s
    cold-rev-cache ``--jobs 0`` override (see that function's
    ``jobs_explicit`` parameter): the override must only kick in when
    the sequential value came from the default, never when the caller
    chose it on purpose (e.g. a memory-constrained CI environment).

    Args:
        args_list: The raw CLI argument list (``--no-daemon`` already
            stripped), as passed to argparse.

    Returns:
        ``True`` if any ``--jobs``/``--jobs=N`` token is present.
    """
    return any(a == "--jobs" or a.startswith("--jobs=") for a in args_list)


def _report_daemon_request_abandoned(
    exc: "daemon_mod.DaemonRequestAbandonedError",
) -> int:
    """Report a timed-out/dropped daemon-routed request, no fallback.

    A client that silently falls back to
    a local ``args.func(args)`` re-run after abandoning a daemon
    request duplicates whatever work the daemon (which has no notion
    of "the client hung up," see ``daemon.py``'s ``_handle_connection``
    docstring) may still be doing in the background, contending with
    it for CPU. ``main()`` calls this instead of falling back whenever
    ``daemon_mod.try_daemon`` raises ``DaemonRequestAbandonedError``.

    Args:
        exc: The abandoned-request exception; its message names the
            underlying cause (timeout, disconnect, malformed reply).
            When its ``jobs`` attribute is ``1``, the
            abandoned request ran sequentially -- the message names
            ``--jobs 0`` as the actual lever likely to avoid a repeat
            timeout, rather than only apologizing.

    Returns:
        ``daemon_mod.EXIT_DAEMON_ABANDONED``.
    """
    hint = ""
    if getattr(exc, "jobs", None) == 1:
        hint = (
            " This request ran with --jobs 1 (sequential); a "
            "cold-rev-cache resolve on a repo this size is "
            "dramatically faster with --jobs 0 (all cores) -- retry "
            "with --no-daemon --jobs 0, or pass --jobs 0 through the "
            "daemon, rather than simply retrying the same command."
        )
    print(
        f"dekko: a daemon-routed request did not respond in time "
        f"({exc}).{hint} The daemon may still be processing it in the "
        "background -- re-running the same command here would "
        "duplicate that work rather than speed it up. Retry with "
        "--no-daemon to force a fresh local run, or retry normally "
        "once the daemon is done.",
        file=sys.stderr,
    )
    return daemon_mod.EXIT_DAEMON_ABANDONED


# What a process killed by SIGPIPE reports (128 + 13), so a reader
# that closed the pipe early (``dekko lean | head``) sees the usual
# status.
EXIT_BROKEN_PIPE = 141


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    A reader that stops early (``| head``) closes the pipe under us;
    that ends the command quietly instead of with a traceback. The
    flush is inside the guard because a buffered write fails only when
    it is flushed, and the interpreter's own exit flush would otherwise
    print ``Exception ignored ... BrokenPipeError``.

    Args:
        argv: Argument list, or ``None`` for ``sys.argv``.

    Returns:
        Process exit code.
    """
    try:
        code = _main(argv)
        sys.stdout.flush()
    except OSError as exc:
        if not _is_closed_pipe(exc):
            raise
        _discard_stdout()
        return EXIT_BROKEN_PIPE

    return code


def _is_closed_pipe(exc: OSError) -> bool:
    """Whether ``exc`` is a write to a pipe whose reader went away.

    ``BrokenPipeError`` on POSIX. Windows reports the same event as
    ``EINVAL`` on the write instead, and only there is that errno read
    this way.
    """
    if isinstance(exc, BrokenPipeError):
        return True

    return os.name == "nt" and exc.errno == errno.EINVAL


def _discard_stdout() -> None:
    """Point the stdout descriptor at the null device.

    Python's documented fix for a closed pipe: the exit-time flush of
    whatever is still buffered then has somewhere to go. A captured
    stdout with no descriptor (tests) has nothing to redirect.
    """
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError):
        return


def _main(argv: list[str] | None) -> int:
    """``main``'s dispatch, outside the closed-pipe guard."""
    args_list = list(sys.argv[1:] if argv is None else argv)

    no_daemon = "--no-daemon" in args_list
    if no_daemon:
        args_list = [a for a in args_list if a != "--no-daemon"]

    if args_list and args_list[0] in SUBCOMMANDS:
        args = build_subcommand_parser().parse_args(args_list)
        if not no_daemon:
            try:
                routed = daemon_mod.try_daemon(
                    args, jobs_explicit=_jobs_flag_explicit(args_list)
                )
            except daemon_mod.DaemonRequestAbandonedError as exc:
                return _report_daemon_request_abandoned(exc)
            if routed is not None:
                exit_code, out, err = routed
                if out:
                    sys.stdout.write(out)
                if err:
                    sys.stderr.write(err)
                return exit_code
        return args.func(args)

    if args_list and args_list[0] in ("-h", "--help"):
        build_subcommand_parser().print_help()
        return 0

    return _legacy_main(args_list)


if __name__ == "__main__":
    sys.exit(main())
