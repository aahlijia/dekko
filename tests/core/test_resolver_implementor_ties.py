"""A tie among a base type's implementors isn't settled by the caller's file.

A typed walk that reaches a method only through the walked type's
implementors hands the ladder each implementor's member. A base-typed
receiver says the object is some implementor; the caller's file defining
one of them says nothing about which, so a pick that lands in the
caller's own file (by the same-file rung, or through the file's own
header) is the ambiguous row instead. A test file keeps the pick: it
builds its own fake and calls it through the base.
"""

from pathlib import Path

from dekko.core.model import CallGraph
from dekko.core.resolver import resolve
from dekko.repo_ops import map_repository


def _graph(root: Path, sources: dict[str, str]) -> CallGraph:
    for rel, text in sources.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    files, _ = map_repository(
        root,
        subpath=None,
        excludes=(),
        max_file_size=1_000_000,
    )
    return resolve(files)


def _callees(graph: CallGraph, caller: str) -> set[str]:
    return {e.callee for e in graph.edges if e.caller == caller}


def _ambiguous(graph: CallGraph, caller: str, name: str) -> set[str]:
    return {
        i
        for c, n, ids in graph.ambiguous
        if c == caller and n == name
        for i in ids
    }


# ``class`` and ``public:`` make the header read as C++, not C.
_FEED_H = "class Feed {\n public:\n  virtual int pull() const = 0;\n};\n"
_DRAIN = "int drain(const Feed* in) { return in->pull(); }\n"
_LOCAL = (
    '#include "feed.h"\n'
    "class LocalFeed : public Feed {\n public:\n"
    "  int pull() const override { return 1; }\n};\n"
)
_REMOTE = (
    '#include "feed.h"\n'
    "class RemoteFeed : public Feed {\n public:\n"
    "  int pull() const override { return 2; }\n};\n"
)
_BOTH = {"local.cc::LocalFeed.pull", "remote.cc::RemoteFeed.pull"}


def test_tie_is_not_settled_by_the_callers_file(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "feed.h": _FEED_H,
            "local.cc": _LOCAL + _DRAIN,
            "remote.cc": _REMOTE,
        },
    )
    assert _callees(graph, "local.cc::drain") == set()
    assert _ambiguous(graph, "local.cc::drain", "pull") == _BOTH


def test_tie_is_not_settled_through_the_callers_own_header(
    tmp_path: Path,
) -> None:
    graph = _graph(
        tmp_path,
        {
            "feed.h": _FEED_H,
            "local.h": (
                '#include "feed.h"\n'
                "class LocalFeed : public Feed {\n public:\n"
                "  int pull() const override;\n};\n"
            ),
            "local.cc": (
                '#include "local.h"\n'
                "int LocalFeed::pull() const { return 1; }\n" + _DRAIN
            ),
            "remote.cc": _REMOTE,
        },
    )
    assert _callees(graph, "local.cc::drain") == set()
    assert _ambiguous(graph, "local.cc::drain", "pull") == _BOTH


def test_a_test_file_keeps_its_own_implementor(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "feed.h": _FEED_H,
            "local_test.cc": _LOCAL + _DRAIN,
            "remote.cc": _REMOTE,
        },
    )
    assert _callees(graph, "local_test.cc::drain") == {
        "local_test.cc::LocalFeed.pull"
    }


def test_a_lone_implementor_is_still_the_target(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {"feed.h": _FEED_H, "local.cc": _LOCAL + _DRAIN},
    )
    assert _callees(graph, "local.cc::drain") == {"local.cc::LocalFeed.pull"}


def test_typescript_forwarder_tie_is_ambiguous(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        {
            "notifier.ts": (
                "export interface Notifier {\n  notify(): void;\n}\n"
            ),
            "relay.ts": (
                'import { Notifier } from "./notifier";\n'
                "export class Relay implements Notifier {\n"
                "  constructor(private inner: Notifier) {}\n"
                "  notify(): void {}\n"
                "  send(): void {\n    this.inner.notify();\n  }\n}\n"
            ),
            "real.ts": (
                'import { Notifier } from "./notifier";\n'
                "export class RealNotifier implements Notifier {\n"
                "  notify(): void {}\n}\n"
            ),
        },
    )
    caller = "relay.ts::Relay.send"
    assert _callees(graph, caller) == set()
    assert _ambiguous(graph, caller, "notify") == {
        "relay.ts::Relay.notify",
        "real.ts::RealNotifier.notify",
    }
