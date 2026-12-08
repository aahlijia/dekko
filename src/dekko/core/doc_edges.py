"""Links from one doc to another: paths, site routes and wikilinks.

The doc index resolves code references in ``core.docs``; this module
answers the narrower question of which doc (and which heading in it) a
link means. It returns a verdict and leaves recording it to the caller,
so the code-link rules and these never see each other's candidates.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote


if TYPE_CHECKING:
    from dekko.core.docs import Candidate, DocSection

EXTRACTED = "EXTRACTED"
INFERRED = "INFERRED"
AMBIGUOUS = "AMBIGUOUS"

# More homes than this for one wikilink name tells a reader nothing.
_MAX_CANDIDATES = 5

# What a route or an extensionless ``:doc:`` target may be on disk, in
# the order a docs site tries them.
_PAGE_FORMS = (
    ".md",
    ".mdx",
    ".rst",
    "/index.md",
    "/index.mdx",
    "/index.rst",
    "/README.md",
)

_DOC_SUFFIX_RE = re.compile(r"\.(?:md|mdx|rst)$", re.IGNORECASE)
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_HTML_ID_RE = re.compile(
    r"""<[a-zA-Z][^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']"""
)
# An Obsidian block id: ``^id`` ending a line, alone or after text.
_BLOCK_ID_RE = re.compile(r"(?:^|\s)\^([A-Za-z0-9-]+)\s*$")
_HTML_PAGE_RE = re.compile(r"\.html?$", re.IGNORECASE)
_MD_LINK_TEXT_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1")

# Every browser scrolls to the page's top for ``#top``, with or without
# an element of that id.
_TOP = "top"

# Front matter that gives a page its own route: Docusaurus ``slug``,
# Jekyll ``permalink``.
_FRONT_ROUTE_RE = re.compile(r"""^(slug|permalink)\s*:\s*["']?([^"'\s#]+)""")


@dataclass(frozen=True)
class DocEdge:
    """A link from a doc section to another doc.

    Attributes:
        section: Index of the linking section in the doc index.
        line: 1-based line of the link.
        text: The link as written (path, route or wikilink name), with
            its ``#anchor`` when it has one.
        kind: ``link``, ``route`` or ``wiki``.
        tier: ``EXTRACTED``, ``INFERRED`` (one of several homes,
            picked as the one nearest the linking doc) or ``AMBIGUOUS``.
        target: The doc linked to; empty when ``AMBIGUOUS``.
        target_section: Index of the heading the anchor names, or
            ``None`` when the link names no heading.
        candidates: The docs an ``AMBIGUOUS`` wikilink could mean.
    """

    section: int
    line: int
    text: str
    kind: str
    tier: str
    target: str
    target_section: int | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class Broken:
    """A doc link that reaches nothing: ``missing`` or ``no-heading``."""

    text: str
    why: str


# What one link gives: an edge, a broken link, or both.
_Verdict = DocEdge | Broken | list[DocEdge | Broken]


# Folders whose docs are test material (fixtures, test notes). Wider
# test-path rules (``spec/``, ``testing/``) would also take spec and
# test-plan folders, which are exactly the docs a reader wants.
_TEST_DOC_DIRS = frozenset(
    {"test", "tests", "__tests__", "fixtures", "__fixtures__"}
)


def is_test_doc(path: str) -> bool:
    """Whether a doc lives in a test folder."""
    return any(part in _TEST_DOC_DIRS for part in path.split("/")[:-1])


def names_a_file(name: str) -> bool:
    """Whether a wikilink names a non-doc file: code, an image, a PDF.

    ``[[src/app.py]]`` or ``![[chart.png]]`` is a file reference, not a
    note; ``[[v1.2 notes]]`` has a dot but no extension.
    """
    ext = _EXT_RE.search(name.rsplit("/", 1)[-1])
    return ext is not None and not _DOC_SUFFIX_RE.search(name)


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, dashes for spaces.

    GitHub slugs the rendered heading, so a link in it counts by its
    text and HTML tags drop out, but not inside a code span, where
    ``Mutex<T>`` is text.
    """
    text = _MD_LINK_TEXT_RE.sub(r"\1", heading)
    parts = _CODE_SPAN_RE.split(text)
    # split() gives [outside, ticks, code, outside, ticks, code, ...].
    text = "".join(
        _HTML_TAG_RE.sub("", part) if i % 3 == 0 else part
        for i, part in enumerate(parts)
        if i % 3 != 1
    )
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def front_matter_routes(path: str, text: str) -> list[str]:
    """Routes a doc's front matter gives it, without their slashes.

    ``slug: /start`` and ``permalink: /about/team/`` are site routes; a
    relative ``slug: why-us`` sits beside the doc. Jekyll placeholders
    (``/:title/``) name no fixed route.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    out: list[str] = []
    for line in lines[1:]:
        if line.strip() in ("---", "..."):
            return out
        m = _FRONT_ROUTE_RE.match(line)
        if m is None or ":" in m.group(2):
            continue
        value = m.group(2)
        if m.group(1) == "slug" and not value.startswith("/"):
            value = posixpath.join(posixpath.dirname(path), value)
        key = posixpath.normpath(value).strip("/")
        if key and key != ".":
            out.append(key)
    return []


def block_anchors(text: str) -> list[tuple[int, str]]:
    """``(line, "^id")`` for each Obsidian block id in a doc."""
    return [
        (num, "^" + m.group(1))
        for num, line in enumerate(text.splitlines(), 1)
        if "^" in line and (m := _BLOCK_ID_RE.search(line))
    ]


def html_anchors(text: str) -> list[tuple[int, str]]:
    """``(line, id)`` for each HTML ``id``/``name`` attribute in a doc.

    ``<a id="readme-top"></a>`` and ``<h2 id="x">`` are link targets
    as real as a heading.
    """
    return [
        (num, m.group(1))
        for num, line in enumerate(text.splitlines(), 1)
        if "<" in line
        for m in _HTML_ID_RE.finditer(line)
    ]


@dataclass
class DocTargets:
    """Every indexed doc and its headings, for resolving links to them.

    Attributes:
        root: Repository root, to tell a missing route from another
            site's.
        docs: Every indexed doc path.
        stems: Lowercased file stem → docs with it, for wikilinks.
        bare: Path without extension → doc, for wikilinks with a path.
        route_roots: Folders a site route may be rooted at: the repo
            root (``""``) and each top-level folder holding docs.
        anchors: Doc → anchor → section index (explicit ids and
            GitHub slugs, numbered for repeats).
        titles: Doc → lowercased heading text → section index.
        slugs: Route (no slashes) → docs whose front matter claims it.
        loose: Doc → anchor with dashes and underscores folded →
            section index, for site generators that slug differently.
    """

    root: Path
    docs: set[str]
    stems: dict[str, list[str]] = field(default_factory=dict)
    bare: dict[str, str] = field(default_factory=dict)
    route_roots: list[str] = field(default_factory=list)
    anchors: dict[str, dict[str, int]] = field(default_factory=dict)
    titles: dict[str, dict[str, int]] = field(default_factory=dict)
    slugs: dict[str, list[str]] = field(default_factory=dict)
    loose: dict[str, dict[str, int]] = field(default_factory=dict)


def _loose(anchor: str) -> str:
    """Fold runs of ``-`` and ``_`` to one ``-``: devsite and Jekyll
    slug ``Use Nightly Snapshots`` as ``use_nightly_snapshots``."""
    return re.sub(r"[-_]+", "-", anchor)


def build_targets(
    root: Path,
    sections: list[DocSection],
    doc_paths: list[str],
    anchor_ids: dict[str, list[tuple[int, str]]] | None = None,
    routes: dict[str, list[str]] | None = None,
) -> DocTargets:
    """Index the docs and their headings once per resolution pass.

    Args:
        root: Repository root.
        sections: Every doc section, in index order.
        doc_paths: Every indexed doc.
        anchor_ids: Doc → ``(line, id)`` of its HTML anchors and
            block ids, each reaching the section that holds its line.
        routes: Doc → the routes its front matter gives it.

    Returns:
        The lookups resolution uses.
    """
    targets = DocTargets(root=root, docs=set(doc_paths))
    tops = sorted({p.split("/", 1)[0] for p in doc_paths if "/" in p})
    targets.route_roots = ["", *tops]
    for path in doc_paths:
        stem = _DOC_SUFFIX_RE.sub("", path)
        targets.bare[stem] = path
        name = stem.rsplit("/", 1)[-1].lower()
        targets.stems.setdefault(name, []).append(path)
    for at, section in enumerate(sections):
        if section.level == 0:
            continue
        _add_heading(targets, at, section)
    _add_anchor_ids(targets, sections, anchor_ids or {})
    for doc, keys in (routes or {}).items():
        for key in keys:
            targets.slugs.setdefault(key, []).append(doc)
    return targets


def _add_anchor_ids(
    targets: DocTargets,
    sections: list[DocSection],
    anchor_ids: dict[str, list[tuple[int, str]]],
) -> None:
    starts: dict[str, list[tuple[int, int]]] = {}
    for at, section in enumerate(sections):
        starts.setdefault(section.path, []).append((section.line, at))
    for doc, ids in anchor_ids.items():
        spans = starts.get(doc, [])
        for line, anchor in ids:
            held = [at for start, at in spans if start <= line]
            at = held[-1] if held else (spans[0][1] if spans else None)
            if at is not None:
                targets.anchors.setdefault(doc, {}).setdefault(anchor, at)


def _add_heading(targets: DocTargets, at: int, section: DocSection) -> None:
    anchors = targets.anchors.setdefault(section.path, {})
    if section.anchor:
        anchors.setdefault(section.anchor, at)
    base = slug(section.heading)
    name, n = base, 0
    while name in anchors:
        n += 1
        name = f"{base}-{n}"
    anchors[name] = at
    loose = targets.loose.setdefault(section.path, {})
    loose.setdefault(_loose(base), at)
    if section.anchor:
        # GitHub ignores ``{#id}`` and slugs the heading with it.
        full = slug(f"{section.heading} {section.anchor}")
        loose.setdefault(_loose(full), at)
    titles = targets.titles.setdefault(section.path, {})
    titles.setdefault(section.heading.strip().lower(), at)


def resolve(
    targets: DocTargets, at: int, doc: str, cand: Candidate
) -> list[DocEdge | Broken] | None:
    """What a link candidate means as a doc link.

    Args:
        targets: The indexed docs and their headings.
        at: Index of the section holding the link.
        doc: Path of the doc holding the link.
        cand: The candidate.

    Returns:
        The edges and broken links it gives (a link whose file exists
        but whose heading is gone gives both), or ``None`` when the
        candidate is not a link to a doc (code rules take it from
        there). An empty list is a doc link worth nothing to report.
    """
    verdict = _verdict(targets, at, doc, cand)
    if verdict is None:
        return None
    found = verdict if isinstance(verdict, list) else [verdict]
    if is_test_doc(doc):
        # Test fixtures plant broken links on purpose.
        found = [v for v in found if not isinstance(v, Broken)]
    return found


def _verdict(
    targets: DocTargets, at: int, doc: str, cand: Candidate
) -> _Verdict | None:
    if cand.kind == "wiki":
        return _wiki(targets, at, doc, cand)
    if cand.kind == "route":
        return _route(targets, at, doc, cand)
    if cand.kind != "link":
        return None
    if not cand.text:
        return _own_anchor(targets, doc, cand)
    return _link(targets, at, doc, cand)


def _link(
    targets: DocTargets, at: int, doc: str, cand: Candidate
) -> _Verdict | None:
    base = posixpath.dirname(doc)
    options = [
        posixpath.normpath(posixpath.join(base, cand.text)),
        posixpath.normpath(cand.text.lstrip("/")),
    ]
    hit = next((p for p in options if p in targets.docs), None)
    if hit is None:
        hit = next(
            (
                page
                for option in options
                for page in _source_pages(option)
                if page in targets.docs
            ),
            None,
        )
    if hit is None:
        return None
    return _edge(targets, at, cand, [hit], cand.anchor)


def _source_pages(page: str) -> list[str]:
    """The docs a site generator renders as ``page``.

    ``a.html`` comes from ``a.md``, ``dir/index.html`` from
    ``dir/README.md`` (mdBook), and a pretty URL ``a`` from ``a.md`` or
    ``a/index.md``.
    """
    if _HTML_PAGE_RE.search(page):
        stem = _HTML_PAGE_RE.sub("", page)
        out = [stem + ext for ext in (".md", ".mdx", ".rst")]
        if stem == "index" or stem.endswith("/index"):
            out.append(stem[: -len("index")] + "README.md")
        return out
    if "." in page.rsplit("/", 1)[-1]:
        return []
    return [page + form for form in _PAGE_FORMS]


def _own_anchor(
    targets: DocTargets, doc: str, cand: Candidate
) -> Broken | None:
    if cand.anchor.lower() == _TOP:
        return None
    if _section_for(targets, doc, cand.anchor, wiki=False) is not None:
        return None
    return Broken(f"#{cand.anchor}", "no-heading")


def _route(
    targets: DocTargets, at: int, doc: str, cand: Candidate
) -> _Verdict | None:
    route = cand.text
    if route.startswith("/"):
        bases = [
            posixpath.normpath(posixpath.join(r, route.lstrip("/")))
            for r in targets.route_roots
        ]
    else:
        bases = [
            posixpath.normpath(posixpath.join(posixpath.dirname(doc), route))
        ]
    pages = [
        base + form
        for base in bases
        for form in _PAGE_FORMS
        if base + form in targets.docs
    ]
    hits = list(dict.fromkeys([*pages, *_slug_hits(targets, route)]))
    if len(hits) > 1 and (home := _home(doc, hits)) is not None:
        return _edge(targets, at, cand, [home], cand.anchor, tier=INFERRED)
    if hits:
        return _edge(targets, at, cand, hits, cand.anchor)
    if route.startswith("/"):
        missing = _route_should_exist(targets, route)
    else:
        missing = _should_be_on_disk(targets.root, bases[0])
    if not missing:
        return None
    return Broken(_with_anchor(route, cand.anchor), "missing")


def _home(doc: str, hits: list[str]) -> str | None:
    """The one route home under the linking doc's own top folder.

    A docs site linking its own route means its own page, not a repo
    folder's README that answers to the same path. A root doc has no
    top folder, so its tie stays a tie.
    """
    top, sep, _ = doc.partition("/")
    if not sep:
        return None
    under = [h for h in hits if h.startswith(top + "/")]
    return under[0] if len(under) == 1 else None


def _slug_hits(targets: DocTargets, route: str) -> list[str]:
    """Docs whose front matter claims ``route``, under any route root."""
    if not route.startswith("/") or not targets.slugs:
        return []
    path = route.strip("/")
    hits: list[str] = []
    for root in targets.route_roots:
        if not root:
            hits += targets.slugs.get(path, [])
        elif path.startswith(root + "/"):
            hits += [
                doc
                for doc in targets.slugs.get(path[len(root) + 1 :], [])
                if doc.startswith(root + "/")
            ]
    return hits


def _should_be_on_disk(root: Path, base: str) -> bool:
    """Whether a relative Sphinx doc name that reached no doc is broken.

    Its folder must exist (a folder only a build makes, such as
    sphinx-gallery's ``auto_examples/``, isn't there on a clean
    checkout), and nothing by that name may be in it: a notebook or a
    ``.txt`` page is a page the doc index doesn't read.
    """
    where = root / base
    if not where.parent.is_dir() or where.exists():
        return False
    return not any(where.parent.glob(where.name + ".*"))


def _route_should_exist(targets: DocTargets, route: str) -> bool:
    """A route whose first folder this repo serves pages from.

    One-segment routes (``/blog``) are as likely another app on the
    same site as a page this repo forgot, so they never count.
    """
    parts = route.strip("/").split("/")
    if len(parts) < 2 or not route.startswith("/"):
        return False
    roots = [targets.root / r for r in targets.route_roots]
    if any((r / route.strip("/")).exists() for r in roots):
        # A repo folder or file, linked the way GitHub renders it.
        return False
    return any((r / parts[0]).is_dir() for r in roots)


def _wiki(
    targets: DocTargets, at: int, doc: str, cand: Candidate
) -> _Verdict | None:
    name = cand.text
    if not name:
        # ``[[#Heading]]`` links within the note itself.
        if _section_for(targets, doc, cand.anchor, wiki=True) is not None:
            return None
        return Broken(f"#{cand.anchor}", "no-heading")
    stem = _DOC_SUFFIX_RE.sub("", name)
    found = _wiki_targets(targets, doc, stem)
    if not found:
        return Broken(_with_anchor(name, cand.anchor), "missing")
    if len(found) > 1:
        pick = _nearest(doc, _without_self(doc, found, cand.anchor))
        if pick is not None:
            return _edge(
                targets,
                at,
                cand,
                [pick],
                cand.anchor,
                wiki=True,
                tier=INFERRED,
            )
        if len(found) > _MAX_CANDIDATES:
            return None
    return _edge(targets, at, cand, found, cand.anchor, wiki=True)


def _shared_folders(doc: str, other: str) -> int:
    """How many leading folders two doc paths have in common."""
    count = 0
    for a, b in zip(doc.split("/")[:-1], other.split("/")[:-1]):
        if a != b:
            break
        count += 1
    return count


def _nearest(doc: str, found: list[str]) -> str | None:
    """The one doc sharing the most leading folders with ``doc``.

    A vault that keeps one copy of a note per language or section means
    the copy beside the linking note. ``None`` when the top score is
    shared, so the link stays a tie.
    """
    scores = [_shared_folders(doc, p) for p in found]
    best = max(scores)
    if scores.count(best) != 1:
        return None
    return found[scores.index(best)]


def _without_self(doc: str, found: list[str], anchor: str) -> list[str]:
    """The homes a tied wikilink may mean, minus the linking doc.

    A bare ``[[Name]]`` in a note named ``Name`` means another page of
    that name when one sits in the same top folder (two pages whose
    translations collide). An anchor is left alone: a heading the note
    itself has is evidence for a self link.
    """
    if anchor or doc not in found:
        return found
    rest = [p for p in found if p != doc]
    if any(_shared_folders(doc, p) for p in rest):
        return rest
    return found


def _wiki_targets(targets: DocTargets, doc: str, stem: str) -> list[str]:
    """Docs a wikilink name means: by path, then by file stem."""
    if "/" in stem:
        beside = posixpath.normpath(
            posixpath.join(posixpath.dirname(doc), stem)
        )
        for key in (posixpath.normpath(stem.lstrip("/")), beside):
            if key in targets.bare:
                return [targets.bare[key]]
        tail = "/" + stem.lstrip("/")
        return sorted(p for k, p in targets.bare.items() if k.endswith(tail))
    return sorted(targets.stems.get(stem.lower(), []))


def _edge(
    targets: DocTargets,
    at: int,
    cand: Candidate,
    found: list[str],
    anchor: str,
    *,
    wiki: bool = False,
    tier: str = EXTRACTED,
) -> _Verdict:
    text = _with_anchor(cand.text, anchor)
    if len(found) > 1:
        return DocEdge(
            at, cand.line, text, cand.kind, AMBIGUOUS, "", None, tuple(found)
        )
    section = None
    if anchor and anchor.lower() != _TOP:
        section = _section_for(targets, found[0], anchor, wiki=wiki)
        if section is None:
            # The file link stands; only the heading is gone. The edge
            # drops the dead anchor so no view shows a heading the link
            # never reached.
            edge = DocEdge(at, cand.line, cand.text, cand.kind, tier, found[0])
            return [edge, Broken(text, "no-heading")]
    return DocEdge(at, cand.line, text, cand.kind, tier, found[0], section)


def _section_for(
    targets: DocTargets, doc: str, anchor: str, *, wiki: bool
) -> int | None:
    """The section of ``doc`` an anchor names, if any."""
    wanted = unquote(anchor).strip()
    if wiki:
        # ``[[Note#Section#Subsection]]`` names the last heading.
        wanted = wanted.rsplit("#", 1)[-1].strip()
    anchors = targets.anchors.get(doc, {})
    for key in (wanted, wanted.lower(), slug(wanted)):
        if key in anchors:
            return anchors[key]
    if wiki and wanted.lower() in targets.titles.get(doc, {}):
        return targets.titles[doc][wanted.lower()]
    return targets.loose.get(doc, {}).get(_loose(slug(wanted)))


def _with_anchor(text: str, anchor: str) -> str:
    return f"{text}#{anchor}" if anchor else text
