# Claude Code (and Cline)

## The `/map` plugin

```sh
/map            # map the whole repository
/map src/       # map a subtree only
```

`dekko install claude` wires up both the `/map` command and the MCP
server (see below); the plugin just runs the installed `dekko` CLI, so
install the package first — see [install.md](install.md).

## The `/doctor` command

```sh
/doctor
```

A read-only diagnostic (`dekko doctor` under the hood, also runnable
standalone from a shell): what's actually wired up in this project
right now, in one report — no more piecing it together from `dekko
status`, `dekko hooks install --help`, and manually checking `command
-v dekko`. Checks:

- **PATH shadowing** — whether the `dekko` a bare `dekko` invocation
  resolves to on `$PATH` is the same binary this process is actually
  running. This is the most common install problem: a stale
  globally-installed `dekko` silently answering from the wrong build,
  with no "command not found"-style error to flag it. This is the
  automated version of a manual `command -v dekko` check.
- **Map freshness** — the same signal `dekko status` reports.
- **MCP registration** (`claude mcp list`) and whether a `dekko serve
  --mcp` process is currently running (best-effort, POSIX only).
- **Plugin registration** (`claude plugin list`).
- **Hooks** — which of the four events (`session-start`,
  `prompt-submit`, `pre-read`, `pre-bash`) are wired in
  `.claude/settings.json`.
- **The CLAUDE.md usage-policy block** — present or absent.

Every check degrades independently to `unknown` on its own failure (a
missing `claude`/`pgrep` binary, an unreadable settings file) instead
of aborting the report. `dekko doctor` never auto-fixes anything and
always exits `0` — the findings are advisory, not errors; each
`missing`/`stale` row names the exact command to fix it. `--json` emits
the same findings as structured data for scripting.

## The `/sanity` command

```sh
/sanity resolve
/sanity Path --usages
/sanity --all
```

Automates the `dekko-verify` skill (below): rather than relying on an
agent to notice a call-graph result looks "suspiciously low" and
remember to run a manual grep sanity check, `dekko sanity <target>`
(also runnable standalone) does it every time, deterministically. It
runs the same `query callers <target>` dekko would answer with (or
`query uses <target>` under `--usages`), runs one scoped grep sweep
across the repo, and diffs the two hit sets into matches/dekko-only/
grep-only buckets — every grep-only hit is labeled with a likely
cause drawn from `dekko-verify`'s own blind-spot list (a qualified
call, with what the map recorded there, an unparsed-language file, a build script, a file the
map skipped, an import or `use` line, a likely unrelated
external-library method sharing the target's bare name, a test-only
call site, or a short/generic target name), never a guess presented as
certain. Always exits `0`; a nonempty grep-only bucket is a finding to
relay, not an error — see
[cli.md](cli.md#sanity-checking-a-lowzero-call-graph-result) for the
full bucket/cause breakdown and every flag.

`dekko sanity --all` (CLI only, no `/sanity`-equivalent slash-command
flag) runs the same callers/grep cross-check across every fan-in
symbol in the repo instead of one human-picked target — a repo-wide
sweep for catching a classification regression or a systemic
grep-vs-dekko disagreement, not a per-symbol spot check. See
[cli.md](cli.md#dekko-sanity---all--sweeping-every-symbol-instead-of-one-target).

## The `/impact` command

```sh
/impact                 # vs the commit the map was generated at (else HEAD)
/impact main            # vs a base branch
/impact HEAD~3 --possible
```

Runs `dekko affected [REV]` and relays the impacted test files by
tier (`[direct]`, `[transitive]`, `[import]`) together with the ready-to-run
test command the report ends with (`pytest a.py b.py`, `cargo test`,
`go test ./...`, the repo's `package.json` test script, or a
Gradle/Maven invocation, one per runner family). The command tells
Claude to rerun with `--budget 0` when the runner line is marked
`# +N more impacted test files not shown` (`--budget 0` lifts the
20-path cap and lists every one), so a budget-capped report never
becomes a partial test run, and to relay the note counting
tests reached only through an ambiguous call (`--possible` lists
them). Leads, not verdicts: static analysis misses fixtures and
dynamic dispatch. The same answer is available to the MCP tools as
`impacted_tests`.

## A persistent usage policy in CLAUDE.md (opt-in)

`dekko hooks` (below) injects per-turn context an agent can weigh
against convenience and ignore. `CLAUDE.md` content is documented as
overriding default agent behavior instead — a materially stronger,
one-time lever:

```sh
dekko install claude-md       # add/update a marker-bounded usage-policy block
dekko uninstall claude-md     # remove just that block, leave the rest of the file
```

Writes a short block bounded by `<!-- dekko:usage-policy:start -->` /
`...:end` markers into the project's `CLAUDE.md`, pointing the agent at
`search_code`/`outline`/`get_callers`/`workset` before `grep`/`Read`.
Idempotent: re-running `dekko install claude-md` replaces the block in
place rather than duplicating it. This is a separate, explicit opt-in
from everything else on this page — it edits a file you own and read,
unlike `.claude/settings.json` or the plugin registration.

The block is written for any agent, not just Claude Code: `dekko
install agents-md` puts the same block into `AGENTS.md` for Codex and
the other agents that read it (see
[codex.md](codex.md#a-persistent-usage-policy-in-agentsmd-opt-in)).

## Push hooks (opt-in)

Everything above is *pull* — it only helps once the agent knows to
ask. `dekko hooks` adds an opt-in *push* layer: four Claude Code hook
events, enabled individually, that inject context or intervene
automatically:

```sh
dekko hooks install                        # session-start only (the default)
dekko hooks install --enable session-start --enable prompt-submit --enable pre-read
dekko hooks install --enable pre-bash                    # ask before a grep/find/cat fallback
dekko hooks install --enable pre-bash --strict           # ...and deny instead of ask
dekko hooks uninstall                      # remove all dekko hooks
```

- **`session-start`** — a steering preamble plus a budget-capped `lean`
  map, so the first turn already has a navigation map. The map targets
  a 2,000-token budget but can render up to its path-only floor (the
  narrowest possible per-file listing) when a repo needs more than
  that just to list every file. On repos so large that even the floor
  would cost more than ~20,000 tokens, the hook drops the map body
  entirely and injects a disclosure note instead, pointing at `dekko
  lean --budget N` or `dekko summary` for a map at a budget you choose
  — a hard ceiling on what an automatic, zero-choice hook can cost,
  independent of how big the repo is.
- **`prompt-submit`** — for the new prompt, a short pointer to the most
  task-relevant files not already read, so the agent doesn't `grep` blind.
  A symbol the prompt names in code form (`generateBones`, `load_map`,
  `Foo.bar`, `run()`, or any name in backticks) lists the file defining
  it first, marked `(defines <name>)`; a plain English word never does.
  The rest of the list is files whose names or docs share a word with
  the prompt (question words like "what" and "how" don't count);
  recently changed files rank higher but are never listed on that
  alone, and a copy under a `fixtures/` directory ranks after the real
  definitions.
- **`pre-read`** — a non-blocking advisory to `outline` a large file
  first, before a whole-file `Read`.
- **`pre-bash`** — the enforcement tier, off by default even when other
  hooks are installed. Matches a repo-wide `grep`/`rg`/`ag` search, a
  `find -name` hunt, or a `cat`/`head`/`sed`/`nl` read of a large
  stretch of a mapped file, and
  surfaces `permissionDecision: "ask"` with the dekko-equivalent
  command — a real interruption, not ignorable text. `--strict`
  escalates matches to `"deny"` instead. Matching is deliberately
  conservative (a non-recursive `grep pattern one_file.py`, an `rg` or
  `grep -r` whose every path argument is an existing file, or a `cat`
  on an unmapped file like `package.json` never matches) to keep false
  positives low; `grep`/`cat` remain correct for string literals,
  comments, config/data files, and anything outside dekko's language
  coverage. Recursive short flags are read letter by letter, so
  `-rli`, `-nR`, and `-rnE` all count, not just a bare `-r`.
  A line-ranged read is a targeted look, so one of at most 200 lines
  never matches however large the file: `sed -n '1,120p' big.py`,
  `head -n 50 big.py`, and a read piped into one
  (`nl -ba big.py | sed -n '600,660p'`). A longer range is costed by
  the lines it prints, not the whole file, and only matches past the
  same ~1,000-token threshold.

Installing writes to `.claude/settings.json` (restart Claude Code to
activate). Every handler is fail-silent — a stale map or hook error
never blocks a session or a tool call, it just produces no output (for
`pre-bash`, "no output" means the command runs normally, unmatched).

### OpenAI Codex

The same hooks work in Codex with `--agent codex` on `install`,
`uninstall` and `run`, written to `.codex/hooks.json`. Codex has no
`pre-read` (it reads files through the shell, which `pre-bash`
covers), no "ask" (so `pre-bash` advises by default and denies under
`--strict`), and its own trust review for every hook. See
[codex.md](codex.md#push-hooks-opt-in).

They work in Cursor with `--agent cursor`, written to
`.cursor/hooks.json`. Cursor also runs the hooks in
`.claude/settings.json` on its own, and a dekko hook answers in the
format of whichever tool called it, so the Claude Code install stays
harmless there. See [cursor.md](cursor.md#push-hooks-opt-in).

## Skills

`dekko install claude` also ships eight Claude Code skills alongside
the `/map` command and MCP server — Claude discovers and invokes them
automatically when their trigger conditions match, no separate install
step:

| Skill | Nudges toward |
| --- | --- |
| `dekko-orient` | reaching for dekko's tools instead of grep/`Read` whenever a repo has a `.dekko/` directory |
| `dekko-verify` | a targeted grep sanity-check before trusting a suspiciously low or zero call-graph result (`get_callers`, `find_usages`, `unused`, ...) — dekko's known resolver blind spots (trait/interface dispatch, qualified calls through a re-export or alias, unparsed-language files); the `/sanity` command (above) automates the check itself rather than only nudging toward running it |
| `dekko-daemon` | starting `dekko daemon start` ahead of a Bash-CLI-heavy stretch of work, and how to handle a `--no-daemon`/exit-7 abandoned-request retry |
| `dekko-notes` | reading a symbol's notes before editing it and writing one after a non-obvious change, via `dekko note add`/`add_note` |
| `dekko-review-context` | composing `workset` + `impacted_tests` + `check_ambiguous` into structural context for a PR description or code-review flow, before reading the diff line by line |
| `dekko-refactor` | listing every site a rename, move, or signature change must touch before editing (`get_callers` with `sites` and `include_tests`, `find_type_usages`, `get_subtypes`, `deps --file` / `query importers` for import lines and aliases), then proving nothing was missed after: `find_usages <old name>` for leftover direct calls, `query importers` for leftover imports, `impacted_tests`, and the `note list --orphaned` sweep |
| `dekko-delegate` | briefing a subagent before dispatching it into a mapped repo: paste one budgeted digest (`dekko orient --budget 800` to explore, `dekko workset --budget 2000` to implement) into its prompt with a paragraph telling it the dekko tools exist and how to use them, since a subagent gets no session-start orientation and otherwise re-explores with grep and whole-file reads |
| `dekko-debug` | working a traceback or error report from the map: `query_symbol` on the innermost in-repo frame (notes first), `query throws` (`--transitive`) for where the exception can come from, `query catches` for who handles it, `get_callers` / `trace` to reconstruct a truncated or async call path, `query env` for environment-dependent failures, then `impacted_tests` after the fix; grep is reserved for the error message text, which dekko doesn't model |

See each skill's `SKILL.md` under `plugin/skills/` for the
full guidance.

The same eight skills ship in the Codex plugin, word for word: they
name dekko's tools by bare name and cover both a Read tool and shell
reads, so one text serves either agent. Codex also gets four skills in
place of the slash commands (see
[codex.md](codex.md#skills)).

## The MCP server

`dekko serve --mcp` speaks the Model Context Protocol over stdio
(newline-delimited JSON-RPC, no SDK dependency), so an agent can ask
"who calls X?" with a tool call instead of reading `MAP.md`. It exposes
18 tools:

| Tool | Backs |
| --- | --- |
| `search_code` | free-text relevance search over every symbol (BM25 by default; `scorer: "embedding"` opt-in with `dekko[search]`) |
| `query_symbol` | signature, doc, fan-in/out, notes, and the doc sections that name it. Given a doc path (`README.md`, `docs/setup.md#install`), the code that doc or section names, as `dekko query refs` |
| `get_callers` / `get_callees` | callers/callees, with call sites. `get_callers` leaves out test-file callers unless you pass `include_tests: true` (the CLI's `query callers` includes them), and says how many it left out. On an indexed doc path the error says it is a doc and names `query_symbol` and `find_usages` |
| `find_usages` | calls into an external name: by function (`run`), import binding (`chalk`, `np`), or module (`numpy`, `node:path`), with a members histogram. Given a doc path (or `doc#heading`), the sections of other docs that link to it, as `dekko query docs` |
| `find_type_usages` | functions/methods taking or returning a type, fields typed with it, and TS annotations, casts and aliases naming it |
| `get_supertypes` / `get_subtypes` | a type's extends/implements heritage, one hop or transitive. `get_subtypes` leaves out test-file subtypes the same way `get_callers` does |
| `get_context_pack` | a symbol's neighborhood, budget-capped. Given a doc path, the code it names, the docs that link to it and the docs it links to |
| `outline` | a file's structure without bodies, or a doc's heading tree with the code and doc links in each section |
| `workset` | one bundle for a change (`rev` or `symbol`; `type_impact` for a type's full blast radius) |
| `summary` | repo digest, including the largest module communities. `docs: true` adds doc counts, the most-linked docs, entry docs and orphans; that section is there on its own when docs outnumber code files |
| `impacted_tests` | test files impacted by changes, plus a note counting tests that reach the change only through an ambiguous call (the CLI's `affected --possible` lists them) |
| `check_ambiguous` | resolver-trust summary: where call resolution was ambiguous |
| `add_note` / `list_notes` | symbol-anchored notes |
| `map_status` / `refresh_map` | freshness check / regenerate |

Tools that take a target accept it under any of `symbol`, `name`,
`target` or `type`, so an agent doesn't have to remember which name each
tool uses. Two of those names with different values is an error,
whichever one the tool's own is. Every `budget` argument takes `0` for
no cap.

A target counts as a doc when the part before any `#heading` names an
indexed doc by path or file name and the whole target names no symbol,
so a symbol always keeps its meaning. A bare stem (`README`) or a
folder (`docs`) is read as a symbol, as before. A target written as a
doc path (`.md`, `.mdx`, `.rst`) that names no doc and no symbol says
`is not an indexed doc` with the closest doc names.

`dekko install claude` registers this automatically for Claude Code.
For a standalone registration: `dekko install claude --mcp-only` (runs
`claude mcp add dekko -- dekko serve --mcp`; add `--dry-run` to print
the command instead).

**Every tool call that omits `root` says so.** `root` (the repo
containing `map.json`) defaults to the server's own working directory
when a call doesn't pass one — often not the repo an agent meant to
query, and a wrong-repo answer otherwise looks identical in shape to a
correct one. Any reply that used the default is prefixed with
`(default root: <path>)`, so a wrong-repo answer is visually obvious
immediately rather than discovered later. Since 0.43.77 this covers
error replies too, not just successful ones — the likeliest outcome of
asking one repo's question against another repo's map is a not-found
error with plausible closest-matches pulled from the wrong repo, which
is exactly the reply shape that used to carry no root line at all.

A `root` that points into a subdirectory of a mapped repo reads the
repo's map, the same as the CLI's `--root`, so a tool call never
builds a second, partial map inside that subdirectory. Paths in tool
arguments may be absolute (as Read and Grep print them) as long as
they sit inside the repo; a path outside it is never looked up.

**Note:** a running `dekko serve --mcp` process holds its code in memory
for its whole lifetime, so restart it after a dekko upgrade. Since
0.43.72 it knows when that has happened: an outdated server answers
from the map on disk, hands any regeneration to the installed dekko
instead of extracting with its own stale code, and appends a `note:
this dekko server is running outdated code ... restart` line to every
reply until you do. Before 0.43.72 an outdated server would call the
current map stale and rewrite it with its older extractor, and a
current CLI would then do the same back, indefinitely. `/doctor`
(above) reports a running server as `stale` when it started before
the installed dekko code last changed, naming the pids to restart.

## Cline

```sh
dekko install cline        # merge dekko into cline_mcp_settings.json
dekko uninstall cline      # remove just the dekko entry
```

Cline has no plugin system, so only the MCP tools are available (no
`/map`-equivalent slash command). See `dekko install cline --help`
for scope/config overrides if auto-detection picks the wrong file.
