"""Per-doc parse cache, kept beside ``map.json``.

Parsing every doc dominates the doc pass on a docs-heavy repo, and an
unchanged doc parses to the same sections and candidates every time.
The cache keeps each doc's ``ParsedDoc`` keyed on its content hash, so
the next run re-parses only the docs whose bytes changed. Resolution
still runs over every doc: a link's target can change without its doc
changing.

The cache lives in ``parsed-docs.json`` in the folder that holds
``map.json``: ``<root>/.dekko/`` normally, whose inner ``.gitignore``
ignores it like every other generated file there, or the ``--output``
folder. The name avoids the substring ``cache.json``, which a test of
the extraction cache treats as a leftover temp file.

The key covers the format, the dekko version, the extraction specs
(which decide what counts as a source file name) and the source of the
modules that decide what a doc parses to, so an unreleased parser edit
never reuses old parses.
"""

import hashlib
from dataclasses import asdict
from pathlib import Path

from dekko import selfcheck
from dekko.core import doc_edges, walker
from dekko.core import docs as docs_mod
from dekko.core.docs import Candidate, DocSection, ParsedDoc
from dekko.core.languages import spec_fingerprint
from dekko.render.mapfile import _json_dumps, _json_loads, atomic_write_bytes

DOC_CACHE_VERSION = 1
DOC_CACHE_FILE = "parsed-docs.json"

_PARSER_FINGERPRINT = ""


def parser_fingerprint() -> str:
    """Hash of the doc parser's source, for invalidating cached parses.

    Returns:
        A hex digest, or ``""`` when the source can't be read (a frozen
        install, where the version string is the operative key).
    """
    global _PARSER_FINGERPRINT
    if not _PARSER_FINGERPRINT:
        try:
            source = b"".join(
                Path(m.__file__).read_bytes()
                for m in (docs_mod, doc_edges, walker)
            )
        except (OSError, TypeError):
            return ""
        _PARSER_FINGERPRINT = hashlib.sha256(source).hexdigest()
    return _PARSER_FINGERPRINT


def load(directory: Path) -> dict[str, ParsedDoc]:
    """The parses saved in ``directory``, or ``{}`` when none are usable.

    Args:
        directory: The folder holding ``map.json`` and the cache.

    Returns:
        Path to parsed doc. A missing, foreign or corrupt cache is a
        miss, never an error.
    """
    try:
        doc = _json_loads((directory / DOC_CACHE_FILE).read_bytes())
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("key") != _key():
        return {}
    try:
        return {
            path: _entry_from_dict(entry)
            for path, entry in doc["docs"].items()
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}


def save(directory: Path, parsed: dict[str, ParsedDoc]) -> None:
    """Persist this run's parses for the next run.

    Args:
        directory: The folder ``map.json`` was written to; it exists.
        parsed: Path to parsed doc, as ``docs.parse_docs`` returned it.
    """
    doc = {
        "key": _key(),
        "docs": {path: asdict(entry) for path, entry in parsed.items()},
    }
    atomic_write_bytes(directory / DOC_CACHE_FILE, _json_dumps(doc))


def _entry_from_dict(entry: dict) -> ParsedDoc:
    return ParsedDoc(
        entry["digest"],
        [DocSection(**s) for s in entry["sections"]],
        [[Candidate(**c) for c in group] for group in entry["groups"]],
        [(num, name) for num, name in entry["anchor_ids"]],
        list(entry["routes"]),
    )


def _key() -> list:
    return [
        DOC_CACHE_VERSION,
        selfcheck.loaded_version(),
        spec_fingerprint(),
        parser_fingerprint(),
    ]
