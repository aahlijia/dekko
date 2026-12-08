"""Read side of the doc index: which sections name code, and doc rot.

Pure lookups and ranking over a loaded ``MapIndex``; ``query`` renders
them for ``query docs``/``query refs``, ``docs --stale`` for rot, and
``contextpack``/``workset``/``query symbol`` for their ``docs:`` lines.
"""

import difflib
import json
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pathspec

from dekko.core import doc_edges, walker
from dekko.core.docs import (
    AMBIGUOUS,
    EXTRACTED,
    INFERRED,
    DocDangling,
    DocSection,
)
from dekko.render.mapfile import MapIndex
from dekko.storage.cache import CACHE_DIR, STALEIGNORE_FILE
from dekko.textutil import fit_to_budget
from dekko.source import outside_root, repo_path

_TIER_RANK = {EXTRACTED: 0, INFERRED: 1, AMBIGUOUS: 2}

# Release notes cite removed names and old paths on purpose; they rank
# last and stay out of the stale report unless asked for.
_CHANGELOG_RE = re.compile(
    r"^(changelog|changes|release[-_ ]?notes|releases?|history|news)\b",
    re.IGNORECASE,
)

# A heading's leading emoji and punctuation, which nobody types.
_LEADING_MARKS = re.compile(r"^[\W_]+")
# Headings a missed ``#heading`` lists before pointing at ``outline``.
_HINT_HEADINGS = 8
# The read commands' exit codes for a doc target that names no doc or
# several.
EXIT_NOT_FOUND = 3
EXIT_AMBIGUOUS = 4

NO_DOC_INDEX = (
    "dekko: this map predates the doc index; run `dekko map` to index "
    "the repo's docs"
)


@dataclass(frozen=True)
class SectionHit:
    """One doc section that names a target.

    Attributes:
        section: The section.
        tier: The strongest tier among its references to the target.
        refs: The distinct reference texts, in document order.
        candidates: For an ``AMBIGUOUS`` hit, how many things the
            reference could mean.
    """

    section: DocSection
    tier: str
    refs: tuple[str, ...]
    candidates: int = 0


def is_changelog(path: str) -> bool:
    """Whether a doc is release notes, by its file name or a folder's."""
    return any(_CHANGELOG_RE.match(part) for part in path.split("/"))


def sections_naming(index: MapIndex, targets: list[str]) -> list[SectionHit]:
    """Every section with a link to any of ``targets``, best first.

    Ranked by changelog last, then tier, then docs under a hidden
    folder (``.agents/``, ``.github/``: notes for tools, not readers),
    then fewer links in the section (a focused section beats a
    catalog), then path and line.
    """
    by_section: dict[int, list[int]] = {}
    for target in targets:
        for i in index.doc_links_by_target.get(target, []):
            by_section.setdefault(index.doc_links[i].section, []).append(i)
    hits = [_hit(index, at, ids) for at, ids in by_section.items()]
    size = _links_per_section(index)
    return sorted(
        hits,
        key=lambda h: (
            is_changelog(h.section.path),
            _TIER_RANK[h.tier],
            _in_hidden_folder(h.section.path),
            size.get((h.section.path, h.section.line), 0),
            h.section.path,
            h.section.line,
        ),
    )


def _in_hidden_folder(path: str) -> bool:
    return any(part.startswith(".") for part in path.split("/")[:-1])


def _hit(index: MapIndex, at: int, link_ids: list[int]) -> SectionHit:
    links = [index.doc_links[i] for i in sorted(set(link_ids))]
    best = min(links, key=lambda link: _TIER_RANK[link.tier])
    # The row carries the best tier, so it lists only the references
    # that earned it: a guess must not ride on a sure link.
    refs = (link.text for link in links if link.tier == best.tier)
    return SectionHit(
        section=index.doc_sections[at],
        tier=best.tier,
        refs=tuple(dict.fromkeys(refs)),
        candidates=len(best.candidates),
    )


def _links_per_section(index: MapIndex) -> dict[tuple[str, int], int]:
    counts: dict[tuple[str, int], int] = {}
    for link in index.doc_links:
        section = index.doc_sections[link.section]
        key = (section.path, section.line)
        counts[key] = counts.get(key, 0) + 1
    return counts


def top_hits(
    index: MapIndex, targets: list[str], n: int
) -> tuple[list[SectionHit], int]:
    """The ``n`` best sections naming ``targets``, and how many there are.

    For the short ``docs:`` lines, which show no candidate lists, so an
    ambiguous mention stays out of them (``query docs`` lists it).
    Empty on a map that predates the doc index.
    """
    if not index.has_doc_index:
        return [], 0
    hits = [h for h in sections_naming(index, targets) if h.tier != AMBIGUOUS]
    return hits[:n], len(hits)


def hit_label(hit: SectionHit) -> str:
    """``path:line heading``, the compact form a ``docs:`` line lists;
    a name match the map only guessed says so."""
    s = hit.section
    guess = " (inferred)" if hit.tier == INFERRED else ""
    return f"{s.path}:{s.line} {s.heading}{guess}"


def docs_line(hits: list[SectionHit], total: int) -> str:
    """The ``docs:`` line body: labels, then ``+N more`` past them."""
    text = ", ".join(hit_label(h) for h in hits)
    if total > len(hits):
        text += f" +{total - len(hits)} more"
    return text


def file_targets(index: MapIndex, path: str) -> list[str]:
    """A file's own path, then every symbol defined in it."""
    return [path, *(s.id for s in index.symbols_by_path.get(path, []))]


def doc_paths(index: MapIndex) -> list[str]:
    """Every indexed doc, in path order."""
    return sorted({s.path for s in index.doc_sections})


def match_doc(index: MapIndex, doc: str) -> list[str]:
    """Indexed docs equal to ``doc`` or ending in ``/doc``."""
    doc = repo_path(index.root_dir, doc)
    known = doc_paths(index)
    if doc in known:
        return [doc]
    return [p for p in known if p.endswith("/" + doc)]


def locate_doc(index: MapIndex, doc: str) -> tuple[str | None, int]:
    """Resolve a doc target to one indexed doc, reporting a miss.

    Returns:
        ``(path, 0)`` on a unique match, else ``(None, EXIT_NOT_FOUND)``
        with the closest doc paths named, or ``(None, EXIT_AMBIGUOUS)``
        with the candidates.
    """
    matches = match_doc(index, doc)
    if len(matches) == 1:
        return matches[0], 0
    if matches:
        print(f"dekko: '{doc}' is ambiguous; candidates:", file=sys.stderr)
        for path in matches:
            print(f"  {path}", file=sys.stderr)
        return None, EXIT_AMBIGUOUS
    if index.root_dir and outside_root(repo_path(index.root_dir, doc)):
        print(
            f"dekko: '{doc}' is not an indexed doc (outside the repository "
            f"at {index.root_dir})",
            file=sys.stderr,
        )
        return None, EXIT_NOT_FOUND
    print(f"dekko: '{doc}' is not an indexed doc", file=sys.stderr)
    close = docs_named(index, doc) or difflib.get_close_matches(
        doc, doc_paths(index), n=3
    )
    if close:
        print(f"  did you mean: {', '.join(close)}", file=sys.stderr)
    return None, EXIT_NOT_FOUND


def docs_named(index: MapIndex, stem: str) -> list[str]:
    """Indexed docs whose file name, extension dropped, is ``stem``."""
    return [
        p
        for p in doc_paths(index)
        if posixpath.splitext(posixpath.basename(p))[0] == stem
    ][:3]


def headings_named(index: MapIndex, text: str) -> list[str]:
    """``doc#heading`` for the headings whose text is ``text``, as a
    ``#heading`` target finds them; at most three."""
    wanted = text.strip().lower()
    return [
        f"{s.path}#{s.anchor or slug(s.heading)}"
        for s in index.doc_sections
        if s.level and wanted in _names(s)
    ][:3]


def heading_hint(index: MapIndex, doc: str, heading: str) -> None:
    """Report a ``#heading`` that names no section, with what does."""
    print(f"dekko: no section '{heading}' in {doc}", file=sys.stderr)
    names = [
        s.heading for s in index.doc_sections if s.path == doc and s.level
    ]
    if names:
        shown = ", ".join(names[:_HINT_HEADINGS])
        more = len(names) - _HINT_HEADINGS
        if more > 0:
            shown += f", +{more} more (dekko outline {doc})"
        print(f"  headings: {shown}", file=sys.stderr)


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, dashes for spaces."""
    return doc_edges.slug(heading)


def sections_of(index: MapIndex, doc: str, heading: str | None) -> list[int]:
    """Section indexes of ``doc``, or of its sections named ``heading``.

    ``heading`` matches the heading text case-insensitively, its
    explicit ``{#id}``, or its GitHub-style slug, with or without a
    leading emoji or symbol (``quick-start`` finds ``🚀 Quick Start``),
    which a reader drops when typing.
    """
    wanted = heading.lower() if heading else None
    return [
        i
        for i, s in enumerate(index.doc_sections)
        if s.path == doc and (wanted is None or wanted in _names(s))
    ]


def _names(s: DocSection) -> set[str]:
    """Every lowercase spelling a ``#heading`` target may give ``s``."""
    bare = _LEADING_MARKS.sub("", s.heading)
    return {
        s.heading.lower(),
        s.anchor.lower(),
        slug(s.heading),
        bare.lower(),
        slug(bare),
    } - {""}


# --- docs --stale -----------------------------------------------------------

EXIT_CLEAN = 0
EXIT_STALE = 1
EXIT_CANNOT_TELL = 2

_WHY_TEXT = {
    "missing": "missing",
    "past-end": "past end of file",
    "no-member": "no such member",
    "no-heading": "no such heading",
}


def why_text(why: str, now: str | None) -> str:
    """A dangling reference's reason, as a reader would say it."""
    return _WHY_TEXT.get(why) or f"moved: now {now}"


STALE_KINDS = ("missing", "no-heading", "no-member", "past-end", "moved")
# The words a row prints (``no such heading``) that ``--kind`` also
# takes, mapped to the reason they stand for.
STALE_KIND_WORDS = {
    "heading": "no-heading",
    "anchor": "no-heading",
    "member": "no-member",
}

_STALEIGNORE = f"{CACHE_DIR}/{STALEIGNORE_FILE}"

# Text only: --json stays whole unless capped, because scripts and CI
# read its rows and must not lose them silently.
STALE_BUDGET = 5000


@dataclass(frozen=True)
class StaleRows:
    """The rows ``docs --stale`` lists, and what it left out.

    Attributes:
        rows: The rows in scope, sorted by doc path and line.
        docs: How many indexed docs the check covered.
        changelogs: Rows left out because they sit in release notes.
        silenced: Rows left out by the silence list.
    """

    rows: list[DocDangling]
    docs: int
    changelogs: int
    silenced: int = 0


def run_stale(
    index: MapIndex,
    root: Path,
    paths: list[str],
    *,
    include_all: bool,
    kinds: frozenset[str] | None,
    limit: int | None,
    budget: int | None,
    as_json: bool,
) -> int:
    """Print every doc reference that no longer points at code.

    Args:
        index: Loaded map index.
        root: Repo root, for ``.dekko/.staleignore`` and to read
            ``paths``.
        paths: Only docs at or under these paths (repo-relative,
            absolute, or ``./`` from the working directory); empty for
            every doc.
        include_all: Report release notes and silenced rows too;
            release notes cite removed names and old paths on purpose,
            so they are skipped by default.
        kinds: Only rows with these reasons; ``None`` for all.
        limit: At most this many rows; ``None`` for no row cap.
        budget: Approximate token cap; ``None`` for the default (text
            only), ``0`` for no cap.
        as_json: Emit JSON instead of text.

    Returns:
        0 when nothing is stale, 1 when something is, 2 when the map
        predates the doc index or the silence list can't be read, 3
        when a path is outside the repo or holds no indexed doc.
    """
    if not index.has_doc_index:
        print(NO_DOC_INDEX, file=sys.stderr)
        return EXIT_CANNOT_TELL
    scope = _stale_scope(index, root, paths)
    if scope is None:
        return EXIT_NOT_FOUND
    try:
        spec = walker.load_pathspec(root / CACHE_DIR / STALEIGNORE_FILE)
    except ValueError as exc:
        print(f"dekko: {_STALEIGNORE}: {exc}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    found = _select(index, scope, include_all, kinds, spec)
    if as_json:
        _print_stale_json(index, found, limit, budget)
    else:
        _print_stale(
            index,
            found,
            limit,
            STALE_BUDGET if budget is None else budget,
        )
    _note_skips(found)
    _note_unused_globs(index, spec)

    return EXIT_STALE if found.rows else EXIT_CLEAN


def _select(
    index: MapIndex,
    paths: list[str],
    include_all: bool,
    kinds: frozenset[str] | None,
    spec: pathspec.PathSpec | None,
) -> StaleRows:
    """The rows under ``paths`` with a wanted reason, changelogs and
    silenced rows aside unless ``include_all``."""
    docs = [p for p in doc_paths(index) if _under(p, paths)]
    rows = [
        d
        for d in index.doc_dangling
        if _under(_doc_of(index, d), paths) and (not kinds or d.why in kinds)
    ]
    changelogs = silenced = 0
    if not include_all:
        docs = [p for p in docs if not is_changelog(p)]
        kept = [d for d in rows if not _in_changelog(index, d)]
        changelogs, rows = len(rows) - len(kept), kept
        if spec is not None:
            kept = [d for d in rows if not _silenced(index, d, spec)]
            silenced, rows = len(rows) - len(kept), kept
    rows.sort(key=lambda r: (_doc_of(index, r), r.line))

    return StaleRows(rows, len(docs), changelogs, silenced)


def _stale_scope(
    index: MapIndex, root: Path, paths: list[str]
) -> list[str] | None:
    """``paths`` as the map spells them, or ``None`` with the miss
    reported: a path that matches no doc must not pass a CI gate as
    "no stale references"."""
    out = [repo_path(root, raw) for raw in paths]
    known = doc_paths(index)
    for raw, rel in zip(paths, out, strict=True):
        if outside_root(rel):
            print(
                f"dekko: '{raw}' is outside the repository at {root}",
                file=sys.stderr,
            )
            return None
        if not any(_under(p, [rel]) for p in known):
            print(
                f"dekko: no indexed doc at or under '{raw}'", file=sys.stderr
            )
            return None

    return out


def _under(doc: str, paths: list[str]) -> bool:
    """Whether ``doc`` is at or under one of ``paths`` (normalized)."""
    if not paths:
        return True
    for prefix in paths:
        if prefix == "." or doc == prefix or doc.startswith(prefix + "/"):
            return True

    return False


def _target(d: DocDangling) -> str:
    """The reference as a path a glob can match: no ``#anchor``."""
    return d.text.split("#", 1)[0]


def _silenced(
    index: MapIndex, d: DocDangling, spec: pathspec.PathSpec
) -> bool:
    """Whether a glob matches the row's doc or the target it names."""
    target = _target(d)
    return spec.match_file(_doc_of(index, d)) or bool(
        target and spec.match_file(target)
    )


def _in_changelog(index: MapIndex, d: DocDangling) -> bool:
    return is_changelog(index.doc_sections[d.section].path)


def _by_kind(rows: list[DocDangling]) -> dict[str, int]:
    """Rows per reason, most frequent first, ties by name."""
    counts: dict[str, int] = {}
    for d in rows:
        counts[d.why] = counts.get(d.why, 0) + 1

    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _header(index: MapIndex, found: StaleRows) -> str:
    docs = _plural(found.docs, "doc")
    if not found.rows:
        return f"dekko: no stale references in {docs}"
    stale_docs = len({_doc_of(index, r) for r in found.rows})
    kinds = ", ".join(
        f"{count} {_WHY_TEXT.get(why, why)}"
        for why, count in _by_kind(found.rows).items()
    )
    refs = _plural(len(found.rows), "stale reference")

    return f"dekko: {refs} in {stale_docs} of {docs} ({kinds})"


def _stale_json(index: MapIndex, d: DocDangling) -> dict:
    section = index.doc_sections[d.section]
    return {
        "path": section.path,
        "line": d.line,
        "heading": section.heading,
        "text": d.text,
        "why": d.why,
        "now": d.now,
    }


def _print_stale_json(
    index: MapIndex,
    found: StaleRows,
    limit: int | None,
    budget: int | None,
) -> None:
    rows = [_stale_json(index, d) for d in found.rows]
    kept, meter = fit_to_budget([json.dumps(r) for r in rows], budget, limit)
    doc = {
        "stale": rows[: len(kept)],
        "count": len(rows),
        "docs": found.docs,
        "by_kind": _by_kind(found.rows),
        "changelogs": found.changelogs,
        "silenced": found.silenced,
        "meta": meter.as_dict(),
    }
    print(json.dumps(doc, indent=2))


def _print_stale(
    index: MapIndex,
    found: StaleRows,
    limit: int | None,
    budget: int,
) -> None:
    """A header with the counts, then by doc: its path, one row per ref."""
    header = _header(index, found)
    if not found.rows:
        print(header)
        return
    kept, meter = fit_to_budget(
        _stale_lines(index, found.rows), budget, limit, prefix=header
    )
    print("\n".join([header, *kept]))
    print(meter.footer())


def _stale_lines(index: MapIndex, rows: list[DocDangling]) -> list[str]:
    """One entry per ref; a doc's first ref carries the doc's path line,
    so a cap never leaves a doc line with no row under it."""
    lines: list[str] = []
    current = None
    for d in rows:
        doc = _doc_of(index, d)
        row = f"  {d.line}  {d.text}  ({why_text(d.why, d.now)})"
        lines.append(row if doc == current else f"{doc}\n{row}")
        current = doc

    return lines


def _note_skips(found: StaleRows) -> None:
    if found.changelogs:
        print(
            f"dekko: note: {found.changelogs} in changelogs not shown "
            "(--all shows them)",
            file=sys.stderr,
        )
    if found.silenced:
        print(
            f"dekko: note: {found.silenced} silenced by {_STALEIGNORE} "
            "(--all shows them)",
            file=sys.stderr,
        )


def _note_unused_globs(
    index: MapIndex, spec: pathspec.PathSpec | None
) -> None:
    """Name each glob that silences no row anywhere: a typo, or a fix.

    Judged on every row in the map, not the run's scope, so a run on
    one folder doesn't call another folder's glob unused.
    """
    if spec is None:
        return
    keys = {_doc_of(index, d) for d in index.doc_dangling}
    keys |= {t for d in index.doc_dangling if (t := _target(d))}
    unused = [
        p.pattern
        for p in spec.patterns
        if p.include and not any(p.match_file(k) for k in keys)
    ]
    if unused:
        print(
            f"dekko: note: {_STALEIGNORE}: silences nothing: "
            f"{', '.join(unused)}",
            file=sys.stderr,
        )


def _doc_of(index: MapIndex, d: DocDangling) -> str:
    return index.doc_sections[d.section].path
