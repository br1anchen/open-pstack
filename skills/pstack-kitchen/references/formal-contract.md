# Formal verification contract

The evidence contract for repos that verify a promise with a model checker, a
prover or a code verifier. A repo writes a manifest next to each `formal-*`
skill, the kitchen turns a run of its command into a result file, and joo reads
both as evidence.

## Purpose and owners

- open-pstack owns the schema: the manifest (`formal.toml` v1) and the result
  (JSON v1).
- It is tool-agnostic: `tool` is a free string, and any model checker, prover or
  code verifier fits.
- joo consumes the evidence. It runs no toolchain and recomputes hashes from
  the head tree.
- Result files are generated at the head and never committed.

## Status

Nothing in this document is enforced until its unit lands.

| Part | Unit | State |
| --- | --- | --- |
| Manifest validation | A2 `fv-manifest-validate` | implemented (`kitchen.py formal validate`, `doctor`) |
| Covers from the manifest | A3 `fv-covers-from-manifest` | implemented (`maintenance`, `doctor`) |
| `kitchen.py formal run` and the result file | A4 `fv-run-result` | implemented (`formal run`, `formal results`) |
| Negative-control expectations (`expect_exit`, `expect_output`) | `fv-control-expect` | implemented (`formal validate`, `formal run`) |
| Report sidecar (`PSTACK_FORMAL_REPORT`) | `fv-report-sidecar` | implemented (`formal run`) |
| Classify escalation | A5 `fv-classify-land` | implemented (`classify`) |
| The land gate | A5 `fv-classify-land` | implemented (`land-check`) |

## Manifest: `formal.toml` v1

One manifest per `formal-*` skill, at `.agents/skills/formal-<name>/formal.toml`;
the skill is named by its directory. A manifest holds `version` and one or more
`[[property]]` tables.

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `version` | yes | `1` | manifest schema version |
| `[[property]]` | at least one | table | one promise |
| `.id` | yes | kebab-case string | unique in the repo |
| `.statement` | yes | string | one plain sentence: the promise |
| `.tool` | yes | string | the tool's name, free text |
| `.tool_version_cmd` | no | string | command that prints the tool's version |
| `.kind` | yes | `model-check`, `bounded`, `proof` or `conformance` | what the check establishes |
| `.covers` | yes | globs, non-empty | the code the promise is about |
| `.spec` | yes | globs, non-empty | the model, proof or spec files |
| `.command` | yes | string | the one command that checks the property |
| `.assumptions` | no | strings | what the check takes as given |
| `.trusted_markers` | no | strings | text that marks trust without proof, such as `sorry`, `axiom`, `assume(` |
| `.block` | no | bool, default `false` | `true`: a new `trusted_markers` hit blocks instead of escalating |
| `.tier` | yes | `fast`, `behavioral`, `landing` or `scheduled` | where the command runs |
| `.budget_s` | no | number | the runtime target in seconds |
| `.sync` | yes | inline table | exactly one of `subject`, `change_id`, `sha`: the commit the check was last confirmed against |
| `.subsumes_tests` | no | strings | tests this check makes redundant; recorded only (see Test subsumption) |
| `.retained_tests` | no | strings | tests kept on purpose |
| `[[property.negative_control]]` | 0..n | table | a check that must fail |
| `.id` | yes | string | stable; joo flags a dropped id |
| `.command` | yes | string | must exit nonzero (the minimum) |
| `.expect_exit` | no | int 1 to 255, or a non-empty list of them | the exit codes that count as a rejection; `0` is refused, since a control that expects success is no control, and so are `124`, `126` and `127`, which mean the control timed out or did not run |
| `.expect_output` | no | non-empty string, a Python regular expression | must be found (`re.search`, default flags) in the control's combined stdout and stderr |
| `[property.bounds]` | no | table, name to int | the limits the check explored, such as holders or max grants |
| `[property.floors]` | no | table, name to int | the declared minimum for each named bound; a bound below its floor is a validation problem |
| `[[property.covered]]` | no | table | a covered file and what is checked in it |
| `.file` | yes | path | the covered file |
| `.functions` | yes | strings | the functions checked in `file`; entries are opaque strings, so `Type::name` is allowed, and the repo's own tool checks that each is defined once |
| `[[property.model]]` | no | table | one model the command runs |
| `.name` | yes | string | the model's name |
| `.expect` | yes | `ok` or `bug` | `ok` must hold; `bug` must fail |
| `.invariants` | yes | strings | the invariants the model protects |
| `.breaks` | when `expect` is `bug` | string, one of `invariants` | the invariant the bug model must break; refused when `expect` is `ok` |
| `[property.model.bounds]` | no | table, name to int | the limits this model explored |
| `[property.model.floors]` | no | table, name to int | this model's minimums; each overrides the property's floor of the same name |
| `[[property.replay]]` | no | table | a test that replays a counterexample or trace against the real code |
| `.file` | yes | path | the test file |
| `.test` | yes | string | the test's name |
| `.command` | yes | string | the command that runs it |
| `.test_path` | no | string | the test's full identifier, such as a nextest path ending in `::<test>` |
| `.binary` | no | string | the test binary that holds it |

A `bug` model is the natural negative control: a `negative_control` may run it.

A negative control's "exits nonzero" is the minimum. An expectation narrows what counts as `caught`, except that an exit named in `expect_exit` counts even when it is one of the kill codes the Result section lists. Exits 0, 124, 126 and 127 and a negative status are `missed` under every expectation, since the control timed out, did not run or was killed. A control that names `expect_exit`, `expect_output` or both is `caught` only when every one it names holds, so a spec that no longer parses, a mutant that no longer builds or a crash reads `missed`, not `caught`. spock 0.13.0, for example, exits 12 when the invariant broke and 150 for a syntax error, so `expect_exit = 12` tells them apart. A Verus-style tool that always exits 1 is pinned by its output: `expect_output = "verification results:: \\d+ verified, [1-9]\\d* errors"`. With no `expect_exit`, an exit that means a signal killed the tool is `missed` too: under `bash -c` a tool killed by a signal reports 128 plus the signal number (an out-of-memory kill is 137), and a control whose tool rejects with one of those exits names it in `expect_exit`. The Result section lists the codes. A control with neither key is `caught` unconfirmed: any other nonzero exit counts. A repo's tool may pin more, as chenchess's `spock-traces.ts` pins each fixture's rejecting line and action from `expected.json`; that pinning lives in the tool, not the manifest.

Example, for chenchess's `formal-daily-run-lease` skill (the registry in
`tooling/scripts/promises.ts` at chenchess `12c90d79e`):

```toml
# Kitchen gates run in the dev shell; outside it, prefix each command with
# `./tooling/nix-develop --command`.
version = 1

[[property]]
id = "daily-run-lease-fencing"
statement = "A write under a lease older than the run's newest grant is refused."
tool = "spock"
tool_version_cmd = "spock --version"
kind = "model-check"
covers = [
  "services/coach-engine/src/daily_coaching/runs.rs",
  "services/coach-engine/src/daily_coaching/runs/lease.rs",
]
spec = ["services/coach-engine/specs/daily_run_lease.spock"]
command = "spock test --no-cache services/coach-engine/specs"
assumptions = ["Firestore txn atomic"]
trusted_markers = []
tier = "fast"
budget_s = 5
block = false
sync = { subject = "Derive a takeover's fencing token from the run's counters" }
subsumes_tests = []
retained_tests = ["a_lease_from_before_a_reopen_is_fenced"]

[[property.negative_control]]
id = "before-fix"
command = "spock check --model before_fix services/coach-engine/specs/daily_run_lease.spock"
expect_exit = 12

[[property.covered]]
file = "services/coach-engine/src/daily_coaching/runs.rs"
functions = ["claimed", "take_over", "reopen_for_regeneration", "require_lease"]

[[property.covered]]
file = "services/coach-engine/src/daily_coaching/runs/lease.rs"
functions = ["first", "takeover", "with_token"]

[[property.model]]
name = "fixed"
expect = "ok"
invariants = ["no_stale_write"]

[property.model.floors]
MAX_GRANTS = 4
holders = 2

[[property.model]]
name = "deploy_overlap"
expect = "ok"
invariants = ["new_build_not_stale"]

[property.model.floors]
MAX_GRANTS = 5
holders = 2

[[property.model]]
name = "before_fix"
expect = "bug"
invariants = ["no_stale_write"]
breaks = "no_stale_write"

[[property.replay]]
file = "services/coach-engine/src/daily_coaching/runs/tests.rs"
test = "a_lease_from_before_a_reopen_is_fenced"
command = "./tooling/cargo-cached nextest run --no-tests=fail -p chen-chess-coach-engine --all-features --lib -E 'test(=daily_coaching::runs::tests::a_lease_from_before_a_reopen_is_fenced)'"
test_path = "daily_coaching::runs::tests::a_lease_from_before_a_reopen_is_fenced"
binary = "chen-chess-coach-engine"

[[property.replay]]
file = "services/coach-engine/src/daily_coaching/runs/tests.rs"
test = "a_takeover_after_a_legacy_reopen_fences_every_earlier_lease"
command = "./tooling/cargo-cached nextest run --no-tests=fail -p chen-chess-coach-engine --all-features --lib -E 'test(=daily_coaching::runs::tests::a_takeover_after_a_legacy_reopen_fences_every_earlier_lease)'"
test_path = "daily_coaching::runs::tests::a_takeover_after_a_legacy_reopen_fences_every_earlier_lease"
binary = "chen-chess-coach-engine"

[[property.replay]]
file = "services/coach-engine/src/daily_coaching/runs/firestore_tests/reopen_with_state.rs"
test = "a_lease_from_before_a_reopen_is_fenced"
# Runs only under the emulator runner, which sets CHENCHESS_REQUIRE_FIRESTORE_EMULATOR=1
# so it fails closed; under plain nextest it skips.
command = "bun tooling/scripts/firestore-emulator-tests.ts --run"
test_path = "daily_coaching::runs::firestore::firestore_tests::reopen_with_state::a_lease_from_before_a_reopen_is_fenced"
binary = "chen-chess-coach-engine"

[[property]]
id = "daily-run-lease-traced"
statement = "Every committed step the lease tests log is a step the traced model allows."
tool = "spock"
tool_version_cmd = "spock --version"
kind = "conformance"
covers = [
  "services/coach-engine/src/daily_coaching/runs.rs",
  "services/coach-engine/src/daily_coaching/runs/lease.rs",
]
spec = ["services/coach-engine/specs/daily_run_lease.spock"]
command = "bun tooling/scripts/spock-traces.ts --run"
tier = "behavioral"
sync = { subject = "Derive a takeover's fencing token from the run's counters" }

[[property.negative_control]]
id = "before-fix-traced"
command = "spock trace --json --model traced services/coach-engine/specs/daily_run_lease.spock services/coach-engine/specs/traces/daily_run_lease/before_fix.jsonl"

[[property.negative_control]]
id = "before-fix-model"
command = "spock trace --json --model before_fix services/coach-engine/specs/daily_run_lease.spock services/coach-engine/specs/traces/daily_run_lease/before_fix.jsonl"

[[property.negative_control]]
id = "regen-only-reopen"
command = "spock trace --json --model traced services/coach-engine/specs/daily_run_lease.spock services/coach-engine/specs/traces/daily_run_lease/regen_only_reopen.jsonl"

[[property.negative_control]]
id = "wrong-takeover"
command = "spock trace --json --model traced services/coach-engine/specs/daily_run_lease.spock services/coach-engine/specs/traces/daily_run_lease/wrong_takeover.jsonl"

[[property.negative_control]]
id = "weak-require-lease"
command = "spock trace --json --model traced services/coach-engine/specs/daily_run_lease.spock services/coach-engine/specs/traces/daily_run_lease/weak_require_lease.jsonl"

[[property.model]]
name = "traced"
expect = "ok"
invariants = ["no_stale_write"]

[property.model.floors]
MAX_GRANTS = 8
holders = 3
```

The sub-tables attach to the last `[[property]]` above them, so a property's
scalar keys come before its `[[property.negative_control]]`, `[property.bounds]`,
`[[property.covered]]`, `[[property.model]]` and `[[property.replay]]` tables.

## Floors and bounds

Floors are the primary rule: a floor is the minimum a check must explore, such
as the holders and grants a lease model covers. `bounds` report what a run
explored. A declared bound can drift from the spec, so a repo's own tool-side
check must read the real value from the spec; in chenchess, `promise-checks.ts`
reads `const MAX_GRANTS` and the `type Holder` inside the model block.
`kitchen.py formal validate` checks only that declared bounds meet the floors,
so a stale manifest bound cannot pass on its own. A model's floors override the
property's floors key by key.

## Sync vs commit

The manifest's `sync` must survive history rewrites (jj), so prefer `subject` or
`change_id`; a bare `sha` is allowed only in repos that never rewrite. The
result file's `commit` is a full sha because the file is generated at the
reviewed head and never outlives it.

## Path globs

`covers` and `spec` use the kitchen's glob dialect, `glob_regex` in
`skills/pstack-kitchen/scripts/kitchen.py`: a pattern is anchored to the whole
path and matched against the tracked files in `commit`'s tree. `**/` matches
zero or more directories; any other `**` matches any characters, `/` included;
`*` matches any characters except `/`; `?` matches one character except `/`.
Dotfiles are not special and matching is case-sensitive. There are no `[]`, `{}`
or `!` negation.

## Covers in the kitchen

When a `formal-*` skill has a manifest that loads, retro's maintain pass for
that skill is decided by the manifest alone: a changed path outside the skill
counts when it matches a property's `covers` or `spec` glob or is a
`covered[].file` or `replay[].file`. A manifest that covers nothing the run
touched names no pass. The skill's documents decide only when there is no
manifest or it does not load.

The manifest declares no profile, so the repo's `kitchen.toml` lists the paths.
`kitchen.py doctor` fails its `formal coverage` check when a file the manifest
names is in no profile's `paths`, or when a `spec` file or the manifest itself
is not in `[escalate].paths`. [pstack-kitchen-setup](../../pstack-kitchen-setup/SKILL.md)
writes that profile and those `[escalate].paths` entries.

## Result file v1

One JSON file per property run, generated at the reviewed head and never
committed. Location: `<kitchen statedir>/formal/<property-id>/<head sha>.json`.
`kitchen.py formal results --head <sha>` lists the paths, one per line.

| Field | Meaning |
| --- | --- |
| `schema` | `"open-pstack.formal-result/1"`, fixed |
| `property_id`, `tool`, `tool_version`, `command` | what ran |
| `commit` | the full 40-character sha; a value other than the reviewed head means stale |
| `manifest_path` | the `formal.toml` the run used |
| `manifest_hash` | the git blob oid of that manifest at `commit` |
| `covers_paths`, `spec_paths` | the expanded file lists, sorted bytewise, so joo does not expand globs |
| `covers_hash`, `spec_hash` | hashes of those lists (below) |
| `result` | `pass`, `fail`, `vacuous`, `error` or `timeout`; the fold of the command's exit, a failed `tool_version_cmd` (`error`), the controls and the models (`formal run`), while `models[]` is the tool's raw report |
| `negative_controls` | `[{id, outcome, exit}]`, `outcome` is `caught` or `missed`, `exit` the control's exit code as an integer (a signal death is negative); ids are the manifest's; `[]` for none. joo ignores unknown keys, so `exit` is additive to v1 |
| `bounds` | `{name: int}`, the manifest's keys |
| `models` | optional `[{name, outcome, detail, expect, violated?, bounds}]`, the tool's report as written, one per model it checked (below); absent without a report and on a malformed one |
| `assumptions` | `[{kind, path, line?}]`, `kind` is `assume`, `sorry`, `axiom`, `admit`, `external_body` or `trusted` |
| `counterexample` | optional absolute path of the statedir copy of the trace a report named, usually of a failed ok model; recorded whatever `result` is, except for a malformed report, which records none (`formal run`, "The report") |
| `report_problems` | optional `[string]`, present only when the tool's report was malformed; `result` is then `error` |
| `runtime_s`, `budget_s`, `over_budget_reason` | measured seconds, the manifest's target, and why a run over target was kept |

`models` entries, as agreed with joo-maintainer:

- `name` equals the manifest's `[[property.model]]` name, so joo matches by name
  and flags a model the manifest lists but the result omits.
- `outcome` is `pass`, `fail`, `vacuous`, `error` or `timeout`; `vacuous` never
  counts as a pass.
- `detail` is free text, possibly empty; nobody parses it.
- `expect` is `ok` or `bug` and echoes the manifest model's `expect`; joo
  cross-checks it.
- `violated` (optional string) is set when `outcome` is `fail` and names the
  invariant the failure broke. For a `bug` model it must equal the model's
  `breaks`; a bug model failing on another invariant is not a valid negative
  control.
- `bounds` is `{name: int}`, what the model explored. joo compares it with the
  manifest's effective floors for that model.

Only `pass` passes. `vacuous` means the command passed and at least one negative
control was `missed`. It also means a model did not count: an ok model reported
`pass` below or without a floored bound, an ok model the report omits, or a bug
model not caught. A bug model that reports `error` or `timeout` gives that
result, not `vacuous`. A file that does not decode never passes (joo says "result
unreadable"); unknown keys are ignored.

`covers_hash` and `spec_hash` are sha256 (hex) over UTF-8 lines
`<repo-relative path>\0<git blob oid>\n` for those lists; an empty set hashes the
empty string. Oids are in the repo's object format (sha1 or sha256).
`manifest_hash` is the git blob oid of the manifest at `commit`. joo recomputes
them from the head tree (`git ls-tree -r`) without running a tool; a mismatch
means stale. Results describe commits only, so a review of uncommitted changes
treats every result as stale.

### `formal run`

`kitchen.py formal run [--id ID]... [--over-budget-reason TEXT]` runs every
property, or the named ones, at `HEAD` and writes one result file each. It
refuses, with exit 1 and no file, a tree with uncommitted changes to tracked
files, a manifest with problems, a manifest that is not in the commit, an `--id`
no property has, `--at` and `--head`. Reads come from two places:

- The manifest is parsed from the working tree, which the clean check holds
  equal to the commit for tracked files.
- The `covers` and `spec` file lists, their oids and hashes, and the text
  scanned for `assumptions` come from the commit's tree. Symlinks and
  submodules are hashed but not scanned.
- Files hidden from `git status` (`assume-unchanged`, `skip-worktree`) are
  outside the clean check, so a run can change them without a refusal.
- Untracked files are not checked, since a tool's ignored build output is
  needed there. A result is as reproducible as the tool's own inputs are
  tracked.
- A property whose `command` or controls leave tracked changes gets no result:
  the run exits 1 with `formal run: <id> left uncommitted changes to tracked
  files; no result written`. One that moves `HEAD` gets none either
  (`formal run: <id> moved HEAD to <sha>; no result written`). Results of
  earlier properties in the run stay.
- The newest attempt is the only one that counts: before a property runs, the
  run removes that property's existing `<head>.json`, `<head>.report.json` and
  `<head>.counterexample`, so a run that is refused or dies leaves no result at
  that head.

- `command` runs with `bash -c` in the repo root, then every negative control
  runs the same way, whatever the command exited. The output of all of them is
  in `<head>.log` beside the result, and each control's own output is also in
  `<head>.<control-id>.log`.
- `result` follows the exits. The kitchen sets no time limit: a manifest that
  wants one wraps its `command` in `timeout`, and exit 124, the `timeout(1)`
  convention, reads as `timeout`.

  | `command` exit | `result` |
  | --- | --- |
  | 126 or 127, or `tool_version_cmd` failed | `error` |
  | 124 | `timeout` |
  | any other nonzero | `fail` |
  | 0 and some control `missed` | `vacuous` |
  | 0 and every control `caught` (or none) | `pass` |

- A control's `outcome` is `caught` or `missed`; `exit` is its exit code, always.
  Every manifest control is listed, in manifest order, even when `command`
  failed.
  - It is `missed` under every expectation when it exits 0, 124, 126 or 127
    (it did not run to a rejection, so it proves nothing) or with a negative
    status (the process was killed by a signal). `expect_exit` may not name
    124, 126 or 127.
  - With `expect_exit` set, the exit must be in it, else `missed`. With none,
    129 to 143, 152 and 153 are `missed`: 128 plus a signal that terminates
    by default (1 to 15), XCPU or XFSZ. 150 is not in the set: it is
    spock's syntax error, and signal 22 stops a process without killing it.
  - With `expect_output` set, `re.search(expect_output, output)` must find a
    match in the control's combined stdout and stderr (bytes that do not
    decode are replaced), else `missed`.
  - Otherwise it is `caught`; with neither key it is `caught` unconfirmed.
- `tool_version` is the stripped stdout of `tool_version_cmd`; it is empty when
  the manifest has none or when the version command failed.
- `bounds` is copied from the manifest, `{}` without one.
- `assumptions` has one row for each line of a `covers` or `spec` file (files
  that are not UTF-8 are skipped) and kind of marker it contains. A file that
  is not UTF-8 is never scanned for markers, and a change to it still escalates
  the unit: with `formal: <id> covered code changed` for a file under `covers`,
  with `formal: <id> spec changed` for one under `spec`. A marker is a
  `trusted_markers` string; its `kind` is its leading identifier when that is
  `assume`, `sorry`, `axiom`, `admit` or `external_body`, else `trusted`
  (`assume(` gives `assume`, `#[verifier::external_body]` gives `trusted`).
  Verus's `trusted_markers` are `assume(`, `admit(`, `external_body` and
  `assume_specification`: `assume(` gives `assume`, `admit(` gives `admit` and
  `assume_specification` gives `trusted`, since `assume_specification` is not
  one of the known kinds.
- `runtime_s` is the wall time of `command` alone. `budget_s` is the manifest's,
  `null` when it has none (a property with no target is never over it).
  `over_budget_reason` is the text of `--over-budget-reason` when `runtime_s` is
  over `budget_s`, else `""`; a run over target with no reason prints a second
  line saying so.
- **The report.** `command` runs with `PSTACK_FORMAL_REPORT` set to the absolute
  path `<statedir>/formal/<id>/<head>.report.json`; every negative control and
  `tool_version_cmd` runs with the variable removed, even when the caller's
  environment holds it, because a control runs a mutant whose report would
  describe the mutant. The tool, or a wrapper the manifest's `command` names, may
  write a JSON object there. Both keys are optional and unknown keys are ignored:

  ```json
  {
    "models": [
      {"name": "fixed", "outcome": "pass", "detail": "3 states", "expect": "ok", "bounds": {"MAX_GRANTS": 3}},
      {"name": "before_fix", "outcome": "fail", "detail": "trace of 7 steps", "expect": "bug", "violated": "no_stale_write", "bounds": {"MAX_GRANTS": 3}}
    ],
    "counterexample": "target/spock/before_fix.trace"
  }
  ```

  The run reads it right after `command` returns, before the first control. A
  `models` entry holds `name` (a `[[property.model]]` of this property, at most
  once), `outcome` (`pass`, `fail`, `vacuous`, `error` or `timeout`), `expect`
  (the manifest model's), `bounds` (`{name: int}`, non-negative integers, not
  booleans), and optionally `detail` (a string, kept as `""` when absent) and
  `violated` (a string, only with `outcome` `fail`). The result file's `models`
  holds these entries as written; the report never raises a result, only lowers
  it, so `command` exits 0 when every model behaved as expected. `result` is the
  most severe, by `error`, `timeout`, `fail`, `vacuous`, `pass`, of the exit
  result and each model's reading:

  | Model | Reading |
  | --- | --- |
  | `ok`, outcome other than `pass` | that outcome |
  | `ok`, `pass`, a floored bound missing from `bounds` or below its floor (the property's `floors` overlaid by the model's) | `vacuous` |
  | `ok`, `pass` otherwise | `pass` |
  | `bug`, `fail` with `violated` equal to the manifest's `breaks` | `pass` (caught) |
  | `bug`, `error` or `timeout` | that outcome |
  | `bug`, anything else | `vacuous` |
  | manifest `ok` model missing from a report that has `models` | `vacuous` |
  | manifest `bug` model missing from a report that has `models` | none; the kitchen only warns, since a control may prove it, while joo still flags any manifest model a result omits (the `models` bullets above), so the review sees it |

  No report, or a report with neither `models` nor `counterexample`, leaves
  `result` and the file's keys as without the sidecar. A report with a valid
  `counterexample` and no `models` keeps today's `result` and adds only
  `counterexample`. A report that is not JSON or UTF-8, or has
  any problem gives `result` `error`, `report_problems` listing each problem
  (every string starts `report: `), and no `models` or `counterexample`. The
  problems are:

  - `report: not valid JSON` (not JSON or not UTF-8) and `report: not a JSON
    object`;
  - `report: models is not a list`, and for an entry `report: models[n] is not an
    object`, or a `name` that is not a non-empty string, not a model of this
    property or a duplicate, an `outcome` outside the five, a `detail` that is
    not a string, an `expect` that is not `ok` or `bug` or differs from the
    manifest's, a `violated` that is not a string or comes without outcome
    `fail`, and `bounds` that is not an object of non-negative integers;
  - `report: counterexample` that is not a non-empty relative path without `..`,
    that does not name a regular file (not a symlink) inside the repo, or that
    could not be copied.

  A valid `counterexample` is copied to `<head>.counterexample` before the
  controls run, and the result records that absolute path whatever `result` is
  (a malformed report records none), so it survives a `cargo clean`.

It prints one line for each property, `formal: <id> <result> <runtime_s>s
(budget <budget_s>s) <path>` (`budget none` without a target), then the lines a
report adds: `formal: <id> report: <problem>` for each problem, `formal: <id> model
<name> <reading>: <why>` for each model whose reading is not `pass` (`why` is
`reported <outcome>` whenever the reading has no other reason: an ok model that reported
`fail`, `error`, `timeout` or `vacuous`, or a bug model that reported `error` or `timeout`; and
`not reported` for an omitted ok model) and `warn: formal: <id> report omits bug model <name>`.
It exits 0 when every result is `pass`, else 2. A second run at the same head replaces the file.

```json
{
  "schema": "open-pstack.formal-result/1",
  "property_id": "daily-run-lease-fencing",
  "tool": "spock",
  "tool_version": "<output of tool_version_cmd>",
  "command": "spock test --no-cache services/coach-engine/specs",
  "commit": "<40-character sha of the reviewed head>",
  "manifest_path": ".agents/skills/formal-daily-run-lease/formal.toml",
  "manifest_hash": "<git blob oid>",
  "covers_paths": ["services/coach-engine/src/daily_coaching/runs.rs"],
  "spec_paths": ["services/coach-engine/specs/daily_run_lease.spock"],
  "covers_hash": "<sha256 hex>",
  "spec_hash": "<sha256 hex>",
  "result": "pass",
  "negative_controls": [{"id": "before-fix", "outcome": "caught", "exit": 12}],
  "models": [
    {"name": "fixed", "outcome": "pass", "detail": "", "expect": "ok", "bounds": {"MAX_GRANTS": 3}},
    {"name": "before_fix", "outcome": "fail", "detail": "trace of 7 steps", "expect": "bug", "violated": "no_stale_write", "bounds": {"MAX_GRANTS": 3}}
  ],
  "bounds": {},
  "assumptions": [],
  "runtime_s": 1.4,
  "budget_s": 5,
  "over_budget_reason": ""
}
```

## Handoff to the judge

- `formal run` writes `<statedir>/formal/<property-id>/<head>.json`.
- `kitchen.py formal results --head <sha>` prints the paths of that commit, one per line, and nothing when `formal run` has not run there; `--head` takes any revision (default `HEAD`) and `results` never runs a tool.
- The master passes them to joo with `--formal-result <path>`, repeatable, one
  per file; the verify packet lists the same paths for the verifier.
- The review note cites the paths next to `engine:` as the record, not as
  transport.
- With no flag joo checks the manifest diff only and says "result not supplied".
- joo runs the result-file checks after model review, outside its reviewer cache
  key.
- joo's run manifest records the result paths and their hashes, so a resumed
  review is deterministic.
- joo diffs each manifest at base and head, and flags any change that removes or
  weakens a guarantee:
  - a weakened `statement`, or weakened content of a spec file;
  - a removed or changed `covers` or `spec` glob (an added glob is no
    weakening);
  - a reduced bound, or a lowered or removed floor;
  - a changed `breaks`;
  - a model bound below its floor;
  - a changed property `command`, negative control `command` or replay
    `command`;
  - a removed property;
  - a removed negative control, or a control that drops `expect_exit` or
    `expect_output`, names an `expect_exit` code the base does not, or changes
    its `expect_output` pattern, which weakens it as a dropped id does (a
    control with neither is `caught` unconfirmed). Removing a code can only
    turn `caught` into `missed`, and `12` and `[12]` are the same list, so a
    narrowed list is no weakening. Whether one regular expression accepts less
    than another cannot be read off a diff, so any `expect_output` change
    counts;
  - a removed model, model invariant, replay, `covered`
    function or `retained_tests` entry;
  - a model's changed `expect`;
  - a changed `kind`;
  - a demoted `tier` (`fast`, then `behavioral`, `landing`, `scheduled`, each
    running less often); the reviewer asks for the reason, as with
    `over_budget_reason`;
  - an added `assumptions` entry;
  - a removed `trusted_markers` entry;
  - `block` turned from true to false;
  - a new `subsumes_tests` entry.

## Escalation (A5)

`classify` escalates a unit when it touches a property. It names each cause on
an `escalate:` line, and `kitchen.sh dispatch` stamps them into the brief:

- `formal: <id> covered code changed`: a file the property's `covers` globs
  match differs between the range's merge-base and its head, or a covered file
  was added or removed;
- `formal: <id> spec changed`: the same for `spec`;
- `formal: <id> manifest changed`: the manifest that holds the property differs
  (the whole `formal.toml` blob, so every property in it); a property new at
  head counts all three;
- `formal: <id> removed`: the property is at the base and not at the head;
- `formal: <id> new trusted marker <kind> at <path>:<line>`: a `trusted_markers`
  hit in a covered or spec file that the base tree does not hold, with
  ` (block = true: land-check refuses)` when the property blocks (below);
- `formal: manifest <path> does not parse at <sha12>` (or `property <n> is
  malformed`, or `property <id> is in <a> and <b>`, or `property <id> is defined twice in <a>`): a manifest of either end
  that cannot be read, or a property id that two manifests of one revision both
  define or one manifest defines twice (the first keeps it). Nothing raises: a wrongly typed value is
  read as absent.

Every weakening on the judge's list above changes a manifest, a spec file or a
covered file, or removes a property, so classify escalates it (`manifest
changed`, `spec changed`, `covered code changed` or `removed`); naming which
weakening it is stays with the judge's list.
The kitchen keeps no second copy of that list.

A hit is new by kind, path and line text, counted against the base tree: a line
that only moved is no hit, three identical lines against two at the base are
one hit, and a property new at head over code that already holds a marker has
none. The markers searched are the union of the base's and the head's
`trusted_markers`, so dropping an entry in the same range cannot hide a hit.
A property blocks when `block` is true at the base or at the head, and the scan
visits every property of either end: one removed at the head, or whose manifest
no longer parses there, is still scanned over its base covers and spec paths
with its base markers. So lowering `block`, or removing a blocking property,
takes effect at the next landing, not in the stack that does it.

In range mode (`--base`, `--head`) every read starts at the merge-base of the
two, the commit the change is diffed from, so a trunk that moved a manifest is
not the unit's change.

A Scope (`--paths`) and the working tree (`--working-tree`) have no revision
pair, so there are no fingerprints and no marker scan: `formal: <id> scope
covers <path>` names the first changed path a property's `covers` or `spec`
globs match (a glob for files that do not exist yet stands for one file it
would match), `formal: manifest <path> in scope` names a changed path that is
itself a formal manifest (whether or not `[escalate].paths` lists it, so a
manifest edit never classifies routine), `formal: scope <glob> may write a formal
manifest` names a Scope glob (`--paths` only) that could match a formal manifest path, such as
`.agents/skills/formal-new/**`, `.agents/skills/formal-new/*.toml`, `**/formal-new/*`, `**/formal.toml` or `**/*.toml`, where no
manifest exists yet: a glob escalates when it matches the stock manifest path, the manifest path under one of its own `formal-` segments, or `formal.toml` in its own directory, whatever its last segment is. This is a heuristic over the glob's text with `land-check` as its backstop, since a manifest a unit creates is a touched property that needs a result before landing (a glob with no literal text once `*`, `?`, `/` and bracket classes are removed, like `**`, `**/*` or `*/**`, does not count, and a
glob whose expansion already names a manifest gets the `in scope` line only), and `formal: manifest <path> does not
validate` stands for a manifest on disk that fails `formal validate`, whose
properties are then not read. Under `--at REV`, a Scope reads the formal manifests of that commit, not the working tree's. This is the rule that decides a unit's class: `kitchen.sh step` records
the class of the range it runs and enforces nothing, so the class a unit runs
under is the one dispatch gave its Scope. The result also carries
`formal: {touched, new_markers}` as data.

`classify` cannot block, so `block = true` is a landing rule, and `land-check`
is where it is enforced. It makes one pass over the stack, from the landing base
(the recorded `.landing.parent`, else the merge-base with trunk) to HEAD, and
runs no tool:

- A property the stack touches (`formal_touched`: its covered code, spec or
  manifest differs from the base) needs a result file for exactly the landing
  head, `<statedir>/formal/<id>/<head sha>.json`, that `formal run` wrote. It
  satisfies the property when it reads as a result object, its `commit` is the
  head, its `covers_hash`, `spec_hash` and `manifest_hash` equal the hashes
  recomputed from the head's tree, and its `result` is `pass`. A `pass` of an
  earlier commit with the same hashes does not count, so a commit on top of a
  passing run asks for a new run.
- `manifest_hash` is the whole `formal.toml`, so editing one property of a
  manifest requires a result for each property in it. No tier exempts a
  property: a touched `scheduled` or `behavioral` property is run before landing
  too.
- A property the stack removes needs no result; its removal escalates and the
  judge reviews it.
- A property that blocks (true at the base or at the head) and has a new
  trusted-marker hit refuses, whether the same stack drops the marker entry,
  lowers `block` or removes the property.
- A manifest of the head that does not parse, a malformed property in one, a
  property id that two manifests both define, or a manifest at the head with no
  landing base, refuses.
- Result files are unsigned state a role can write, so `land-check` never trusts
  one: it recomputes the three hashes and the commit and refuses a file that does
  not match, naming which part differs.
- A repo with no formal manifest prints and refuses nothing.

The output is one line per touched property that is satisfied, and a problem
line (exit 2) for each that is not. One property can get two problem lines, a
`does not match the head` line and a `result is` line:

| Line | Meaning |
| --- | --- |
| `formal: <id> pass <n>s of <m>s` | a matching `pass`: its runtime against `budget_s` (`formal: <id> pass <n>s` when the result has no `budget_s`) |
| `formal: <id> has no result at <sha12>; run kitchen.py formal run --id <id>` | no result file for the head |
| `formal: <id> result at <sha12> is unreadable (<path>); run kitchen.py formal run --id <id>` | a result file that is not a JSON object with the result keys and `runtime_s` |
| `formal: <id> result is <result> at <sha12>` | `vacuous`, `fail`, `error` or `timeout` |
| `formal: <id> result at <sha12> does not match the head (<parts>)` | `commit`, `covers`, `spec` or `manifest` differs |
| `formal: manifest <path> does not parse at <sha12>` | a manifest of the head that is not valid TOML |
| `formal: manifest <path> property <n> is malformed at <sha12>` | a property that is not a table with an id (`property list` when `property` is not a list) |
| `formal: property <id> is in <manifest> and <manifest> at <sha12>` | one id defined in two manifests |
| `formal: property <id> is defined twice in <manifest> at <sha12>` | one id twice in one manifest (the first is kept) |
| `formal: <id> new trusted marker <kind> at <path>:<line> (block = true)` | a blocking property gained a hit |
| `formal: no landing base; run verify --landing --parent REF` | a manifest at the head and nothing to diff from |

## Time budgets

`budget_s` is a target, not a limit. The runtime is measured at landing; a run
over target needs a stated `over_budget_reason`. `land-check` prints each
touched property's runtime against its target (`formal: <id> pass 9.5s of 5s`),
adds ` (over target: <reason>)` when the result records a reason, and warns
`formal: <id> over target with no reason` when it records none. Neither refuses. A check over about 120 s moves
to `behavioral` or `scheduled`; it is never dropped.

## Test subsumption

v1 is record-only: `subsumes_tests` is recorded and no test is deleted. v2 comes
only after joo has reviewed at least 3 recorded cases. A model separate from the
code never subsumes tests on that code.
