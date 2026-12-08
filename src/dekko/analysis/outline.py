"""Structural outline of a file or directory: signatures, no bodies.

``dekko outline <path>`` renders a file's module doc and every symbol's
signature, first doc line, and line number — the file's shape at roughly
a tenth of the cost of reading it. ``<path>`` may also be a directory,
which rolls every mapped file under it into one budgeted report.

The outline is built entirely from the loaded map; the only file read is
a best-effort size estimate for the "full file vs outline" comparison,
which is simply omitted when the source is unreadable.
"""

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dekko.analysis import doc_outline
from dekko.analysis import docs as docs_mod
from dekko.classify import is_test_path
from dekko.core import languages
from dekko.render.mapfile import MapIndex
from dekko.core.model import TYPE_KINDS, Symbol
from dekko.analysis.query import NO_ROW_LIMIT, paths_matching
from dekko.source import read_lines, repo_path, unmapped_reason
from dekko.textutil import (
    Meter,
    estimate_tokens,
    fit_to_budget,
    oneline,
)

EXIT_OK = 0
EXIT_NOT_FOUND = 3
EXIT_AMBIGUOUS = 4

_DOC_LIMIT = 80

DEFAULT_LIMIT = 200


def effective_limit(limit: int | None, budget: int | None) -> int:
    """Row cap for ``outline``: ``query.effective_limit``'s rule with
    outline's own 200-row default.

    An explicit budget with no explicit limit lets the budget govern
    alone. The CLI's ``--limit`` default used to be a plain 200, so
    ``outline big/ --budget 20000`` stopped at 200 rows while the MCP
    tool (which already applied this rule) returned them all.

    Args:
        limit: The caller's explicit row limit, or ``None``.
        budget: The caller's explicit token budget, or ``None``.
    """
    if limit is not None:
        return limit

    return NO_ROW_LIMIT if budget is not None else DEFAULT_LIMIT


@dataclass
class FileOutline:
    """One file's structural outline, drawn from the map index.

    Attributes:
        path: Repo-relative file path.
        language: Language name, or empty when unknown.
        doc: Module docstring first line, or ``None``.
        error: Parse error message, or ``None``.
        symbols: The file's symbols in definition order.
    """

    path: str
    language: str
    doc: str | None = None
    error: str | None = None
    symbols: list[Symbol] = field(default_factory=list)


def build(index: MapIndex, path: str) -> FileOutline:
    """Assemble the outline of one (already validated) file."""
    return FileOutline(
        path=path,
        language=index.languages_by_path.get(path, ""),
        doc=index.docs_by_path.get(path),
        error=index.errors_by_path.get(path),
        symbols=list(index.symbols_by_path.get(path, [])),
    )


def _under(path: str, prefix: str) -> bool:
    """Whether a repo-relative path sits under a directory prefix."""
    if prefix in ("", "."):
        return True
    return path == prefix or path.startswith(prefix + "/")


def collect_dir(index: MapIndex, prefix: str) -> list[FileOutline]:
    """Outlines of every mapped file under a directory, prod first."""
    norm = prefix.strip("/")
    files = [p for p in index.languages_by_path if _under(p, norm)]
    files.sort(key=lambda p: (is_test_path(p), p))
    return [build(index, p) for p in files]


def _outline_sig(sym: Symbol) -> str:
    """Signature using the bare name; nesting is shown by indentation."""
    if sym.kind in TYPE_KINDS:
        return f"{sym.kind} {sym.name}"
    if sym.kind == "variable":
        return sym.name
    parts = [
        f"{p.name}: {p.type}" if p.type else p.name
        for p in sym.params
        if not p.receiver
    ]
    sig = f"{sym.name}({', '.join(parts)})"
    if sym.returns:
        sig += f" -> {sym.returns}"
    return sig


def _symbol_row(sym: Symbol) -> str:
    """One outline row: indent + line + signature + first doc line."""
    indent = "  " * (sym.qualname.count(".") + 1)
    row = f"{indent}{sym.start_line}  {_outline_sig(sym)}"
    if sym.doc:
        row += f" — {oneline(sym.doc, _DOC_LIMIT)}"
    return row


def _file_header(fo: FileOutline) -> list[str]:
    """Header rows for a file: identity, module doc, parse error."""
    lines = [f"outline: {fo.path}  [{fo.language}]"]
    if fo.doc:
        lines.append(f"  {oneline(fo.doc, _DOC_LIMIT)}")
    if fo.error:
        lines.append(f"  (parse error: {fo.error})")
    return lines


def _sym_json(sym: Symbol) -> dict:
    """Structured rendering of one outlined symbol."""
    return {
        "line": sym.start_line,
        "kind": sym.kind,
        "signature": _outline_sig(sym),
        "doc": sym.doc,
    }


def _full_tokens(root: Path | None, path: str) -> int:
    """Estimated token cost of reading the whole file (0 if unknown)."""
    if root is None:
        return 0
    return estimate_tokens("\n".join(read_lines(root, path)))


def _size_tokens(root: Path | None, path: str) -> int:
    """A file's token cost from its size alone, ~4 bytes a token.

    For a folder's docs: a vault holds thousands, and tokenizing each
    one tripled the time of ``outline .`` for a figure shown as ``≈``.
    """
    if root is None:
        return 0
    try:
        return (root / path).stat().st_size // 4
    except OSError:
        return 0


def _pct(part: int, full: int) -> str:
    """``part`` as a percentage of ``full``, formatted for the size line."""
    raw_pct = 100 * part / full
    # Rounding to the nearest integer reads a true ~0.1% ratio as a
    # misleading "(0%)" on very-high-savings files. Fall back to one
    # decimal place only in that band; normal cases (1%, 45%, ...)
    # render exactly as before, with no ".0" noise.
    return f"{raw_pct:.1f}" if 0 < raw_pct < 1 else f"{round(raw_pct)}"


def _size_line(
    full: int,
    outline_tokens: int,
    meter: Meter | None = None,
    complete_tokens: int = 0,
    noun: str = "symbols",
) -> str | None:
    """The 'full file vs outline' savings line, or ``None``.

    This line is the one people quote as "outline saves N%", so when a
    budget or limit cut rows it says so on the same line and gives the
    complete outline's cost too. Otherwise a truncated outline's ratio
    reads exactly like the whole thing's.

    Args:
        full: Estimated tokens of reading the whole file(s).
        outline_tokens: Estimated tokens of the outline as printed.
        meter: The printed outline's meter; when it shows omitted
            rows, the line is marked partial.
        complete_tokens: Estimated tokens of the untrimmed outline,
            used only when the view is partial.
        noun: What the meter's rows are, for the partial clause.

    Returns:
        The savings line, or ``None`` when the full size is unknown.
    """
    if full <= 0:
        return None
    line = (
        f"full ≈ {full} tok · outline ≈ {outline_tokens} tok "
        f"({_pct(outline_tokens, full)}%)"
    )
    if meter is None or meter.omitted == 0:
        return line

    return (
        f"{line} · partial: {meter.returned} of {meter.total} {noun}; "
        f"complete outline ≈ {complete_tokens} tok "
        f"({_pct(complete_tokens, full)}%)"
    )


# Thresholds for ``_sparse_note``: a file has to be substantial
# (``_SPARSE_MIN_FULL_TOKENS``) with very few named symbols
# (``_SPARSE_MAX_SYMBOLS``) *and* an outline that covers only a
# sliver of it (``_SPARSE_MAX_RATIO``) before the caveat fires — a
# genuinely small/simple file (little content either way) must not
# trip this.
_SPARSE_MIN_FULL_TOKENS = 500
_SPARSE_MAX_SYMBOLS = 8
_SPARSE_MAX_RATIO = 0.15


def _file_outline_tokens(fo: FileOutline) -> int:
    """Token estimate of one file's full (untrimmed) outline rows."""
    rows = _file_header(fo) + [_symbol_row(s) for s in fo.symbols]
    return estimate_tokens("\n".join(rows))


def _sparse_note(
    full: int,
    outline_tokens: int,
    symbol_count: int,
    error: str | None = None,
) -> str | None:
    """Caveat when a file's outline looks suspiciously thin for its size.

    A callback-heavy file — handlers registered via anonymous
    function expressions passed to a handful of top-level calls (an
    MCP server's ``server.tool("x", async () => {...})``, an Express
    app's ``router.get(...)``) — has almost no *named* symbols for
    the extractor to find, so its outline can look like an extreme
    (and perfectly legitimate-looking) token-savings ratio while
    actually hiding nearly the entire file's real content (e.g.
    claude-buddy's 1,344-line MCP server entrypoint outlined to 5
    rows/43 tokens, ~0.2% of the full file). This doesn't detect the
    callback pattern itself (that needs new extraction work) — it
    flags the precondition (large file, almost no named symbols, and
    an outline covering only a sliver of it) so a caller knows to
    cross-check with a targeted grep before trusting a near-empty
    outline as complete.

    Args:
        full: Estimated tokens of the whole file (0 if unknown).
        outline_tokens: Estimated tokens of the file's full,
            untrimmed outline (see ``_file_outline_tokens``).
        symbol_count: Number of symbols the outline lists.
        error: The file's ``FileOutline.error``, if any. A file that
            failed to parse at all (most often an unsupported/
            uninstalled grammar — Scala/Swift without ``pip install
            dekko[all]``) always has 0 symbols, which used to trip this
            heuristic en masse even though the real cause is already
            shown in the file's own ``(parse error: ...)`` header line,
            not a callback-heavy file the outline is silently missing
            content from.

    Returns:
        A one-line caveat, or ``None`` when the file doesn't look
        anomalously sparse.
    """
    if error:
        return None
    if full < _SPARSE_MIN_FULL_TOKENS or symbol_count > _SPARSE_MAX_SYMBOLS:
        return None
    if full <= 0 or outline_tokens / full > _SPARSE_MAX_RATIO:
        return None
    return (
        "this file has very few named symbols for its size — if it "
        "registers behavior via anonymous callbacks (route handlers, "
        "event listeners, tool/command registration, ...), this "
        "outline may be missing most of its real content; consider "
        "`grep` for the registration pattern"
    )


def size_estimate(
    index: MapIndex, root: Path, path: str
) -> tuple[int, int] | None:
    """Token cost of reading a file whole vs. outlining it.

    The single source of truth for the "full file vs outline" trade,
    reused by the proactive push layer (``orient --read``) so its
    advisory and ``outline``'s own size line agree.

    Args:
        index: Loaded map index.
        root: Repository root the path is relative to.
        path: Repo-relative POSIX path of a single mapped file.

    Returns:
        ``(full_tokens, outline_tokens)`` for a mapped, readable file,
        or ``None`` when ``path`` is not a mapped file or cannot be read.
    """
    if path not in index.languages_by_path:
        return None
    full = _full_tokens(root, path)
    if full <= 0:
        return None
    fo = build(index, path)
    rows = _file_header(fo) + [_symbol_row(s) for s in fo.symbols]
    return full, estimate_tokens("\n".join(rows))


def _render_text_file(
    fo: FileOutline, root: Path | None, budget: int | None, limit: int
) -> int:
    """Render a single-file outline; header is non-droppable prefix."""
    prefix = "\n".join(_file_header(fo))
    rows = [_symbol_row(s) for s in fo.symbols]
    kept, meter = fit_to_budget(rows, budget, limit, prefix=prefix)
    print(prefix)
    for row in kept:
        print(row)
    full = _full_tokens(root, fo.path)
    complete = _file_outline_tokens(fo)
    size = _size_line(full, meter.tokens, meter, complete)
    if size:
        print(size)
    note = _sparse_note(full, complete, len(fo.symbols), fo.error)
    if note:
        print(f"  note: {note}", file=sys.stderr)
    print(meter.footer())
    return EXIT_OK


def _render_text_dir(
    target: str,
    outlines: list[FileOutline],
    root: Path | None,
    budget: int | None,
    limit: int,
    docs: list[doc_outline.DocOutline] | None = None,
) -> int:
    """Render a directory rollup; whole low-priority files drop first.

    Docs come after the code files, so a budget drops them first.
    """
    banner = f"outline: {target} — {len(outlines)} files"
    if docs:
        banner = (
            f"outline: {target} — {_plural(len(outlines), 'file')}, "
            f"{_plural(len(docs), 'doc')}"
        )
    rows: list[str] = []
    for fo in outlines:
        rows += _file_header(fo)
        rows += [_symbol_row(s) for s in fo.symbols]
    rows += doc_outline.dir_rows(docs or [])
    kept, meter = fit_to_budget(rows, budget, limit, prefix=banner)
    print(banner)
    for row in kept:
        print(row)
    # The rollup lists docs too, so reading the folder means them as well.
    full = sum(_full_tokens(root, fo.path) for fo in outlines)
    full += sum(_size_tokens(root, d.path) for d in docs or [])
    complete = estimate_tokens("\n".join([banner, *rows]))
    size = _size_line(full, meter.tokens, meter, complete, noun="rows")
    if size:
        print(size)
    for fo in outlines:
        note = _sparse_note(
            _full_tokens(root, fo.path),
            _file_outline_tokens(fo),
            len(fo.symbols),
            fo.error,
        )
        if note:
            print(f"  note: {fo.path} — {note}", file=sys.stderr)
    print(meter.footer())
    return EXIT_OK


def _render_json(
    target: str,
    outlines: list[FileOutline],
    root: Path | None,
    budget: int | None,
    limit: int,
    docs: list[doc_outline.DocOutline] | None = None,
) -> int:
    """Emit the outline(s) as structured JSON with a cost meter."""
    flat = [(fi, s) for fi, fo in enumerate(outlines) for s in fo.symbols]
    serialized = [json.dumps(_sym_json(s)) for _, s in flat]
    kept, meter = fit_to_budget(serialized, budget, limit)
    keep_by_file: dict[int, list[Symbol]] = {}
    for fi, sym in flat[: len(kept)]:
        keep_by_file.setdefault(fi, []).append(sym)
    files = []
    for fi, fo in enumerate(outlines):
        kept_syms = keep_by_file.get(fi, [])
        full = _full_tokens(root, fo.path)
        complete = _file_outline_tokens(fo)
        entry = {
            "path": fo.path,
            "language": fo.language,
            "doc": fo.doc,
            "error": fo.error,
            "symbols": [_sym_json(s) for s in kept_syms],
            "full_tokens": full,
            "outline_tokens_complete": complete,
            "complete": len(kept_syms) == len(fo.symbols),
        }
        note = _sparse_note(full, complete, len(fo.symbols))
        if note:
            entry["sparse_note"] = note
        files.append(entry)
    doc = {"target": target, "files": files, "meta": meter.as_dict()}
    if docs:
        doc["docs"] = [doc_outline.json_entry(d) for d in docs]
    print(json.dumps(doc, indent=2))
    return EXIT_OK


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _run_doc(
    index: MapIndex,
    target: str,
    budget: int | None,
    limit: int,
    as_json: bool,
) -> int | None:
    """Outline the doc ``target`` names, or ``None`` when it names none."""
    found = docs_mod.match_doc(index, target)
    if len(found) > 1:
        print(f"dekko: '{target}' is ambiguous; candidates:", file=sys.stderr)
        for p in found:
            print(f"  {p}", file=sys.stderr)
        return EXIT_AMBIGUOUS
    if not found:
        return None
    outline = doc_outline.build(index, found[0])
    if as_json:
        doc_outline.render_json(target, [outline], budget)
    else:
        doc_outline.render_text(outline, budget, limit)
    return EXIT_OK


def run(
    index: MapIndex,
    target: str,
    root: Path | None,
    budget: int | None,
    limit: int,
    as_json: bool,
) -> int:
    """Render the outline of a file or directory.

    Args:
        index: Loaded map index.
        target: A mapped file path (or trailing suffix) or a directory.
        root: Repository root, for the best-effort size estimate.
        budget: Approximate token budget, or ``None``.
        limit: Cap on symbol rows.
        as_json: Emit structured JSON instead of text.

    Returns:
        Process exit code.
    """
    target = repo_path(root or index.root_dir, target)
    matches = paths_matching(index, target)
    if len(matches) > 1:
        print(f"dekko: '{target}' is ambiguous; candidates:", file=sys.stderr)
        for p in matches:
            print(f"  {p}", file=sys.stderr)
        return EXIT_AMBIGUOUS
    if not matches:
        code = _run_doc(index, target, budget, limit, as_json)
        if code is not None:
            return code
    docs: list[doc_outline.DocOutline] = []
    if len(matches) == 1:
        outlines = [build(index, matches[0])]
    else:
        outlines = collect_dir(index, target)
        docs = doc_outline.collect_dir(index, target)
    if not outlines and not docs:
        reason = languages.unindexed_reason(target) or unmapped_reason(
            root or index.root_dir, target, index.provenance
        )
        why = f" ({reason})" if reason else ""
        print(
            f"dekko: no mapped file or directory '{target}'{why}",
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND

    if as_json:
        return _render_json(target, outlines, root, budget, limit, docs)
    if len(outlines) == 1 and not docs:
        return _render_text_file(outlines[0], root, budget, limit)
    return _render_text_dir(target, outlines, root, budget, limit, docs)
