"""A Rust receiver that is visibly a primitive number records it.

A literal, an ``as`` cast to a number, and arithmetic with a number on
the left of ``+``/``-`` (or a float literal on the right) can only be
a number, so the call is std's method on it. One number beside ``*``
or ``/`` is no evidence: a repo type may multiply by an ``f32``.
"""

from pathlib import Path

import pytest

from dekko.core import languages
from dekko.core.extractor import extract_file
from dekko.core.languages import RUST


def _receiver_type(tmp_path: Path, statement: str, name: str) -> str | None:
    (tmp_path / "a.rs").write_text(f"fn host() {{\n    {statement};\n}}\n")
    fm = extract_file(tmp_path, "a.rs", RUST)
    (call,) = [c for c in fm.calls if c.name == name]
    return call.receiver_type


@pytest.mark.parametrize(
    ("statement", "name", "expected"),
    [
        ("(a as i16 - b as i16).abs()", "abs", "i16"),
        ("(x - 1.0).abs()", "abs", "f64"),
        ("(0.5 - t).abs()", "abs", "f64"),
        ("(2.0 * l - 1.0).abs()", "abs", "f64"),
        ("1.5f32.abs()", "abs", "f32"),
        ("4.try_into()", "try_into", "i32"),
        ("assert!((x - 13.5).abs() < 1e-6)", "abs", "f64"),
        ("assert!((a[0] as i16 - b[0] as i16).abs() <= T)", "abs", "i16"),
    ],
)
def test_number_receiver_is_recorded(
    tmp_path: Path, statement: str, name: str, expected: str
) -> None:
    assert _receiver_type(tmp_path, statement, name) == expected


@pytest.mark.parametrize(
    ("statement", "name"),
    [
        ("(a - b).abs()", "abs"),
        ("(px * 2.0).abs()", "abs"),
        ("(offset - 1).abs()", "abs"),
        ("delta.abs()", "abs"),
        ("assert!(g(1.0).abs() < 1.0)", "abs"),
        ("assert!(t.0.is_leaf())", "is_leaf"),
    ],
)
def test_receiver_without_number_evidence_records_nothing(
    tmp_path: Path, statement: str, name: str
) -> None:
    assert _receiver_type(tmp_path, statement, name) is None


def test_fingerprint_covers_number_receivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = languages.spec_fingerprint()
    monkeypatch.setattr(languages, "_RUST_NUMERIC_RECEIVER_VERSION", 99)
    assert languages.spec_fingerprint() != baseline
