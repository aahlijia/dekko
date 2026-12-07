"""Doc parsing: heading sections and the code references they hold."""

from pathlib import Path

from dekko.core import doc_edges
from dekko.core.docs import (
    NOISE_NAMES,
    Candidate,
    DocIndex,
    DocSection,
    build_doc_index,
    parse_doc,
    parse_docs,
    resolve_docs,
)
from dekko.core.model import Field, FileMap, RawHeritage, Symbol


def _sections(path: str, text: str) -> list[DocSection]:
    return parse_doc(path, text)[0]


def _cands(path: str, text: str) -> list[Candidate]:
    return [c for group in parse_doc(path, text)[1] for c in group]


def _shapes(path: str, text: str) -> set[tuple[str, str, str]]:
    return {(c.text, c.kind, c.shape) for c in _cands(path, text)}


# --- sections -------------------------------------------------------------


def test_atx_headings_make_flat_sections() -> None:
    text = "# Title\nintro\n## Usage ##\nrun it\n### Deep\nx\n"

    assert _sections("README.md", text) == [
        DocSection("README.md", "Title", 1, 1, 2),
        DocSection("README.md", "Usage", 2, 3, 4),
        DocSection("README.md", "Deep", 3, 5, 6),
    ]


def test_text_before_the_first_heading_is_a_preamble() -> None:
    text = "Some intro.\n\n# First\nbody\n"

    sections = _sections("docs/guide.md", text)

    assert sections[0] == DocSection("docs/guide.md", "guide.md", 0, 1, 2)
    assert sections[1] == DocSection("docs/guide.md", "First", 1, 3, 4)


def test_setext_headings() -> None:
    text = "Title\n=====\n\nSub\n---\nbody\n"

    assert [(s.heading, s.level, s.line) for s in _sections("a.md", text)] == [
        ("Title", 1, 1),
        ("Sub", 2, 4),
    ]


def test_a_rule_after_a_blank_line_is_not_a_heading() -> None:
    text = "# Top\npara\n\n---\nmore\n"

    assert [s.heading for s in _sections("a.md", text)] == ["Top"]


def test_headings_inside_fences_are_ignored() -> None:
    text = "# Real\n```python\n# not a heading\n```\n"

    assert [s.heading for s in _sections("a.md", text)] == ["Real"]


def test_a_lone_dash_between_list_items_is_no_heading() -> None:
    text = "- item\n-\n- other\n"

    assert [s.level for s in _sections("a.md", text)] == [0]


def test_a_setext_heading_joins_its_paragraph_lines() -> None:
    text = "intro\n\nLine one\nLine two [b](b.md)\n===\nbody\n"

    sections, groups = parse_doc("a.md", text)

    assert [(s.heading, s.level, s.line) for s in sections] == [
        ("a.md", 0, 1),
        ("Line one Line two [b](b.md)", 1, 3),
    ]
    assert [[c.line for c in g] for g in groups] == [[], [4]]


def test_a_blockquoted_heading_is_a_section() -> None:
    text = "intro\n> ## Q\nbody\n"

    assert [(s.heading, s.level, s.line) for s in _sections("a.md", text)][
        1:
    ] == [("Q", 2, 2)]


def test_a_comment_in_a_blockquoted_fence_is_no_heading() -> None:
    text = "# Top\n> ```rust\n> # hidden\n> ```\n"

    assert [s.heading for s in _sections("a.md", text)] == ["Top"]


def test_triple_backticks_closed_on_one_line_open_no_fence() -> None:
    text = "```x```\n## H\n"

    assert [s.heading for s in _sections("a.md", text)][1:] == ["H"]


def test_front_matter_is_skipped() -> None:
    text = "---\ntitle: x\n---\n# Doc\nbody\n"

    sections = _sections("a.md", text)

    assert [(s.heading, s.line) for s in sections] == [("Doc", 4)]


def test_rst_levels_follow_first_appearance() -> None:
    text = (
        "=====\nTitle\n=====\n\nIntro\n\nPart\n----\n\nText\n\n"
        "Sub\n~~~\n\nOther\n-----\n"
    )

    got = [(s.heading, s.level) for s in _sections("guide.rst", text)]

    assert got == [("Title", 1), ("Part", 2), ("Sub", 3), ("Other", 2)]


def test_rst_underline_shorter_than_title_is_not_a_heading() -> None:
    text = "Long title here\n---\n"

    assert [s.level for s in _sections("a.rst", text)] == [0]


def test_crlf_input() -> None:
    text = "# One\r\nuse `MapIndex`\r\n"

    assert _sections("a.md", text)[0].heading == "One"
    assert ("MapIndex", "span", "bare") in _shapes("a.md", text)


# --- candidates -----------------------------------------------------------


def test_code_span_shapes() -> None:
    text = (
        "# S\n"
        "`MapIndex` and `MapIndex.load()` and `tsl::Status`\n"
        "and `src/dekko/core/walker.py:120` and `map(x)`\n"
    )

    shapes = _shapes("a.md", text)

    assert ("MapIndex", "span", "bare") in shapes
    assert ("MapIndex.load", "span", "qualified") in shapes
    assert ("tsl::Status", "span", "qualified") in shapes
    assert ("src/dekko/core/walker.py:120", "span", "path") in shapes
    assert ("map", "span", "bare") in shapes


def test_a_code_span_with_spaces_yields_its_qualified_tokens() -> None:
    text = "# S\n`x = MapIndex.load(root)` then `dekko query docs`\n"

    shapes = _shapes("a.md", text)

    assert ("MapIndex.load", "span", "qualified") in shapes
    assert not any(shape == "bare" for _, _, shape in shapes)


def test_double_backtick_spans() -> None:
    text = "# S\n`` a `tick` `` and ``Config.load``\n"

    assert ("Config.load", "span", "qualified") in _shapes("a.md", text)


def test_rst_literals_and_roles_are_code_spans() -> None:
    text = (
        "T\n=\n\n``Config.load`` and :func:`~pkg.mod.run` and :class:`Pack`\n"
    )

    shapes = _shapes("a.rst", text)

    assert ("Config.load", "span", "qualified") in shapes
    assert ("pkg.mod.run", "span", "qualified") in shapes
    assert ("Pack", "span", "bare") in shapes


def test_untagged_and_mapped_language_fences_give_names_and_paths() -> None:
    text = (
        "# S\n```\nidx = MapIndex.load(root)\n```\n"
        "```python\nfrom x import y  # see src/a.py\nwalker.discover(r)\n```\n"
    )

    shapes = _shapes("a.md", text)

    assert ("MapIndex.load", "fence", "qualified") in shapes
    assert ("walker.discover", "fence", "qualified") in shapes
    assert ("src/a.py", "fence", "path") in shapes
    assert not any(s == "bare" for _, k, s in shapes if k == "fence")


def test_shell_fences_give_paths_only() -> None:
    text = "# S\n```bash\nuv.run tool src/app.py\n```\n"

    shapes = _shapes("a.md", text)

    assert shapes == {("src/app.py", "fence", "path")}


def test_other_tagged_fences_give_paths_only() -> None:
    text = '# S\n```json\n{"a.b": "docs/x.md"}\n```\n'

    assert _shapes("a.md", text) == {("docs/x.md", "fence", "path")}


def test_an_unclosed_fence_runs_to_the_end() -> None:
    text = "# S\n```python\nMapIndex.load(r)\n# Not heading\n"

    assert [s.heading for s in _sections("a.md", text)] == ["S"]
    assert ("MapIndex.load", "fence", "qualified") in _shapes("a.md", text)


def test_rst_code_blocks_are_fences() -> None:
    text = (
        "T\n=\n\n.. code-block:: python\n\n   MapIndex.load(root)\n\n"
        "Back to ``prose``.\n\nExample::\n\n   Pack.build()\n"
    )

    shapes = _shapes("a.rst", text)

    assert ("MapIndex.load", "fence", "qualified") in shapes
    assert ("Pack.build", "fence", "qualified") in shapes


def test_links_normalize_their_targets() -> None:
    text = (
        "# S\n"
        '[a](src/x.py) [b](../y.py#L10) [c](z.py#L5-L9 "title")\n'
        "[d](https://example.com/a.py) [e](mailto:x@y.z) [f](#local)\n"
        "[g](docs/cli.md#query) ![img](img/logo.png)\n"
        "[ref]: src/ref.py\n"
    )

    links = {c.text for c in _cands("a.md", text) if c.kind == "link"}

    assert links == {
        "src/x.py",
        "../y.py:10",
        "z.py:5-9",
        "docs/cli.md",
        "img/logo.png",
        "src/ref.py",
        "",  # [f](#local): a heading in this same doc
    }


def test_link_labels_are_kept() -> None:
    text = "# S\n[resolve](src/resolver.py#L12)\n"

    (link,) = [c for c in _cands("a.md", text) if c.kind == "link"]

    assert link.label == "resolve"
    assert link.shape == "path"


def test_a_link_wrapped_across_lines_is_read_from_its_tail() -> None:
    text = "# S\nSee [Agent\nProfiles](./profiles.md) and [x](y.md).\n"

    links = [(c.line, c.text, c.label) for c in _cands("a.md", text)]

    assert (3, "./profiles.md", "") in links
    assert (3, "y.md", "x") in links


def test_a_closing_bracket_after_a_whole_link_is_no_tail() -> None:
    text = "# S\n[a](b.md) then ](c.md)\n"

    targets = {c.text for c in _cands("a.md", text) if c.kind == "link"}

    assert targets == {"b.md"}


def test_rst_links() -> None:
    text = "T\n=\n\nSee `the walker <src/walker.py>`_ now.\n"

    links = [c for c in _cands("a.rst", text) if c.kind == "link"]

    assert [(c.text, c.label) for c in links] == [
        ("src/walker.py", "the walker")
    ]


def test_prose_gives_paths_but_never_names() -> None:
    text = (
        "# S\nEdit src/dekko/core/walker.py:30, then run MapIndex.load or "
        "resolve.\nAlso setup.py and e.g. this.\n"
    )

    shapes = _shapes("a.md", text)

    assert shapes == {
        ("src/dekko/core/walker.py:30", "prose", "path"),
        ("setup.py", "prose", "path"),
    }


def test_candidates_are_grouped_by_section_with_lines() -> None:
    text = "intro `Alpha`\n# One\n`Beta`\n# Two\n`Gamma`\n"

    groups = parse_doc("a.md", text)[1]

    assert [[(c.text, c.line) for c in g] for g in groups] == [
        [("Alpha", 1)],
        [("Beta", 3)],
        [("Gamma", 5)],
    ]


def test_a_bare_extension_is_not_a_path() -> None:
    text = "# S\nFiles ending in `.h` or `.py` count.\n"

    assert _shapes("a.md", text) == set()


def test_block_ids_are_read_at_a_line_end() -> None:
    text = "# S\nA quote. ^quote-1\n^solo\nx^2 is math\nnot ^ a block\n"

    assert doc_edges.block_anchors(text) == [(2, "^quote-1"), (3, "^solo")]


# --- resolution -----------------------------------------------------------


def _sym(
    path: str,
    qualname: str,
    start: int,
    end: int,
    kind: str = "function",
    suffix: str = "",
) -> Symbol:
    name = qualname.rsplit(".", 1)[-1]
    return Symbol(
        id=f"{path}::{qualname}{suffix}",
        name=name,
        qualname=qualname,
        kind=kind,
        path=path,
        language="python",
        start_line=start,
        end_line=end,
    )


def _repo(tmp_path: Path) -> list[FileMap]:
    """A small mapped tree on disk plus its extracted symbols."""
    sources = {
        "src/pkg/walker.py": 40,
        "src/pkg/index.py": 60,
        "src/pkg/other.py": 20,
        "src/pkg/__init__.py": 1,
    }
    for rel, count in sources.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n" * count)
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("# Guide\n")
    return [
        FileMap(
            "src/pkg/walker.py",
            "python",
            symbols=[_sym("src/pkg/walker.py", "discoverFiles", 5, 30)],
        ),
        FileMap(
            "src/pkg/index.py",
            "python",
            symbols=[
                _sym("src/pkg/index.py", "MapIndex", 1, 50, "class"),
                _sym("src/pkg/index.py", "MapIndex.load", 10, 20, "method"),
                _sym("src/pkg/index.py", "MapIndex.build", 22, 40, "method"),
                _sym("src/pkg/index.py", "Config.save", 52, 55, "method"),
                _sym("src/pkg/index.py", "run", 56, 57),
            ],
        ),
        FileMap(
            "src/pkg/other.py",
            "python",
            symbols=[
                _sym("src/pkg/other.py", "Config.save", 1, 5, "method"),
                _sym("src/pkg/other.py", "renderRow", 6, 8),
                _sym("src/pkg/other.py", "renderRow", 9, 12, suffix="#2"),
            ],
        ),
        FileMap("src/pkg/__init__.py", "python"),
    ]


def _resolve(
    tmp_path: Path, text: str, doc: str = "docs/guide.md"
) -> DocIndex:
    files = _repo(tmp_path)
    sections, cands = parse_doc(doc, text)
    return resolve_docs(tmp_path, sections, cands, files, [doc])


def _links(index: DocIndex) -> set[tuple[str, str, str]]:
    return {(link.text, link.tier, link.target) for link in index.links}


def test_paths_resolve_from_the_doc_and_from_the_root(tmp_path: Path) -> None:
    text = "# S\n[a](../src/pkg/walker.py) and `src/pkg/index.py`\n"

    assert _links(_resolve(tmp_path, text)) == {
        ("../src/pkg/walker.py", "EXTRACTED", "src/pkg/walker.py"),
        ("src/pkg/index.py", "EXTRACTED", "src/pkg/index.py"),
    }


def test_a_path_line_targets_the_innermost_symbol(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`src/pkg/index.py:15`\n")

    (link,) = index.links
    assert link.target == "src/pkg/index.py::MapIndex.load"
    assert link.target_line == 15


def test_a_path_line_outside_any_symbol_targets_the_file(
    tmp_path: Path,
) -> None:
    index = _resolve(tmp_path, "# S\n`src/pkg/walker.py:35`\n")

    assert _links(index) == {
        ("src/pkg/walker.py:35", "EXTRACTED", "src/pkg/walker.py")
    }


def test_a_partial_path_matches_a_unique_suffix(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\nsee `pkg/walker.py` and `walker.py`\n")

    assert {t for _, _, t in _links(index)} == {"src/pkg/walker.py"}


def test_qualified_names(tmp_path: Path) -> None:
    text = (
        "# S\n`MapIndex.load` and `pkg.walker.discoverFiles` and `pkg.index`\n"
    )

    assert _links(_resolve(tmp_path, text)) == {
        ("MapIndex.load", "EXTRACTED", "src/pkg/index.py::MapIndex.load"),
        (
            "pkg.walker.discoverFiles",
            "EXTRACTED",
            "src/pkg/walker.py::discoverFiles",
        ),
        ("pkg.index", "EXTRACTED", "src/pkg/index.py"),
    }


def test_a_module_qualified_function(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n```\nwalker.discoverFiles(root)\n```\n")

    assert _links(index) == {
        (
            "walker.discoverFiles",
            "INFERRED",
            "src/pkg/walker.py::discoverFiles",
        )
    }


def test_a_qualified_name_with_two_homes_is_ambiguous(tmp_path: Path) -> None:
    (link,) = _resolve(tmp_path, "# S\n`Config.save`\n").links

    assert link.tier == "AMBIGUOUS"
    assert link.target == ""
    assert set(link.candidates) == {
        "src/pkg/index.py::Config.save",
        "src/pkg/other.py::Config.save",
    }


def test_an_overload_family_is_ambiguous(tmp_path: Path) -> None:
    (link,) = _resolve(tmp_path, "# S\n`renderRow`\n").links

    assert link.tier == "AMBIGUOUS"
    assert len(link.candidates) == 2


def test_bare_names(tmp_path: Path) -> None:
    text = "# S\n`discoverFiles` and `run` and `MapIndex` and `missing_name`\n"

    assert _links(_resolve(tmp_path, text)) == {
        ("discoverFiles", "INFERRED", "src/pkg/walker.py::discoverFiles"),
        ("MapIndex", "INFERRED", "src/pkg/index.py::MapIndex"),
    }


def test_noise_names_are_never_bare_links(tmp_path: Path) -> None:
    assert "describe" in NOISE_NAMES
    files = _repo(tmp_path)
    files[2].symbols.append(_sym("src/pkg/other.py", "describe", 13, 14))
    sections, cands = parse_doc("a.md", "# S\n`describe`\n")

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert index.links == []


def test_more_than_five_candidates_is_dropped(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    for i in range(6):
        files[2].symbols.append(_sym(f"src/m{i}.py", "Shared.go_now", 1, 2))
    sections, cands = parse_doc("a.md", "# S\n`Shared.go_now`\n")

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert index.links == []


def test_five_candidates_is_ambiguous(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    for i in range(5):
        files[2].symbols.append(_sym(f"src/m{i}.py", "Shared.go_now", 1, 2))
    sections, cands = parse_doc("a.md", "# S\n`Shared.go_now`\n")

    (link,) = resolve_docs(tmp_path, sections, cands, files, ["a.md"]).links

    assert link.tier == "AMBIGUOUS"
    assert len(link.candidates) == 5


def test_unknown_and_non_code_targets_are_not_links(tmp_path: Path) -> None:
    text = (
        "# S\n`os.path.join` and [cfg](../pyproject.toml) and "
        "[guide](guide.md) and `self.value`\n"
    )

    index = _resolve(tmp_path, text)

    assert index.links == []
    assert index.dangling == []


def test_links_record_their_section(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# A\n`discoverFiles`\n# B\n`MapIndex.load`\n")

    assert [(link.section, link.line) for link in index.links] == [
        (0, 2),
        (1, 4),
    ]


def _resolve_with(tmp_path: Path, extra: list[Symbol], text: str) -> DocIndex:
    """``_repo`` plus ``extra`` symbols, each in its own path's file."""
    tmp_path.mkdir(exist_ok=True)
    files = _repo(tmp_path)
    by_path = {fm.path: fm for fm in files}
    for sym in extra:
        if sym.path not in by_path:
            by_path[sym.path] = FileMap(sym.path, sym.language)
            files.append(by_path[sym.path])
        by_path[sym.path].symbols.append(sym)
    sections, cands = parse_doc("docs/guide.md", text)
    return resolve_docs(tmp_path, sections, cands, files, ["docs/guide.md"])


def test_a_plain_word_binds_only_beside_its_file(tmp_path: Path) -> None:
    word = [_sym("src/pkg/walker.py", "harvest", 31, 35)]

    alone = _resolve_with(tmp_path / "a", word, "# S\n`harvest`\n")
    named = _resolve_with(
        tmp_path / "b", word, "# S\n`harvest` in `src/pkg/walker.py`\n"
    )

    assert alone.links == []
    assert ("harvest", "INFERRED", "src/pkg/walker.py::harvest") in _links(
        named
    )


def test_support_comes_from_the_section_not_the_doc(tmp_path: Path) -> None:
    word = [_sym("src/pkg/walker.py", "harvest", 31, 35)]
    text = "# A\n`src/pkg/walker.py`\n# B\n`harvest`\n"

    index = _resolve_with(tmp_path, word, text)

    assert [link.text for link in index.links] == ["src/pkg/walker.py"]


def test_a_snake_member_needs_support_a_compound_one_does_not(
    tmp_path: Path,
) -> None:
    extra = [
        _sym("src/pkg/other.py", "Panel", 13, 19, "class"),
        _sym("src/pkg/other.py", "Panel.tab_width", 14, 15, "method"),
        _sym("src/pkg/other.py", "Panel.addHooks", 16, 17, "method"),
    ]

    index = _resolve_with(tmp_path, extra, "# S\n`tab_width` `addHooks`\n")

    assert _links(index) == {
        ("addHooks", "INFERRED", "src/pkg/other.py::Panel.addHooks")
    }


def test_a_private_variable_needs_support(tmp_path: Path) -> None:
    hidden = _sym("src/pkg/other.py", "hiddenLimit", 13, 13, "variable")
    shared = _sym("src/pkg/other.py", "sharedLimit", 14, 14, "variable")
    shared.exported = True

    index = _resolve_with(
        tmp_path, [hidden, shared], "# S\n`hiddenLimit` `sharedLimit`\n"
    )

    assert _links(index) == {
        ("sharedLimit", "INFERRED", "src/pkg/other.py::sharedLimit")
    }


def test_a_standard_type_name_needs_support(tmp_path: Path) -> None:
    result = [_sym("src/pkg/other.py", "Result", 13, 14, "class")]

    alone = _resolve_with(tmp_path / "a", result, "# S\n`Result`\n")
    named = _resolve_with(
        tmp_path / "b", result, "# S\n`Result` from `src/pkg/other.py`\n"
    )

    assert alone.links == []
    assert ("Result", "INFERRED", "src/pkg/other.py::Result") in _links(named)


def test_a_class_and_its_constructors_are_one_home(tmp_path: Path) -> None:
    extra = [
        _sym("src/pkg/Shelf.java", "Shelf", 1, 20, "class"),
        _sym("src/pkg/Shelf.java", "Shelf.Shelf", 2, 4, "method"),
        _sym("src/pkg/Shelf.java", "Shelf.Shelf", 5, 8, "method", "#2"),
    ]

    index = _resolve_with(tmp_path, extra, "# S\n`Shelf`\n")

    assert _links(index) == {
        ("Shelf", "INFERRED", "src/pkg/Shelf.java::Shelf")
    }


def test_a_free_home_does_not_narrow_past_rivals(tmp_path: Path) -> None:
    extra = [
        _sym("src/pkg/other.py", "fetchRows", 13, 14),
        _sym("src/pkg/walker.py", "fetchRows", 31, 31, "variable"),
    ]

    (link,) = _resolve_with(tmp_path, extra, "# S\n`fetchRows`\n").links

    assert link.tier == "AMBIGUOUS"
    assert len(link.candidates) == 2


def test_a_bare_name_sorts_after_a_path_on_its_line(tmp_path: Path) -> None:
    text = "# A\n`discoverFiles` `src/pkg/index.py`\n# B\n`MapIndex.load`\n"

    index = _resolve(tmp_path, text)

    assert [(link.section, link.text) for link in index.links] == [
        (0, "src/pkg/index.py"),
        (0, "discoverFiles"),
        (1, "MapIndex.load"),
    ]


# --- dangling -------------------------------------------------------------


def _dangling(index: DocIndex) -> set[tuple[str, str, str | None]]:
    return {(d.text, d.why, d.now) for d in index.dangling}


def test_a_missing_repo_path_dangles(tmp_path: Path) -> None:
    text = "# S\n[old](../src/pkg/gone.py) and `src/pkg/old.py`\n"

    assert _dangling(_resolve(tmp_path, text)) == {
        ("../src/pkg/gone.py", "missing", None),
        ("src/pkg/old.py", "missing", None),
    }


def test_paths_outside_the_repo_layout_do_not_dangle(tmp_path: Path) -> None:
    text = "# S\n`etc/hosts` and `install.sh` and [x](../../elsewhere.py)\n"

    assert _resolve(tmp_path, text).dangling == []


def test_prose_paths_never_dangle(tmp_path: Path) -> None:
    text = "# S\nSee src/pkg/gone.py for details.\n"

    index = _resolve(tmp_path, text)

    assert index.links == []
    assert index.dangling == []


def test_a_line_past_the_end_dangles(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`src/pkg/other.py:400`\n")

    assert index.links == []
    assert _dangling(index) == {("src/pkg/other.py:400", "past-end", None)}


def test_a_missing_member_of_a_known_class_dangles(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`MapIndex.lod` and `Thing.lod`\n")

    assert _dangling(index) == {("MapIndex.lod", "no-member", None)}


def test_a_member_check_skips_code_blocks(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n```\nMapIndex.lod()\n```\n")

    assert index.dangling == []


def test_a_labeled_line_link_to_a_moved_symbol_dangles(tmp_path: Path) -> None:
    text = "# S\n[MapIndex.build](../src/pkg/index.py#L12)\n"

    index = _resolve(tmp_path, text)

    assert _dangling(index) == {
        ("../src/pkg/index.py:12", "moved", "src/pkg/index.py:22")
    }


def test_a_labeled_line_link_still_in_place_is_a_link(tmp_path: Path) -> None:
    text = "# S\n[`load`](../src/pkg/index.py#L12)\n"

    index = _resolve(tmp_path, text)

    assert index.dangling == []
    assert [link.target for link in index.links] == [
        "src/pkg/index.py::MapIndex.load"
    ]


def test_bare_names_never_dangle(tmp_path: Path) -> None:
    assert _resolve(tmp_path, "# S\n`removed_helper`\n").dangling == []


def test_a_file_name_alone_is_inferred(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`walker.py` and `pkg/walker.py`\n")

    assert _links(index) == {
        ("walker.py", "INFERRED", "src/pkg/walker.py"),
        ("pkg/walker.py", "INFERRED", "src/pkg/walker.py"),
    }


def test_missing_paths_in_code_blocks_do_not_dangle(tmp_path: Path) -> None:
    text = "# S\n```bash\ndekko outline src/app.py\n```\n"

    assert _resolve(tmp_path, text).dangling == []


def test_paths_under_unindexed_top_level_dirs_do_not_dangle(
    tmp_path: Path,
) -> None:
    (tmp_path / ".cache").mkdir()
    text = "# S\n`.cache/notes.json` and `vendor/lib/x.py`\n"

    assert _resolve(tmp_path, text).dangling == []


def test_a_field_of_a_known_type_links_to_the_type(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    files[1].symbols[0].fields.append(Field("ambiguous_in", line=7))
    sections, cands = parse_doc("a.md", "# S\n`MapIndex.ambiguous_in`\n")

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert index.dangling == []
    assert [(x.target, x.target_line) for x in index.links] == [
        ("src/pkg/index.py::MapIndex", 7)
    ]


def test_a_test_fixture_type_is_not_a_member_check_head(
    tmp_path: Path,
) -> None:
    files = _repo(tmp_path)
    fixture = _sym("tests/fixtures/a.py", "Widget", 1, 9, "class")
    fixture.test = True
    files[2].symbols.append(fixture)
    sections, cands = parse_doc(
        "a.md", "# S\n`Widget.gone` `MapIndex.class`\n"
    )

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert index.dangling == []


def test_dot_slash_inline_code_is_not_read_beside_the_doc(
    tmp_path: Path,
) -> None:
    text = "# S\nimport `./x` or run `./gradlew`\n"

    assert _resolve(tmp_path, text).dangling == []


def test_a_missing_span_path_needs_a_sibling_of_its_kind(
    tmp_path: Path,
) -> None:
    text = "# S\n`src/screens/App.tsx` and `src/pkg/App.tsx` and `src/x.py`\n"

    assert _resolve(tmp_path, text).dangling == []


def test_a_link_written_inside_inline_code_is_code(tmp_path: Path) -> None:
    text = "# S\nWrite it as `[Pack.build](src/gone.py#L8)` in docs.\n"

    kinds = {c.kind for c in _cands("a.md", text)}

    assert "link" not in kinds


def _with_fixture(tmp_path: Path) -> list[FileMap]:
    files = _repo(tmp_path)
    fixture = tmp_path / "tests/fixtures/lib.rs"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("x\n" * 9)
    point = _sym("tests/fixtures/lib.rs", "Point.new", 1, 3, "method")
    point.test = True
    files.append(FileMap("tests/fixtures/lib.rs", "rust", symbols=[point]))
    return files


def test_names_in_a_non_test_doc_skip_test_code(tmp_path: Path) -> None:
    files = _with_fixture(tmp_path)
    text = "# S\n`Point.new` and `new_point_thing` and `lib.rs`\n"
    sections, cands = parse_doc("CHANGELOG.md", text)

    index = resolve_docs(tmp_path, sections, cands, files, ["CHANGELOG.md"])

    assert index.links == []


def test_exact_paths_into_tests_still_resolve(tmp_path: Path) -> None:
    files = _with_fixture(tmp_path)
    sections, cands = parse_doc("README.md", "# S\n`tests/fixtures/lib.rs`\n")

    index = resolve_docs(tmp_path, sections, cands, files, ["README.md"])

    assert [x.target for x in index.links] == ["tests/fixtures/lib.rs"]


def test_a_doc_under_tests_can_name_test_code(tmp_path: Path) -> None:
    files = _with_fixture(tmp_path)
    doc = "tests/fixtures/README.md"
    sections, cands = parse_doc(doc, "# S\n`Point.new`\n")

    index = resolve_docs(tmp_path, sections, cands, files, [doc])

    assert [x.target for x in index.links] == [
        "tests/fixtures/lib.rs::Point.new"
    ]


def _rust_repo(tmp_path: Path) -> list[FileMap]:
    files = _repo(tmp_path)
    for rel in (
        "crates/panel/src/project_panel.rs",
        "crates/ctx/src/types.rs",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n" * 30)

    def rust(path: str, qualname: str, kind: str = "function") -> Symbol:
        sym = _sym(path, qualname, 1, 9, kind)
        sym.language = "rust"
        return sym

    files.append(
        FileMap(
            "crates/panel/src/project_panel.rs",
            "rust",
            symbols=[rust("crates/panel/src/project_panel.rs", "git_status")],
        )
    )
    files.append(
        FileMap(
            "crates/ctx/src/types.rs",
            "rust",
            symbols=[
                rust("crates/ctx/src/types.rs", "Prompt", "struct"),
                rust("crates/ctx/src/types.rs", "Kind", "enum"),
            ],
        )
    )
    return files


def _resolve_in(files: list[FileMap], tmp_path: Path, text: str) -> DocIndex:
    sections, cands = parse_doc("README.md", text)
    return resolve_docs(tmp_path, sections, cands, files, ["README.md"])


def test_a_language_tagged_block_only_names_that_language(
    tmp_path: Path,
) -> None:
    files = _rust_repo(tmp_path)
    text = (
        "# S\n```python\nreturn types.Prompt()\n```\n"
        "```rust\ntypes::Prompt\n```\n"
    )

    index = _resolve_in(files, tmp_path, text)

    assert [(x.text, x.target) for x in index.links] == [
        ("types::Prompt", "crates/ctx/src/types.rs::Prompt")
    ]


def test_a_partial_path_is_inferred(tmp_path: Path) -> None:
    index = _resolve(
        tmp_path, "# S\n`pkg/walker.py` and `src/pkg/walker.py`\n"
    )

    assert _links(index) == {
        ("pkg/walker.py", "INFERRED", "src/pkg/walker.py"),
        ("src/pkg/walker.py", "EXTRACTED", "src/pkg/walker.py"),
    }


def test_a_dotted_name_into_a_rust_module_is_inferred(tmp_path: Path) -> None:
    files = _rust_repo(tmp_path)
    text = "# S\n`project_panel.git_status` and `project_panel::git_status`\n"

    index = _resolve_in(files, tmp_path, text)

    assert {(x.text, x.tier) for x in index.links} == {
        ("project_panel.git_status", "INFERRED"),
        ("project_panel::git_status", "EXTRACTED"),
    }


def test_relative_and_dot_dir_span_paths_do_not_dangle(tmp_path: Path) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "a.md").write_text("# A\n")
    files = _repo(tmp_path)
    text = "# S\n`./src/pkg/gone.py` and `.github/copilot-instructions.md`\n"
    sections, cands = parse_doc("docs/guide.md", text)

    index = resolve_docs(
        tmp_path, sections, cands, files, ["docs/guide.md", ".github/a.md"]
    )

    assert index.dangling == []


def test_an_enum_variant_is_not_a_missing_member(tmp_path: Path) -> None:
    files = _rust_repo(tmp_path)

    index = _resolve_in(files, tmp_path, "# S\n`Kind::Global`\n")

    assert index.dangling == []


def test_an_extensionless_link_is_a_site_route(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    (tmp_path / "docs" / "perf").mkdir(parents=True)
    (tmp_path / "docs" / "perf" / "gpu.md").write_text("# GPU\n")
    text = "# S\n[gpu](perf/gpu) and [api](../src/pkg/Generated)\n"
    sections, cands = parse_doc("docs/guide.md", text)

    index = resolve_docs(
        tmp_path, sections, cands, files, ["docs/guide.md", "docs/perf/gpu.md"]
    )

    assert index.dangling == []


def _two_interpreters(tmp_path: Path, inherits: bool) -> DocIndex:
    """Two ``Interpreter`` types; only the first defines ``resize``."""
    files = _repo(tmp_path)
    files[2].symbols += [
        _sym("src/pkg/other.py", "Interpreter", 13, 18, "class"),
        _sym("src/pkg/other.py", "Interpreter.resize", 14, 15, "method"),
    ]
    other = _sym("src/pkg/walker.py", "Interpreter", 31, 39, "class")
    files[0].symbols.append(other)
    if inherits:
        files[0].heritage.append(
            RawHeritage(
                subtype_id=other.id,
                path="src/pkg/walker.py",
                text="Base",
                name="Base",
            )
        )
    sections, cands = parse_doc("a.md", "# S\n`Interpreter.resize`\n")
    return resolve_docs(tmp_path, sections, cands, files, ["a.md"])


def test_a_member_of_a_type_named_in_two_places_is_inferred(
    tmp_path: Path,
) -> None:
    index = _two_interpreters(tmp_path, inherits=True)

    assert [(x.text, x.tier) for x in index.links] == [
        ("Interpreter.resize", "INFERRED")
    ]


def test_a_namesake_type_that_cannot_inherit_keeps_it_extracted(
    tmp_path: Path,
) -> None:
    index = _two_interpreters(tmp_path, inherits=False)

    assert [(x.text, x.tier) for x in index.links] == [
        ("Interpreter.resize", "EXTRACTED")
    ]


def test_a_python_subpackage_import_name_is_inferred(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    for rel in ("top/__init__.py", "top/sub/__init__.py", "top/sub/mod.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x = 1\n")
        files.append(FileMap(rel, "python"))
    files[-1].symbols.append(_sym("top/sub/mod.py", "fold_rows", 1, 1))
    text = "# S\n`sub.mod.fold_rows` `top.sub.mod.fold_rows` `mod.fold_rows`\n"
    sections, cands = parse_doc("a.md", text)

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert {(x.text, x.tier) for x in index.links} == {
        ("sub.mod.fold_rows", "INFERRED"),
        ("top.sub.mod.fold_rows", "EXTRACTED"),
        ("mod.fold_rows", "EXTRACTED"),
    }


def test_line_checks_need_an_exact_link_or_inline_path(tmp_path: Path) -> None:
    text = (
        '# S\n```\n  File "other.py", line 400\n  at src/pkg/other.py:400\n'
        "```\n`other.py:400`\n"
    )

    assert _resolve(tmp_path, text).dangling == []


def test_constant_members_never_dangle(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`MapIndex.CATEGORY_MASK`\n")

    assert index.dangling == []


def test_a_dotted_name_through_a_namespace_is_inferred(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    shape = _sym("src/pkg/other.py", "gpu.data.shape", 13, 14)
    files[2].symbols.append(shape)
    sections, cands = parse_doc(
        "a.md", "# S\n`data.shape` and `gpu::data::shape`\n"
    )

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert {(x.text, x.tier) for x in index.links} == {
        ("data.shape", "INFERRED"),
        ("gpu::data::shape", "EXTRACTED"),
    }


def test_a_member_of_a_module_named_twice_is_inferred(tmp_path: Path) -> None:
    files = _repo(tmp_path)
    for rel in ("src/a/walker.py", "src/b/walker.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n" * 5)
    files.append(
        FileMap(
            "src/a/walker.py",
            "python",
            symbols=[_sym("src/a/walker.py", "function", 1, 2)],
        )
    )
    files.append(FileMap("src/b/walker.py", "python"))
    sections, cands = parse_doc("a.md", "# S\n`walker.function`\n")

    index = resolve_docs(tmp_path, sections, cands, files, ["a.md"])

    assert [(x.text, x.tier) for x in index.links] == [
        ("walker.function", "INFERRED")
    ]


def test_a_huge_line_parses_quickly() -> None:
    import time

    text = "# S\n" + "a" * 300_000 + "\n```js\n" + "x." * 100_000 + "\n```\n"

    start = time.perf_counter()
    parse_doc("a.md", text)

    assert time.perf_counter() - start < 2


def test_a_member_of_a_subtype_or_rust_type_never_dangles(
    tmp_path: Path,
) -> None:
    files = _rust_repo(tmp_path)
    child = _sym("src/pkg/other.py", "Child", 13, 18, "class")
    files[2].symbols.append(child)
    files[2].heritage.append(
        RawHeritage(
            subtype_id=child.id,
            path="src/pkg/other.py",
            text="Base",
            name="Base",
        )
    )
    text = "# S\n`Child.run_job` and `Prompt::default` and `MapIndex.gone`\n"

    index = _resolve_in(files, tmp_path, text)

    assert [d.text for d in index.dangling] == ["MapIndex.gone"]


def test_a_one_word_module_head_in_a_code_block_is_inferred(
    tmp_path: Path,
) -> None:
    text = (
        "# S\n```python\nvalue = walker.discoverFiles(root)\n```\n"
        "`walker.discoverFiles`\n"
    )

    index = _resolve(tmp_path, text)

    assert {(x.kind, x.tier) for x in index.links} == {
        ("fence", "INFERRED"),
        ("span", "EXTRACTED"),
    }


def test_a_field_link_honors_the_block_language(tmp_path: Path) -> None:
    files = _rust_repo(tmp_path)
    prompt = files[-1].symbols[0]
    prompt.fields.append(Field("width", line=3))
    text = "# S\n```python\nprint(Prompt.width)\n```\n"

    assert _resolve_in(files, tmp_path, text).links == []


def test_long_unbroken_words_are_cheap() -> None:
    import time

    text = "# S\n" + "a" * 9_900 + "\n```js\n" + "x." * 4_900 + "\n```\n"

    start = time.perf_counter()
    parse_doc("a.md", text)

    assert time.perf_counter() - start < 0.3


def test_a_line_in_a_code_block_links_the_file_only(tmp_path: Path) -> None:
    text = '# S\n```\n  File "src/pkg/index.py:15", in load\n```\n'

    (link,) = _resolve(tmp_path, text).links

    assert (link.target, link.target_line) == ("src/pkg/index.py", None)


def _root_doc_dangling(
    tmp_path: Path, text: str, files: list[FileMap] | None = None
) -> set[tuple[str, str, str | None]]:
    (tmp_path / "README.md").write_text(text)
    return _dangling(build_doc_index(tmp_path, ["README.md"], files or []))


def test_a_written_out_link_to_no_file_dangles(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "logo.png").write_bytes(b"")
    text = (
        "# Home\n"
        "[a](NOPE.md) [b](./NOPE.md) [c](./guide/x.md)\n"
        "![i](./assets/none.png)\n"
        '[t](missing.md "title")\n\n'
        "[zz]: ch88.md\n"
    )

    assert _root_doc_dangling(tmp_path, text) == {
        ("NOPE.md", "missing", None),
        ("./NOPE.md", "missing", None),
        ("./guide/x.md", "missing", None),
        ("./assets/none.png", "missing", None),
        ("missing.md", "missing", None),
        ("ch88.md", "missing", None),
    }


def test_links_a_source_checkout_cannot_hold_never_dangle(
    tmp_path: Path,
) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "pic.png").write_bytes(b"")
    text = (
        "# Home\n"
        "[o](../outside/x.md) [p](ch99.html) [q](./pretty-page)\n"
        "![v](pic.png) and a note[^1]\n\n"
        "[^1]: See.\n"
    )

    assert _root_doc_dangling(tmp_path, text) == set()


def test_a_dot_dir_span_beside_other_kinds_stays_silent(
    tmp_path: Path,
) -> None:
    files = [FileMap(".github/x/main.go", "go")]
    text = "# Home\nRun `.github/x/check.js` first.\n"

    assert _root_doc_dangling(tmp_path, text, files) == set()


def test_a_symbol_id_names_that_symbol(tmp_path: Path) -> None:
    text = (
        "# S\n`src/pkg/index.py::MapIndex.load` "
        "`src/pkg/other.py::renderRow#2`\n"
    )

    index = _resolve(tmp_path, text)

    assert {(x.tier, x.target) for x in index.links} == {
        ("EXTRACTED", "src/pkg/index.py::MapIndex.load"),
        ("EXTRACTED", "src/pkg/other.py::renderRow#2"),
    }


def test_a_symbol_id_with_an_unknown_overload_is_ambiguous(
    tmp_path: Path,
) -> None:
    text = "# S\n`src/pkg/other.py::renderRow#3`\n"

    (link,) = _resolve(tmp_path, text).links

    assert link.tier == "AMBIGUOUS"
    assert len(link.candidates) == 2


def test_a_symbol_id_with_an_unknown_member_dangles(tmp_path: Path) -> None:
    index = _resolve(tmp_path, "# S\n`src/pkg/index.py::MapIndex.gone`\n")

    assert index.links == []
    assert _dangling(index) == {
        ("src/pkg/index.py::MapIndex.gone", "no-member", None)
    }


def test_a_symbol_id_in_an_unmapped_file_reads_as_its_path(
    tmp_path: Path,
) -> None:
    index = _resolve(tmp_path, "# S\n`src/pkg/gone.py::helper`\n")

    assert index.links == []
    assert _dangling(index) == {("src/pkg/gone.py", "missing", None)}


def test_a_rust_path_is_not_a_symbol_id() -> None:
    assert _shapes("a.md", "`std::fs::read`") == {
        ("std::fs::read", "span", "qualified")
    }


def _go_repo(tmp_path: Path, *folders: str) -> list[FileMap]:
    """``_repo`` plus a Go package per folder; the first folder's
    ``b.go`` defines ``Generate``."""
    files = _repo(tmp_path)
    for folder in folders:
        for name in ("a.go", "b.go"):
            rel = f"{folder}/{name}"
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_text("package slug\n")
            files.append(FileMap(rel, "go"))
    home = f"{folders[0]}/b.go"
    gen = _sym(home, "Generate", 1, 1)
    gen.language = "go"
    next(fm for fm in files if fm.path == home).symbols.append(gen)
    return files


def test_a_go_package_qualified_name_is_extracted(tmp_path: Path) -> None:
    files = _go_repo(tmp_path, "pkg/slug")

    index = _resolve_in(files, tmp_path, "# S\n`slug.Generate`\n")

    assert _links(index) == {
        ("slug.Generate", "EXTRACTED", "pkg/slug/b.go::Generate")
    }


def test_a_go_package_name_in_a_code_block_is_inferred(
    tmp_path: Path,
) -> None:
    files = _go_repo(tmp_path, "pkg/slug")
    text = "# S\n```go\nslug.Generate(title)\n```\n"

    index = _resolve_in(files, tmp_path, text)

    assert _links(index) == {
        ("slug.Generate", "INFERRED", "pkg/slug/b.go::Generate")
    }


def test_two_go_packages_of_one_name_are_inferred(tmp_path: Path) -> None:
    files = _go_repo(tmp_path, "pkg/slug", "internal/slug")

    index = _resolve_in(files, tmp_path, "# S\n`slug.Generate`\n")

    assert _links(index) == {
        ("slug.Generate", "INFERRED", "pkg/slug/b.go::Generate")
    }


# --- path prefilter -------------------------------------------------------


def test_a_word_ending_in_a_period_is_still_scanned_for_a_path() -> None:
    found = {
        c.text for c in _cands("a.md", "Edit main.py. Then src/app. Done.\n")
    }

    assert found == {"main.py", "src/app"}


def test_urls_and_addresses_are_still_dropped_before_the_path_scan() -> None:
    text = "Mail ops@example.com or see https://x.io/a.py and lib/b.py\n"

    assert {c.text for c in _cands("a.md", text)} == {"lib/b.py"}


# --- per-doc parse reuse ----------------------------------------------


def test_parse_docs_reuses_an_unchanged_doc_and_reparses_an_edit(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_text("# A\n`main.py`\n")
    (tmp_path / "b.md").write_bytes(b'# B\r\n<a id="top"></a>\r\nx ^blk\r\n')
    first = parse_docs(tmp_path, ["a.md", "b.md", "gone.md"], {})
    (tmp_path / "a.md").write_text("# A\n`other.py`\n")

    second = parse_docs(tmp_path, ["a.md", "b.md"], first)

    assert list(first) == ["a.md", "b.md"]
    assert second["b.md"] is first["b.md"]
    assert second["a.md"].groups[0][0].text == "other.py"
    text = (tmp_path / "b.md").read_text()
    assert first["b.md"].anchor_ids == [
        *doc_edges.html_anchors(text),
        *doc_edges.block_anchors(text),
    ]
    assert first["b.md"].anchor_ids[0] == (2, "top")
