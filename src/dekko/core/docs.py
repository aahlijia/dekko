"""Doc sections and the code references they hold.

Markdown and reStructuredText are read line by line: just enough to find
headings, fenced or literal code blocks, inline code, and links. Each
heading opens a section; each section collects reference candidates
that a later pass resolves against the map. Names are only taken from
code (inline code and code blocks), never from prose, so ordinary words
such as "run" or "new" can't turn into links.
"""

import bisect
import hashlib
import itertools
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from urllib.parse import unquote

from dekko.classify import is_test_path
from dekko.core import languages, tier2
from dekko.core import doc_edges
from dekko.core import resolver as resolver_mod
from dekko.core.model import TYPE_KINDS, FileMap, Symbol
from dekko.core.walker import DOC_EXTENSIONS, list_files


@dataclass(frozen=True)
class DocSection:
    """One heading's span of a doc file.

    Attributes:
        path: Repo-relative path of the doc.
        heading: Heading text; the file name for the text before the
            first heading.
        level: Heading level (1 = top); 0 for the text before the first
            heading.
        line: First line of the heading (1-based).
        end_line: Last line before the next heading, or the file's end.
        anchor: The heading's explicit id (``{#id}``), or empty when
            it has none and links reach it by its slug.
    """

    path: str
    heading: str
    level: int
    line: int
    end_line: int
    anchor: str = ""


@dataclass(frozen=True)
class Candidate:
    """A possible code reference, before resolution.

    Attributes:
        line: 1-based line in the doc.
        text: The reference: a name (``MapIndex.load``, ``Pack``) or a
            path with an optional ``:LINE`` or ``:START-END``.
        kind: Where it was found: ``span`` (inline code), ``fence``
            (a code block), ``link`` (a link target), ``wiki`` (a
            ``[[wikilink]]``), ``route`` (a docs-site route such as
            ``/features/x``) or ``prose``.
        shape: ``path``, ``qualified`` (dotted or ``::`` name),
            ``bare`` (one identifier) or ``id`` (dekko's own symbol id,
            ``path/to/file.py::Owner.name``).
        label: A link's text, empty for everything else.
        lang: The language a code block was tagged with, as dekko
            names it, so its names only match that language's code;
            empty when untagged or not in a block.
        anchor: The heading a link names after ``#``, if any.
    """

    line: int
    text: str
    kind: str
    shape: str
    label: str = field(default="", compare=False)
    lang: str = field(default="", compare=False)
    anchor: str = field(default="", compare=False)


# Shell sessions name commands and files, not the repo's symbols, so a
# block tagged with one of these gives paths only, even where the shell
# is a language dekko maps.
_SHELL_TAGS = frozenset(
    {
        "bash", "sh", "shell", "zsh", "fish", "console", "shell-session",
        "shellsession", "powershell", "ps1", "pwsh", "cmd", "bat", "text",
        "txt", "plain", "output",
    }
)  # fmt: skip

_TAG_ALIASES = frozenset(
    {
        "py", "python3", "pycon", "js", "jsx", "mjs", "cjs", "ts", "rs",
        "golang", "c++", "cc", "cxx", "h", "hpp", "kt", "kts", "rb", "cs",
        "ex", "exs", "hs", "ml", "pl", "scala", "lua", "zig", "swift",
    }
)  # fmt: skip

_TAG_LANGUAGE = {
    "py": "python", "python3": "python", "pycon": "python",
    "js": "javascript", "jsx": "javascript", "mjs": "javascript",
    "cjs": "javascript", "ts": "typescript", "rs": "rust",
    "golang": "go", "c++": "cpp", "cc": "cpp", "cxx": "cpp",
    "hpp": "cpp", "h": "c", "kt": "kotlin", "kts": "kotlin",
    "rb": "ruby", "cs": "csharp", "ex": "elixir", "exs": "elixir",
    "hs": "haskell", "ml": "ocaml", "pl": "perl",
}  # fmt: skip

# Languages whose names cross over: a TS block can name JS or TSX code,
# a C++ block C code.
_LANGUAGE_FAMILY = {
    "typescript": "js", "tsx": "js", "javascript": "js",
    "cpp": "c", "c": "c",
}  # fmt: skip

# Families that write a module member as ``module::name``; the rest use
# ``module.name``.
_COLON_FAMILIES = frozenset({"rust", "c"})

_NAME_TAGS = (
    frozenset(languages.SPEC_BY_NAME)
    | frozenset(tier2.TIER2_SPECS)
    | _TAG_ALIASES
) - _SHELL_TAGS

_IDENT = r"[A-Za-z_]\w*"
_QUALIFIED_RE = re.compile(
    rf"(?<![\w.:/-]){_IDENT}(?:(?:\.|::){_IDENT})+(?![\w/(-]*/)"
)
# dekko's own symbol id: ``path/to/file.ts::Owner.name`` (``#2`` for an
# overload).
_SYMBOL_ID_RE = re.compile(
    rf"[\w./@+-]+::{_IDENT}(?:(?:\.|::){_IDENT})*(?:#\d+)?"
)
_NAME_RE = re.compile(rf"[~!@]?({_IDENT}(?:(?:\.|::){_IDENT})*)(?:\(.*\))?")
_PATH_RE = re.compile(
    r"(?<![\w./@+-])"
    r"((?:\.{1,2}/)*(?:[\w.@+-]+/)*[\w.@+-]*\w)"
    r"(?::(\d+)(?:-(\d+))?)?"
    r"(?![\w/])"
)
_URL_RE = re.compile(
    r"(?<![\w+.-])[A-Za-z][\w+.-]*://\S+"
    r"|(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
)

# Lines longer than this (minified code, base64 data, generated tables)
# hold no reference a reader wrote, and scanning them costs time that
# grows with their length.
_MAX_LINE = 10_000

# Paths and names never hold whitespace, so they are looked for one
# word at a time; a word longer than this is data, and skipping it keeps
# the path pattern from backtracking across it.
_MAX_WORD = 500
_WORD_RE = re.compile(r"\S+")
_MD_LINK_RE = re.compile(
    r"!?\[([^\]]*)\]\(\s*<?([^()\[\]\s>]+)>?(?:\s+[^)]*)?\)"
)
# The tail of a link whose text wrapped onto this line from the last.
_MD_LINK_TAIL_RE = re.compile(
    r"^[^\[\]()`]*\]\(\s*<?([^()\[\]\s>]+)>?(?:\s+[^)]*)?\)"
)
# ``[^1]: text`` is a footnote, not a link target.
_MD_REFDEF_RE = re.compile(
    r"^\s{0,3}\[(?!\^)([^\]]+)\]:\s*<?(\S+?)>?(?:\s.*)?$"
)
_RST_LINK_RE = re.compile(r"`([^`<]*?)\s*<([^>`]+)>`__?")
_RST_LITERAL_RE = re.compile(r"``(.+?)``")
_RST_ROLE_RE = re.compile(r":[\w-]+(?::[\w-]+)?:`([^`]+)`")
_RST_INTERPRETED_RE = re.compile(r"(?<![`\w])`([^`]+)`(?!_)")
_MD_SPAN_RE = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
_SCHEME_RE = re.compile(r"^[A-Za-z][\w+.-]*:")
_ANCHOR_LINE_RE = re.compile(r"^L(\d+)(?:-L?(\d+))?$")
# ``[[text]](https://...)`` is a Markdown link whose text has brackets.
_WIKI_RE = re.compile(
    r"!?\[\[(?!\s)([^\[\]\n]+?)(?<!\s)\]\](?!\([A-Za-z][\w+.-]*://)"
)
_HREF_RE = re.compile(r"""\bhref=["'](/[^"'#?\s]*)(?:#([^"'\s]*))?["']""")
# ``:doc:`` alone: ``:external+numpy:doc:`` names another project's page.
_RST_DOC_ROLE_RE = re.compile(r"(?<![\w:+-]):doc:`([^`]+)`")
_RST_TOCTREE_RE = re.compile(r"^(\s*)\.\.\s+toctree::")
_TOC_SUFFIX_RE = re.compile(r"\.(?:rst|md|mdx|txt)$", re.IGNORECASE)
# Pages Sphinx makes itself, which a toctree may list.
_SPHINX_PAGES = frozenset({"self", "genindex", "modindex", "search"})
# A MyST toctree option: a ``---`` fence line or ``key: value``.
_MYST_OPTION_RE = re.compile(r"^(?:---|[\w-]+:(?:\s|$))")
# The block tag a toctree's body is read under; braces keep it apart
# from any language tag ``_tag`` gives.
_TOCTREE = "{toctree}"
# ``{#id}``, and kramdown's ``{:#id}`` / ``{: #id}``.
_HEADING_ID_RE = re.compile(r"\s*\{:?\s*#([\w.:-]+)(?:\s+[^}]*)?\}\s*$")

_ATX_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*#*[ \t]*$")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)")
_RST_ADORN_CHARS = "=-~^\"'`*+#:._<>!$%&,;/?@[]\\|{}()"
_RST_DIRECTIVE_RE = re.compile(
    r"^(\s*)\.\.\s+(?:code-block|code|sourcecode)::\s*(\S*)"
)


def parse_doc(
    path: str, text: str
) -> tuple[list[DocSection], list[list[Candidate]]]:
    """Split a doc into heading sections and collect their candidates.

    Args:
        path: Repo-relative path; ``.rst`` selects reStructuredText,
            anything else Markdown.
        text: The file's text.

    Returns:
        The sections in file order, and for each section the reference
        candidates found inside it (same order).
    """
    lines = text.splitlines()
    if path.lower().endswith(".rst"):
        body = 0
        headings, cands = _scan_rst(lines)
    else:
        body = _front_matter_end(lines)
        headings, cands = _scan_markdown(lines, body)
    sections = _sections(path, headings, lines, body)
    return sections, _group(sections, cands)


# --- sections -------------------------------------------------------------


def _sections(
    path: str,
    headings: list[tuple[int, int, str]],
    lines: list[str],
    body: int,
) -> list[DocSection]:
    """Turn ``(line, level, text)`` headings into flat sections.

    ``body`` is the index of the first line after any front matter,
    which never makes a preamble section on its own.
    """
    total = len(lines)
    starts = [h[0] for h in headings]
    first = starts[0] if starts else total + 1
    out: list[DocSection] = []
    if any(line.strip() for line in lines[body : first - 1]):
        name = path.rsplit("/", 1)[-1]
        out.append(DocSection(path, name, 0, body + 1, first - 1))
    for i, (line, level, heading) in enumerate(headings):
        end = starts[i + 1] - 1 if i + 1 < len(starts) else total
        text, anchor = _heading_id(heading)
        out.append(DocSection(path, text, level, line, end, anchor))
    return out


def _heading_id(heading: str) -> tuple[str, str]:
    """``("Title", "id")`` for ``Title {#id}``; no id gives ``""``."""
    m = _HEADING_ID_RE.search(heading)
    if m is None:
        return heading, ""
    return heading[: m.start()], m.group(1)


def _group(
    sections: list[DocSection], cands: list[Candidate]
) -> list[list[Candidate]]:
    """Bucket candidates into the section whose lines hold them."""
    groups: list[list[Candidate]] = [[] for _ in sections]
    starts = [s.line for s in sections]
    for cand in cands:
        at = bisect.bisect_right(starts, cand.line) - 1
        if at >= 0:
            groups[at].append(cand)
    return groups


# --- markdown -------------------------------------------------------------


def _front_matter_end(lines: list[str]) -> int:
    """Index of the first line after a leading ``---`` block (or 0)."""
    if not lines or lines[0].strip() != "---":
        return 0
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            return i + 1
    return 0


def _scan_markdown(
    lines: list[str], body: int
) -> tuple[list[tuple[int, int, str]], list[Candidate]]:
    """Headings and candidates of a Markdown doc."""
    headings: list[tuple[int, int, str]] = []
    cands: list[Candidate] = []
    fence: tuple[str, str] | None = None
    quoted_fence = ""
    underline = -1
    for i in range(body, len(lines)):
        line, num = lines[i], i + 1
        if fence is not None:
            if _closes_fence(line, fence[0]):
                fence = None
            else:
                cands += _block_candidates(line, num, fence[1])
            continue
        quoted_fence = _quoted_fence(line, quoted_fence)
        if quoted_fence:
            # A code block inside a blockquote: its ``# hidden`` lines
            # are code, not headings.
            cands += _md_line_candidates(line, num)
            continue
        opened = _FENCE_OPEN_RE.match(line)
        if opened and not _is_inline_span(line, opened):
            raw = opened.group(2)
            tag = _TOCTREE if raw.lower() == _TOCTREE else _tag(raw)
            fence = (opened.group(1), tag)
            continue
        if i == underline:
            continue
        heading = _md_heading(lines, i)
        if heading is not None:
            start, level, text, setext = heading
            headings.append((start + 1, level, text))
            if setext:
                underline = i + 1
        cands += _md_line_candidates(line, num)
    return headings, cands


def _is_inline_span(line: str, opened: re.Match[str]) -> bool:
    """```` ```code``` ```` on one line: a backtick fence's info string
    never holds a backtick, so this is an inline span, not a fence."""
    return opened.group(1)[0] == "`" and "`" in line[opened.end(1) :]


def _quoted_fence(line: str, opener: str) -> str:
    """The opener of the blockquoted code block ``line`` is in, if any."""
    quote = _QUOTE_RE.match(line)
    if quote is None:
        return ""
    inner = line[quote.end() :]
    if opener:
        return "" if _closes_fence(inner, opener) else opener
    opened = _FENCE_OPEN_RE.match(inner)
    return opened.group(1) if opened else ""


def _closes_fence(line: str, opener: str) -> bool:
    stripped = line.strip()
    return (
        len(stripped) >= len(opener)
        and set(stripped) == {opener[0]}
        and len(line) - len(line.lstrip()) <= 3
    )


def _md_heading(lines: list[str], i: int) -> tuple[int, int, str, bool] | None:
    """``(start, level, text, is_setext)`` when line ``i`` ends a heading.

    ``start`` is the heading's first line index: a Setext heading's text
    may run over several lines, and its section starts at the first so
    links on the earlier lines land in it.
    """
    atx = _ATX_RE.match(_QUOTE_RE.sub("", lines[i], count=1))
    if atx:
        return i, len(atx.group(1)), (atx.group(2) or "").strip(), False
    if i + 1 >= len(lines) or not _is_paragraph_line(lines[i]):
        return None
    under = _SETEXT_RE.match(lines[i + 1])
    if not under:
        return None
    start = i
    while start > 0 and _is_paragraph_line(lines[start - 1]):
        start -= 1
    text = " ".join(line.strip() for line in lines[start : i + 1])
    return start, (1 if under.group(1)[0] == "=" else 2), text, True


def _is_paragraph_line(line: str) -> bool:
    """A line a Setext underline can turn into heading text."""
    return bool(
        line.strip()
        and len(line) - len(line.lstrip()) <= 3
        and not _FENCE_OPEN_RE.match(line)
        and not _SETEXT_RE.match(line)
        and not _ATX_RE.match(line)
        and not _LIST_ITEM_RE.match(line)
        and not _QUOTE_RE.match(line)
    )


def _md_links(
    line: str, outside: Callable[[re.Match[str]], bool]
) -> list[re.Match[str]]:
    """Markdown links on ``line``, the wrapped tail of one first."""
    links = [m for m in _MD_LINK_RE.finditer(line) if outside(m)]
    tail = _MD_LINK_TAIL_RE.match(line)
    if tail and not any(m.start() < tail.end() for m in links):
        links.insert(0, tail)
    return links


def _md_line_candidates(line: str, num: int) -> list[Candidate]:
    """Links, inline code and prose paths on one Markdown line."""
    if len(line) > _MAX_LINE:
        return []
    cands: list[Candidate] = []
    refdef = _MD_REFDEF_RE.match(line)
    if refdef:
        cands += _link_candidate(refdef.group(2), refdef.group(1), num)
        return cands
    code = [m.span() for m in _MD_SPAN_RE.finditer(line)]

    def outside(m: re.Match[str]) -> bool:
        return not any(start <= m.start() < end for start, end in code)

    # A wikilink to a code file or an attachment stays prose, so its
    # path reaches the code rules as it would without the brackets.
    # Each pattern needs its literal marker, so most prose lines skip
    # the regex passes outright.
    wikis = [
        m
        for m in (_WIKI_RE.finditer(line) if "[[" in line else ())
        if outside(m) and not doc_edges.names_a_file(_wiki_name(m.group(1)))
    ]
    links = _md_links(line, outside) if "](" in line else []
    hrefs = [
        m
        for m in (_HREF_RE.finditer(line) if "href=" in line else ())
        if outside(m)
    ]
    cands += [_wiki_candidate(m.group(1), num) for m in wikis]
    for m in links:
        if m.re is _MD_LINK_TAIL_RE:
            cands += _link_candidate(m.group(1), "", num)
        else:
            cands += _link_candidate(m.group(2), m.group(1), num)
    cands += [
        Candidate(num, _route(m.group(1)), "route", "path", anchor=m[2] or "")
        for m in hrefs
        if _is_route(m.group(1))
    ]
    rest = line
    for m in sorted([*wikis, *links], key=lambda m: m.start(), reverse=True):
        rest = rest[: m.start()] + " " + rest[m.end() :]
    if "`" in rest:
        for m in _MD_SPAN_RE.finditer(rest):
            cands += _span_candidates(m.group(2).strip(), num)
        rest = _MD_SPAN_RE.sub(" ", rest)
    cands += _path_candidates(rest, num, "prose")
    return cands


# --- reStructuredText -----------------------------------------------------


def _is_adornment(line: str) -> bool:
    stripped = line.rstrip()
    return (
        len(stripped) >= 2
        and stripped[0] in _RST_ADORN_CHARS
        and set(stripped) == {stripped[0]}
    )


def _rst_heading(
    lines: list[str], i: int
) -> tuple[tuple[str, bool], str, int] | None:
    """``(style, title, lines used)`` when line ``i`` opens a heading."""
    line = lines[i]
    if _is_adornment(line) and i + 2 < len(lines):
        title, under = lines[i + 1], lines[i + 2]
        if (
            title.strip()
            and under.rstrip() == line.rstrip()
            and len(line.rstrip()) >= len(title.strip())
        ):
            return (line[0], True), title.strip(), 3
    if not line.strip() or _is_adornment(line) or i + 1 >= len(lines):
        return None
    if line[0].isspace():
        return None
    under = lines[i + 1]
    if _is_adornment(under) and len(under.rstrip()) >= len(line.rstrip()):
        return (under[0], False), line.strip(), 2
    return None


def _scan_rst(
    lines: list[str],
) -> tuple[list[tuple[int, int, str]], list[Candidate]]:
    """Headings and candidates of a reStructuredText doc."""
    headings: list[tuple[int, int, str]] = []
    cands: list[Candidate] = []
    styles: list[tuple[str, bool]] = []
    block: tuple[int, str] | None = None
    i = 0
    while i < len(lines):
        line, num = lines[i], i + 1
        if block is not None:
            if line.strip() and _indent(line) <= block[0]:
                block = None
            else:
                cands += _block_candidates(line, num, block[1])
                i += 1
                continue
        heading = _rst_heading(lines, i)
        if heading is not None:
            style, title, used = heading
            if style not in styles:
                styles.append(style)
            headings.append((num, styles.index(style) + 1, title))
            i += used
            continue
        block = _rst_block_start(line)
        cands += _rst_line_candidates(line, num)
        i += 1
    return headings, cands


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _rst_block_start(line: str) -> tuple[int, str] | None:
    """``(indent, tag)`` when ``line`` opens a code or literal block,
    or a toctree."""
    toctree = _RST_TOCTREE_RE.match(line)
    if toctree:
        return len(toctree.group(1)), _TOCTREE
    directive = _RST_DIRECTIVE_RE.match(line)
    if directive:
        return len(directive.group(1)), _tag(directive.group(2))
    if line.rstrip().endswith("::") and not line.lstrip().startswith(".."):
        return _indent(line), ""
    return None


def _rst_line_candidates(line: str, num: int) -> list[Candidate]:
    """Links, literals, roles and prose paths on one RST line."""
    if len(line) > _MAX_LINE:
        return []
    cands: list[Candidate] = []
    for m in _RST_LINK_RE.finditer(line):
        cands += _link_candidate(m.group(2), m.group(1).strip(), num)
    rest = _RST_LINK_RE.sub(" ", line)
    for m in _RST_DOC_ROLE_RE.finditer(rest):
        target = _role_target(m.group(1))
        if not _SCHEME_RE.match(target):
            cands.append(Candidate(num, target, "route", "path"))
    rest = _RST_DOC_ROLE_RE.sub(" ", rest)
    for pattern in (_RST_LITERAL_RE, _RST_ROLE_RE, _RST_INTERPRETED_RE):
        for m in pattern.finditer(rest):
            cands += _span_candidates(_role_target(m.group(1)), num)
        rest = pattern.sub(" ", rest)
    cands += _path_candidates(rest, num, "prose")
    return cands


def _role_target(text: str) -> str:
    """A role's target: ``title <target>`` gives ``target``."""
    m = re.search(r"<([^>]+)>\s*$", text)
    return (m.group(1) if m else text).strip()


# --- candidate extraction -------------------------------------------------


def _tag(raw: str) -> str:
    """A code block's language tag, normalized (``{.python}`` → python)."""
    return raw.strip("{}").lstrip(".").split(",")[0].lower()


def _block_candidates(line: str, num: int, tag: str) -> list[Candidate]:
    """Candidates on one line inside a code block or a toctree."""
    if tag == _TOCTREE:
        return _toctree_entry(line, num)
    return _fence_candidates(line, num, tag)


def _toctree_entry(line: str, num: int) -> list[Candidate]:
    """A toctree entry (``install``, ``Title <guide/start>``) as a route.

    Options (RST ``:opt:``, MyST ``key: value`` and its ``---``
    fences), Sphinx's own pages, globs and URLs name no one doc.
    """
    entry = line.strip()
    if not entry or entry.startswith(":") or _MYST_OPTION_RE.match(entry):
        return []
    target = _role_target(entry)
    if target in _SPHINX_PAGES or _SCHEME_RE.match(target):
        return []
    if any(c in target for c in "*?["):
        return []
    return [Candidate(num, _TOC_SUFFIX_RE.sub("", target), "route", "path")]


def _fence_candidates(line: str, num: int, tag: str) -> list[Candidate]:
    """Paths from any code block; names only from code-language blocks."""
    if len(line) > _MAX_LINE:
        return []
    text = _strip_urls(line)
    cands = _path_candidates(text, num, "fence")
    if tag and tag not in _NAME_TAGS:
        return cands
    lang = _TAG_LANGUAGE.get(tag, tag)
    cands += [
        Candidate(num, name, "fence", "qualified", lang=lang)
        for name in _qualified_names(text)
    ]
    return cands


def _words(text: str) -> list[str]:
    """The whitespace-separated words of ``text`` short enough to scan."""
    return [w for w in _WORD_RE.findall(text) if len(w) <= _MAX_WORD]


def _qualified_names(text: str) -> list[str]:
    """Dotted or ``::`` names in free text, outside any path."""
    return [
        m.group(0)
        for word in _words(text)
        for m in _QUALIFIED_RE.finditer(_PATH_RE.sub(_blank_paths, word))
    ]


def _family(language: str) -> str:
    return _LANGUAGE_FAMILY.get(language, language)


def _span_candidates(content: str, num: int) -> list[Candidate]:
    """What one inline code span refers to."""
    if not content:
        return []
    if _SYMBOL_ID_RE.fullmatch(content) and _looks_like_path(
        content.partition("::")[0]
    ):
        return [Candidate(num, content, "span", "id")]
    path = _whole_path(content)
    if path is not None:
        return [Candidate(num, path, "span", "path")]
    name = _NAME_RE.fullmatch(content)
    if name:
        text = name.group(1)
        shape = "bare" if re.fullmatch(_IDENT, text) else "qualified"
        return [Candidate(num, text, "span", shape)]
    text = _strip_urls(content)
    cands = _path_candidates(text, num, "span")
    cands += [
        Candidate(num, name, "span", "qualified")
        for name in _qualified_names(text)
    ]
    return cands


def _link_candidate(target: str, label: str, num: int) -> list[Candidate]:
    """A link target as a path or route candidate; nothing for a URL.

    A ``#heading`` anchor rides along on the candidate; a ``#L10`` line
    anchor becomes part of the path, as ``path:10``.
    """
    target = target.strip()
    if not target or _SCHEME_RE.match(target) or target.startswith("//"):
        return []
    target, _, anchor = target.split("?", 1)[0].partition("#")
    target, anchor = unquote(target), unquote(anchor)
    lines = _ANCHOR_LINE_RE.match(anchor)
    if lines:
        target += f":{lines.group(1)}"
        if lines.group(2):
            target += f"-{lines.group(2)}"
        anchor = ""
    if not target and not anchor:
        return []
    if _is_route(target):
        return [
            Candidate(num, _route(target), "route", "path", label, "", anchor)
        ]
    return [Candidate(num, target, "link", "path", label, "", anchor)]


def _is_route(target: str) -> bool:
    """A site-absolute link with no file extension: ``/features/x``."""
    name = target.rstrip("/").rsplit("/", 1)[-1]
    return target.startswith("/") and bool(name) and "." not in name


def _route(target: str) -> str:
    return target.rstrip("/")


def _wiki_name(inner: str) -> str:
    return _unescape_pipe(inner).partition("|")[0].partition("#")[0].strip()


def _unescape_pipe(inner: str) -> str:
    """``[[A\\|b]]`` escapes the pipe so a table cell holds the link."""
    return inner.replace("\\|", "|")


def _wiki_candidate(inner: str, num: int) -> Candidate:
    """``[[target#heading|alias]]`` as a ``wiki`` candidate."""
    target, _, alias = _unescape_pipe(inner).partition("|")
    name, _, heading = target.partition("#")
    return Candidate(
        num, name.strip(), "wiki", "path", alias.strip(), "", heading.strip()
    )


def _path_candidates(text: str, num: int, kind: str) -> list[Candidate]:
    """Path-shaped tokens in free text."""
    text = _strip_urls(text)
    return [
        Candidate(num, _with_lines(m), kind, "path")
        for word in _words(text)
        if _may_hold_path(word)
        for m in _PATH_RE.finditer(word)
        if _looks_like_path(m.group(1))
    ]


def _strip_urls(text: str) -> str:
    """``text`` with URLs and e-mail addresses blanked out.

    Each of ``_URL_RE``'s two forms needs ``://`` or ``@``, so text with
    neither skips the substitution.
    """
    if "://" in text or "@" in text:
        return _URL_RE.sub(" ", text)
    return text


def _may_hold_path(word: str) -> bool:
    """Whether a path token could sit in ``word``.

    ``_looks_like_path`` accepts a token only when it has a ``/`` or a
    file name whose extension (always starting with ``.``) names a
    language or doc type. The token ends in a word character, so that
    ``.`` is never the word's last character. Most prose words have
    neither and skip the path pattern. If ``_looks_like_path`` ever
    accepts a name with neither (``Makefile``), widen this to match.
    """
    return "/" in word or "." in word[:-1]


def _whole_path(content: str) -> str | None:
    """The span as a path, when the whole span is one."""
    if len(content) > _MAX_WORD:
        return None
    m = _PATH_RE.fullmatch(content)
    if m and _looks_like_path(m.group(1)):
        return _with_lines(m)
    return None


def _with_lines(m: re.Match[str]) -> str:
    text = m.group(1)
    if m.group(2):
        text += f":{m.group(2)}"
    if m.group(3):
        text += f"-{m.group(3)}"
    return text


def _looks_like_path(token: str) -> bool:
    """A token with a directory part, or a source or doc file name."""
    name = token.rsplit("/", 1)[-1]
    if name.startswith(".") and "/" not in token:
        return False
    if "/" in token:
        return bool(name) and not token.startswith("//")
    return languages.is_supported(name) or name.lower().endswith(
        DOC_EXTENSIONS
    )


def _blank_paths(m: re.Match[str]) -> str:
    """Blank out a path token so its dotted file name isn't a name."""
    return " " * len(m.group(0)) if _looks_like_path(m.group(1)) else m[0]


# --- resolution -----------------------------------------------------------

EXTRACTED = "EXTRACTED"
INFERRED = "INFERRED"
AMBIGUOUS = "AMBIGUOUS"

# A name with more homes than this tells a reader nothing; it is dropped
# rather than listed.
MAX_CANDIDATES = 5

# A bare name shorter than this is unique only by luck.
MIN_BARE_LENGTH = 4

# Names too generic to read as a reference to this repo's code even
# when the repo happens to define one: language builtins and ambient
# globals the resolver already treats as noise, plus a few method names
# every codebase has. A bare ``main`` in a doc is almost always the
# branch; a doc naming the entry point gives its file path.
NOISE_NAMES = (
    resolver_mod.AMBIENT_GLOBAL_NAMES
    | resolver_mod.BUILTIN_METHOD_NAMES
    | frozenset({"clone", "iter_mut", "main"})
)

# A bare name of only lowercase letters reads as a word first
# (``provider``, ``name``): a setting, a field or a command as often as
# this repo's symbol.
_PLAIN_WORD_RE = re.compile(r"[a-z]+")

# A capital right after a lowercase letter or digit (``addListeners``,
# ``ErrorPage``): only code is spelled that way, so such a member name
# may bind on its own; ``vim_mode`` or ``Value`` may not.
_COMPOUND_RE = re.compile(r"[a-z0-9][A-Z]")

# Standard library type and trait names: a doc naming one means the
# language's own type, not a repo look-alike (a listing's
# ``type Result<T>``), unless its section names that file too.
STD_TYPE_NAMES = frozenset(
    {
        # Rust prelude and std.
        "Option", "Result", "Vec", "String", "Box", "Rc", "Arc",
        "Cell", "RefCell", "Mutex", "RwLock", "HashMap", "HashSet",
        "BTreeMap", "BTreeSet", "VecDeque", "Path", "PathBuf",
        "Iterator", "IntoIterator", "Clone", "Copy", "Default", "Debug",
        "Display", "Drop", "PartialEq", "PartialOrd", "Hash", "From",
        "Into", "TryFrom", "TryInto", "AsRef", "AsMut", "Deref",
        "DerefMut", "FnMut", "FnOnce", "Send", "Sync", "Sized",
        "ToString", "ToOwned", "Future", "Error",
        # Java and Python.
        "Object", "Integer", "Long", "Boolean", "Double", "Float",
        "List", "Optional", "Collection", "Iterable", "Class", "Thread",
        "Runnable", "Exception", "RuntimeException", "Override",
        "Enum", "Dict", "Tuple",
    }
)  # fmt: skip

# Members every type has through the language itself (``Foo.class``,
# ``Foo.prototype``), never a missing member.
_LANGUAGE_MEMBERS = frozenset(
    {"class", "new", "prototype", "constructor", "this", "super", "self"}
)

# Index files that stand for their directory as a module, by extension.
_PACKAGE_STEMS = {
    "py": "/__init__",
    "rs": "/mod",
    "js": "/index",
    "jsx": "/index",
    "mjs": "/index",
    "ts": "/index",
    "tsx": "/index",
}


@dataclass(frozen=True)
class DocLink:
    """A resolved reference from a doc section to code.

    Attributes:
        section: Index of the section in the doc index's ``sections``.
        line: 1-based line in the doc.
        text: The reference as normalized by parsing.
        kind: ``span``, ``fence``, ``link`` or ``prose``.
        tier: ``EXTRACTED``, ``INFERRED`` or ``AMBIGUOUS``.
        target: Symbol id or file path; empty when ``AMBIGUOUS``.
        target_line: The line a ``path:LINE`` reference named, if any.
        candidates: The symbol ids or paths an ``AMBIGUOUS`` reference
            could mean.
    """

    section: int
    line: int
    text: str
    kind: str
    tier: str
    target: str
    target_line: int | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocDangling:
    """A doc reference that no longer points at anything.

    Attributes:
        section: Index of the section in ``sections``.
        line: 1-based line in the doc.
        text: The reference as normalized by parsing.
        kind: ``span``, ``fence`` or ``link``.
        why: ``missing`` (no such path), ``past-end`` (line past the
            file's end), ``no-member`` (a known type or module lacks the
            member) or ``moved`` (a link's line no longer holds the
            symbol its text names).
        now: For ``moved``, where that symbol is now (``path:line``).
    """

    section: int
    line: int
    text: str
    kind: str
    why: str
    now: str | None = None


@dataclass
class DocIndex:
    """Every indexed doc section with its resolved and dangling refs."""

    sections: list[DocSection] = field(default_factory=list)
    links: list[DocLink] = field(default_factory=list)
    dangling: list[DocDangling] = field(default_factory=list)
    edges: list[doc_edges.DocEdge] = field(default_factory=list)


@dataclass
class _Tables:
    """Lookups over the mapped code, built once per resolution pass."""

    root: Path
    paths: set[str]
    docs: set[str]
    by_qualname_suffix: dict[str, list[Symbol]]
    by_name: dict[str, list[Symbol]]
    by_path_suffix: dict[str, list[str]]
    modules: dict[str, list[str]]
    symbols_in: dict[str, list[Symbol]]
    dir_exts: dict[str, set[str]]
    languages: dict[str, str]
    subtypes: set[str]
    line_counts: dict[str, int] = field(default_factory=dict)

    @cached_property
    def file_names(self) -> set[str]:
        """The base name of every file in the repo, listed on first use."""
        return {p.rsplit("/", 1)[-1] for p in list_files(self.root)}


@dataclass
class ParsedDoc:
    """What parsing one doc yields, kept with its bytes' hash for reuse.

    Attributes:
        digest: Short content hash of the doc's bytes.
        sections: ``parse_doc``'s sections.
        groups: Each section's candidates (same order).
        anchor_ids: The doc's HTML anchors, then its block ids.
        routes: The routes its front matter gives it.
    """

    digest: str
    sections: list[DocSection]
    groups: list[list[Candidate]]
    anchor_ids: list[tuple[int, str]]
    routes: list[str]


def parse_docs(
    root: Path, doc_paths: list[str], prior: dict[str, ParsedDoc]
) -> dict[str, ParsedDoc]:
    """Parse every readable doc, reusing ``prior`` for unchanged bytes.

    Args:
        root: Repository root.
        doc_paths: Repo-relative docs, as ``walker.discover_docs`` found
            them.
        prior: A previous run's results by path; an entry is reused only
            when its digest matches the doc's bytes now.

    Returns:
        Path to parsed doc, in ``doc_paths`` order; a doc that can't be
        read is left out.
    """
    parsed: dict[str, ParsedDoc] = {}
    for path in doc_paths:
        try:
            raw = (root / path).read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(raw).hexdigest()[:16]
        old = prior.get(path)
        if old is not None and old.digest == digest:
            parsed[path] = old
            continue
        parsed[path] = _parse_doc_bytes(path, raw, digest)
    return parsed


def _parse_doc_bytes(path: str, raw: bytes, digest: str) -> ParsedDoc:
    """Parse one doc's bytes, decoded as ``Path.read_text`` would."""
    text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    sections, groups = parse_doc(path, text)
    return ParsedDoc(
        digest,
        sections,
        groups,
        [*doc_edges.html_anchors(text), *doc_edges.block_anchors(text)],
        doc_edges.front_matter_routes(path, text),
    )


def build_doc_index(
    root: Path,
    doc_paths: list[str],
    files: list[FileMap],
    parsed: dict[str, ParsedDoc] | None = None,
) -> DocIndex:
    """Parse every doc and resolve its references against ``files``.

    Args:
        root: Repository root.
        doc_paths: Repo-relative docs, as ``walker.discover_docs`` found
            them.
        files: Every mapped code file.
        parsed: ``parse_docs``' result for ``doc_paths``, when the
            caller already has it.

    Returns:
        The doc index; a doc that can't be read is skipped.
    """
    if parsed is None:
        parsed = parse_docs(root, doc_paths, {})
    sections: list[DocSection] = []
    candidates: list[list[Candidate]] = []
    for doc in parsed.values():
        sections += doc.sections
        candidates += doc.groups
    return resolve_docs(
        root,
        sections,
        candidates,
        files,
        list(parsed),
        {path: doc.anchor_ids for path, doc in parsed.items()},
        {path: doc.routes for path, doc in parsed.items()},
    )


def resolve_docs(
    root: Path,
    sections: list[DocSection],
    candidates: list[list[Candidate]],
    files: list[FileMap],
    doc_paths: list[str],
    anchor_ids: dict[str, list[tuple[int, str]]] | None = None,
    routes: dict[str, list[str]] | None = None,
) -> DocIndex:
    """Resolve every section's candidates against the mapped code.

    Args:
        root: Repository root, for path existence and line counts.
        sections: Every doc section, in a stable order.
        candidates: Each section's candidates (same order).
        files: Every mapped code file.
        doc_paths: Every indexed doc, so doc-to-doc links are known.
        anchor_ids: Doc → its HTML anchors (``id``/``name`` attributes)
            and block ids, which links may target like headings.
        routes: Doc → the routes its front matter gives it.

    Returns:
        The sections with their links and dangling references.
    """
    tables = _tables(root, files, doc_paths)
    docs = doc_edges.build_targets(
        root, sections, doc_paths, anchor_ids, routes
    )
    index = DocIndex(sections=list(sections))
    for _, run in itertools.groupby(
        range(len(sections)), key=lambda at: sections[at].path
    ):
        _resolve_doc(tables, docs, sections, candidates, list(run), index)
    return index


def _resolve_doc(
    t: _Tables,
    docs: doc_edges.DocTargets,
    sections: list[DocSection],
    candidates: list[list[Candidate]],
    ats: list[int],
    index: DocIndex,
) -> None:
    """One doc's references, bare names last: whether a bare name may
    bind depends on which files its section's other references name."""
    first = len(index.links)
    bare: list[tuple[int, Candidate]] = []
    for at in ats:
        doc = sections[at].path
        for cand in candidates[at]:
            if _resolve_doc_link(docs, at, doc, cand, index):
                continue
            if cand.shape == "bare":
                bare.append((at, cand))
            else:
                _resolve_one(t, at, doc, cand, index)
    if not bare:
        return
    linked = _linked_files(t, index.links[first:])
    for at, cand in bare:
        _resolve_one(
            t, at, sections[at].path, cand, index, linked.get(at, set())
        )
    index.links[first:] = sorted(
        index.links[first:], key=lambda link: (link.section, link.line)
    )


def _linked_files(t: _Tables, links: list[DocLink]) -> dict[int, set[str]]:
    """Each section → the files its unambiguous references land in."""
    out: dict[int, set[str]] = {}
    for link in links:
        if link.tier != AMBIGUOUS:
            path = link.target
            if path not in t.paths:
                path = path.split("::", 1)[0]
            out.setdefault(link.section, set()).add(path)
    return out


_DOC_ONLY_KINDS = frozenset({"wiki", "route"})


def _resolve_doc_link(
    docs: doc_edges.DocTargets,
    at: int,
    doc: str,
    cand: Candidate,
    index: DocIndex,
) -> bool:
    """Record a link to another doc; ``False`` leaves it to code rules."""
    verdicts = doc_edges.resolve(docs, at, doc, cand)
    if verdicts is None:
        return cand.kind in _DOC_ONLY_KINDS or not cand.text
    for verdict in verdicts:
        if isinstance(verdict, doc_edges.DocEdge):
            index.edges.append(verdict)
        else:
            index.dangling.append(
                DocDangling(
                    at, cand.line, verdict.text, cand.kind, verdict.why
                )
            )
    return True


def _tables(root: Path, files: list[FileMap], doc_paths: list[str]) -> _Tables:
    by_suffix: dict[str, list[Symbol]] = {}
    by_name: dict[str, list[Symbol]] = {}
    symbols_in: dict[str, list[Symbol]] = {}
    for fm in files:
        symbols_in[fm.path] = fm.symbols
        for sym in fm.symbols:
            by_name.setdefault(sym.name, []).append(sym)
            parts = sym.qualname.replace("::", ".").split(".")
            for start in range(len(parts) - 1):
                key = ".".join(parts[start:])
                by_suffix.setdefault(key, []).append(sym)
    paths = {fm.path for fm in files}
    return _Tables(
        root=root,
        paths=paths,
        docs=set(doc_paths),
        by_qualname_suffix=by_suffix,
        by_name=by_name,
        by_path_suffix=_suffixes(paths, lambda p: p),
        modules=_suffixes(paths, _module_of),
        symbols_in=symbols_in,
        dir_exts=_dir_extensions((*paths, *doc_paths)),
        languages={fm.path: fm.language for fm in files},
        subtypes={h.subtype_id for fm in files for h in fm.heritage},
    )


def _dir_extensions(paths: tuple[str, ...]) -> dict[str, set[str]]:
    """Each directory → the extensions of the indexed files right in it."""
    out: dict[str, set[str]] = {}
    for path in paths:
        parent, _, name = path.rpartition("/")
        if "." in name:
            out.setdefault(parent, set()).add(name.rsplit(".", 1)[1])
    return out


def _module_of(path: str) -> str:
    """A file's module path: no extension; a package index is its dir,
    and a Go file's package is its dir."""
    if "." not in path.rsplit("/", 1)[-1]:
        return path
    if path.endswith(".go"):
        return path.rpartition("/")[0]
    module, ext = path.rsplit(".", 1)
    stem = _PACKAGE_STEMS.get(ext)
    return module.removesuffix(stem) if stem else module


def _suffixes(
    paths: set[str], key: Callable[[str], str]
) -> dict[str, list[str]]:
    """Every ``/``-boundary suffix of ``key(path)`` → the paths."""
    out: dict[str, list[str]] = {}
    for path in sorted(paths):
        parts = key(path).split("/")
        for start in range(len(parts)):
            out.setdefault("/".join(parts[start:]), []).append(path)
    return out


def _resolve_one(
    t: _Tables,
    at: int,
    doc: str,
    cand: Candidate,
    index: DocIndex,
    linked: set[str] | None = None,
) -> None:
    # Test fixtures define throwaway names (``Point.new``, ``lib.rs``)
    # that docs elsewhere use for other projects' code, so only a doc
    # that lives with the tests may name test code; exact paths still
    # resolve from anywhere.
    scope = _Scope(is_test_path(doc), _family(cand.lang), t.languages)
    if cand.shape == "id":
        _resolve_id(t, at, doc, cand, index, scope)
    elif cand.shape == "path":
        _resolve_path(t, at, doc, cand, index, scope)
    elif cand.shape == "qualified":
        _resolve_qualified(t, at, cand, index, scope)
    else:
        _resolve_bare(t, at, cand, index, scope, linked or set())


@dataclass(frozen=True)
class _Scope:
    """Which matches a reference may make by name.

    Attributes:
        allow_tests: Whether test code counts (only for docs that live
            with the tests).
        family: The language family a tagged code block names, or empty
            for any language.
        languages: Mapped path → language, to judge module matches.
    """

    allow_tests: bool
    family: str
    languages: dict[str, str]

    def symbols(self, found: list[Symbol]) -> list[Symbol]:
        return [
            s
            for s in found
            if (self.allow_tests or not s.test)
            and (not self.family or _family(s.language) == self.family)
        ]

    def paths(self, found: list[str]) -> list[str]:
        return [
            p
            for p in found
            if (self.allow_tests or not is_test_path(p))
            and (
                not self.family
                or _family(self.languages.get(p, "")) == self.family
            )
        ]


def _emit(
    index: DocIndex,
    at: int,
    cand: Candidate,
    targets: list[str],
    tier: str,
    target_line: int | None = None,
) -> None:
    """Record a link for one target, or an ambiguous one for several."""
    unique = list(dict.fromkeys(targets))
    if not unique or len(unique) > MAX_CANDIDATES:
        return
    ambiguous = len(unique) > 1
    index.links.append(
        DocLink(
            section=at,
            line=cand.line,
            text=cand.text,
            kind=cand.kind,
            tier=AMBIGUOUS if ambiguous else tier,
            target="" if ambiguous else unique[0],
            target_line=target_line,
            candidates=tuple(unique) if ambiguous else (),
        )
    )


def _dangle(
    index: DocIndex, at: int, cand: Candidate, why: str, now: str | None
) -> None:
    if doc_edges.is_test_doc(index.sections[at].path):
        # Test fixtures cite missing files and names on purpose.
        return
    index.dangling.append(
        DocDangling(at, cand.line, cand.text, cand.kind, why, now)
    )


# --- paths ----------------------------------------------------------------


def _split_lines(text: str) -> tuple[str, int | None]:
    """``"a.py:10-20"`` → ``("a.py", 10)``; no line → ``None``."""
    m = re.fullmatch(r"(.*?):(\d+)(?:-\d+)?", text)
    if m:
        return m.group(1), int(m.group(2))
    return text, None


def _candidate_paths(doc: str, raw: str) -> list[str]:
    """Where a path could point: beside the doc, then from the root."""
    out = []
    if "/" in doc:
        out.append(
            posixpath.normpath(posixpath.join(doc.rsplit("/", 1)[0], raw))
        )
    out.append(posixpath.normpath(raw.lstrip("/")))
    return list(dict.fromkeys(out))


def _resolve_path(
    t: _Tables,
    at: int,
    doc: str,
    cand: Candidate,
    index: DocIndex,
    scope: _Scope,
) -> None:
    raw, line = _split_lines(cand.text)
    options = _candidate_paths(doc, raw)
    hit = next((p for p in options if p in t.paths), None)
    if hit is not None:
        _emit_path(t, at, cand, [hit], line, index, EXTRACTED)
        return
    matches = scope.paths(_suffix_matches(t, raw))
    if matches and (len(matches) == 1 or cand.kind != "prose"):
        # A partial path or bare file name is a guess at which file it
        # means; only a path that exists as written is certain.
        _emit_path(t, at, cand, matches, line, index, INFERRED)
        return
    if cand.kind in ("link", "span") and _is_missing(t, cand, options, raw):
        _dangle(index, at, cand, "missing", None)


def _resolve_id(
    t: _Tables,
    at: int,
    doc: str,
    cand: Candidate,
    index: DocIndex,
    scope: _Scope,
) -> None:
    """``file.ts::Owner.name``: that file's symbol, by id or qualname."""
    path, _, qualname = cand.text.partition("::")
    if path not in t.paths:
        alone = Candidate(cand.line, path, cand.kind, "path")
        _resolve_path(t, at, doc, alone, index, scope)
        return
    key = qualname.split("#", 1)[0].replace("::", ".")
    found = [
        s.id
        for s in t.symbols_in.get(path, [])
        if s.id == cand.text or s.qualname.replace("::", ".") == key
    ]
    if cand.text in found:
        found = [cand.text]
    if found:
        _emit(index, at, cand, found, EXTRACTED)
    else:
        _dangle(index, at, cand, "no-member", None)


def _suffix_matches(t: _Tables, raw: str) -> list[str]:
    """Mapped files a partial path or bare file name ends with."""
    if raw.startswith(".."):
        return []
    return t.by_path_suffix.get(posixpath.normpath(raw), [])


def _is_missing(
    t: _Tables, cand: Candidate, options: list[str], raw: str
) -> bool:
    """Whether an unresolved path names a file this repo should have.

    A link is held to the path its author wrote (see
    ``_link_is_missing``). Inline code is looser: a bare file name, a
    path into an ignored or generated dir, or another project's layout
    is not this repo's rot, so it counts only when its directory (read
    from the root) already holds an indexed file of the same kind, the
    shape a renamed or deleted file leaves behind.
    """
    if any(p in t.docs or (t.root / p).exists() for p in options):
        return False
    if cand.kind == "link":
        return _link_is_missing(t, options, raw)
    if "/" not in raw:
        return False
    if "." not in raw.rsplit("/", 1)[-1]:
        # A path with no extension is a docs-site route (``../perf/gpu``
        # for ``gpu.md``, or a generated API page), not a file path.
        return False
    # ``./x`` names a base the doc doesn't give, and dot-dirs
    # (``.github/``, ``.vscode/``) are conventions docs cite for the
    # reader's own projects.
    if raw.startswith("."):
        return False
    return _has_sibling_kind(t, options[-1])


def _link_is_missing(t: _Tables, options: list[str], raw: str) -> bool:
    """Whether an explicit link target that reaches nothing is broken.

    The author wrote the path out, so it is broken wherever it points,
    unless it leaves the repo, names a page (``x.html`` that no source
    doc builds, or an extensionless route) a checkout of sources can't
    hold, or is a bare file name a vault resolves wherever the file is.
    """
    if all(p.startswith("..") for p in options):
        return False
    name = raw.rsplit("/", 1)[-1]
    if "." not in name or name.lower().endswith((".html", ".htm")):
        return False
    return "/" in raw or name not in t.file_names


def _has_sibling_kind(t: _Tables, path: str) -> bool:
    parent, _, name = path.rpartition("/")
    if "." not in name:
        return False
    return name.rsplit(".", 1)[1] in t.dir_exts.get(parent, set())


def _emit_path(
    t: _Tables,
    at: int,
    cand: Candidate,
    paths: list[str],
    line: int | None,
    index: DocIndex,
    tier: str,
) -> None:
    if len(paths) != 1 or line is None or cand.kind not in ("link", "span"):
        # A line in a code block or prose is a snapshot (a traceback, a
        # log), not a pointer at today's file, so only the file links.
        _emit(index, at, cand, paths, tier)
        return
    path = paths[0]
    # A guessed file isn't judged by its line either: it may not be the
    # file the doc meant.
    judged = tier == EXTRACTED
    if line > _line_count(t, path):
        if judged:
            _dangle(index, at, cand, "past-end", None)
        return
    moved = _moved(t, cand, path, line) if judged else None
    if moved is not None:
        _dangle(index, at, cand, "moved", moved)
        return
    target = _innermost(t.symbols_in.get(path, []), line)
    _emit(index, at, cand, [target.id if target else path], tier, line)


def _line_count(t: _Tables, path: str) -> int:
    if path not in t.line_counts:
        try:
            data = (t.root / path).read_bytes()
        except OSError:
            data = b""
        t.line_counts[path] = data.count(b"\n") + (
            1 if data and not data.endswith(b"\n") else 0
        )
    return t.line_counts[path]


def _innermost(symbols: list[Symbol], line: int) -> Symbol | None:
    """The smallest symbol whose line range holds ``line``."""
    holding = [s for s in symbols if s.start_line <= line <= s.end_line]
    return min(holding, key=lambda s: s.end_line - s.start_line, default=None)


def _moved(t: _Tables, cand: Candidate, path: str, line: int) -> str | None:
    """Where a link's named symbol is now, when its line no longer holds it."""
    if cand.kind != "link" or not cand.label:
        return None
    name = _NAME_RE.fullmatch(cand.label.strip("` "))
    if name is None:
        return None
    named = _symbols_named(t, name.group(1))
    in_file = [s for s in named if s.path == path]
    if len(in_file) != 1:
        return None
    sym = in_file[0]
    if sym.start_line <= line <= sym.end_line:
        return None
    return f"{path}:{sym.start_line}"


def _symbols_named(t: _Tables, text: str) -> list[Symbol]:
    key = text.replace("::", ".")
    if "." in key:
        return t.by_qualname_suffix.get(key, [])
    return t.by_name.get(key, [])


# --- names ----------------------------------------------------------------


def _resolve_qualified(
    t: _Tables, at: int, cand: Candidate, index: DocIndex, scope: _Scope
) -> None:
    key = cand.text.replace("::", ".")
    symbols = scope.symbols(t.by_qualname_suffix.get(key, []))
    if symbols:
        sure = _owner_is_unique(t, key, cand.text, scope)
        tier = EXTRACTED if sure else INFERRED
        _emit(index, at, cand, [s.id for s in symbols], tier)
        return
    parts = key.split(".")
    modules = scope.paths(t.modules.get("/".join(parts), []))
    if modules:
        tier = _module_tier(t, cand.text, modules, len(parts))
        _emit(index, at, cand, modules, tier)
        return
    members, one_module, head = _module_members(t, parts, scope)
    if members:
        paths = [s.path for s in members]
        # In a code block a one-word head is far more often a local
        # variable (``cache.get(k)``) than a module.
        guess = not one_module or (cand.kind == "fence" and head == 1)
        tier = INFERRED if guess else _module_tier(t, cand.text, paths, head)
        _emit(index, at, cand, [s.id for s in members], tier)
        return
    owner = _known_type(t, parts, scope)
    if owner is None or owner.kind == "enum":
        # Enum variants are not in the map, so ``Kind::Variant`` can't
        # be judged missing.
        return
    line = next((f.line for f in owner.fields if f.name == parts[-1]), None)
    if line is not None:
        _emit(index, at, cand, [owner.id], EXTRACTED, line)
    elif cand.kind == "span" and _could_be_a_member(t, owner, parts[-1]):
        _dangle(index, at, cand, "no-member", None)


def _owner_is_unique(t: _Tables, key: str, text: str, scope: _Scope) -> bool:
    """Whether ``owner.member``'s owner names one thing for certain.

    Two ``Interpreter`` types (Swift and Java, say) make the one that
    defines ``resizeInput`` a guess: the other can inherit it, which the
    map doesn't follow. A dotted owner must also be a type or a module:
    ``data.shape`` in a snippet is a variable's attribute, even when a
    namespace ``data`` happens to hold a ``shape``. A ``::`` path is
    written through namespaces on purpose and needs no type.
    """
    owner, _, member = key.rpartition(".")
    types = [
        s
        for s in scope.symbols(_symbols_named(t, owner))
        if s.kind in TYPE_KINDS
    ]
    if len(types) > 1:
        # A same-named type with no supertype can't get the member by
        # inheritance, so only the ones that could hold it count.
        types = [
            s for s in types if s.id in t.subtypes or _defines(t, s, member)
        ]
        if len(types) != 1:
            return False
    if types or "::" in text:
        return True
    modules = scope.paths(t.modules.get(owner.replace(".", "/"), []))
    return len(modules) == 1


def _defines(t: _Tables, owner: Symbol, member: str) -> bool:
    qualname = f"{owner.qualname}.{member}".replace("::", ".")
    return any(
        s.qualname.replace("::", ".") == qualname
        for s in t.symbols_in.get(owner.path, [])
    )


def _could_be_a_member(t: _Tables, owner: Symbol, name: str) -> bool:
    """Whether a missing ``Type.name`` member counts as stale.

    Only for a type whose members the map sees in full. A subtype can
    inherit the name, and a Rust type gets members from derives and
    trait defaults, none of which the map records. Language-given
    members (``class``, ``prototype``), UPPER_CASE constants and enum
    values, and the std method names the resolver never resolves
    (``toString``, ``clone``) never count either.
    """
    if owner.id in t.subtypes or owner.language == "rust":
        return False
    if name in _LANGUAGE_MEMBERS or name.isupper():
        return False
    return not resolver_mod.is_guarded_method_name(name, owner.path)


def _module_tier(t: _Tables, text: str, paths: list[str], written: int) -> str:
    """EXTRACTED when the reference spells the module path the way the
    target's language does (``a::b`` in Rust, ``a.b`` in Python);
    a settings key like ``panel.option`` landing on Rust is a guess.

    A Python path that starts at a package nested in another one
    (``keras.saving`` for ``tensorflow/python/keras/saving``) is that
    package's own import name, which another project may have; a
    short module name (``resolver.link``) is the repo's shorthand.
    """
    colon = "::" in text
    fits = all(
        (_family(t.languages.get(p, "")) in _COLON_FAMILIES) == colon
        for p in paths
    )
    borrowed = any(
        t.languages.get(p) == "python" and _starts_in_subpackage(t, p, written)
        for p in paths
    )
    return EXTRACTED if fits and not borrowed else INFERRED


def _starts_in_subpackage(t: _Tables, path: str, written: int) -> bool:
    """Whether the last ``written`` segments of ``path``'s module start
    at a package folder that sits inside another package."""
    parts = _module_of(path).split("/")
    first = len(parts) - written
    if first < 1:
        return False
    package = "/".join(parts[: first + 1]) + "/__init__.py"
    parent = "/".join(parts[:first]) + "/__init__.py"
    return package in t.paths and parent in t.paths


def _module_members(
    t: _Tables, parts: list[str], scope: _Scope
) -> tuple[list[Symbol], bool, int]:
    """``a.b.name`` as module ``a/b`` plus a symbol in it, longest first.

    Returns:
        The matching symbols; whether the module path named one file
        (with two ``def_function`` modules, picking the one that
        defines the name is a guess); and how many segments the module
        path has.
    """
    for split in range(len(parts) - 1, 0, -1):
        modules = scope.paths(t.modules.get("/".join(parts[:split]), []))
        member = ".".join(parts[split:])
        found = scope.symbols(
            [
                s
                for path in modules
                for s in t.symbols_in.get(path, [])
                if s.qualname.replace("::", ".") == member
            ]
        )
        if found:
            return found, len({_module_of(p) for p in modules}) == 1, split
    return [], False, 0


def _known_type(t: _Tables, parts: list[str], scope: _Scope) -> Symbol | None:
    """The one non-test in-repo type all but the last segment names.

    Test fixtures define throwaway types (``A``, ``Box``) whose names
    docs use for other things, so they never anchor a member check.
    """
    head = ".".join(parts[:-1])
    types = [
        s
        for s in scope.symbols(_symbols_named(t, head))
        if s.kind in TYPE_KINDS and not s.test
    ]
    return types[0] if len(types) == 1 else None


def _resolve_bare(
    t: _Tables,
    at: int,
    cand: Candidate,
    index: DocIndex,
    scope: _Scope,
    linked: set[str],
) -> None:
    """A bare name binds to the symbols that carry it in a file its
    section names elsewhere, or else only when some home is one the
    name alone can stand for."""
    name = cand.text
    if len(name) < MIN_BARE_LENGTH or name in NOISE_NAMES:
        return
    symbols = _without_own_constructors(
        t, scope.symbols(t.by_name.get(name, []))
    )
    if len(symbols) > MAX_CANDIDATES:
        return
    named = [s for s in symbols if s.path in linked]
    if named:
        _emit(index, at, cand, [s.id for s in named], INFERRED)
    elif any(not _needs_support(t, s, name) for s in symbols):
        # A rival home that needs support keeps the row ambiguous
        # rather than leaving the free one as a sure pick.
        _emit(index, at, cand, [s.id for s in symbols], INFERRED)


def _without_own_constructors(
    t: _Tables, symbols: list[Symbol]
) -> list[Symbol]:
    """``ErrorPage`` names the class, not also each of its constructors."""
    ctors = {
        c.id
        for s in symbols
        if s.kind in TYPE_KINDS
        for c in resolver_mod.constructors_of(s, t.by_name)
    }
    return [s for s in symbols if s.id not in ctors]


def _needs_support(t: _Tables, sym: Symbol, name: str) -> bool:
    """Whether a bare name is too weak, on its own, to mean ``sym``.

    A plain lowercase word is as likely a setting, a field or a command;
    a member is reached through its owner, which a bare name doesn't
    give, unless only code could be spelled like it; a module-private
    variable is one file's detail; a standard type name means the
    language's own type.
    """
    return (
        _PLAIN_WORD_RE.fullmatch(name) is not None
        or name in STD_TYPE_NAMES
        or (sym.kind == "variable" and not sym.exported)
        or (_COMPOUND_RE.search(name) is None and _is_member(t, sym))
    )


def _is_member(t: _Tables, sym: Symbol) -> bool:
    """A method, or a symbol nested in another symbol of its file."""
    if sym.kind == "method":
        return True
    owner = sym.qualname.replace("::", ".").rpartition(".")[0]
    return bool(owner) and any(
        s.qualname.replace("::", ".") == owner
        for s in t.symbols_in.get(sym.path, [])
    )
