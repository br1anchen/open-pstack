# Master: what classify prints

A failed step's `gate-fail` event names the log of that run
(`steps/jobs/<unit>-<sha>/out.<n>`); each run keeps its own.

A `warn: Scope covers ...` line means the Scope reaches a generated file's
source but not its outputs: add them to may write before dispatch, or say
in the brief why not.

A `warn: Acceptance runs <command>, which Verify does not` line names a
backquoted command in Acceptance (one starting with git, python3, test,
grep, awk, uv, bash or rg, with `./`, or with the first word of a touched
profile's gate) that neither Verify nor a touched profile's fast or
behavioral gate runs (Verify runs it when it appears there whole, between
command boundaries: `test -f a` is not run by `test -f ab`), so `finish` would not rerun it: add it to Verify, a
"prints nothing" check as `test -z "$(...)"`, or say in the brief why not;
`queue` prints it too.

A `warn: Acceptance line <n> (...) names no proof` (or `names no break`) line
means the verifier cannot tell whether that line's proof is able to fail: add
the missing `proof:` or `break:` line under it. On an escalated brief classify
exits 2 instead, after it has printed and stamped everything else, and so do
`dispatch` and `queue`. A brief with unfilled placeholders is not judged.
A `warn: Scope covers <path>, which the kitchen lists
under generated_inputs` line suggests proving a line with generated inputs; it
never refuses.

Classify also runs the brief's read-only Verify lines once at the current
tree: a pipeline of `rg`, `grep`, `wc`, `head`, `tail` or `cut`
stages (or `git grep`, `git ls-files`), `test -e|-f|-d|-s <path>`,
and `test -z|-n "$(...)"` around such a pipeline, each with an optional
leading `!`. A `|` is the only operator a probe may hold: anything with `;`,
`&&`, `||`, a redirection, a backtick, another first word, or an option that
writes or starts a program (`--pre`, `--output`, `-O`) is never run. Each
prints `probe: passes now: <command>` or `probe: fails now: <command>`; a
probe that wrote to stderr or exited 2 or more prints `warn: Verify probe
<command> errored (exit N): <stderr line>`, and an rg glob such as `!bin/**`
that is matched from the search root prints `warn: Verify glob ...` (write
`!**/bin/**` to exclude at any depth). A "prints nothing" check should fail
now when the unit is meant to remove the text, and pass now when it guards
against a regression. Probes never stop classify, dispatch or queue.

A `formal: <id> ...` escalate line means the change touches a formal property
(covered code, spec, manifest, removal or a new trusted marker), or, from a
Scope or the working tree, that a changed path is one the property covers. The
unit is escalated: plan it with the consultant. Run `kitchen.py formal run
--id <id>` at the landing head before landing, and hand the `formal results
--head` paths to joo and the landing verifier; a `formal: <id> removed` line
needs no run (the property is gone), only the judge's review. A `formal: manifest
<path> in scope` line is a Scope or working-tree path that is itself a formal
manifest. A `formal: scope <glob> may write a formal manifest` line is a Scope
glob that could create or edit one, such as `.agents/skills/formal-new/**` or a
leading-wildcard glob like `**/formal.toml` or `**/*.toml`. A glob escalates when it matches `.agents/skills/formal-x/formal.toml`, the manifest path under any of its own `formal-` segments, or `formal.toml` in its own directory, whatever its last segment is; only a glob with no
literal text (`**`, `*`, `**/*`, `*/**`) is skipped. The rule is a heuristic over the glob's text, with land-check as the backstop: a manifest a unit creates is a touched property that needs a result before landing. Narrow the glob or plan the unit. A `formal: manifest <path> does not parse` or `does not validate` line
is a manifest to fix first; the properties in it were not read. A line with `(block = true: land-check
refuses)` is cleared by removing the marker. Lowering `block` or removing the property takes effect only at the next landing (`block` counts at base or head), so it does not clear this stack.
