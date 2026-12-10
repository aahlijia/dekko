# CLI usage

```sh
dekko map                            # (re)generate the map
dekko map src                        # ...restricted to a subtree
dekko summary                        # repo digest: dirs, hotspots, entry points
dekko summary --docs                 # + doc counts, most-linked, entry and orphan docs (automatic when docs outnumber code)
dekko communities                    # files grouped into subsystems, even across directories
dekko communities src/server.py      # one file's subsystem and its links to the others
dekko communities --docs             # docs grouped by the links between them
dekko outline src/server.py          # a file's signatures + docs, no bodies (a path that exists but isn't mapped says why)
dekko outline docs/guide.md          # a doc's heading tree, with the code and doc links in each section
dekko trace README.md docs/api.md    # shortest link path from one doc to another
dekko query symbol run_map           # signature card: doc, location, fan-in/out
dekko query callers resolve --sites  # who calls resolve, with call sites, then who passes it as a value ('referenced (not called)')
dekko query callers resolve --no-tests  # production callers only (the MCP get_callers default; the CLI includes tests)
dekko query callees main             # what does main call?
dekko query uses Path                # who references the external name Path?
dekko query type Config              # what takes/returns Config? (--exact for literal match)
dekko query importers os.path        # what files import a source matching os.path?
dekko query peers load_config        # symbols sharing 2+ callees with load_config
dekko query supertypes BufferDiff    # what BufferDiff extends/implements/impl's-for (one hop)
dekko query supertypes BufferDiff --transitive  # full ancestor chain/DAG
dekko query subtypes Serializable    # what directly extends/implements/impl's-for Serializable
dekko query subtypes Serializable --transitive  # every direct + indirect implementor
dekko query subtypes Serializable --relation implements  # filter to one relation kind
dekko query throws load_config       # what load_config's own body raises (one level, not transitive)
dekko query throws load_config --transitive --depth 3  # + everything its callees raise, depth-capped
dekko query catches ConfigError      # every catch clause that would handle ConfigError
dekko query catches ConfigError --lang java  # ...scoped to one language, cuts cross-language noise
dekko query env DATABASE_URL         # every statically-known read site for this env var
dekko query env --list               # every distinct env var read anywhere, ranked by read-site count
dekko query cohesion src/app.py      # cluster one file's symbols by their own calls (weak signal)
dekko query docs MapIndex            # the doc sections that name a symbol (or a file)
dekko query docs docs/setup.md       # ...or, given a doc, the sections of other docs that link to it
dekko query refs README.md#install   # the code a doc, or one of its sections, names
dekko docs --stale                   # doc references that no longer point at code (exit 0/1)
dekko docs --stale --kind missing    # ...only broken paths and links, as a CI gate
dekko context run_map --budget 1500  # minimal context pack for an edit
dekko search "retries failed http requests"  # free-text relevance search (a one-word query that is a symbol's name ranks it first; `getcwd` finds `getCwd`, `c` finds a symbol named `c`)
dekko search "..." --scorer embedding        # optional; needs dekko[search]
dekko search "..." --scorer both             # fuses lexical+embedding; needs dekko[search]
dekko workset                        # one bundle for your current change
dekko workset --symbol Config --type-impact  # + type-usage + heritage impact, unioned
dekko affected                       # test files impacted by your changes (exit 0/1)
dekko affected --possible            # + tests reaching the change only through unresolved calls
dekko diff                           # symbols changed since the map's commit (exit 0/1; --budget 4000 by default, 0 = no cap)
dekko unused                         # symbols nothing calls (dead-code leads)
dekko unused --kinds types           # unused types only (heritage + type-usage aware)
dekko unused --kinds all             # callables + types, unioned
dekko unused --suspect               # + flag excluded symbols whose name is a proven collider
dekko unused --dispatch              # + list flagged symbols dynamic dispatch might reach
dekko ambiguous                      # resolver-trust report: where resolution was ambiguous
dekko deps                           # module-level dependency graph: edge/file counts, cycle count
dekko deps src/app.py                # one file's resolved imports/importers/external sources
dekko deps --cycles                  # every detected circular-import cluster
dekko export --format html           # interactive single-file browser
dekko export --format mermaid --granularity file  # file graph, one subgraph per community
dekko status                         # is the map still fresh? (exit 0/1)
dekko doctor                         # diagnose install/environment issues (PATH shadowing, hooks, MCP, ...)
dekko install claude                 # wire dekko into a client (claude, cline) or file (claude-md, agents-md); see below
dekko sanity resolve                 # cross-check `callers resolve` against a targeted grep sweep
dekko sanity Path --usages           # cross-check `uses Path` instead of `callers`
dekko sanity --all                   # repo-wide sweep: every fan-in symbol, not just one target
dekko daemon start                   # warm-cache background process (see below)
```

Symbol targets accept a bare `name`, `Class.method`, a qualified
`file.py:name` or `file.py:Class.method`, a trailing `:LINE` to pick
one overload (`Foo.java:Foo.run:12`), or a symbol id exactly as any
command prints it (`Foo.java::Foo.run#2`, also accepted with one colon
as `Foo.java:Foo.run#2`). An id always names its own symbol. A leading
`./` on any path or target is ignored. In `file:name`, a symbol whose full qualname is `name` wins
over ones that only share the bare name, so `ErrorPage.java:ErrorPage`
is the class, not the class plus its constructors. A bare name shared
only by one class and that class's own constructors resolves to the
class, with a note on stderr (its callers are every construction).
A `Class.method` (or `Class::method`) that is no symbol's whole
qualname matches the qualnames it ends, whole segments only, so
`Scope.ToGraph` finds C++'s `tensorflow.Scope.ToGraph`. Other ambiguous names list their candidates instead of guessing;
`query --lang LANG` keeps only the LANG ones (`dekko query symbol main
--lang go`), and a name with none in LANG says which languages it does
have. A mistyped command (`dekko serach`) exits 2 with a suggestion.
Every read command takes `--json` for structured output.
Most also regenerate a stale map automatically (`--no-regen` to fail
instead). `status` and `ledger` never regenerate and don't accept
`--no-regen`. `diff` and `affected` re-map a stale tree in memory
(they need a snapshot of it, not a loaded map), reusing the last map's
caches the same way an incremental map does (see "Incremental vs.
`--full` map runs"), and then write that re-map as the map, so the next
call of any read command finds it fresh. With `--no-regen` they still
answer from the in-memory re-map but leave the map on disk as it is;
under the daemon or the MCP server (`impacted_tests` under `serve
--no-regen`), a repeat call on a tree that hasn't changed since then
reuses that re-map instead of redoing it. They also never write over a
tree that has no map yet, over a map another process is regenerating,
from an MCP server older than the installed dekko, or into a read-only
checkout (one `note:`); the answer is the same either way. A stale map
is also never parsed just to be rejected: freshness is judged from the
small provenance sidecar, and `map.json` is loaded only when it's
current. On a large repo (5,000+ mapped files) both waits print a
`note:` to stderr first: a stale map's re-map, and the regen every
other read command does. A missing map is always announced, since the
first build is a cold one. On any repo, a read command whose regen took
longer than about 2 s says how long once it's done (`note: the stale
map took 3.4 s to regenerate`); so do `diff`, `affected` and `workset`
when they write their re-map as the map.

`diff`/`affected` compare at symbol-body-hash granularity, not a whole-file
diff: an edit outside every symbol's body span (a trailing comment after the
last function's closing brace, a blank line, a module-level comment) doesn't
change any symbol's hash, so it won't show up as a changed symbol or trigger
an impacted-test report. This is deliberate: comment and whitespace noise
shouldn't flag every test in a file as impacted. When files changed but no
symbol did, `diff`, `workset` and `affected` add that to their first line
(`; 1 file changed, no symbol in it changed (comments, whitespace, or
top-level code)`). A doc edit is named the same way, with the command that
checks its links: ``; 1 doc changed: en/Home.md (`dekko docs --stale
en/Home.md`)``. Past three docs the list ends `+N more` and the command checks
every doc. Their `--json` carries `changed_files` (code files) and
`changed_docs` (doc paths), `workset`'s under `seed`; a change that touches
symbols keeps its usual first line and lists its docs in the JSON only.

`diff`, `affected` and `workset` compare against git history, so they need
a git work tree that tracks the mapped folder. Outside one, or in a folder
its repository ignores (a nested checkout with a broken `.git`, say), they
exit 2 with `dekko: <root> has no git history to compare against`. Such a
map's `status` shows `commit no git`.

`affected` reports test *files*: what a runner discovers by directory
(`test/`, `tests/`, `__tests__/`, `spec/`, `specs/`, Maven's `src/test/`) or
by filename (`test_*`, `*_test.*`, `*.test.*`, `*.spec.*`, `*Test.*`,
`*Tests.*`). Test-support code under a `testing/` directory (mocks,
matchers, test-case generators, a tool that only exists in a test build)
counts as test code for `--no-tests` and `unused`, but is never listed as an
impacted test; the walk passes through it to whatever tests lie beyond.

Rust test code is whatever the compiler builds only under `cargo test`: an
item or module gated by a `cfg` predicate that can't hold without `test`
(`#[cfg(test)]`, `#[cfg(all(test, ...))]`), a whole file opening with
`#![cfg(test)]`, an inline `mod tests`, and a whole file declared out of line
as `#[cfg(test)] mod editor_tests;` from its parent (plus that file's own
submodules). `--no-tests` drops it, and `unused` never flags it as dead. Code
gated `any(test, feature = "test-support")` stays production code: the
feature builds it into benchmarks and binaries too. `affected` lists a
source file holding such code as an impacted test file when the walk reaches
its test code: `crates/vim/src/motion.rs` for a `#[gpui::test]` in its
`#[cfg(test)] mod test`. That's where most Rust unit tests live, so on a Rust
repo most impacted files are ordinary source paths. The runner hint stays
`cargo test`.

The report ends with a ready-to-run runner line per runner family
(`pytest a.py b.py`, `cargo test`, `go test ./...`, the repo's
`package.json` test script, `./gradlew test`/`mvn test`). Under a budget
it names at most 20 impacted paths per family and says how many it left
out (`# +1266 more impacted test files not shown; --budget 0 lists all`).
`--budget 0` lifts that cap too: the line lists every impacted path. The
same holds for `workset`'s runner line. On a very large set, the whole
suite is often the saner run, and on Windows a command line past about
32,000 characters won't start.

`affected` follows resolved calls only. A test that calls changed code
through a call dekko couldn't pin to one target (`handler.createMessage()`,
with nine classes defining `createMessage`) is a *possible* impact. It is
never mixed into the impacted list, the runner hint or the exit status,
because following those calls reaches most of a large suite. Instead a note
counts them and names the strongest lead, and `--possible` lists them all:

```
note: 8 more test file(s) call changed code through a call dekko couldn't
resolve to one target (strongest:
apps/vscode/src/sdk/vscode-lm/vscode-lm-handler.test.ts -> createMessage, 9
candidates); they may be impacted. --possible lists them.
```

Leads are ranked by how many leading directories the test shares with the
code it may reach (tests usually sit beside what they test), then by how few
same-named definitions the call matched. `--json` always carries
`possible_total` and `possible_example`, and adds a `possible` list (with
`via`, `candidates`, `shared_dirs` and `callers`) under `--possible`.
`workset` counts them too (`possible_tests_total`), and the MCP
`impacted_tests` tool includes the note.

`query type` covers parameter and return-type annotations at every
function-shaped site: named functions and methods, and (TypeScript/TSX)
the sites the map has no symbol for: a returned or callback arrow
function, a function-typed interface member, a `type Fn = (a: A) => B`
alias, a method or overload signature, a class-field arrow. It also
lists every declared struct/class/interface **field** typed with the
target, in every language (`main.go:8  field in Page  [field: Links]`;
a type inferred from an initializer is not an annotation and is left
out), and in TypeScript/TSX every other place a type is written: a
variable annotation (`[annotation]`), an index signature or mapped
type, a cast with `as`, `satisfies` or `<T>x` (`[cast]`), a type
predicate `x is T` (`[predicate]`), a type alias body (`[alias]`), the
type arguments of a call, `new` or heritage clause and a type
parameter's constraint or default (`[generic]`), and a source-less
`export type { T }` (`[export]`). A site row prints its own file and
line, what kind of site it is, and the enclosing definition
(`app.ts:31  function type in Options  [param: config]`), or `(module
level)` when there is none. JSX and literals are not recorded, so a
clean result set from `query type` doesn't mean the type is otherwise
unused. When it finds nothing but the type has callers or value
references (built in a literal or a construction), the reply says so
and points at `query callers <T>`.
Default matching is identifier-token based (`Config` matches
`Optional[Config]`, `Vec<Config>`, `Config | None`, but not
`ConfigManager`); pass `--exact` to match the stored type text
verbatim instead.

`query importers` and `query peers` are **CLI-only** (no MCP tool),
like `deps`/`throws`/`catches`/`env`/`cohesion` — they answer "what
else imports/uses the same thing as X", a reverse-import lookup and a
shared-callee peer lookup, respectively. `importers <source>` matches against each
file's raw, unresolved import-source text (`os.path`, `../utils`,
`std::collections::HashMap`) — no cross-language module-path
resolution is attempted, so it's a text match, not a "does this
resolve to a real file" answer; default matching is substring
(`os.path` matches both `import os.path` and `from os.path import
join`), `--exact` requires the literal source string (trailing slash
normalized for relative sources). For JS/TS, `--exact` matches the
bare module specifier, not a particular named/default import binding
(`--exact react` matches `import React from "react"` and `import
{ useState } from "react"` alike) — Import.source stores JS/TS names
with an arbitrary local binding name appended internally, which
`--exact` strips back off before comparing, so two different named
imports from the same package both satisfy the same `--exact` match.
A JS/TS binding doesn't have to be an `import` statement to count:
`const { X } = await import("./x")`, `const { X } = require("./x")`,
`const x = require("./x")` and TypeScript's `require("./x") as typeof
import("./x")` are all recorded as imports, so `importers` and `deps`
see lazily loaded modules too.
`peers <symbol>` finds other symbols
whose outgoing calls overlap the target's by at least `--min-shared`
callees (default 2 — a single shared callee, like both calling
`print`/`log`, is usually noise); results are ranked by shared-callee
count, and each row lists the shared callee names so it's clear *why*
two symbols are peers without a second lookup. A symbol with zero
callees has no peers by construction (a clean empty result, not an
error); a symbol with fewer callees than `--min-shared` gets a hint to
lower the threshold. Small/sparse repos often need `--min-shared 1`
to find any peers at all under the default threshold of 2.

`query uses <name>` matches an external name three ways, and labels
each row (`match` in `--json`): **base**, the callee's own last segment
(`uses run` finds `subprocess.run`); **binding**, an import binding
used through member calls (`uses chalk` finds every `chalk.red(...)`,
`uses np` finds `np.array(...)`), gated on the name actually being
imported in the calling file so a parameter named `path` is never
counted; and **module**, the bare import source (`uses numpy`, `uses
fs`, `uses node:path`) reaching calls through whatever the file bound
it to, including bare named imports (`existsSync(...)` after
`import { existsSync } from 'fs'`). Output leads with a summary
(`chalk: 284 call sites in 44 files`, the top members used, counting
a bare call through a named import as that member, and `imported by
47 files`). That last number is the honest denominator:
`uses` sees *calls*, and a name used only in type position, JSX, or
as a property read never lands in the call bucket, so on a React
codebase the importing-file count is much larger than the call-site
count. A name that appears as a receiver but is never imported is
reported as such rather than as "no match" (it is a local variable).
A row shows the callee as the map stores it: a chained receiver with
its arguments elided (`[chalk.hex().bold]`, `[expect().toBe]`,
`[[].join]`), a very long chain as its head, `…` and the member
(`[program.….version]`). Before 0.43.75 only the base match existed,
and `uses chalk` said "no external reference matches" while hundreds
of `chalk.*` calls sat in the map under `red`/`dim`/`bold`.

`query uses <symbol>` (and `unused`, which reads the same edges) only
credits a value reference the referencing file could actually make. In
Python and JS/TS that means the symbol lives in the same file, or the
file imports that name from somewhere inside the repo. A local
`const count = ...; if (count >= 3)` in a file that never imports
`count` is not a use of `utils/array.ts::count`, and `os.tmpdir()`
after `import os from "node:os"` is not a use of a script's own `const
os`. Two cases keep their edge because the import table can't settle
them: a JS-family file with no imports at all (script-style globals)
and a target declared in a `.d.ts`. Known gap: a local that shadows a
name the same file *does* import or define still counts as a use.

`query supertypes`/`subtypes` cover declared heritage — `extends`/
`implements` for Python, JavaScript, TypeScript, and Java; `impl`
(Rust's `impl Trait for Type`, plus `trait Sub: Super` supertrait
bounds as `extends`) and `extends` (C++'s `class Foo : public Base`,
access specifiers stripped from the base name) for Rust and C++. Go
struct embedding (`embeds`) is not extracted — deliberately deferred,
not just unimplemented: it only answers struct *composition*, not
"what implements this Go interface" (the actual common Go heritage
question), and Go's structural interface satisfaction has no
declaring syntax to extract in the first place — any type whose
method set matches an interface satisfies it, with no `implements`
keyword anywhere. Answering that for real needs a method-signature
type-checking pass, a different feature in kind, not a language gap
in this one. `--transitive` walks the full ancestor (`supertypes`) or
descendant (`subtypes`) DAG — Python/C++ multiple inheritance and
multi-interface implementation both fan out, not a single chain —
deduplicating diamond-inheritance repeats to each node's shallowest
depth. `--relation {extends,implements,impl}` filters to one relation
kind (Java/TS distinguish extends/implements; Python and C++ have only
`extends`; Rust's `impl Trait for Type` is `impl`, its supertrait
bounds are `extends`); `embeds` is accepted as a valid value for
forward compatibility with a possible future Go pass but never appears
in current output. An external base class or trait (`class MyModel
(BaseModel):` from a third-party package, `impl std::fmt::Debug for
Foo`) shows as a labeled `(external)` row in `supertypes` output
rather than being silently dropped — a type extending/impl'ing a
framework base is a common, expected case, not a corner case worth
hiding. The row also carries its relation, `(external) Ordered
[implements]`, matching the label an in-repo heritage row already
gets — the parser and resolver always knew the relation for an
external clause, but before 0.43.77 the three external exit paths
dropped it on the way to the row. A map written before 0.43.77 has no
stored relation for these rows and renders them exactly as before,
with no `[relation]` suffix, until the next `dekko map`.

Rust's `impl` heritage resolves the `Type` side by same-file
name lookup (an `impl` block's own file, not cross-file) — an `impl`
block for a type defined in a different file, or a same-named type
appearing twice in one file (two `mod` blocks), produces no heritage
edge rather than a guess. When a Rust trait/type name collides across
two same-named crates in the workspace (e.g. a real crate plus a
same-named `test_fixture`/`vendor`-shaped directory used to test
tooling), dekko resolves the collision only when exactly one crate's
own path avoids that synthetic-looking marker — a narrow,
convention-based tiebreak, not a guess between two equally plausible
real crates, which still resolves ambiguous. A `note: N heritage
edge(s) repo-wide resolved by preferring a non-test-fixture/vendor
crate root...` on `supertypes`/`subtypes` output (repo-wide, not
scoped to that one query) discloses when this tiebreak fired anywhere
in the map, so a caller can double-check results against the real
source if the repo genuinely has two workspace crates sharing a name.

`workset --symbol NAME --type-impact` widens the touched set beyond
the target symbol's own direct callers: when the target is a
class/interface/struct/trait, every type-usage site (`query type`) and
every transitive implementor (`query subtypes --transitive`) is
unioned in too — the full blast radius of changing a shared type's
shape, not just its call sites. It's a no-op (not an error) on a
non-type target — the widened set just equals the base set — and it
requires `--symbol`: combined with a rev diff (or with no `--symbol`
at all, which defaults to a rev diff) it's rejected with an error,
since a changed-files diff has no single target type. Text output gets
one extra `blast radius: N direct target, M type-usage sites, K
implementors` line under the manifest; JSON output gets a
`seed.blast_radius` object (`direct`/`type_usage`/`heritage` counts)
plus an optional `seed.blast_radius_note` when the target's heritage
has ambiguous inbound edges dekko couldn't resolve — the disclosed
counts are then a conservative undercount, never an overcount, since
ambiguous and external matches are excluded rather than guessed at.

Exit status 0 and 1 are both answers, with normal stdout (`--json`
included). 1 means the command found what it looks for: `affected`
impacted tests, `diff` changed symbols, `unused` unused symbols,
`status` a stale or missing map, `trace` no resolved path. That's the
`git diff --exit-code` convention, so a CI step can gate on it. Any
error (an ambiguous match, a not-found symbol, a stale map under
`--no-regen`, an unknown rev, an invalid argument) is always a
plain-text message on stderr with an exit status of 2 or more,
regardless of `--json`. The one opt-in exception is `sanity
--fail-on-unexplained`, which exits 3 on a completed sweep. So parse
stdout as JSON when the status is 0 or 1.

Run `dekko <command> --help` for the full flag list, or see
`dekko --help` for every subcommand (`trace`, `stats`, `lean`, `note`,
`ledger`, `orient`, `deps` cover more specialized workflows; hooks,
including `--agent codex` for OpenAI Codex and `--agent cursor` for
Cursor, are documented in
[claude-code.md](claude-code.md#push-hooks-opt-in),
[codex.md](codex.md#push-hooks-opt-in) and
[cursor.md](cursor.md#push-hooks-opt-in)).

## Wiring dekko into a client

`dekko install <target>` wires dekko into one client or file, and
`dekko uninstall <target>` takes it back out. `dekko install --help`
lists the targets:

```sh
dekko install claude                 # Claude Code plugin: MCP server, skills, slash commands
dekko install claude --mcp-only      # just the MCP server (claude mcp add)
dekko install claude --dry-run       # print the claude commands instead of running them
dekko install codex                  # OpenAI Codex plugin: MCP server and skills
dekko install codex --mcp-only       # just the MCP server (codex mcp add)
dekko install codex --dry-run        # print the codex commands instead of running them
dekko install cursor                 # Cursor plugin: MCP server and skills, copied into ~/.cursor/plugins/local
dekko install cursor --mcp-only      # just the MCP server, in this repo's .cursor/mcp.json (--root DIR, --force)
dekko install cline                  # MCP server in Cline's cline_mcp_settings.json
dekko install cline --scope global   # ...a standalone cline CLI's config (--config PATH to name the file)
dekko install claude-md              # usage-policy block in this repo's CLAUDE.md (--root DIR)
dekko install agents-md              # the same block in this repo's AGENTS.md, for Codex, Cursor and other agents (--root DIR)
dekko uninstall claude               # the reverse of each, same options
```

`--dry-run` works only on the `claude` and `codex` targets, which shell
out to the `claude` / `codex` CLI; `cursor`, `cline`, `claude-md` and
`agents-md` edit files and refuse it (exit 2) rather than write for real. No
target, or an unknown one, exits 2 with the list.

`claude-md` and `agents-md` write the same agent-neutral block between
the same markers, so installing one and then the other in a repo whose
`CLAUDE.md` is a symlink to `AGENTS.md` (or the reverse) leaves a
single block, and the link stays a link. After `agents-md`, dekko warns
when Codex won't see the block: when the root `AGENTS.md` is over
Codex's default 32 KiB `project_doc_max_bytes` (Codex cuts the end of
the file, where the block sits), or when a root `AGENTS.override.md`
exists (Codex reads that instead of `AGENTS.md`).

Hooks have their own opt-in per event, under `dekko
hooks install` (see
[claude-code.md](claude-code.md#push-hooks-opt-in)).

`dekko install codex` registers the plugin bundled in the dekko wheel
(`codex plugin marketplace add`, then `codex plugin add dekko@dekko`).
Codex copies the plugin into its own cache and refreshes that copy
whenever dekko's version changes. Its skills are invoked as
`$dekko:<skill>` (for example `$dekko:dekko-orient`); the `/map`,
`/impact`, `/doctor` and `/sanity` commands become the skills
`dekko-map`, `dekko-impact`, `dekko-doctor` and `dekko-sanity`, since
Codex has no plugin slash commands. `codex` has no legacy flag.

`dekko install cursor` copies the same bundle into
`~/.cursor/plugins/local/dekko/`, pointing its MCP server at the
resolved `dekko` executable; reload the Cursor window afterward. It
only replaces its own earlier copy, and refuses (exit 2) a symlink or
another plugin there. `--mcp-only` merges just the MCP server into
`<root>/.cursor/mcp.json` instead (`--root`, default the cwd; `--force`
replaces a malformed file); `--root` and `--force` without `--mcp-only`
exit 2. The skills are called as `/dekko-orient`, `/dekko-impact` and
so on. See [cursor.md](cursor.md). `cursor` has no legacy flag.

The older flags still work and do exactly the same thing:

| Flag | Same as |
|---|---|
| `--claude-install` / `--claude-uninstall` | `dekko install claude` / `dekko uninstall claude` |
| `--mcp-install` / `--mcp-uninstall` | `dekko install claude --mcp-only` / `dekko uninstall claude --mcp-only` |
| `--cline-install` / `--cline-uninstall` (`--cline-scope`, `--cline-config`, `--cline-force`) | `dekko install cline` / `dekko uninstall cline` (`--scope`, `--config`, `--force`) |
| `--claude-md-install` / `--claude-md-uninstall` (`--root`) | `dekko install claude-md` / `dekko uninstall claude-md` (`--root`) |

## Diagnosing environment issues

`dekko doctor` reports, in one shot: whether a bare `dekko` on `$PATH`
resolves to the binary you think it is (the single most-repeated
friction point across past eval rounds — a stale globally-installed
`dekko` silently answering from the wrong build), whether the map is
fresh, and the install state of every opt-in Claude Code layer (MCP
registration, plugin, hooks, the `CLAUDE.md` policy block). Each row is
`ok`/`missing`/`stale`/`unknown`, with the exact fix command named for
anything not `ok`; `--json` for scripting. It never regenerates the map
and never auto-fixes anything — reporting only. Full check list and the
Claude Code `/doctor` slash command:
[claude-code.md](claude-code.md#the-doctor-command).

When Codex is installed (`codex` resolves on `$PATH`, or
`$CODEX_HOME/plugins/cache/` exists; `CODEX_HOME` defaults to
`~/.codex`), doctor adds Codex rows. A leftover `~/.codex/` alone
doesn't count.

| Row | Checks | Fix it names |
|---|---|---|
| `codex-plugin-installed` | `codex plugin list --json` has dekko installed and enabled, at this dekko's version (Codex caches the plugin and refreshes it only when the version changes, so a mismatch is `stale`) | `dekko install codex` |
| `codex-mcp-registered` | `codex mcp list --json` has an enabled `dekko` server that runs `dekko serve`; plugin-provided servers show here too | `dekko install codex` (or `--mcp-only`) |
| `agents-md-policy` | The policy block is in the root `AGENTS.md`; `advisory` when a root `AGENTS.override.md` shadows it, or the file is over Codex's 32 KiB default | `dekko install agents-md` |
| `codex-hook:<event>` | One row each for `session-start`, `prompt-submit`, `pre-bash` in `.codex/hooks.json`. `stale` when an entry differs from what this dekko writes (Codex reads a changed hook as modified and won't run it until it's reviewed again). On Python 3.11+, `advisory` when Codex's config has no trust record for the hook yet; a record found reads "trusted (hash not verified)" | `dekko hooks install --agent codex --enable <event>` |

The `agents-md-policy` row also shows without Codex when the block is
already in `AGENTS.md`, since other agents read that file too.

When Cursor is installed (`cursor-agent` or `cursor` on `$PATH`, an
`agent` on `$PATH` that resolves into Cursor's install,
`/Applications/Cursor.app`, or dekko's own
`~/.cursor/plugins/local/dekko`), doctor adds Cursor rows. A leftover
`~/.cursor/` alone doesn't count.

| Row | Checks | Fix it names |
|---|---|---|
| `cursor-plugin` | The copy in `~/.cursor/plugins/local/dekko` is dekko's, at this dekko's version (a copy doesn't follow upgrades, so a mismatch is `stale`), and its MCP command resolves | `dekko install cursor` |
| `cursor-mcp` | A `dekko` server in `<root>/.cursor/mcp.json` or `~/.cursor/mcp.json` whose command resolves, or the `cursor-plugin` row is `ok` | `dekko install cursor --mcp-only` |
| `cursor-policy` | The policy block is in the root `AGENTS.md` or `CLAUDE.md` (Cursor applies both) | `dekko install agents-md` |
| `cursor-hook:<event>` | One row each for `session-start`, `prompt-submit`, `pre-read`, `pre-bash` in `.cursor/hooks.json`; `stale` when an entry differs from what this dekko writes | `dekko hooks install --agent cursor --enable <event>` |
| `cursor-claude-overlap` | `advisory` when Cursor's import of Claude Code setups loads dekko twice: the Claude Code plugin and the Cursor plugin, or dekko hooks in both `.claude/settings.json` and `.cursor/hooks.json` | remove one, or turn off Cursor's Settings > Agents > Third-Party Imports |

## Sanity-checking a low/zero call-graph result

`dekko sanity <target>` automates the `dekko-verify` skill's "reach
for one targeted grep" check: it runs the same `query callers <target>`
dekko would answer with (or `query uses <target>` under `--usages`),
runs one scoped `grep -rn <bare-name>` across the repo (excluding the
same directories `dekko map` already excludes), and diffs the two hit
sets by `(file, line)` into three buckets:

- **matches** — both found it.
- **dekko-only** — dekko resolved a call grep's literal pattern
  didn't match (an alias, a multi-line call) — informational.
- **grep-only** — grep found a line dekko's answer missed. Each entry
  is labeled with a likely cause: a qualified call (`pkg.Func(`,
  `Type::method(`, `Type.method(`) — which says what the map
  recorded at that line when it recorded anything: external (with the
  callee, `external_callee` in `--json`), ambiguous (2+ in-repo
  candidates, none picked), or nothing at all, the real blind spot —
  a bare
  import/require statement naming the symbol (`import { X } from
  '...'`, `from x import X`, `const { X } = require('...')`, a Rust
  `use a::{X, Y};` line or one row of a multi-line `use` list — not a
  call site), a file in a language dekko can't parse, a file in a
  language it does parse that the map doesn't hold (skipped as too
  large or generated, or excluded; checked first, since no other
  cause can apply to a file dekko never read), a likely
  unrelated external-library method sharing the target's bare name
  (see "Receiver-mismatch detection" below), a test-only call
  site (tests are excluded from the dekko-side query by default here,
  unlike the plain `query callers` default — see `--include-tests`;
  "test" means exactly what that filter drops, so a call inside Rust
  `#[cfg(test)]` code counts, not only a call in a test-named file), a
  short/generic target name (resolver precision degrades in a dense
  repo), or "unexplained" when none of those fit.

**Reconciling the buckets against the grep.** Declaration lines are
excluded from the comparison before bucketing — the target's own
definition, and every other same-bare-named symbol's. A declaration
always contains the bare name but is never a call site, so counting
one as a "miss" would be noise on every single check. Because that
exclusion would otherwise leave `matches + grep-only` mysteriously
short of the `grep:` command printed directly above them, the report
discloses it: text prints a `note:` with the excluded count, and
`--json` carries `counts.excluded_declarations` alongside
`counts.grep_hits_swept` (`matches + grep_only +
excluded_declarations`). That total is the real hit count of the
printed grep command, so you can run the command yourself and check
the arithmetic — which on an overload-heavy repo is the difference
between "dekko dropped results" and "dekko excluded declarations."
The identity holds unless `grep_truncated` is set, in which case the
sweep hit its safety cap and discarded hits past it by design.

**Comments, value references, Rust constructions, JS/TS non-calls.**
Line shapes a person classifies at a glance get a named cause instead
of `unexplained miss`:

- *A comment line, anywhere.* Near the symbol's definition or in its
  file's header it reads `comment mention ... (near the symbol's own
  definition, or in its file's leading header comment)`. Everywhere
  else it reads `comment mention ... (a comment line, away from the
  symbol's definition)`. A comment that quotes the name
  (`# "tfrun" commands can't include pipes`) is a comment, not a
  string literal.
- *A recorded value reference.* `names.some(isChrome)`,
  `process.on("exit", cleanup)`, `.map(Src::getSource)`, and since
  1.8.2 a Java constructor reference `.map(Entry::new)`: the map
  already holds that line as a reference edge to the target (Python,
  JS/TS, Go, Java), and the row says `passed or stored as a value,
  not called: dekko has this as a reference (see: dekko query callers
  <target>, 'referenced (not called)')`. `query callers` lists those
  references below the callers since 1.6.11. Only when the file
  could really have made that reference: it defines the target,
  imports its name or its declaring type, or is a same-package
  sibling, and it binds no local of the same name. Go's package is
  the directory; a Java or Kotlin package is the directory under the
  source root, so since 1.8.2 a test in `src/test/java/org/x/` sees
  `src/main/java/org/x/` without an import. A
  `const count = ...; if (count >= 3)` in a file that never imports
  `count` stays unexplained.
- *A path-qualified function value in Rust or C++*, where dekko
  records no reference edges: `.map(ExternalSourcePrompt::as_str)`,
  `let f = handlers::my_fn;`. The cause says `line-shape match` and
  names the blind spot. Never fires when a `(`, `::<` or `!` follows
  the name, so a real missed call can't hide here. Function targets
  only. A *bare* name (`register(my_fn)`, `handler: my_fn,`) is left
  alone on purpose: in Rust it is nearly always a same-named local.
- *Rust struct literals and payloads* for a type target:
  `let loc = AbortLoc {`, `Variant(AbortLoc),`,
  `struct Wrapper(pub AbortLoc);` read `type position (annotation,
  generic argument, construction, or enum payload)`.
- *JS/TS only, since 1.4.3*, three shapes that were most of the
  unexplained rows on TypeScript repos (64-68% on the three measured):
  - The name only inside string or template text, once quoted text
    is blanked and `${...}` bodies kept:
    `logForDebugging('CCRClient: Epoch mismatch')` reads `mention
    inside a string or template text`. Not when the string text
    calls it (`eval("cleanup()")`, `setTimeout("cleanup()")`), which
    is a real reference the resolver can't see. Since 1.8.15 Rust,
    Python and Go lines get the same reading, with strings found over
    the whole file so a docstring's or a raw string's inner lines
    count too; a Rust `{name}` format argument and a Python f-string
    field stay code.
  - A property read the map records at that line (`result.warn.map(...)`)
    reads `a property read of a same-named field`. Not in `--usages`
    mode, where a `this.handler` passed along could be the reference
    being looked for.
  - An object key, one-line interface/type-literal field or typed
    parameter: `{ ok: [], warn: [] }`, `interface R { warn: string[] }`,
    `(action: string) => void` read `... an object key/field ...`. Not
    `{ warn: warn }`, where the name is also the value.

  A line that also calls the name bare (`x.warn || warn()`) gets none
  of the three, so a real missed call can't hide behind a same-line
  string or key. `export { X } from './x'` re-exports read as import
  statements.

Two shapes are left unexplained on purpose. Outside JS/TS, Java and
Kotlin, a name *inside* a longer string (`"settings.json cleanup
complete."`) also matches `eval("cleanup()")` and dispatch by string,
which are real references, and Python f-strings, Go map keys and Ruby
interpolation make "inside a string" mean something else. And a name in
the middle of a multi-line Python docstring can't be told from code one
line at a time. None of this moves a
count: `matches`, `dekko-only` and `grep-only` are untouched, only the
cause on a grep-only row changes. `--fail-on-unexplained` will fail
less often as a result.

**Language rules, since 1.8.14.** Three causes follow from a language
itself, per target. A line the resolver can't link to the target's
language (it links Java and Kotlin, JS/TS/TSX, C and C++ both ways,
and Swift to C functions; every other language only to itself) reads
`a <hit lang> line, the target is <target lang>:
dekko never links calls across languages ...`, the two grammars on the
row as `languages`; a binding layer (pybind, JNI) may still reach the
target, and the label says so. On a method target in Rust, Python,
JS/TS or Go, a line whose only occurrences are bare identifiers reads
`bare identifier, not the method`: those languages reach a method only
through a receiver or a path (`x.name(..)`, `x.name::<..>(..)`,
`T::name`; any `.name` in the non-Rust ones), and a Python hit inside the method's own class is
never judged (`@name.setter`). On a Rust struct, enum, trait or alias,
a line with no `Name {` / `Name(` reads as a type mention (below); a
unit struct is skipped, since a bare `Marker` is a value. An unparsed
file keeps its own label under all three.

**Java and Kotlin type mentions, since 1.6.10.** On a type target, or
a constructor of one, a Java or Kotlin line that names the type without
constructing it reads `names the type without constructing it (a type
position, path, generic argument, static member access, cast or class
literal): not a call site`: `ConfigurationPropertyName
oldName = property.getName();`, `List<Name> all`, `Name.of("a")`,
`Name.class`, `(Name) o`, `o instanceof Name`, `new Name[3]`. It holds
only when no occurrence of the name on the line could construct it:
`Name(`, `Name<..>(` and `Name::new` (plus `::Name` and a trailing-lambda
`Name {` in Kotlin) keep the row a miss, since a Java constructor can't
run without one of them. `Name::new` is a construction dekko records no
edge for, so it stays unexplained on purpose. A class and its own
constructors count as one type for this, in single-target and `--all`
mode alike; a name that is also an unrelated method gets no such label
in `--all`. On spring-boot this took 17,589 of 18,349 unexplained rows.
A name only inside a Java or Kotlin string or char literal reads
`mention inside a string or template text` (a Kotlin `${...}` template
is code and never does).

**A Java or Kotlin line a private target can't be named from, since
1.7.5.** The resolver never puts a call on a method its file can't
reach (`private` outside its own file, Java package-private outside
its own package, or a member of a private or package-private type), so
a grep hit there names some other type's method. It reads `the target
is private to its file or package (or sits in a private type), so this
line names some other type's same-named method: not a miss`, even on
a `x.name(` line that would otherwise read as a qualified call. On
spring-boot, every one of the 729 other-file `.extracting(` lines for
the private `ItemMetadataAssert.extracting` reads this way.

**A Java or Kotlin line that names the target through another type
path, since 1.7.7.** `new org.apache.catalina.ErrorPage()` can't be the
repo's own `ErrorPage` in another package, `org.other.Tool.m(..)` can't
be the repo's `Tool.m`, and `new Other.Inner()` can't be `Outer.Inner`;
the resolver reads the written path the same way. Such a line reads
`written through another package's or type's qualified name, so it
names a different type: not a miss`, instead of a qualified-call
label.

**A site the map attributed to a same-named sibling, since 1.5.9.**
When two unrelated symbols share a bare name (a 1-arg `errorMessage(e)`
helper and a 2-arg one elsewhere), a grep-only row for one of them
whose `(path, line)` the map records as a call site or a value
reference of the *other* reads `dekko attributes this line to a
different, same-named declaration (see resolved_to): a miss only if
that attribution is wrong`, with the sibling's id on the row
(`resolved_to` in `--json`, `(resolved to <id>)` in text). It is an
index fact, exact to the line, so it takes precedence over every shape
rule above, in single-target and `--all` mode alike; it never applies
to a line the map also attributes to the target itself (that keeps
`dekko has this as a reference`), nor to a test-file line under the
default `--no-tests`. A row under it that does not in fact call or
reference the named symbol is a resolver error worth reporting. The
older `call-shaped reference to a different, same-named declaration
elsewhere in the repo` cause remains for a call-shaped hit inside a
sibling's own file that the map attributed to nobody, which is what an
ambiguous site among several same-named candidates looks like.

For a constructor target the class is not a rival: a construction is
recorded on the class and on the overload its arguments pick. Since
1.6.10 a row the map gave to another overload of the same class reads
`resolved to another constructor of the same class (see resolved_to)`,
and a row the map gave only to the class, from a caller whose
arguments fit two or more overloads equally, reads `a construction
whose arguments fit 2+ constructors of the class: recorded on the
class, not on one overload (see: dekko query callers <class>)`. Since
1.8.2 a Java `X::new` line the map recorded as a reference to the
class reads ``a constructor reference (`X::new`): recorded on the
class, since the functional interface it is passed to picks the
overload``: the reference names a constructor only when the class has
exactly one the line can reach.

**Four more index facts, since 1.5.10.** Each is read off the map, not
the line, and named as such:

- *A type-declaration body.* A hit whose innermost enclosing symbol is
  an interface, type alias or enum (an interface member signature,
  `readonly count?: number`, a generic parameter default, an enum
  member, any comment or string in there) reads `inside an interface,
  type-alias or enum body: a type context, never a call site`. Not
  `class`/`struct`/`trait` bodies, which hold code. It sits below the
  comment rungs and below a recorded reference of the target (a fact
  about the target beats one about the line), above every other shape.
- *A recursive self-call.* A bare `name(` inside the target's own span
  reads `recursive call inside the symbol's own body: dekko records
  no self edges by design`. Decided per target: the same line is a
  plain call for a same-named sibling. Since 1.6.11 a function or
  method target's own name *mentioned* without a call inside its own
  body (`setTimeout(doRefresh, 1000)` inside `doRefresh`, a same-named
  field `self.blame` inside `fn blame`) reads `mention inside the
  symbol's own body, not a call: never a missed caller (dekko records
  no self edges by design)`. Only rows no more specific cause claimed;
  a type's body holds methods that are callers of their own, so not
  for types.
- *A name bound to a different import in this file.* When the hit's
  file imports the bare name from a source the map could not place in
  the repo (`import { appendFileSync } from 'fs'`) or from a repo file
  other than the target's, the row reads `this file imports a
  different declaration of the name (see bound_to): the resolver
  bound the name to that import, not the target`, with the module
  string or repo path on the row (`bound_to` in `--json`, `(bound to
  fs)` in text). Applied only to rows the ladder left `unexplained` or
  under one of its trailing causes (generic name, test filter, ...): a
  comment line that names `appendFileSync` is still best described as
  a comment. A repo file that re-exports the name out of the target's
  own file (a barrel: `export { X } from`, `export * from`, up to
  eight files deep) is not a different declaration, so an import
  through it gets no such label and the row stays a miss.
- *A heritage clause the map recorded.* `export class FocusEvent
  extends TerminalEvent {` on a type target whose subtype the map
  resolved reads `heritage clause (extends/implements) the map records:
  not a call site; see: dekko query subtypes <target>`, over any
  shape cause. A clause the map resolved to a same-named *sibling*
  reads as resolved elsewhere; a clause the map did not resolve keeps
  the `extends`/`implements` shape under `type position`.

**Files dekko does not index, since 1.5.12.** A hit in a Gradle build
script reads `build script: dekko does not index build scripts, so a
call here never becomes an edge`, and a hit in a file of an unparsed
language (`.groovy`, `.astro`) reads `unparsed-language file`. Both are
decided before any rung that reads the line's shape, the same way a
file the map skipped is: those rungs guess why the resolver missed a
call, and the resolver never saw the file. A bare `normalizeLiveReloadPort()`
inside a `tasks.register(...) { ... }` closure used to read
`unexplained miss`, and `version.forAntora()` a `qualified call`. A
hit in a doc (`.md`, `.mdx`, `.rst`) reads `doc prose: dekko indexes
docs for links, not calls`: the line is prose that names the symbol,
not a call the resolver missed. Hits in other files dekko does not
recognize at all (`package.json`) keep the labels they had.

**Two file-state shapes and the leftover line shapes (JS/TS), since
1.5.10.** A one-line rule cannot see that a line sits inside a template
literal or a `/* */` block opened above it, which is what a prompt's
continuation line or a JSDoc body without `*` prefixes is. A small
three-state lexer over the file (quoted strings end at their line,
template literals with brace-aware `${}` bodies and block comments
carry across lines, `//` ends the line) now gives every JS/TS line its
starting state: a line that starts inside a template and loses the
name once the template text is blanked reads `mention inside a string
or template text` outright (the `eval("name()")` exception is for a
one-line string that *is* code, not for prompt prose and generated-
code templates that hold `name(` all the time), and a line that starts
inside a block comment reads as a comment line. A file the lexer does
not leave in code state (a backtick in JSX text, a regex literal: 11
of claude-code's 1,902 JS/TS files) gets no state-based cause at all.
The line shapes that rode in with this:

- A trailing comment after code (`since: number; // timestamp of last
  mood change`) reads `comment mention: not a call site (a trailing
  comment after code on the line)`: the name is in the comment part
  and absent from the code part, strings blanked first. JS/TS, the `#`
  grammars (Python, Bash, Ruby) and the C family.
- Type positions the anchored templates missed read `type position`:
  a union or generic member (`Promise<Svc | undefined>`, `x: A | Svc`),
  `typeof Name`, an `extends`/`implements` clause, and for a type
  target only `as`/`satisfies Name`, a namespace-qualified `x: ns.Name`,
  a function-type return `) => Name`, a return type `): ...Name... {`
  (no space before the colon, which a ternary `) : x` has), a type-alias
  body and an indexed-access type `Name["key"]`.
- A method call on an expression result (`foo().name(`, `items[0].
  name(`, `x!.name(`, `x?.name(`) or a line-start `.name(` chain
  continuation reads as the qualified-call blind spot, in any grammar.
- A JSX attribute `name="..."`/`name={...}` (`.tsx`/`.jsx`) reads as an
  object key does; `action={action}` keeps a bare `action` and falls
  through to the shadow pass. JSX text between `>` and `<`
  (`<span>debug this</span>`) reads `JSX text content: literal text,
  not a call site`; a text line with no tag on it is left alone.
- An `abstract`/`declare` method, an interface member `name(params):
  Type;` or a `function name(params): Type;` overload with no body reads
  `a method or function signature with this name (abstract, interface
  member or overload): a declaration, not a call site`.
- `x.name` with no `(` after it, on a line the map records no read for,
  reads `a property access of a same-named member (`x.name`), not a
  call: line-shape match; the map records no read at this line`, the
  shape twin of the tier-1 property read.
- An alias-only re-export `export { a as b };` and a member line of a
  multi-line `export {` list read as import statements; a
  destructuring declaration (`const [state, name] =`, `const { name }
  =`, a member line of a multi-line one), a bare `let name`, a `for`-of
  binding, an arrow or `function` parameter list and `readonly name: T`
  read as declarations; Rust `let mut name =` joins the declaration
  shape.
- A shell line whose only mention is inside quotes (a jq filter, a
  `POOLS=("...")` literal) reads `mention inside a string or template
  text`: Bash is Tier 2 but does yield call links, so "unparsed
  language" would be false.
- Two older rules were fixed alongside: a quoted string *inside* a
  `${...}` body is blanked too (`${isLoading ? "animate-pulse" : ""}`
  used to keep `animate` visible), and the `eval("name()")` exception
  now requires some string on the line to be *nothing but* a call
  expression; a string that merely contains `name(` among other text is
  string text.

Every one of these refuses a line that also calls the name bare, so a
real missed call never hides behind it. Still left unexplained on
purpose: regex literals naming the target, JSX text lines with no tag
on them, multi-line Bash strings and heredocs, Python and Rust twins of
the JS/TS-only rules (attribute reads, f-strings, docstring prose, bare
uses of a `let` local), files the lexer desyncs on, and ambiguous
sites, which have no line in the map. Measured with `sanity --all`
(unexplained rows): claude-buddy 30 → 1, claude-code 957 → 51, cline
1,439 → 218; the grep-only totals are unchanged, since only causes on
grep-only rows move.

**Same-named locals (JS/TS since 0.43.76, widened in 1.5.10; Rust and
Python since 1.8.15).**
A second pass over whatever is still `unexplained` after every shape
above: a use of a local declared earlier in an enclosing scope reads
as `use of a same-named local declared earlier in an enclosing scope:
not a reference to the target; scope heuristic, not a parse`, with the
declaration's own line riding on the row (`decl_line` in `--json`,
`(declared at line N)` in text) — never a per-hit line in the cause
string itself, so `--all` keeps this in one bucket instead of
fragmenting by line number. A binding is a `const`/`let`/`var` (plain
or destructured, including a member line of a multi-line `const {`),
a `catch (e)` parameter, an arrow or `function` parameter on a line
above (`xs.map(count => ...)`, `({ action }) =>`), a `for`-of binding,
in Rust a `let` / `if let` / `while let` pattern, a closure parameter
(on the hit's own line too: `.map(|callback| callback(1))`) or a `for`
pattern, in Python an assignment, a `for` target, `with`/`except ...
as name` or a `lambda` parameter, or a parameter of any enclosing
symbol, read off the map (a
destructured parameter `{ slots, activeSlot }` and an optional one
`count?` count). Scope is every enclosing symbol, then the file's top
level: an inner arrow sees the outer function's locals, and a hit with
no indexed enclosing symbol at all (an inline `server.tool(...)`
callback, module-level code inside an `if` block) is scanned up to the
first indent-0 line above it. A bare call of the name with such a
binding in scope (`const [state, dispatch] = useReducer(..)` then
`dispatch({...})`) is explained too: it calls the local by the
language's own rule, and the resolver vetoes exactly that edge on the
same evidence. The guards that keep it from hiding a real miss: never
a `x.name(` method call, never a call-shaped line with no binding in
scope, never a declaration found by the scan that is the target's own
definition line (the nearest binding is then the target itself), never
a declaration indented deeper than the use, and the check only ever
*upgrades* an `unexplained` row, never a row a more specific cause
already claimed. On claude-code's own worst-case sample the first
version closed 759 of 4,104 unexplained rows (18.5%); the widening
closed 194 more of the 957 that were left after 1.5.9.

Also since 0.43.76: the `x: Name` colon-annotation shape (an object
literal's `error: errorMessage,`, a variable's `let x: Name`) counts
toward `type position` only when the *target itself* is a type. Before
0.43.76 it fired for any target, so a grep-only hit on a function
whose name happened to match an object-literal key or value —
`error: errorMessage,` when `errorMessage` is a function — was
mislabeled `type position` instead of the value reference it actually
is; it now falls out to a more accurate cause (often `unexplained`, or
the same-named-local cause above). The `import type` statement and
generic-type-argument shapes were never gated this way and are
unaffected.

**Receiver-mismatch detection.** When the target is a method (not a
free function) with exactly one repo-defined symbol sharing its bare
name and its declaring type resolves unambiguously, `sanity` checks
each grep-only hit for whether the declaring type's own simple name
appears on the hit's line or in the first few lines of its file
(where imports/`using` live). If neither does, the hit is classified
`likely an unrelated external-library method sharing this bare name`
instead of a generic/test/unexplained miss — the case where a
same-named method from a completely different library (e.g. AssertJ's
`isTrue()` colliding with a repo's own `isTrue()`) reads as a real
grep-only miss when it isn't one. This is a cheap textual proxy, not
real type inference (no alias tracking, no import resolution) — false
positives (missing the real evidence) are the accepted failure mode,
not false confidence. Since 1.6.11 it runs in `--all` too, per
symbol, and only on a line that calls the name (`name(`): the label
says "method", and a line with no call (`entries.length`, a regex,
JSX text) is not one. It re-decides only rows the shared rules left
unexplained or "generic name", so a same-named local stays a local
and a test file's own helper stays with the test filter. And only for
a hit in the target's own language family where an import names a
type (Java/Kotlin/Scala, JS/TS, Python, C#): a C/C++ `#include` names
a file, so on tensorflow a real `shape->AddDim(..)` miss read as a
library method, as did a Python docstring naming a C++ method and a
Rust closure sharing a method's name.

**Both modes classify from the same facts, since 1.6.11.** `sanity
<target>` and `sanity --all` share one classification of each grep
hit, built from facts about the bare name only: every same-named
symbol's definitions and recorded references, their kinds (a type's
own constructors count as the type), and the name's recorded property
reads. What depends on which same-named symbol is asked about runs
afterwards, per target, in both modes: resolved elsewhere, a heritage
clause, a self-call or self-mention, an import binding the name
elsewhere, a call in a file declaring a same-named sibling (never the
target's own file), and the receiver check. So a row reads the same
in both. Before, `--all` blamed a call in the target's own file on a
"cross-file collision", and single-target labelled 416 rows on
claude-code and cline "external-library method" that `--all` (rightly)
did not. One known cost: on a name that is both a type and a function
(cline's `ClineFreeModelLimitError`, a class and a React component), a
TypeScript type predicate `error is Name` is unexplained in both modes,
where single-target used to call it a type position.

The grep sweep itself has two safety caps: it stops reading raw grep
output past 5,000 lines, and drops any single raw line over ~10,000
characters (a binary/data blob grep's own binary-skip heuristic didn't
catch, not real source — e.g. a stray minified/cache file). A snippet
shown in the report is also capped at ~240 characters. If the 5,000-line
cap is hit, that's disclosed explicitly (`grep_truncated` in `--json`,
a `note:` line otherwise) and the **dekko-only** bucket is reported as
inconclusive rather than a count — a truncated sweep can't rule out
that grep would have matched a dekko-resolved location past the
cutoff, so a "dekko-only" number under truncation would be false
confidence, not a finding.

```sh
dekko sanity resolve                 # cross-check `callers resolve`
dekko sanity Path --usages           # cross-check `uses Path` instead
dekko sanity resolve --include-tests # include test files in the dekko-side query
dekko sanity resolve --group-by-file # roll up grep-only rows by file
```

`--group-by-file` rolls up the **grep-only** bucket by file (count and
cause breakdown per file, largest cluster first) instead of listing
individual match rows — useful for spotting a single file that
accounts for a large share of a big "unexplained" count instead of
reading past `--limit`'s default truncation or reaching for `--json`
and aggregating by hand. Grouping runs over the *full* grep-only
bucket — every hit the sweep found — before `--limit`/`--budget` are
applied; those caps then bound the number of file *groups* printed,
not the number of rows grouping is allowed to see. (In older versions,
`--limit`/`--budget` were applied to rows first and grouping ran only
over the survivors, which could hide the very clustering the flag
exists to show — a file with the most real hits could still print
zero rows if none of them individually made the row cut.) Scoped to
the grep-only bucket in single-target text mode; has no effect under
`--json` (already fully groupable by an external consumer) or `--all`
(which rolls up by symbol, not by file).

Always exits `0` on a completed comparison — a nonempty `grep-only`
bucket is a finding to relay, not itself an error; this is a spot
check, not a re-verification. See the Claude Code `/sanity` slash
command: [claude-code.md](claude-code.md#the-sanity-command).

### `dekko sanity --all` — sweeping every symbol instead of one target

`dekko sanity <target>` only ever checks the one symbol a human or
agent happens to pick. `dekko sanity --all` removes that selection
bias: it runs the same callers/grep cross-check over *every* in-repo
symbol with at least one caller (nonzero `calls_in` fan-in), so a
classification bug in `sanity` itself (or a genuine grep-vs-dekko
disagreement) can't hide behind whichever target nobody happened to
try. It's callers-mode only — `--all` combined with `--usages` or
`--unused` is a CLI error, not a silently different mode.

```sh
dekko sanity --all                        # sweep every fan-in symbol, jobs=4
dekko sanity --all --jobs 1                # sequential (no thread pool)
dekko sanity --all --jobs 0                # use all cores
dekko sanity --all --max-names 500         # cap unique bare names swept
dekko sanity --all --fail-on-unexplained   # CI gate: nonzero exit if any unexplained miss
```

The grep sweep is deduped by bare name, not by symbol: two symbols
sharing a name (an overload set, same-named methods on different
types) produce byte-identical grep sweeps and classifications, so
`--all` runs one `grep -rn` per *unique* bare name among fan-in
symbols, not one per symbol — the same expensive-subprocess-per-name
work `sanity <target>` already does, just amortized. `--jobs N`
(default `4`; `0` = all cores, `1` = sequential) parallelizes the
remaining per-name sweeps across a thread pool, since each is I/O-bound
(waiting on a `grep` subprocess), not CPU-bound.

The repo is walked only once per sweep. One `grep -rlI` lists every
text file a per-name grep could print from, in grep's own walk order,
and one read of each file finds which swept names it can contain.
Each name's `grep -w -F` then runs over just those files, in that
order, so its rows, their order and where the 5,000-line cap cuts are
the same as `sanity <target>`'s. A file with a line over 10,000
characters (a minified bundle, a one-line data file) is matched
in-process instead, once for all names, keeping its short rows and
counting the long ones the way the single-target sweep does. On
spring-boot a 2,000-name sweep went from about 7 minutes of grep to
about 10 seconds.

Output is a triage summary, not a full per-symbol report: an aggregate
histogram of grep-only causes across the whole sweep, then the symbols
with a nonzero *unexplained* miss, sorted by count. Re-run `dekko
sanity <target>` on any flagged symbol for the full match/dekko-only/
grep-only detail. `--json` carries the full per-symbol breakdown (not
just the flagged subset) for programmatic/CI use.

A safety cap (`--max-names`, default 2,000) bounds how many unique
bare names get swept on a very large repo; names are swept in a fixed
alphabetical order, and hitting the cap is disclosed (`names_truncated`
in `--json`, a `note:` line otherwise) rather than silently covering a
partial, unlabeled subset.

Exits `0` regardless of findings by default, matching `sanity
<target>`'s "advisory, not an error" contract. `--fail-on-unexplained`
exits `3` when the aggregate unexplained-cause count is nonzero — opt
in for CI, so adopting `--all` in a pipeline can't surprise-break it on
first use.

This sweep only re-checks symbols dekko already believes have callers
— it does not find a resolver false-negative that undercounts a symbol
to zero callers in the first place (a different, already-tracked
class of gap).

## Incremental vs. `--full` map runs

Bare `dekko map` reuses the per-file extraction cache
(`.dekko/cache.json`) for any file whose content hash hasn't changed
since the last run, re-parsing only what actually changed;
`--full` ignores the cache and re-parses everything.

Call resolution is also incremental. Per-file call edges are cached in
`.dekko/resolved-calls.json.gz`, so an edit re-resolves only the files
that changed instead of the whole repo. On tensorflow, a one-line edit
remaps in ~47s where it used to take ~229s. The reuse is deliberately
conservative: it applies only when the repo's *global* resolution inputs
are provably unchanged — no file added, deleted, or renamed, and no
changed file altering its own symbols (a new, renamed, or deleted
function, or a changed signature). Anything else falls back to the
previous repo-wide resolve, so correctness never rests on guessing what
an edit could have affected. Either way the output is identical; you can
check that yourself by diffing `map.json` against a `--full` run of the
same tree.

`dekko diff`, `dekko affected` and `dekko workset` on an edited tree
use the same reuse for the current side without saving anything. On
tensorflow a one-line edit's `diff` takes ~32s instead of ~205s. The
edits the reuse doesn't cover (an added, removed or renamed file, a
changed type) still resolve the whole repo there, just as they do for
`dekko map`, and the stale-map note says so.

The other resolution passes (references, heritage, imports, throws,
catches) still run repo-wide every time. They're a small share of the
cost, so an incremental run's remaining floor is those plus rendering,
not call resolution.

Docs are incremental the same way. A doc whose bytes haven't changed
reuses its parse from `parsed-docs.json`, kept beside `map.json`
(`.dekko/parsed-docs.json`, git-ignored with the rest of `.dekko/`, or
in the `--output` folder). A run where only docs changed rewrites just
the doc half of `map.json`: `MAP.md`, the call graph and communities
don't depend on docs, so they stay as they were and the summary lists
only `map.json`. Link resolution still runs over every doc, since a
link's target can change without its doc changing. A run with
`--output` or `--json-output` writes everything, even when the tree's
own map is current. `--full` re-parses every doc too.

`--output DIR` (or `--json-output`) aimed outside `<root>/.dekko/`
writes only there: `MAP.md`, `map.json` and `parsed-docs.json` go to
`DIR`, and the tree's `.dekko/` (its `cache.json`,
`resolved-calls.json.gz` and inner `.gitignore`) is neither created
nor touched. The run still reads the tree's caches, so it stays
incremental. `--exclude` still saves its globs to the tree's
`.dekko/.dekkoignore`.

A folder that git lists nothing for (one its parent repository
ignores, or one whose own `.git` git can't read) is walked instead, so
`dekko map` on it maps its files, honoring the folder's own
`.gitignore`. With `--shard`, a folder whose page name would run past
120 characters gets the first 120 plus a short hash, so deep trees
never hit the file system's name limit.

`dekko map` defaults to `--jobs 0` (all cores), the same worker choice
the auto-regen path every read subcommand uses on a stale map has
always made; pass `--jobs 1` explicitly if you need a sequential run
(e.g. to keep a shared machine quiet). Note that `--jobs N` is an
**upper bound, not a target**: each resolve worker needs its own copy of
the repo's symbol index, so dekko lowers the count to what the work
actually justifies and runs fully sequentially when even two workers
wouldn't pay for themselves. `--jobs 11` legitimately running three
workers is expected. Small repos and small deltas stay sequential
automatically regardless of the flag.

`dekko diff`, `dekko affected` and `dekko workset` default to
`--jobs 0` too. The flag only matters on their slow path: the first
time one of them is asked about a commit, dekko has to map that old
commit from scratch, and on a very large repo that is minutes of work
(it is cached per commit afterwards, so the second call is seconds).
The MCP `impacted_tests` and `workset` tools make the same choice.
Pass `--jobs 1` for a sequential run.

## Mapping a subtree

`dekko map` takes its two positional arguments in `[DIR] [SUBPATH]`
order — `DIR` is the repo root, `SUBPATH` (optional) restricts the map
to a subtree of it:

```sh
dekko map . src        # map only src/, rooted at the repo in cwd
dekko map /path/to/repo src   # same, with an explicit repo root
```

A single positional argument that happens to be a subdirectory of an
*already-mapped* repo — `dekko map src` where `src/` is a subtree of a
repo mapped at its parent — is the one shape that reads ambiguously:
it looks like "re-map just this subtree," but is actually "treat `src`
as a brand-new, independent repo root," which would silently create a
second, unrelated `.dekko/` tree nested inside `src/`. `dekko map`
detects this and refuses (exit 2) with a suggested corrected command,
rather than creating the nested root silently. Pass `--force-new-root`
to map the subdirectory as its own independent root anyway — the
legitimate use case (a vendored subproject deliberately mapped in
isolation, with no git submodule boundary of its own). A subdirectory
that already has its own `.git` (a real git submodule) is never
flagged, since that already marks a distinct, intentional root.

Read commands follow the same rule. Run from a subdirectory of a
mapped repo, or given `--root` pointing into one, they use the repo's
map (paths in the output stay repo-relative) and write nothing in the
subdirectory. MCP tools do the same with their `root` argument. A
directory with its own map or its own `.git` is still its own root,
and `dekko map SUBDIR --force-new-root` is the way to give a
subdirectory a map of its own. A subdirectory with no map above it,
up to the nearest `.git`, still gets a map built where it is.

A `--root` that isn't a directory stops every command with one line,
`dekko: root 'X' does not exist` (or `is not a directory`), and exit 2.

## Excluding files

`--exclude GLOB` (repeatable) skips extra files for `dekko map`,
matched against both the basename and the full relative path:

```sh
dekko map --exclude 'fixtures/*' --exclude '*.generated.py'
```

Every pattern is also persisted to `.dekko/.dekkoignore` (tracked, not
git-ignored), so a bare `dekko map` afterward keeps honoring it without
retyping `--exclude`. That file is directly hand-editable too,
gitignore-style (comments, negation, `**`). The two sources are
additive — a file is skipped if either matches — but use different
matching engines (`--exclude` is plain `fnmatch`; `.dekkoignore` is
gitignore syntax), so an identical pattern can occasionally match a
slightly different set of nested paths depending on which file it's
in; run `dekko map --help` for the details. Skips are reported
separately in the run summary: `excluded` for `--exclude`, `ignored`
for `.dekkoignore`.

`.dekko/.staleignore` sits beside it but is a different list: it only
silences rows of `docs --stale` (see that section) and never excludes
a doc from the map.

## Notes

Anchor a durable, committed note to a symbol — it shows up in
`query symbol` and `context` automatically:

```sh
dekko note add resolver.py:resolve "ambiguous calls are marked, never guessed"
dekko note list resolver.py:resolve
```

## Interpreting `--sites` call-site counts

`query callers`/`query callees --sites` expands each caller/callee
into one row per call site instead of one row per entity, since a
single caller can invoke the target more than once in its own body.
Without `--sites`, both counts agree (one row per caller); with it,
they can legitimately diverge — a caller invoking the target three
times contributes one caller but three call-site rows. This looked
like a truncation bug before both numbers were disclosed together:

```sh
dekko query callers resolve --sites
# (~340 tokens · 15 callers · 19 sites)
```

The footer's `N callers`/`N callees` clause is the distinct-entity
count; the row/omission total (`X of Y sites omitted`, when capped)
is the call-site count. `--json` mirrors this: `meta.related_total`/
`meta.related_label` carry the distinct-entity count, and
`meta.sites_total` (only present under `--sites`) carries the
pre-cap call-site total. If `sites_total` is higher than the number
of `results` entries, that's the same expected divergence, not a sign
rows were dropped — check `meta.related_total`/the omission fields
for whether anything was actually capped.

## Interpreting `dekko unused`

`unused` finds symbols with no *statically resolvable* inbound call — it
cannot see reflective or dynamic-dispatch invocation, so frameworks that
call code by convention or configuration rather than a direct source-level
call are a predictable source of false positives: Gradle/Maven
plugin-action callbacks invoked through reflective wiring, Rust trait
methods invoked only through `format!`/`.into()`/other trait-dispatch
machinery, and similar "called by the framework, not by name" patterns.
This isn't a bug in the detector — it's an inherent limit of static
call-graph analysis — but treat a raw `unused` count as a set of leads to
spot-check, not a list to delete from unread, especially on
framework-heavy or trait-heavy codebases.

`--kinds {callables,types,all}` (default `callables`, matching the above
unchanged) controls which symbol kinds are scanned. `types` restricts the
scan to classes/interfaces/enums/structs/records/traits/type-aliases
(TS/TSX `type X = ...`) and additionally
weighs heritage (`heritage_in` — implemented/extended by something else)
and type-usage (used as a parameter, return or field type elsewhere,
or in TypeScript written anywhere `query type` lists, the same matching
`query type` does) as evidence a type is alive: a called
function's `calls_in`/`referenced_in` entry, which a type-definition
rarely accumulates directly, isn't the only signal that matters for a
type. `all` scans every symbol kind with every evidence source unioned
in, and shows a per-kind subtotal in its header
(`dekko: 8 unused symbols (5 callables, 3 types)`); JSON output always
carries a `"kind_totals"` field alongside `"results"`/`"meta"`. Type-mode
inherits `unused`'s existing blind spots (dynamic dispatch/reflection,
now also for types) plus `query type`'s own disclosed gaps (JSX, and
outside TypeScript, a type written only in a local variable's
annotation or a generic argument). A type's mention of its own name (a
linked-list `next: Node` field, a recursive `type Json = string |
Json[]`) is not evidence it is used. An exported/`pub`
type with zero in-repo implementors or usages (a plausible public library
surface) is still excluded via the same root check every other symbol
kind already gets, not flagged as dead just because `--kinds` widened
the scan.

**C/C++ caveat.** When results include at least one C or C++ symbol,
`unused` prints an extra advisory line after the summary footer (text
mode) or a non-empty `"caveats"` list (JSON mode, `[]` otherwise):
`note: exported/extern "C" symbols may be consumed outside this repo's
call graph — treat top hits on a public C API skeptically`. A C/C++
codebase commonly exports a public ABI (`extern "C"` functions called
from Go/Swift/pip bindings through a compiled `.so`) that no in-repo
call graph can see, so a top hit on a `TF_*`-shaped or similarly
ABI-flavored name deserves more scrutiny than a same-shaped internal
helper. This is advisory only — it does not change which symbols are
reported, and it's gated on the actual results (not just "this repo
has a `.c` file somewhere"), so a repo whose C/C++ files happen to
produce zero unused hits stays silent.

**`--suspect` (off by default).** `unused` trusts inbound call-graph
fan-in as proof a symbol is alive — but that fan-in can itself be a
resolver misattribution: a bare-name call site resolves to *some*
repo-defined symbol whenever exactly one shares that name, with no
arity or receiver-type check (see "Interpreting `dekko ambiguous`"
below). `--suspect` cross-references every symbol `unused` excluded
via direct fan-in against `dekko ambiguous`'s collision list — names
`ambiguous` independently proved collide across 2+ repo-defined
candidates somewhere else in the repo. A hit means the name is a
proven collider *somewhere*, not that this specific symbol's credited
calls are wrong; treat it as a lead worth a `dekko ambiguous --name
<name>` glance, not a verdict. Coverage is inherently partial: a name
colliding with exactly one non-repo builtin/library method and nothing
else repo-wide never produces an `ambiguous` triple, so it never
becomes a suspect either — this closes the loop only for names that
also collide 2+ ways somewhere else in the repo. `--suspect` adds a
`"suspects"` JSON key / text section without changing the existing
unused-list output at all when omitted.

**Dispatch-candidate caveat (always on) and `--dispatch` (off by
default).** The mirror-image case of `--suspect`: a symbol *is*
reported unused, but some call site elsewhere in the repo may reach it
through dynamic dispatch the resolver can't attribute. Two shapes
produce that:

- **An ambiguous call names it.** Its own id is one of the unresolved
  candidates of some ambiguous call site (`MapIndex.ambiguous_in`
  keyed by candidate id, the same table `--suspect`/`dekko ambiguous`
  already read). An abstract base calling its own virtual method
  (`this.method()`/`self.method()`) with 2+ overriding subclasses
  produces this, and so does a receiver call through an interface- or
  trait-typed value: `tool.prompt(...)` where 40 tool objects each
  define `prompt`, whether they are classes or object literals. None
  of the candidates can be picked over the others, so each shows up in
  `unused` with zero direct fan-in even though every one is called.
  This is a same-symbol-id match, not a same-name match, so it's more
  precise than `--suspect` (though a symbol's id can land in
  `ambiguous_in` for a collision unrelated to dispatch; the
  recommended check is correct either way).
- **A guarded-name receiver call uses its name.** The resolver never
  resolves a receiver call to a handful of built-in method names
  (`description`, `parse`, `build`, `map`, `unwrap`, ...), because
  those almost always mean a library method. Such a call goes
  external, never ambiguous, so it can't be a candidate in the table
  above. When 2+ repo symbols define the name and some receiver call
  uses it (`tool.description()`), each definition counts as a
  candidate on this weaker evidence.
- **A property read uses its name.** A getter or an object-literal
  handler is used by being read, not called: `cmd.isHidden`,
  `matchingCommand?.immediate`, `const { immediate } = cmd`. The map
  records those reads (JS/TS/TSX) per reader and name, and a flagged
  symbol whose name is read somewhere is a candidate when 2+
  definitions share the name or when it is itself an object-literal
  member. A read is never an edge and never marks a symbol used:
  property names are far too common for a name match to pick a
  definition (`msg.type` has thousands of reads and one definition).

One shape is not a candidate but a root: an object-literal member
whose literal is a direct argument of a call to a binding imported
from outside the repo (`createReconciler({ hideInstance() {} })` with
`createReconciler` imported from `react-reconciler`, a `marked.use({
renderer: { del() {} } })` extension). That package calls the members;
nothing in the repo ever will. They are spared the same way
`decorated` and `exported` symbols are. The test is the import, not
"the call went external": a literal passed through a receiver the
resolver could not follow (`deps.callModel({...})`,
`Promise.resolve({...})`) is consumed by in-repo code, so its members
stay flagged, where the property-read evidence can still mark them.

The check is cheap, so it runs on every `unused` call. Each candidate
row in the main listing is marked: text rows end with `[dispatch?]`,
JSON rows carry `"dispatch_candidate": true` (the key is absent on
every other row). An advisory count prints the moment any exist,
mirroring the C/C++ ABI caveat's "silent unless relevant" behavior.
When there are 20 or more candidates and they make up at least half
the listing, a warning also prints above the rows:

```
note: 2 of these are unresolved-ambiguous-call or property-read
candidates elsewhere in the repo -- may be reached via polymorphic
dispatch the resolver can't attribute (this.method()/self.method(), or
a receiver call through an interface/trait-typed value like
tool.prompt()) or via a getter/handler read as a property
(cmd.isHidden). They are marked [dispatch?]; run `dekko sanity --unused
<name>` before deleting any of them (--dispatch lists them with the
command).
```

`--dispatch` additionally lists the candidates, one row each with the
exact `dekko sanity --unused <path>:<qualname>:<line>` command to run
before deleting it: the `"dispatch_candidates"` JSON key (each row
names its `"evidence"`, `"ambiguous"`, `"guarded-name"` or
`"property-read"`) or a text section, independent of and composable
with `--suspect`. `dekko sanity --unused` on a property-read candidate
prints the read sites next to its "dekko evidence" line. As with
`--suspect`, this is a lead, not a verdict: cross-check with `dekko
sanity --unused` before deleting any flagged symbol this catches,
especially on interface- and inheritance-heavy codebases.

`--suspect` and `--dispatch` each cap their own section at 20 rows by
default, independent of the main list's 50, so neither section can
steal budget from it. An explicit `--limit N` replaces both defaults:
the main list and each section show up to N rows, so `--dispatch
--limit 2000` lists every candidate on a repo with hundreds. `--budget`
applies to each section on its own, and a truncated section ends with
a `(N of M omitted · raise --limit ...)` footer, the same
`fit_to_budget` footer every other capped dekko output uses. `--json`
carries the true totals as `suspects_meta`/`dispatch_meta`
(`{"returned": N, "total": M}`), however many rows are capped into
`suspects`/`dispatch_candidates`.

## Interpreting `dekko ambiguous`

`ambiguous` aggregates every call site where a bare name matched 2+
repo-wide candidates the call could actually reach, and couldn't be
resolved. "Reach" means the call site's own language, or failing that
its language family (C/C++; Java/Kotlin; JS/TS/TSX; Swift calling C
functions): a Python `print(...)` is never listed against a C++
`print`, and a call whose only namesakes live in other languages is
counted external instead. Tier-2 files (shell, Starlark, Ruby, ...)
follow the same rule, keyed on their grammar. A C/C++ call written
with its full path (`a::b::Name(..)`, or from the root, `::ns::Name(..)`)
only reaches symbols whose qualified name ends with that path (from the
root, whose qualified name *is* that path). So its row lists only the
overloads on that path, and a path that names no repo symbol, or any
`std::` path, is counted external. A call written through one
namespace (`absl::OkStatus()`, `ops::Add(..)`) only reaches symbols
directly inside a namespace of that name, plus the ones a
namespace-scope `using`-declaration there re-exports (`namespace
tensorflow { using tsl::F; }` makes `tensorflow::F()` the `tsl`
function). A call nothing qualifies for is counted external rather
than listed, and several that qualify are the only ones its row lists.
A C/C++ definition's argument count is read with the defaults its
header prototype declares (same qualified name and parameter count),
since a `.cc` definition can't repeat them. When exactly one symbol
qualifies but its parameters don't fit the call's argument count even
with those defaults, the call is counted external. When no prototype
of it was found, so dekko can't know its defaults, the call resolves
the way it did before this rule, except that a target outside the
written namespace is counted external. A one-scope call through a
class (`TensorShape::IsValid()`, which may reach a base class, or
`View<T>::Next()`) or through a name dekko never saw as a namespace (a
namespace alias) resolves as before. A Rust `Type::name(..)` call
only reaches `Type`'s own members, so its row lists only those. That
holds through a turbofish (`Vec::<T>::new()`), a type alias (`type
HashMap<K, V> = FxHashMap<K, V>` makes `HashMap::default()` a call on
`FxHashMap`, external when the repo doesn't define it) and a renaming
`use` (`use text::Buffer as TextBuffer` makes `TextBuffer::new(..)` a
call on `Buffer`). A type with no symbol of its own but with members in
the repo (`String` with the repo's `impl From<X> for String`) lists
those members. A lowercase path through a workspace crate
(`release_channel::init(cx)`, directly or through a `use` of the crate
or one of its modules) keeps the candidates inside that crate's
directory, functions before methods, when it has any. A Rust dot-call
`x.name(..)` row lists only the methods that take `self` and the
written count, when two or more do. Since 1.9.7 a dot-call whose own
file defines a free `name` (which it can't call) resolves to the
repo's one `name` that takes `self`, when there is exactly one and the
receiver isn't one of the caller's typed parameters; with no such
same-file function, or two methods, the call stays as it was. A Rust call
through a `use` rooted at `std`, `core` or `alloc` (`use std::path::
Path; Path::new(..)`) is counted external even when the repo defines a
type of that name. The same goes for a `use` rooted at any crate the
repo's `Cargo.toml` files don't declare (`use windows::core::HSTRING`),
unless its first segment is a module of a repo crate, and for a type
imported from a workspace crate that only re-exports it from outside
(`use collections::BTreeMap`): no repo symbol carries the name and no
`use .. as` in the repo renames anything to it. A repo with no
`Cargo.toml` keeps the older file-name test. One blind spot: a local
variable or parameter named like such an import (`let fs =
FakeFs::new(..)` after `use smol::fs`) is read as the import, so its
calls count external. A Rust call never resolves to a function its shape
or argument count rules out (Rust has no overloads or default
arguments): `x.name(..)` needs a method taking `self` and the written
count, a bare `name(..)` never reaches a method, and
`Type::name(obj, ..)` counts `self` as an argument. The call goes to the
next candidate that fits, or stays ambiguous or external. A Java call
works the same way with its argument count (Java has no default
arguments, and varargs take any count from the fixed minimum): it never
resolves to a method that can't take the count it wrote, and when every
candidate is an overload of one class, the count picks the overload,
unless it is a receiver call by a JDK core-type method name (`add`,
`put`, `size`, `stream`, ...). A Java row lists only the candidates the
call can reach (no `private` method in another file, no package-private
one in another package) and call with its count, when two or more are
left; a call none can answer is counted external. Argument types are not
read, so two one-parameter overloads stay ambiguous, and Kotlin calls
(default and named arguments) are not judged by count. A Java or
Kotlin call written through a package path (`new org.apache.catalina.
ErrorPage()`, `java.util.Collections.emptyList()`, Kotlin
`org.a.C()`) only reaches the type with that package and top-level
type path, and `new Outer.Inner()` only a type whose qualified name
ends `Outer.Inner`; a path no repo type is on is counted external. A
package needs two lowercase segments or a known first one (`java`,
`javax`, `jakarta`, `org`, `com`, `io`, `net`, `kotlin`, ...), so
`foo.Bar.m()` on a local `foo` is left to the ladder, and an ALL_CAPS
segment is read as a constant, not a type. Since 1.8.3 a Java `new
X(..)` or `X::new` that is still ambiguous, with no import of `X` in
the file, takes the one top-level `X` in the file's own package, as
Java does (the package is the directory under the source root, so
`src/test/java/org/x` and `src/main/java/org/x` are one package). Two
`X` in that package, or none, leave it ambiguous. Since 1.9.4 a Java
`new X(..)` or `X::new` (a simple name, not `new Outer.X(..)`) first
names a member type of the enclosing classes, innermost out, as the
compiler does: one the class declares, else one an in-repo supertype
declares (an interface's nested record), else the class itself when it
is called `X`. A class with a supertype outside the repo stops the
search, since that type may declare an `X` dekko can't see, and a
construction inside an anonymous class body is left to the ladder.
Since 1.9.5 a bare Java call `m(..)` names the methods of the nearest
enclosing class that has a method called `m`, declared or inherited
from an in-repo supertype, narrowed by argument count: one fit is the
target, and several make the ambiguous row list only those. A class
with a supertype outside the repo stops the search when it has no
`m` of its own, and so does a name a class has without a symbol for
it (`equals` and `Object`'s other methods, an enum's `values()`, a
record's zero-argument accessor); a call inside an anonymous class
body is left to the ladder. Since 1.9.6 a bare Java call whose pick is
no method of an enclosing class (own or inherited from an in-repo
supertype) and that no import in the file binds is counted external:
Java has no other way to name it, so `getProject()` in a class
extending Gradle's `DefaultTask` is `DefaultTask`'s, not the one
repo class's that happens to declare it. A class whose supertype
clause names an in-repo type that couldn't be read (a Kotlin class,
say) keeps the pick. A
low ambiguous rate
means the call graph is trustworthy as-is; a high one concentrated in
a few files or names means those spots are worth a manual check before
trusting `query callers`/`callees`/`workset`/`impacted_tests` output
there for an impact-analysis decision:

```sh
dekko ambiguous                    # summary: totals + top-N by name + top-N by file
dekko ambiguous --by name          # every colliding name, ranked by occurrence
dekko ambiguous --by file          # every caller file, ranked by ambiguous-site count
dekko ambiguous --name Generate    # drill down: every caller site + full candidate set for one name
```

Counts here are **distinct `(caller, name)` collisions, not physical
call-site counts**: the resolver keys its ambiguous-call accumulator on
`(caller, name)`, not `(caller, name, line)`, so a caller that
references the same colliding name at 3 different lines counts once in
this report — the same granularity `query symbol`'s "+N caller(s)
named 'X' resolved ambiguously" disclosure has, which is why it says
callers, not call sites. `--name` reuses `query`'s own ambiguous-candidate rendering, so a
very-high-cardinality collision (a bare `main`/`New`/`Generate`
matched against dozens of same-named repo-wide candidates) truncates
the same way an unresolved-target error does, rather than dumping every
candidate unconditionally.

**External JVM imports.** A Java or Kotlin file's `import` names a
class by qualified path, and dekko trusts it: a call, `new`, `extends`
or `throws` on a name imported from a package that is not in the repo
(`import java.util.jar.Manifest;` next to a repo `Manifest.java`) is
counted external, not listed as ambiguous among the repo's namesakes
and never resolved to one of them. The other way round, an import of
one of several same-named repo classes resolves to the one it spells
instead of going ambiguous, so `ambiguous --name JSONObject` on a repo
with three shaded copies lists only a copy's own constructor overloads.

**Constructor overloads.** `new X(...)` always resolves to the class
`X`. When `X` declares several constructors, the call's argument count
picks one: an exact declared-count match first, then a unique varargs
or default-argument fit. In Java, a literal argument comes first: an
overload a string, class literal, boolean, plain int, char, `null`,
`new T(..)` or lambda can't be passed to is dropped before the count
decides, so `new SpringApplication(A.class, B.class)` is the
`(Class<?>...)` constructor, not `(ResourceLoader, Class<?>...)`, and
`new ErrorPage(Oops.class, "/500")` is `ErrorPage(Class, String)`.
Overloads nothing visible tells apart (`new
ErrorPage(HttpStatus.NOT_FOUND, "/404")` against
`ErrorPage(HttpStatus, String)` and `ErrorPage(Class, String)`) need
argument types, which dekko doesn't have, so the call shows under
`ambiguous --name X` rather than being credited to one constructor.
The class still gets the edge. `query callers` on one of those
constructors says so: with no caller resolved to it, it prints `(no
caller resolved to this constructor of ErrorPage: <id>)` instead of
"no callers", and a note on stderr counts the callers whose
arguments fit it and another overload, names the other overload, and
gives the command that lists them all (`dekko query callers <class
id>`, with the class's caller count). `--json` adds `overload_ties`
(`callers`, `class`, `class_callers`, `siblings`) next to
`ambiguous_in`, which stays the total. A call whose name could also
mean an unrelated symbol is not a tie; it keeps the plain "resolved
ambiguously — not counted here" note, counted separately. `query
symbol` and `context` split the two the same way.

A Java constructor reference, `X::new` (also `X<T>::new` and
`Outer.X::new`), is a reference, not a call, since 1.8.2: the
constructor runs when the functional interface it is passed to is
invoked, and that interface picks the overload. `query callers X`
lists the line under "referenced (not called)", and so does `query
callers` on `X`'s constructor when it is the only one the line can
reach (a record's included). An array constructor (`X[]::new`) and a
package-qualified one (`a.b.X::new`) are not recorded. Like `Foo::bar`,
it is not followed by `affected`, which walks calls.

In C++, `new X(...)`, `std::make_unique<X>(...)`/`make_shared` (and
the `absl::` spellings) and a temporary `X(...)` all count as
constructing `X`, and `query callers` on the class lists them. The
constructors are found wherever they're defined, so out-of-line
`X::X(...)` definitions in a `.cc` are credited too. A definition
outside the class body doesn't show the default arguments its header
declaration gives, so any argument count up to its parameter count fits
it. A stack declaration `X x(args);` isn't counted yet: without type
information it reads the same as a function declaration. A
namespace-qualified construction (`absl::Status()`) never reaches an
in-repo type outside that namespace. One reached through a `using`
alias (`ops::NodeOut` for `NodeBuilder::NodeOut`) is left unresolved
too. `= delete` functions aren't symbols, since nothing can call them.

**Standing high-ambiguous-rate flag.** A repo whose repo-wide
ambiguous rate is **30% or higher** doesn't stay silent until you think
to run this command — that threshold (`ambiguous.HIGH_AMBIGUOUS_RATE`,
calibrated against a 7-repo eval spread ranging from 0% to 57%) is
surfaced proactively in three places so an agent can't accidentally
trust `query callers`/`workset` fan-in numbers without knowing a large,
invisible slice of the call graph never became a resolved edge at all:

- `dekko summary` / `dekko orient` (and the `summary` MCP tool/
  resource, which render the same digest) print a `note: this repo's
  call resolution is N% ambiguous (M sites) — treat query
  callers/workset fan-in counts as a floor, not exact; run \`dekko
  ambiguous --by name\` to see what's colliding.` line right after the
  coverage note.
- The `session-start` hook (see `docs/claude-code.md`) injects the same
  line into its preamble on every session where the hook is installed —
  the one channel here that's genuinely proactive rather than
  pull-based.
- `dekko doctor` reports an `ambiguous-rate` finding: `ok` below the
  threshold, an `advisory` status at/above it (`fix: dekko ambiguous
  --by name`), or `unknown` when the map predates this field (rerun
  `dekko map` to pick it up — the rate is stamped into `provenance` at
  map-write time so `doctor` stays fast, no full `map.json` parse).

## Interpreting `dekko deps`

`deps` reports the **module-level dependency graph**: which files
import which files, resolved from every extracted `import`/`use`/
`#include` statement's raw source string to the in-repo file it
actually names (or left external when it names a stdlib/third-party
source, or dekko can't confidently place it). This is a distinct
question from the call-graph views `export --granularity file`/
`--granularity symbol` already answer ("which files call into which
files" — a runtime
question) — the two usually roughly agree but can diverge: a file
can import a module purely for a type annotation or a side effect
(`import "./polyfill"`) with zero calls ever crossing that edge:

```sh
dekko deps                           # summary: file/edge counts, cycle count, top-N most-depended-on
dekko deps src/app.py                # this file's resolved imports/importers + external sources
dekko deps --file src/app.py         # same as above -- explicit/scriptable spelling of FILE
dekko deps --cycles                  # every detected circular-import cluster, one block per cycle
dekko deps --top 20                  # widen the most-depended-on ranking in the default summary
dekko deps --export mermaid          # emit the module graph via `export`'s existing renderers
dekko deps --export dot --output deps.dot
```

An import the resolver couldn't tie to a file is listed under
`unresolved` when its source names this repo's own files (a relative
`./types/message.js` whose target is missing, or a root-relative
`src/...` path) and under `external` otherwise (`zod`, `crypto`); the
summary line counts both.

`dekko deps FILE` and `dekko deps --file FILE` are equivalent — the
bare positional is a convenience alias for interactive use, `--file`
remains the explicit spelling for scripts. `FILE`/`--file`,
`--cycles`, and `--export` are mutually exclusive — give at most one,
the same "one, not several" rule `ambiguous`'s `--by`/`--name` already
follows.

**Static imports only.** `deps` resolves imports that are declared
statically. A file that wires its dependencies up at *runtime* —
Python's `importlib.import_module`/`__import__`/`LazyLoader`,
JS/TS dynamic `import()`, Rust's `include!`, Java's
`Class.forName`/`ServiceLoader` — genuinely resolves to zero edges,
which is accurate but easy to misread as "this file depends on
nothing." So when `--file` finds such a construct in the file's own
source, it says so: text prints a `note:` naming each construct and
its occurrence count, and `--json` adds `dynamic_imports` (a
`{construct, occurrences}` list) plus `dynamic_import_note`. This is
a disclosure, not resolution — dekko still does not follow those
edges, it just stops presenting an incomplete zero as a confident
one. The note appears only when such a construct is actually present,
never on every zero.

**Languages `deps` never resolves imports for** (Go today) get a
second, independent disclosure. The bare `dekko deps` summary already
carries a coverage note (since 0.43.53) when the repo-wide edge count
is zero and that gap would actually explain it. `dekko deps --file` on
one such file goes further and always explains itself: a `note:` on
stderr (`import_scope_note` in `--json`) says the file's language
isn't import-resolved by design, so entries listed under `external`
may in fact be this repo's own packages, and `imported by` is always
empty for that language — not "nothing depends on this file," which
isn't a claim dekko can make there.

**A JS/TS re-export is a dependency.** `export { X } from "./x"`,
`export * from "./x"` and `export * as ns from "./x"` make the file
depend on `./x` exactly as an import does, so a barrel file has an
edge to every file it re-exports (carrying the exported name, or `*`
for a star), and a re-export of a package is listed under `external`.
A barrel that re-exports a file which imports back from the barrel is
a real import cycle and is reported as one: on a monorepo whose
packages each have an `index.ts`, expect `--cycles` to show fewer,
larger clusters than it did before 1.6.3, when barrels had no
outgoing edges at all.

Cycle detection groups files into strongly-connected components
(Tarjan's SCC): a reported cycle is every file mutually reachable from
every other file in that group via resolved imports, not necessarily
a single walked chain — a group of 2+ files means those files can't be
split apart without addressing the cycle first. Each multi-file
cluster prints its members (comma-separated, no order implied), one
`shortest loop:` chain in which every `->` is a verified direct import
(the only arrows on the page), and its internal import edges when there
are at most 12, or a count plus the number of two-file loops inside it
otherwise. Before 0.43.73 the member list itself was joined with arrows,
which read as an import path and usually wasn't one. `--json` adds
`internal_edges`, `shortest_loop`, `two_file_loops`, and (under the
same cap) `edges` next to the unchanged `files`/`self_import`. A file
that imports itself (a re-export pattern gone wrong, or simply unusual
code) is
reported as its own distinct 1-file cycle, labeled `(self-import)`,
never merged into a real multi-file group's count. On Rust repos
specifically, an inline submodule referencing an earlier item in the
same file (`mod tests { use crate::Foo; }`, or any non-test inline
`mod` doing the same) also shows up as `(self-import)` — this is
ordinary, extremely common Rust, not a re-export smell; the label
means "this file's own `use` graph has a cycle," which for Rust's
per-file-module convention is frequently harmless rather than a sign
of anything to fix.

**Per-language resolution coverage** — a source string is matched
against the repo's real file layout, not guessed when more than one
file could plausibly be meant:

- **Python**: relative imports (leading dots) resolve against the
  importing file's own directory; absolute imports resolve against the
  repo's real package layout (a directory with its own `__init__.py`),
  found by package name regardless of whether it sits at the repo root
  or nested under `src/`. A dotted import's last segment is tried both
  as a submodule file and, when no such file exists, as a symbol
  defined in the parent module — real Python import semantics have no
  actual ambiguity here once the submodule file is checked for.
- **JavaScript/TypeScript/TSX**: `./`/`../`-prefixed sources resolve
  relative to the importing file, trying `.ts`/`.tsx`/`.js`/`.jsx` and
  `index.*` in turn. Bare specifiers (`"react"`, `"lodash"`) are
  external by construction; a `tsconfig.json` path-alias/`baseUrl`
  absolute import is not resolved (out of scope — would need
  `tsconfig.json` parsing).
- **Rust**: `crate::`/`self::`/`super::` paths resolve against a
  best-effort crate-root/module-tree walk (the nearest ancestor
  directory with `lib.rs`/`main.rs`, absent any `Cargo.toml` parsing).
  A bare crate name (`use serde::Deserialize`) is external.
- **Java/Kotlin**: `import com.foo.Bar;` maps mechanically to
  `.../com/foo/Bar.java`, searched against the repo regardless of
  whether sources sit at the repo root or nested under a Maven/Gradle
  module directory — confirmed against `spring-boot`'s real
  multi-module layout. Any `src/<sourceSet>/java*` or
  `src/<sourceSet>/kotlin*` directory is a source root (`main`, `test`,
  Gradle's `intTest`, `dockerTest`, `testFixtures`, a `json-shade` or
  `javaTemplates` set alike), and a file under no such root is matched
  by the trailing segments of its path. A qualified import is matched
  as a path, never by simple name: `import java.util.jar.Manifest;`
  stays external even when the repo has a `Manifest.java` of its own,
  and an import of one of several same-named repo classes names
  exactly the one whose package it spells. A static import
  (`import static a.b.Checks.check;`) and a nested-class import
  (`import a.b.Outer.Inner;`) reach the declaring file; a Kotlin
  top-level function or property is reached through its package.
- **C/C++**: `#include` resolves by filename search (no
  package-qualified path the way Java's `import` has); two headers
  sharing a basename in different directories are left external rather
  than guessed. Quoted (`"local.h"`) and angle-bracket (`<system.h>`)
  forms are **not** distinguished — that information doesn't survive
  extraction — so this is a filename search for both forms alike, not
  the "angle brackets are always external" shortcut a compiler gets;
  in practice a system header only resolves in error if the repo
  happens to have its own same-named file, which the basename-
  uniqueness check above already guards against for the common case.
- **Go**: not resolved. Go's import paths need the module's own
  declared prefix (`go.mod`), which dekko does not parse — every Go
  import is reported external rather than guessed from a bare
  directory-name match. A documented limitation, not a silent gap:
  `dekko deps` on a Go-heavy repo will show every Go file as
  external-only rather than a misleadingly sparse (but wrong) graph.

`dekko deps` is **CLI-only** (no MCP tool) — a repo-architecture report
for refactor/circular-import planning, not a per-turn lookup an agent
reaches for mid-edit, the same call `stats`/`unused` already make.

## Interpreting `dekko query throws`/`catches`

`throws`/`catches` trace exception/error flow: what can calling a
function raise, and who catches a given exception type. This is a
**scoped pilot, not a general feature** — exception handling isn't a
uniform language feature, so coverage is deliberately narrower than
every other `query` action:

- **Python, Java, C++**: full support. `throws` reads `raise`/`throw`
  sites; Java additionally reads a method's own declared `throws
  IOException` checked-exception clause as an independent signal (a
  method that only propagates a caught exception, with no `throw`
  statement of its own, still shows up). `catches` reads `except`/
  `catch` clauses, typed or catch-all.
- **JS/TS**: `throws` works fully (`throw` sites are ordinary syntax).
  `catches` is a **weak signal** — JS/TS never type-discriminate a
  caught value at the syntax level, so every plain JS `catch` and
  every untyped TS `catch (e)` extracts as a catch-all that matches
  any query; only a rare `catch (e: SomeType)` TS annotation is a real
  typed match. `dekko query catches` always prints this caveat in its
  own output (not just here), so a near-empty result on a JS/TS-heavy
  repo isn't mistaken for "nothing catches this."
- **Kotlin: not covered yet.** `throws` says so in its output.
- **Rust, Go, C: not supported, permanently** — not a coverage gap
  waiting on a future pass. Rust's `Result<T, E>`/`?` propagation and
  Go's returned-`error`-value convention are type-inference questions,
  not syntax a tree-sitter query can point at; C has no exception
  concept to extract at all. `throws`/`catches` against a Rust/Go/C
  file report nothing, the same as if the file weren't parsed for this
  feature at all — and unlike a silent gap, both commands now disclose
  this directly in their own output rather than only here: `throws`
  against a Rust/Go/C target prints a distinct "not tracked for
  `<language>`" message (and `--json` sets `"language_supported":
  false`) instead of the generic empty-result text; `catches` prints a
  `note:` line (and `--json` adds a `language_coverage` object) whenever
  the repo has any Rust/Go/C files, giving the excluded/total file
  count so a partial-coverage repo doesn't read as "nothing catches
  this."

```sh
dekko query throws load_config              # what load_config's own body raises (one level)
dekko query throws load_config --transitive # + everything its callees raise, up to --depth hops
dekko query throws load_config --transitive --depth 4  # widen the walk (default depth: 2)
dekko query catches ConfigError             # every catch clause that would handle ConfigError
```

`throws <symbol>` (a function/method target, resolved the same way
`callers`/`callees` resolve one) defaults to one level — only the
target's own raise/throw sites (plus, for Java, its own declared
`throws` clause). `--transitive` walks the call graph outward instead,
unioning every throw found along the way, up to `--depth` hops
(default 2) — call-graph reachability can be very deep, and "everything
this function's entire call tree might raise" degrades toward "every
exception type in the repo" on a well-connected codebase, so the walk
is hard-capped rather than unbounded. Hitting the cap with callees
still unwalked prints a `note:` disclosing the truncation rather than
silently under-reporting — raise `--depth` to widen. Output always
states how many throw sites are repo-defined vs. external (`N throw
site(s): M repo-defined, K external`) since the overwhelming majority
of real raised types are stdlib/third-party (`ValueError`,
`IOException`, `std::runtime_error`) — this is expected, not a sign
the feature isn't working. A bare re-raise (Python bare `raise`, C++
bare `throw;`) can't be resolved to a specific type — its actual type
depends on the enclosing handler, a data-flow fact this pass doesn't
track — so it's counted separately and disclosed (`note: N re-raise
site(s) omitted`), never silently dropped or miscounted as "no throw."

`catches <type-name>` (a bare raised-type name, like `ConfigError` or
`ValueError` — not a resolved symbol lookup, since the common case is
a stdlib/third-party type never extracted as a repo symbol at all)
scans every catch clause repo-wide and reports every one that would
handle that type: an exact name match, or a catch-all (which always
matches, regardless of type). **This is exact-name matching only** —
catching a *superclass* of the queried type (`except Exception:`
catching a raised `ConfigError` that extends `Exception`) is **not**
detected as a match in this version; a real, disclosed precision gap,
not an assumed-away one. **Default sort puts exact matches ahead of
catch-alls** — always on, no flag needed — so a real typed match (rare
on a JS/TS-heavy repo per the caveat above) always ranks before the
catch-all noise instead of being interleaved with it by path
alphabetization; within each group, rows still sort by path/line/
caller. This matters most when `--limit`/`--budget` truncates: the
higher-signal exact matches are now what survives the cap.

`query` has two independent caps: `--limit` (rows, default 50) and
`--budget` (estimated tokens). Passing `--budget N` **without**
`--limit` lets the budget govern alone, so `query callers X --budget
20000` returns every row that fits rather than stopping at 50. An
explicit `--limit` is always honored. The footer names whichever cap
actually cut the output (`raise --limit` / `raise --budget`). `outline`
follows the same rule with its own 200-row default.

`--budget 0` means no cap, on every command and MCP tool that takes a
budget. It's the way to get a whole result from the commands that are
budgeted by default (`affected`, `workset`, `search`, `summary`,
`orient`, and `docs --stale` text), and like any explicit budget it also lifts the default row
limit and, on `affected`/`workset`, the runner line's 20-path cap. For the lean map, whose cap never goes away, `0` means the
default size-scaled cap. A negative budget is a usage error.

Row counts (`--limit`, `--top`, `--hops`, `--packs`) take `0` or more.
`--limit 0` is the counts-only call: the header and a `N of N omitted`
footer, no rows. `trace --max-paths` takes 1 or more. A negative
count is a usage error, and the MCP tools reject the same values (plus
`true`, fractions and lists) with an error that names the argument.

Token counts depend on the output mode. The text footer's `(~N
tokens)` estimates the text you're reading. Under `--json`,
`meta.tokens` (and what `--budget` caps) estimates the result rows
serialized as compact JSON, keys and quotes included, so the same
query reports more: 1.5x to 2.5x the text figure is typical (`query
callers --sites` measured 192 vs. 79). Neither number is the size of
the printed `--json` document, which adds indentation and the
envelope. Quote the figure for the mode an agent actually consumes.

`query file` (and `query cohesion`) on a mapped file with nothing to
list exits 0 and says why on stderr: `mapped, no symbols` for a
docstring-only or declaration-only file, or `only test code (N symbols
hidden by --no-tests)`. `--json` returns `symbols: []`, plus
`hidden_test_symbols` in the second case. Exit 3 is reserved for a
path the map doesn't hold at all.

A budget can only drop whole rows, and always keeps at least one, so
it is a promise only while rows are small. Labels that could grow
without bound (an external callee text is the whole receiver
expression, arguments included, so a fluent builder chain can run to
100K+ characters) are elided in the middle at 120 characters,
`head…[+N chars]…tail`, keeping the receiver and the method; `--json`
marks such an entry `callee_truncated: true` and the full text stays
in `map.json`. If a single row ever exceeds the budget on its own, the
footer says so (`over --budget N: first row alone exceeds it`) rather
than reporting the overrun as if it were fine. Generated `map/` pages
cap inline `calls`/`called by` link lists at 25 with a pointer to the
`dekko query` that lists the rest.

**`--lang <language>` scopes `throws`/`catches` to one language** —
cuts cross-language noise on a multi-language repo, e.g. a 99%-Java
repo carrying a handful of vendored JS files whose untyped catch-alls
(see the JS/TS weak-signal caveat above) would otherwise dominate a
`catches` result for a Java-only exception type:

```sh
dekko query catches ConfigurationPropertiesBindException --lang java
dekko query throws handleRequest --transitive --lang java
```

For `throws`/`catches`, `--lang` must be a language they extract
data for (currently `cpp`, `java`, `javascript`, `python`, `tsx`,
`typescript`, derived from the language registry, so it stays in sync
with coverage automatically); any other value (`rust`, `go`, ...)
exits 2 with that list rather than producing an always-empty result. For `catches`, filtering is by
each catch clause's own file language; the excluded count and its
per-language breakdown are disclosed (`note: --lang java filter
applied — 30 catch clause(s) in another language excluded (28
javascript, 2 typescript)`; `--json` adds `lang_filter`/
`lang_filtered_out`). For `throws`, one-level filtering is by the
target symbol's own language — a `--lang` that disagrees with the
target's language necessarily empties the result, and a distinct
`note:` calls this out as a filter mismatch rather than reading like
"target throws nothing"; `--transitive` filtering additionally applies
to whatever the call-graph walk reaches, with the same excluded-count
disclosure as `catches`.

`throws`/`catches` are **CLI-only** (no MCP tool) — given the scoped-
pilot framing and the JS/TS caveat above, this doesn't yet clear the
bar `get_callers`/`find_type_usages` cleared for always-loaded MCP
schema rent; revisit once real usage confirms the signal is worth it.

## Interpreting `dekko query env`

`env` finds statically-known environment-variable **read** call sites
— "where is `DATABASE_URL` read" — across a small, hand-curated
allowlist of known `getenv`-shaped call idioms per language: Python's
`os.getenv(...)`/`os.environ.get(...)`/`os.environ[...]`, JS/TS's
`process.env.X`/`process.env["X"]`, Java's `System.getenv(...)`,
Rust's `std::env::var(...)`/`env::var(...)`/their `_os` variants, Go's
`os.Getenv(...)`/`os.LookupEnv(...)`, C/C++'s bare `getenv(...)`, and
Kotlin's `System.getenv(...)`.
All Tier-1 languages are covered (unlike `throws`/`catches`, there's
no Rust/Go/C exclusion here — an env-var read is just a call/member
expression, not a language feature some languages structurally lack).

This is a **detector, not a resolver** — it is explicitly **not**:

- A general string-literal search (`search` already covers free-text
  lookups, imperfectly; this doesn't replace or extend that).
- Assignment/data-flow tracking. "Where does the value read from
  `DATABASE_URL` end up, and does anything override it" is out of
  scope — only the read call site itself is indexed.
- Config-*file* tracing (YAML/JSON/TOML/`.env` key lookups) — scoped
  to in-source `getenv`-shaped call expressions only.

```sh
dekko query env DATABASE_URL   # every read site for this exact env-var name
dekko query env --list         # every distinct env-var name read anywhere, with read-site counts
```

`env <NAME>` is an **exact-match** lookup (no loose/token matching,
and no case-folding — `PORT` and `port` are genuinely different keys,
matching how environment variables actually behave on POSIX systems).
`--list` is the aggregate view: every distinct key read anywhere,
ranked by read-site count descending. `TARGET` may be omitted only
with `--list`; every other action still requires it.

Only a **literal string** key argument produces a match —
`os.getenv(some_var)` (a variable) and `os.getenv(f"APP_{suffix}")`
(an f-string/template-literal key) are correctly invisible here, not
a bug: a dynamically-constructed key name is genuinely unknowable
without running the code, so no attempt is made to guess it. A
default-value second argument, when present (`os.getenv("PORT",
"8080")`), is never captured or shown — only the key matters for this
command's question. The same key read via two different call idioms
in one file (`os.getenv("PORT")` in one function, `os.environ["PORT"]`
in another) correctly surfaces as two distinct rows, so an agent can
see the idiom difference without a second lookup.

`env` is **CLI-only** (no MCP tool) — an even narrower, single-purpose
scope than `throws`/`catches`'s own CLI-only pilot; revisit if a
recurring "which env vars does this service read" need surfaces for
an MCP-only agent session.

## Interpreting `dekko communities`

`summary` groups files by directory. Real subsystems often don't
follow the folders: a feature can live half in `core/` and half in
`api/`. `communities` groups files by how much they use each other
instead, so those subsystems show up.

```sh
dekko communities                    # every community, largest first
dekko communities src/app/server.py  # one file: its community and links
dekko communities src/app/server.py::Server.start  # a symbol works too (its file)
dekko communities --tests            # put test files back in
dekko communities --json
```

`dekko map` builds a file graph and stores the grouping in `map.json`.
Two files are linked by every call and reference between them (one per
call site), one per import, and one per `extends`/`implements` clause.
The grouping is Louvain modularity clustering, run the same way every
time, so the same map always gives the same communities. Labels,
cohesion and bridges are worked out when you ask, from the edges the
map already has.

Each community row shows:

- **a label.** The folder holding most of its files, as deep as a
  majority goes (`app/core`). When no folder has a majority, two
  folders that hold half the files between them get both names
  (`core + api`), as long as the second has at least half as many as
  the first. One folder with twice the files of any other gets its
  name alone. When the files scatter, it's the last majority
  folder plus its hub: the busiest of the three `top:` files inside
  it (`app (server.py)`), or the first `top:` file written as a path
  when none is (`utils (bootstrap/state.ts)`). When one file carries
  half the link weight inside a community and sits outside the
  folders the label names, the label adds it (`markdown + slug
  (./main.go)`). Folders every label starts with, like `src/myapp/`,
  are left off. A folder deeper than five levels keeps its first two
  and its last (`core/spring-boot/…/context`). When two labels name the same folder (`analysis` and
  `analysis + render`), each gets its hub added so you can tell them
  apart.
- **files and symbols**, the three files with the most weight inside
  it (`top:`), and the three symbols the most other files call or
  reference (`key:`). A helper only its own file calls doesn't make
  that list, however busy it is.
- **cohesion**: the share of its link weight that stays inside it.
  1.00 means nothing outside touches it.
- **`spans:`** the folders its files sit in, with file counts, when
  three or more hold two files or more. When one folder holds them
  all, the counts start below it (`spans in crates: project 36,
  migrator 28, ...`); `.` counts files directly in that folder. A big
  community with a long `spans:` line and low cohesion is held
  together by shared helpers, not by one subsystem: the cross-cutting
  grouping `summary` can't show. `--json` gives the folders as
  `spans`, the folder they sit below as `spans_in`, and the counts as
  `span_files`.

After the rows come the five heaviest **bridges** (pairs of
communities and the two files on each side that carry most of the
traffic between them) and the **directory mismatches**: folders whose
files land in three or more communities. Files with no link to any
other file are counted on the header line (`unconnected`), and groups
under three files are folded into `small groups`. Both still answer
`dekko communities <file>`: a file in a folded group reads `is in no
listed community (small group with a.md)`, naming the other files in
its group, and a file with no links reads `(unconnected)`.

On a big repo built around one shared framework, don't trust the
biggest communities to be subsystems. Files that lean on the same
framework file end up together whatever they do: in zed, the largest
community is 443 files from 123 crates, gathered around gpui's
`app.rs`. A `spans:` line and low cohesion give these away. Look for
the subsystems in the smaller communities with high cohesion.

Tests are left out unless you pass `--tests`. That's the opposite of
most commands (which have `--no-tests`), on purpose: shared test
helpers call into every subsystem and would glue them into one big
community. `--budget` (default 5000 tokens) sheds the mismatches first,
then the bridges, then communities from the bottom. The footer's
omitted count includes the bridges and mismatches sections. `--limit
N` lists the first N. `--json` ignores `--budget` and `--limit` and
lists every member file. A map from before communities existed says so and asks
for `dekko map`.

`summary` (and the `summary` MCP tool) lists the eight largest
communities with their label, size and cohesion. `export --granularity
file` draws each community as a Mermaid subgraph or a DOT cluster, and
`export --format html` shows a file's community and lets you filter by
it. MAP.md doesn't show communities: they can shift when the code
changes, and MAP.md is often committed.

## Interpreting `dekko query cohesion`

`cohesion` answers "if I split this file, which symbols go together?"
It clusters a file's symbols with the same Louvain algorithm
`communities` uses, over calls and references that start and end in
that file.

```sh
dekko query cohesion src/app/big_module.py         # groups, largest first
dekko query cohesion src/app/big_module.py --json
```

`FILE` is matched the same way as `query file`: exact repo-relative
path, or any unambiguous trailing path suffix. Every command that
takes a file, folder or doc path also accepts an absolute path inside
the repo, tidies `//`, `/./` and `a/../`, and reads `./x` and `../x`
from the working directory when that is inside the repo, as a shell
would. A path outside the repo is never looked up: the miss says
`outside the repository at <root>` whether or not it exists, and a
symlink that leads out of the repo gets a plain miss. Symbols with no call or
reference to anything else in the file are listed separately as
`isolated`. Two tight groups joined by a single call come out as two
groups. Every run prints this note, in text and JSON, and no
`--budget` or `--limit` drops it:

> note: groups come from this file's own calls and references only;
> calls from other files and shared state don't count, so treat a
> split as a hint, not a verdict.

It's a hint because a file's own calls are a thin signal. Two
functions that never call each other but always change together (they
share a data structure, or the same callers use both) still land in
different groups. The JSON keeps the `components` key it has always
had.

`cohesion` is CLI-only (no MCP tool). It's a refactor-planning aid,
not something an agent needs mid-task, so it isn't worth a schema in
every session.

## Docs and the code they name

`dekko map` reads the repo's Markdown (`.md`, `.mdx`) and
reStructuredText (`.rst`) files along with its code. Each heading
starts a section. dekko pulls the code references out of every section
and matches them against the map. It never guesses from prose: a name
only counts inside inline code or a code block, so a word like "run"
or "load" in a sentence never turns into a link. Docs follow the same
`--exclude`, `.dekkoignore`, vendored-dir and size rules as code, and
dekko's own `.dekko/` pages are skipped. A doc the size cap drops is
counted under `skipped: too large` with the code, and `outline` on it
says so. `query file` on a doc points at `outline` and `query refs`,
which read docs.

```sh
dekko query docs MapIndex            # which sections name this symbol
dekko query docs src/app/walker.py   # ...this file, or anything defined in it
dekko query docs src/app/            # ...any file under this folder
dekko query docs docs/guides/        # ...and, for docs in it, the sections outside it that link in
dekko query docs docs/guide.md#setup # the sections of other docs that link to this heading
dekko query refs README.md           # every code reference in a doc, by section
dekko query refs README.md#install   # ...one section, by heading text or GitHub anchor
dekko docs --stale                   # references that point at nothing now
```

A `#heading` matches the heading text, its explicit `{#id}`, its
GitHub anchor, or either of those after a leading emoji or symbol, so
`#license` finds `📜 License` and `#quick-start` finds `🚀 Quick
Start`. A heading that matches nothing lists the doc's headings. A
name with no extension that matches no symbol but is a doc's file name
(`query docs CONTRIBUTING`) points at that doc, and one that is a
heading's text (`query docs "Quick Start"`) names the `doc#heading` to
ask for. A bare name is a symbol first; when no symbol has it and it
is a folder (`query docs src`), it answers as `src/`, and when a
symbol does, the reply adds `also a folder: src/`.

On a folder, `query docs` lists the sections that name a file under
it, then the sections of docs outside the folder that link to a doc
under it, each with the docs it links to; a header line counts those.
Links between docs inside the folder are its own structure and are
left out. `--json` puts the link rows under `linked_from`.

`query symbol`, `callers`, `callees` (and `trace`, `workset`,
`context`) on an indexed doc path say it is a doc and name `query
refs` and `query docs`, rather than listing unrelated symbols; exit 3.

Every match has a tier:

| Tier | What matched |
|---|---|
| `EXTRACTED` | A path that exists. A `path:LINE` reference (it points at the innermost symbol holding that line). A qualified name (`MapIndex.without_tests`, `tsl::Status`) or dotted module path (`dekko.analysis.trace`, or `slug.Generate` for a Go package's folder) with exactly one home. A member of a type whose namesakes elsewhere can't inherit it (they have no supertype and don't define it). A symbol id as dekko prints it (`src/app/walker.py::Walker.scan`, `#2` for an overload). A field of a known type. |
| `INFERRED` | A bare name in inline code (`generateBones`) with one home, at least 4 characters long and not a common builtin. A plain lowercase word (`provider`), a standard type name (`Result`), a member whose name isn't compound (`tab_size`, not `addListeners`) or a non-exported variable binds only in a section that also names its file, and there it picks the home in that file. A file name with no folder (`walker.py`) that only one file has. A member of a type named in two places that could both hold it. A dotted Python name that starts at a package nested in another package (`keras.utils` for `tensorflow/python/keras/utils`), since a separately installed project can share that import name. |
| `AMBIGUOUS` | 2 to 5 possible homes. dekko lists them and picks none (`query refs` names two and counts the rest; `--json` has all). A name with more than 5 is dropped as noise. |

`query docs` lists `EXTRACTED` sections first, then `INFERRED`, then
`AMBIGUOUS`, with changelogs last and docs under a hidden folder
(`.github/`, `.agents/`) after the rest of their tier. Each row lists
only the references at its own tier. `query symbol` (and the MCP
`query_symbol` tool) adds a `docs:` line with the top three sections,
and `context` and `workset` packs carry the top two. Those lines skip
`AMBIGUOUS` sections, which `query docs` still lists, and mark an
`INFERRED` section with `(inferred)`. Those are the
first rows a tight `--budget` drops. Over MCP, `query_symbol` on a doc
path answers as `query refs`, `find_usages` on one as `query docs`, and
`get_context_pack` on one gives both plus the doc's own doc links.

Editing a doc makes the map stale, the same as editing code, so the
next read command rebuilds it and doc answers never lag behind the
docs.

### `dekko docs --stale`

`--stale` lists doc references that have rotted:

- `missing`: a link, or a path in inline code, names a file that isn't
  there. A path in inline code only counts when its folder already
  holds files of the same type, which is what a renamed or deleted
  file leaves behind. A link counts when its folder exists.
- `past end of file`: a `path:LINE` reference past the file's last
  line.
- `no such member`: inline code names a member that an in-repo type
  doesn't have (`Widget.lod` when `Widget` has no `lod`).
- `moved: now path:LINE`: a line link whose text names a symbol
  (`[Widget.build](src/widget.py#L8)`) that isn't at that line any
  more.
- `missing` also covers links to other docs: a doc path, a site route
  or a wikilink that reaches no doc (see "Links between docs" below).
- `no such heading`: a link reaches a doc, but no heading in it has
  that `#anchor`.

Paths in prose or code blocks and bare names never count as stale. An
unknown bare name is as likely to belong to a library as to be a
removed function. Changelogs and release notes (`CHANGELOG*`,
`RELEASE*`, `HISTORY*` and similar, or anything under a folder named
that way, such as `Release notes/`) cite old paths on purpose, so they
are skipped unless you pass `--all`. Pass paths to check only some
docs: `dekko docs --stale docs/`. A path is read as `outline` reads
one (absolute, `./`, doubled slashes); a path outside the repository,
or one with no indexed doc at or under it, exits 3, so a typo in a CI
gate fails instead of passing on zero docs.

The first line counts what was found:

```
dekko: 32 stale references in 14 of 274 docs (24 missing, 8 no such heading)
```

A clean run prints `dekko: no stale references in 274 docs`. The rows
follow, grouped under each doc's path, and a footer gives the token
estimate and how many rows a cap left out. Text output is capped at
about 5,000 tokens by default; the footer then says `raise --budget`.

- `--budget TOKENS` sets the cap; `--budget 0` lists every row.
- `--limit N` lists at most N references; `--limit 0` prints only the
  header and footer.
- `--kind KIND[,KIND...]` keeps only some reasons: `missing`,
  `no-heading`, `no-member`, `past-end`, `moved` (or `heading`,
  `anchor` and `member`, as the rows say them). The header, JSON and
  exit code then describe only those, so `docs --stale --kind missing`
  gates CI on broken paths alone.

`--json` is never capped unless you pass `--limit` or `--budget`, so a
script sees every row. It prints `stale` (one object per row: `path`,
`line`, `heading`, `text`, `why`, `now`), `count` (every row in scope,
even when `stale` is capped), `docs` (how many docs were checked),
`by_kind`, `changelogs` (rows skipped in release notes), `silenced`
(rows the silence list hid, below) and `meta` (the usual `returned`, `total` and `truncated_by`).

#### Silencing intentional rows

Some stale rows are on purpose: a plan that names files it will
create, an authoring template, a link-syntax demo. List them in
`.dekko/.staleignore`, which you write by hand. It uses gitignore
syntax (comments, `**`, a trailing `/` for a folder, `!` to
re-include, a glob with no `/` matches a name at any depth), and each
glob is matched against two things:

- the doc's path, the line a row prints under (`docs/*-plan.md`,
  `docs/.doc-examples/`);
- the reference's target as printed, without its `#anchor`
  (`chapterXX.md`, `first-edition/`, `Example`). A glob with a folder
  in it only matches a target written from the repo root.

```
# .dekko/.staleignore
docs/.doc-examples/
docs/.conventions/
docs/*-plan.md
```

Silenced rows leave the header, the listing, `count` and the exit
code, so a repo whose only rows are silenced exits 0. stderr says how
many (`dekko: note: 21 silenced by .dekko/.staleignore (--all shows
them)`), and `--all` lists them again with the changelogs. A glob that
matches no stale row anywhere in the map (a typo, or a doc that got
fixed) is named on stderr: `dekko: note: .dekko/.staleignore: silences
nothing: docs/.doc-exmples/`. A line the gitignore syntax can't parse
makes `docs --stale` exit 2, since a silence list it can't read must
not turn into a pass or a false failure.

The file is read on every run and never makes the map stale. A new
`.dekko/` lets git track it; in a checkout whose `.dekko/` is older,
run `git add -f .dekko/.staleignore` once.

`docs --stale` exits 0 when nothing is stale and 1 when something is,
even when a cap hides the rows, so it works as a CI check. It exits 2 when the map was built before
docs were indexed and `--no-regen` kept it from rebuilding, and 3 when
a path it was given is outside the repository or holds no indexed doc.

### Links between docs

dekko also follows the links docs make to each other, so a docs site,
a spec folder or a notes vault gets the same kind of map code does. A
repo with docs and no code at all maps fine.

What counts as a link to another doc:

- A Markdown or RST link to a doc, beside the linking doc or from the
  repo root: `[setup](guide/setup.md)`. Percent-encoded targets are
  decoded first, so `my%20notes.md` finds `my notes.md`. Links to code
  get the same treatment.
- A docs-site route, an absolute link with no extension:
  `[rules](/features/rules)`, or an MDX `href="/features/rules"`.
  dekko tries it under the repo root and under each top-level folder
  that holds docs, as `.md`, `.mdx`, `.rst`, `/index.*` or
  `/README.md`. A page whose front matter gives it a route of its own
  (Docusaurus `slug: /start`, Jekyll `permalink: /about/team/`) answers
  to that route too. When two docs match, the one under the linking
  doc's own top folder wins, tier `INFERRED` (`/sdk/examples` from
  `docs/sdk/overview.mdx` reaches `docs/sdk/examples.mdx`, not
  `sdk/examples/README.md`); otherwise the link is `AMBIGUOUS` between
  them.
- A Sphinx doc name: an RST `:doc:` role, or an entry in a `toctree`
  (the RST directive, or a MyST `{toctree}` block in Markdown). These
  resolve like routes. One that is relative to its doc and finds no
  doc, and no other file by that name either (a notebook, say), is
  reported `missing`. Toctree globs, `self` and URLs are skipped.
- A wikilink, Obsidian style: `[[Note]]`, `[[folder/Note]]`,
  `[[Note#Heading]]`, `[[Note|shown text]]` and embeds `![[Note]]`.
  A bare name matches any doc with that file name. When several docs
  share it, the link goes to the one sharing the most leading folders
  with the linking doc (`[[Search]]` from `fr/Plugins/Home.md` reaches
  `fr/Plugins/Search.md`, not `en/Plugins/Search.md`), tier
  `INFERRED`. A bare `[[Name]]` in a doc named `Name` skips itself when
  another `Name` sits in the same top folder. When two or more stay
  tied, the link is `AMBIGUOUS` with 2 to 5 docs and dropped past 5.
  Wikilinks
  inside code are ignored, so a shell `[[ -f x ]]` never counts.
- A `#heading` on any of these lands on that heading. dekko reads an
  explicit id (`## Install {#install}`, as mdBook and Pandoc write it)
  and GitHub's anchor for the heading text, numbered for repeats
  (`#example-1` is the second "Example"). HTML anchors count too
  (`<a id="readme-top">`, `<h2 id="x">`), and so does `#top`, which
  every browser understands. A wikilink's heading can also be the
  heading text as written.

Tables of contents (`SUMMARY.md`, `_sidebar.md`, `_toc.md`, or any
page that is mostly a list of links) point at many docs at once.
dekko keeps them as entry points but leaves them out of "most linked"
and never routes a `trace` path through one. A contents page for the
whole site also stays out of doc communities. One for a single section,
like a `languages.md` that lists every language page, stays in: it's
what holds that section together.

```sh
dekko outline docs/guide.md          # heading tree: lines, then (N code, M doc) per section
dekko outline docs/                  # every doc in a folder, top two heading levels each
dekko summary --docs                 # doc counts by folder, most linked, entry docs, orphans
dekko communities --docs             # docs grouped by the links between them
dekko communities docs/guide.md      # one doc's group and its links to the others
dekko trace README.md docs/api.md    # shortest link path: README.md:12 -> docs/guide.md#setup:40 -> docs/api.md
dekko query docs docs/guide.md       # the sections of other docs that link to it
```

When `outline` runs past `--budget` or `--limit`, it keeps every
top-level heading first, then as many of the next level as fit, so you
keep the shape of a long doc. A folder outline's `full` size counts
its docs too. `summary`
shows its docs section on its own when docs outnumber code files;
otherwise it prints `docs: N files indexed (summary --docs for the doc
section)`, and `dekko map` prints `docs: N indexed`. Its orphan list
leaves out README and index files and tables of contents, since a
reader starts there and nothing has to link to them; a capped list of
entry or orphan docs ends with `+N more`. `query refs` on a doc with no
code references counts the doc's links to other docs.
`trace` prints each doc with the heading the link arrived at and the
line that links onward; `trace A A` prints the one doc. When there is
no path and one end explains it, the reply says so: `(A links to no
other doc)` or `(no doc links to B)`. An end written as a doc path
that isn't indexed exits 3 with the closest doc names. A broken link or a missing name
from a doc in a `test/`, `tests/`, `__tests__/`, `fixtures/` or
`__fixtures__/` folder is never reported, since test fixtures break
them on purpose. Spec and test-plan folders (`specs/`,
`docs/testing/`) are ordinary docs. Docs in test folders also stay
out of doc communities unless you pass `--tests`.

## Daemon mode

`dekko daemon start` spawns a small per-repo background process that
keeps a warm, in-memory index across CLI calls instead of every
invocation reparsing `map.json` from scratch:

```sh
dekko daemon start                   # spawn it, returns immediately
dekko daemon status                  # running? pid, uptime, busy, cache hits/misses
dekko daemon status --json           # structured form of the above
dekko daemon stop                    # graceful shutdown
```

Once running, every read-only subcommand (`query`, `deps`, `search`,
`workset`, `diff`, `affected`, `outline`, `context`, `trace`, `stats`,
`summary`, `communities`, `lean`, `unused`, `status`, `note list`,
`export`)
transparently routes through the daemon: identical output and exit
code, just without the reload. Write-path commands (`map`, `note add`/
`note rm`, `hooks ...`) always run directly, sidestepping
write-concurrency entirely. Pass `--no-daemon` on any command to force
direct execution for that one call regardless of whether a daemon is
running.

The daemon fails open: a stale socket, an unreachable process, or any
transport error *before* a request is sent falls back silently to
normal direct execution, so a dead or never-started daemon is never a
hard failure. It self-shuts-down after 30 minutes idle by default
(`dekko daemon start --idle-timeout SECONDS` to change it), and
re-validates its cached index on every read the same way a direct
invocation would, so a working-tree edit or an out-of-band `dekko map`
is never served stale.

A slow request is waited for as long as the daemon is working on it.
The client's first wait is an estimate from the repo's size; when it
runs out, the client asks the daemon's status listener whether it is
still busy and, while it is, keeps waiting, printing `note: the daemon
is still working on this (N s so far)` once a minute. It gives up only
when the daemon says it is no longer busy, stops answering, or one
request passes 30 minutes. `busy` means busy with any request, so a
request queued behind another client's slow one waits for both.

One case is deliberately *not* a silent fallback: if a request has
already been sent to the daemon and no response comes back (the
daemon stopped working on it or answering, the 30-minute limit
passed, or the connection dropped mid-wait), the CLI does **not** transparently
re-run the command locally — the daemon's accept loop is
single-threaded and has no notion of "the client gave up," so it
keeps computing the abandoned request in the background regardless;
silently duplicating that same work locally would waste CPU racing
against its own orphaned daemon-side copy. Instead this prints a
message to stderr and exits with a distinct code (`7`) so the
difference from every other daemon-unavailable case is visible. Retry
with `--no-daemon` to force a fresh local run, or just retry normally
once the daemon has had time to finish.

`diff` and `affected`'s dominant cost — re-parsing and resolving the
*old* side of the comparison (the git rev being diffed against) — is
**not** covered by the daemon's warm cache at all: that cache only
ever holds the current working tree's index. Only the separate,
on-disk `.dekko/rev-cache/` (shared by daemon-routed and direct calls
alike, keyed by resolved commit SHA) makes a *repeat* comparison
against the same rev faster. A daemon-routed `diff`/`affected` against
a rev it hasn't seen before pays the same old-side reparse cost a
direct invocation would — daemon routing speeds up the current-tree
side only. The exception is a working tree that is exactly the rev
being compared (no changes, no untracked files outside `.dekko/`) with
a fresh map, which is what a bare `workset`/`affected`/`diff` sees
right after a commit or checkout: the old side would only rebuild
what's already on disk, so both sides come from the current map, no
old-side reparse runs, and no rev-cache entry is written.

The same holds once you edit, as long as the map was built from a
clean tree (no change to a tracked file; dekko records this in the
map's provenance as `git_clean`) and the rev is the map's own commit,
the default. The map on disk is then that commit's snapshot, so a
stale `diff`, `affected` or `workset` takes it as the old side instead
of exporting and re-mapping the commit, and saves it to the rev-cache.
dekko first checks that every source file the map holds is tracked
at that commit and that every source file changed since the map still
matches the commit; any doubt falls back to the export. Docs don't
count, since they never reach the comparison, so an untracked or
edited Markdown file doesn't block this. A map built with edits to a
tracked file is never used this way.

When the old side does have to be built, it reuses the working tree's
cached call resolution for every file the difference between the rev
and the last `dekko map` can't reach, the way an incremental `map`
does. Against the map's own commit or a nearby one, that makes the
first comparison cost about an incremental map instead of a full one.
A rev that adds, removes or renames a file relative to the map, or
changes a type, still resolves in full.

On a stale map the current-tree side is the re-map described under the
read commands above, written as the map afterwards, so an agent that
edits once and then calls `diff`, `affected` and `workset` pays for the
re-map once (tensorflow: ~27 s for every stale call before, ~8 s for
each call after the first). When the re-map isn't written
(`--no-regen`, an outdated MCP server), the daemon and the MCP server
keep the last one and reuse it while the working tree holds the same
content. That costs memory: one extra current-tree snapshot, about the
size of the map, dropped as soon as a call finds the map fresh again.

Even for the current-tree side, the warm cache's win is specifically
skipping map *loading* (re-parsing `map.json` into an in-memory
index), not every part of a query's own cost. A query whose per-hit
rendering dominates — `get_callers`/`find_usages` on a very
high-fan-in "hub" symbol, where formatting hundreds or thousands of
fan-in rows costs more than the index load ever did — can show little
or no measurable wall-clock difference between a cold and warm daemon
call even though `dekko daemon status`'s `hits`/`misses` counters
correctly show the request was served warm. That's expected, not a
sign the cache isn't working.

`dekko daemon status` answers off a dedicated status-only listener
(a second socket, separate from the one routed commands use), not the
daemon's main accept loop — which is deliberately single-threaded and
can't answer anything while busy on another request. So `status` stays
fast and honest even while the daemon is mid-request on a slow query:
it replies immediately with `busy: true` instead of blocking until the
other request finishes or timing out and falsely reporting "not
running."

Under sustained CPU contention on the host machine (many competing
processes, or an unset-`--jobs` cold resolve on a huge repo pegging a
core), even the status-only listener's own reply can be delayed by
GIL/OS scheduling, independent of the main loop being busy. `status`
distinguishes this from a genuinely dead daemon: a connect that
succeeds but doesn't get an answer within a short probe window (2s)
reports `{"running": true, "confirmed": false, "note": "..."}` instead
of lying with `"running": false` — a live-but-momentarily-unanswering
daemon is never misreported as not running.

All three subcommands take `--root DIR` (default: cwd) for a repo
other than the current directory. Transport is a Unix domain socket at
`.dekko/daemon.sock` on macOS/Linux (with a second, status-only socket
alongside it), or a token-authenticated TCP loopback connection on
Windows (likewise a second port for status).

`dekko serve --mcp` (the MCP server, see below) does **not** talk to
the daemon — it keeps its own independent in-memory index for the
lifetime of that MCP session instead. Running both a daemon and an MCP
session against the same repo works fine, but they don't share a warm
cache or invalidation with each other: `dekko daemon status`'s cache
hit/miss counters only reflect daemon-routed CLI calls, never MCP tool
calls.

## Language support

Tier 1 (full fidelity, offline): Python, Rust, C, C++, JavaScript,
TypeScript/TSX, Go, Java, Kotlin.

Tier 2 (names and calls, no types, no imports), via `pip install
dekko[all]`: 43 languages. Each one is read through its own set of
rules for its grammar, and each was measured on a real open-source
repository before it was listed
([`benchmarks/tier2_corpus.py`](../benchmarks/README.md#tier-2-languages-one-real-repository-per-grammar)).
A language dekko cannot read well is not on this list, and dekko says
so when it meets one.

- **Supported (39):** Ada, Bash, C#, Clojure, CMake, Common Lisp, D,
  Dart, Elixir, Elm, Emacs Lisp, Erlang, F#, Fortran, GDScript, Gleam,
  Hare, Haskell, Julia, Lua, Nim, Nix, OCaml, Odin, Perl, PHP,
  PowerShell, R, Racket, Ruby, Scala, Scheme, Solidity, SQL, Starlark,
  Swift, Tcl, Vim script, Zig. On its repository dekko finds at least
  90% of the functions and 80% of the types a line regex finds, and
  attributes calls to the function they sit in.
- **Partial (4):** Pascal (89% of functions), Zsh (89%), Crystal
  (86%), Haxe (82% of functions, 77% of types). The grammar fails to
  parse parts of real files in these languages, and a definition in
  such a part is missed. What dekko does report is right; "no symbol"
  and "no callers" are weaker evidence here than elsewhere.

What Tier 2 does not do, in any of them:

- **Imports.** A call resolves by name among the symbols of its own
  language, so two functions with one name make a call ambiguous
  where an import would have settled it.
- **Types.** Parameters are raw text; there is no heritage
  (`supertypes`/`subtypes`), `throws` or type-use data.
- **Constructor calls** (`new X()` in C#, PHP, Dart, Haxe) are not
  recorded as calls.
- **Case-insensitive matching.** Pascal, Fortran, PowerShell, SQL and
  CMake ignore case; dekko matches a call to a definition by exact
  spelling.
- **Calls with no call syntax:** a Pascal procedure called without
  parentheses, Haskell's `f $ x` and `f . g`, a function passed by
  name.
- **Project-defined definition macros.** A Lisp or Elixir macro that
  defines functions is a call; what it defines is not a symbol.

In SQL the symbols are tables (`CREATE TABLE`), functions and
procedures. A table is never called, so expect tables in `dekko
unused`.

Recognized and not indexed, on either install:

- **Vue and Svelte components (`.vue`, `.svelte`)** and **Mojo
  (`.mojo`)** have no usable parser. The Vue and Svelte grammars return
  a component's `<script>` block as one piece of raw text, and the Mojo
  grammar predates the language's current syntax. The files are
  skipped as `no parser (vue)` and counted in the same coverage note
  as Groovy below: `76 files unparsed — no parser for: vue (76)`. A
  TypeScript file's import of a `.vue` file is not a module edge in
  `dekko deps`.
- **tree-sitter query files.** `.scm` is Scheme, and it is also what
  tree-sitter names its query files (`highlights.scm`). A `.scm` file
  with a capture (`(identifier) @name`) and no `define` is skipped as
  `tree-sitter query`, shown on `dekko map`'s `skipped:` line.
- **OCaml interface files (`.mli`)** are not read. Each restates the
  signatures of its `.ml`, so indexing it would give every function a
  twin and make every call to one ambiguous.
- **Groovy (`.groovy`)** has no usable parser. The files are skipped
  as `no parser (groovy)` and counted in the coverage note that
  `stats`, `status`, `summary`, `search`, `affected` and every empty
  `query` answer carry: `24 files unparsed — no parser for: groovy
  (24)`. If a repo's tests are Spock specs, read "no callers" and "no
  impacted tests" with that note in mind.
- **Gradle build scripts (`.gradle`)** are skipped as `build script
  (gradle)` and reported on their own line by `stats`, `status`,
  `summary` and `map_status`: `build scripts: 736 not indexed: gradle
  (736)` (`build_scripts` in their JSON). They are left out of the
  per-query coverage note, because a build script calls the Gradle API
  and the build's own logic rather than product code. The exception is
  a symbol under `buildSrc/`: an empty `query callers` there adds a
  note that a build script may be the caller, with the `dekko sanity`
  command to check. `build.gradle.kts` is Kotlin and is indexed.

`query file` and `outline` on an unparsed-language file or a build
script say which of the two it is instead of a bare "no mapped file".

Java and Kotlin resolve against each other: a Kotlin file's imports
reach Java classes and Kotlin ones alike, and each language still
prefers its own symbols first. A Kotlin constructor is `Foo.Foo` like
a Java one, so `Foo(1)` credits the class and the constructor the
argument count picks. Companion-object members read as `Foo.create`,
the way callers write them. Not tracked yet for Kotlin: `throws`/
`catches`, callable references (`::fn`) and type-only uses, and calls
to extension functions through their receiver.
