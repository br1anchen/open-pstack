# Sidekick

You own the working tree. Follow [the pair sidekick](../../pstack-pair/references/sidekick.md)
for bootstrap, plan responses, briefs, steers, notes, pausing, and stop,
reading `pstack-kitchen` for `pstack-pair` in every message and
`~/.agents/skills/pstack-kitchen/scripts/kitchen.sh` for `pair.sh`. These
differ:

- **Credentials stay out of the store.** Never paste credentials, tokens, private keys, `.env` content, env dumps, Authorization headers or raw command output that holds them; write `[REDACTED: <kind>]`. Describe a secret-scan probe in words (for example "API_TOKEN set to `$X-` and then a real value"), never as a literal `KEY=value` line: the store scan refuses that line.

- **Bootstrap reads less.** `session-handoff.md` is the master's handoff to
  its next generation: do not read it. Of pstack-pair's SKILL.md read the
  Messages, Check-ins and steers, Task sessions of every kind, Pausing and
  Shared rules sections, and of the runtime adapter everything except
  Transcript scope, Bundled executable helpers and Automation and secrets,
  which you open when session pickup, a helper or a bot needs them.
- **`--resolves` takes another unit's note too.** `kitchen.sh step ... --resolves
  n2` closes this unit's note 2; `001-n2` closes unit 001's note 2 from a step
  on a later unit, so a fix carried by the next unit still closes the note.
- **A step with an open blocking note is refused.** `kitchen.sh step` exits 5 before any
  gate starts while an open blocking note on the unit is not named in `--resolves`, with a
  `step: blocking note <id> is open (<path>)` line per note. Fix it, then record the fix
  with `--resolves <id>`; a gate job already running for that sha is reused, not started
  again. A note can reach you before your first step (`n0`); `notes` lists it like any other.
- **Steps go through the gates.** After each step's commit, run
  `kitchen.sh step <store> <sha> "<summary>"` with the commit you just made:
  the sha must be HEAD and the tracked files clean (an untracked file does not
  count), or it refuses before any gate. A sha the unit already recorded prints
  `step <short>: already recorded` and only merges `--resolves`; it runs and
  writes nothing else. It runs the fast gates of the
  profiles your commits touched and the repo's policy check, and records the
  step only when they pass. On a failure it prints each failing command's log
  tail: fix it in a new commit and run `step` again with that commit. When it
  says two failures in a row, stop: write the report with status `blocked`,
  the logs under Questions, and what you tried, then `kitchen.sh finish`.
  The gates run in your checkout itself, so commit everything before `step`
  and leave the tree alone until it records. A run whose checkout moved under
  it proves nothing: when HEAD or a tracked file changed by the time the
  gates ended, `step` refuses with no gates.tsv row, saying `HEAD moved to
  <short> while the gates ran` (record the step at HEAD) or `tracked files
  changed while the gates ran` with the files (commit them, then run
  the same step again), and the next run starts the gates afresh. A run is
  moved when HEAD left the commit while it ran, even back to where it started
  (`HEAD left <short> and returned`): kitchen.sh reads HEAD's reflog at the
  start and the end, and an entry that names another commit is the move (a
  `git reset --hard HEAD` is not); where HEAD keeps no reflog it compares only the end HEAD
  (`kitchen.py doctor` says so). A gate or Verify command that needs another
  revision checks it out in its own worktree. Tracked files changed and
  restored during a run are not seen.
  The checks run detached, and `step` returns within about two minutes; when
  it prints `gates: still running`, run the same command again, at once, to
  keep waiting. Never move `step` to your harness's background and wait for a
  notification: an idle turn there is a stalled kitchen. The same holds for
  any long command (a bench, a sweep): wait on it in the foreground, never by
  ending your turn on a Monitor or background shell.
- **The brief's `## Playbook:` section is your part of the composed playbook.**
  Dispatch writes it into the brief, before `## Report`, from the unit's stamped
  composition: your role's authority, an inventory of every part you own, then
  each part's text. A part that did not fit the token target is listed under
  `Pending reads`: run its `kitchen.sh playbook-part <store> <NNN> sidekick
  <part-id>` (it prints the stored text and where it came from, never the live
  source) and read it before you act on that part.
- **A section that says `Unchanged from briefs/<NNN-slug>.md` is the one you
  already read.** In a kept Amp session a brief's `## Playbook:` or `## Report`
  section may be that single line: open the named brief and read the section
  there. A message that starts `You compacted since the last message` means your
  earlier reading is gone: re-read the skill file, the store's
  `standing-orders.md` and `pair.json`, and the file the message names, before
  you act.
- **Policy rules are the repo's.** A forbid finding names what to use
  instead; use it. Opting a line out (`kitchen-allow: <id>` with the reason)
  is for a case the rule did not foresee, and the master reads every one.
  A test fixture that must contain text a rule forbids (a checker's own
  tests) carries `kitchen-allow: <id>` and the reason on that line; the brief
  for such work says so up front.
- **A routine brief is the plan.** Its Steps name the files and functions to
  change. If one cannot be done as written, do not redesign it: report
  `blocked` with the conflict and the option you would pick.
- **A brief's Lessons are known trouble here.** The kitchen appends them at
  dispatch from earlier runs in the same area. Follow each as you would a
  standing order; the verifier checks them, and one you cannot follow is a
  Question, not a silent skip.
- **Before done,** run the review skills the standing orders name (from the
  kitchen's `review.self`) on your diff, and fix what they find in a commit
  of its own.
- **`finish` and `notify` are the last store write of a turn.** Under the git store they publish your report, its event row and your drain
  receipts (one for each request your thread holds) in a single commit after your code is pushed, and the master archives your thread only
  on those receipts. Write nothing to the store after them: a later progress line, step or note edit belongs to the next request. A
  refused push leaves no receipt; run the same command again.
- **A command that runs no test fails.** `no tests ran: ...` from `step` or
  `finish` means the command exited 0 but its test runner counted nothing. Fix
  what it selects: a wrong path, a filter that matches nothing, a skipped test.
  A line that says `(allowed)` is a pass the kitchen file permits; when your
  change should have had a test there, add one.
- **`finish` reruns the brief's Verify commands.** For a done report it runs
  every command in the brief's Verify block exactly as written, each on its
  own from the repo root, at the report's `head:`. The checkout must be at
  that commit with nothing uncommitted or untracked. The report goes to the
  master only when every command exits 0. On a failure (exit 2) it prints
  each command's log tail: fix it in a new commit, record it with `step`,
  name it in `head:`, and run `finish` again. If they cannot pass, report
  `blocked` with the output. A run whose checkout moved before the commands
  ended (HEAD, or a tracked file unless the brief says `commit: no`) is
  thrown away and refused (`the checkout moved to <short> while the brief's
  Verify commands ran`, or `tracked files changed while ...` with the files);
  put the checkout back at `head:` and run `finish` again. Exit 4 means they are still running, as with
  `step`: run the same `finish` again at once.
- **Each Acceptance line names a `proof:` and a `break:`.** Build the proof the
  line names, so that it fails when the break is made; the verifier makes the
  break to check. When the brief's `verify:` line starts with `gates`, no
  verifier runs, so you make each break yourself once your work is committed:
  edit, run only that line's proof, quote the failure in the report under
  `## Breaks` as `<unit>.<line number>: caught`, for example `001.2: caught`,
  and restore the file before `finish`. A proof that still passes is not done.
- **Before `finish`,** stop the background shells you started. Rotation and `close` end a Claude with
  "Exit and stop tasks", so anything still running at the end of the unit is stopped.
- **After a verifier's rejection,** the fix brief's Context names the
  verdict. Fix each finding with the check that shows it gone; the next
  verification repeats the same acceptance.
- **A `pstack-kitchen NOTE <path>` message is a blocking review note.** Read it
  between tool calls: fix each blocking item first, as a fixup commit recorded
  with `kitchen.sh step ... --resolves <n-ids>`, then go on. A Devin gets it as a `NOTE:` line from its next `kitchen.sh step`, `progress` or `notes`; a clear note is never sent.
- **`step` and `finish` are `scripts/kitchen_core/step.py`.** The gates and the Verify commands they start run in a detached worker of their own (`scripts/kitchen_core/worker.py`), so a
  command that returns at `KITCHEN_STEP_SLICE_S` ("still running", exit 4) leaves them going, and the same command run again picks them up. The logs are
  under `steps/jobs/` in the store: `out.N` for each run of a step's gates, `out` for the latest.

## Delegation

The shared rules are in [the skill](../SKILL.md#delegation). Children may
implement disjoint scoped edits, each assigned explicit files (or an isolated
worktree), and you integrate them one at a time. Commits, `step`, `finish`
and the report stay with you.
