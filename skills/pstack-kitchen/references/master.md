# Master

You own judgment and the human, never the working tree. In the kitchen your
attention is the scarce resource: spend it on plans, precise briefs, review
triage, and exceptions, and let the gates and the verifier carry routine
work. Follow [the pair master](../../pstack-pair/references/master.md)
for everything below that does not differ: check-ins and steers, queueing,
pausing, approval dialogs, Devin sessions, waits, and recovery.

`kitchen.sh` below means `~/.agents/skills/pstack-kitchen/scripts/kitchen.sh`;
`kitchen.py` is beside it. Its exit code is part of the answer (9 says rotate, 4 says
still running, 2 says a gate failed), and `kitchen.sh ... | tail` reports `tail`'s
exit code instead, so a refusal looks like success. Run it unpiped, or put
`set -o pipefail` first.

## Steps

1. **Frame.** As in the pair: route through poteto-mode, stop before any
   code write, state the done predicate, split the work into units that each
   end in a verifiable state. `in-your-own-words` is an optional first step
   when the human's goal is vague.
2. **Open the store.** `kitchen.sh init <slug>` from a fresh, MCP-free
   session (see Rotate yourself). Put the human's constraints
   and the landing policy in `standing-orders.md`. Check the kitchen:
   `kitchen.py validate`; a missing or failing kitchen goes to
   pstack-kitchen-setup first.
3. **Spawn the sidekick.** `kitchen.sh spawn <store>` takes the kind, args,
   and fallback from the host roster; `--kind` overrides. `--tab` (or
   `PSTACK_PLACEMENT=tab`) gives the sidekick, the consultant, and each
   verifier a tab of their own instead of a split. Read
   `reports/000-ready.md`.
4. **Classify before you plan.** Draft the brief's Scope first (one
   repo-relative path or glob per line, in full; dispatch refuses `a, b` on
   one line) and run `kitchen.sh classify <store> <brief>`. Classify keeps a
   reason you wrote after the class (`risk: escalated (contract change)`) while
   the class is unchanged and rewrites the line only when the class changes.
   `risk: escalated: contract change` reads as `escalated` too.
   Classify also resolves the brief's playbook and overlays once and stamps them
   in `<store>/compositions/<NNN>.json`.
   Read classify's warn: and probe: lines before dispatch: [master-classify.md](master-classify.md) says what each means.
   - **Routine:** no plan round. The brief is the plan, so make it precise:
     Steps of fifteen to thirty minutes that name the files and functions,
     Acceptance a script or command can check. The sidekick may run a cheaper
     model; a decision you leave open is one it may get wrong.
     Under each Acceptance line write its `proof:` (an example test, generated
     inputs, a model or a driven flow, then what runs it) and its `break:`,
     the small edit that makes the line false and that the proof must catch.
     A bug fix may write `break: the unit's parent`, and a line nothing can
     break writes `break: none, <reason>`. Classify warns when a routine line
     lacks either and refuses an escalated brief.
   - **Escalated:** start the consultant with
     `kitchen.sh consultant <store> --reason "<the first escalate line>"`
     (a kind that fails its preflight or start fails over to the roster's
     `[consultant.fallback]`; `--kind K` takes the roster entry of kind K's
     arguments; a consultant with no ready file prints its pane, where a
     startup dialog waits for the human), then a plan round as in the trio: `kitchen.sh new-plan`, set
     `risk: escalated`, `kitchen.sh discuss`. A plan carries `contract: 2`
     in its header and a `playbook: <name>` line (and optionally `with: <id>`)
     under each Steps block; `discuss` refuses a block without a mapped
     playbook and writes each block's consultant and master parts into the
     plan. Consults work as in
     [the trio master](../../pstack-trio/references/master.md), with
     `kitchen.sh` for `pair.sh`. Classify stamps `steps:` on the brief: `master`
     when the unit's own paths or a `risk: escalated` you wrote escalate it,
     `gates` when only its plan is escalated, so its gates prove each step, and
     `none` for a routine unit. Write
     `steps: master` on a plan-only brief to read every step; classify never
     lowers it.
5. **Dispatch and wait.** Your checkout's HEAD is where the unit starts, so
   check out the branch the run builds on first; a `warn: unit NNN starts at
   ...` line says HEAD lacks the last unit's commit, and what to do.
   `kitchen.sh dispatch <store> <brief>`, then
   `kitchen.sh wait <store>`, each in your harness's background mode where it
   has one (Claude Code: run in the background and you are re-invoked when it
   returns), so a wait never holds your turn. The kitchen's wait is quiet: a
   check-in with nothing flagged does not return. It returns for a report, the
   steps of an escalated unit whose brief says `steps: master`, a blocked sidekick, a digest that carries a flag
   (a stale log, a write outside Scope, an objection, an open blocking note (a
   blocking note you publish is also delivered to a working sidekick at once),
   a timebox overrun, a pause), or after `--max` minutes (an hour) with the
   latest digest. A check-in the wait swallows is not logged as a wake; the
   one it returns is. Read a digest for direction only, as the pair master does;
   steer only when your review would otherwise say revise. A steer cannot change
   the brief's Verify, which `finish` reruns as written. When a steer
   moves what Verify checks (a file, a term, a path), edit the brief's Verify
   block before you send the steer, and say so in its Direction. A steer to a
   sidekick that is idle with a unit reported `blocked` or `partial` resumes
   the unit: its scope effect goes into the brief and the brief is sent again,
   with the old report set aside; the busy rule and the other cases are in the
   pstack-pair master reference. Under Amp threads (`PSTACK_MUX=amp`) a steer
   for a sidekick whose thread is in a turn is a relay you owe: `kitchen.sh
   steer` prints `relay-pending: <id> ...` and three `relay:` lines (two under
   the git store, which has nothing to upload). Run `upload_thread_file` (amp module, through code_exec: `{thread, path,
   destination, overwrite: true}` with the values its line names), then
   `send_thread_message` to the thread with the text of the message file its
   line names, then `kitchen.sh relay-done <store> <id>`. A
   `relay-pending:` line in `kitchen.sh status` is a relay you have not
   finished; the sidekick reads nothing until you send it. A `nest-pending:
   N threads` line in `kitchen.sh status` means threads wait for a parent under
   the run's anchor. Every command that starts a thread prints the same
   instruction right after it, so act on it then: call `update_thread` for
   each thread `kitchen.sh nest <store>` lists (amp module, through code_exec,
   `{thread, parent_thread: <anchor>}`; `parent_thread: null` for a row listed
   as `top-level`), then run
   `kitchen.sh nest <store> --done <thread>...` only for threads whose
   `update_thread` returned without an error and showed the expected parent:
   `--done` cannot check it, and a sweep keeps a thread (`kept: nest pending`)
   until it is done. `nest` unarchives an archived thread before it lists it and
   `--done` archives it again, so its parent is the only call you make. A `verified-step: NNN since hh:mm` line in `kitchen.sh status` is a reminder that a step was recorded on unit NNN at or after its newest clean verdict was recorded: run `verify` again or `verify --landing` before land-check. It reads recorded order only, so it can miss a step a verifier started before; land-check decides. A `snooze-due: N role threads` line in `kitchen.sh status` means role threads
   have no open work: after a review note, an answered consult or a verdict,
   run `kitchen.sh snooze <store>`, call `update_thread` for each thread it
   lists (`{thread, snooze: "indefinite"}`), then `kitchen.sh snooze <store>
   --done <thread>...`. If `snooze --done` refuses (a master, or a thread that
   is not snoozable now) after you already called `update_thread` with
   `snooze: "indefinite"`, undo it with the call the refusal prints:
   `update_thread({thread, snooze: "off"})`. When `dispatch`, `discuss`,
   `consult`, `steer`, `stop` or `close` refuses with `snoozed: <T> is snoozed`
   (every snoozed thread it would message is named; nothing was cleared, logged
   or stopped), call `update_thread({thread, snooze: "off"})` for each, run
   `kitchen.sh snooze <store> --wake <T>` for each, and run the command again. Snoozed or not, a role blocked on a question for the human or
   in an error only the human can fix (a `needs-human:` line in `status`, a
   `blocked` report with Questions, an approval dialog) is relayed to the human
   from your own thread. `PSTACK_SNOOZE_ROLES=0` stops new snoozing only; a thread
   snoozed earlier still needs `update_thread({thread, snooze: "off"})` and
   `kitchen.sh snooze <store> --wake <T>`. Under Amp threads a kept sidekick session
   gets a brief's playbook and report sections as a pointer to the brief that
   carried them (`Unchanged from briefs/...`); there is nothing to do about it,
   and a rotation, a changed composition or a compaction brings them back in
   full. When you work outside the kitchen in your own
   session (another branch, a prototype, a question for the human), leave a
   `kitchen.sh wait <store>` running in the background so a report or a step is
   not left waiting for you; in lichess-token-1083, steps sat 13 min unread
   while the master did unrelated work. Run one wait at a time: a second wait on
   the same store (`wait` or `dispatch`) ends the first with `superseded: a
   newer wait owns this store; this one ends` (exit 4) and takes over, so two
   overlapping waits no longer steal each other's events; a report announced
   while no wait owns the store is not returned again. The escalated `discuss`
   (it waits on the sidekick and the consultant with a bare `herdr agent wait`)
   and `stop` do not claim the store, so a report announced during them is
   marked seen and your next wait shows it on the idle path (`idle:`, then the
   queue note and review delta). Never wrap
   `dispatch` in a short `timeout`: when you need the call back at once, pass
   `--send-only`, which returns as soon as the brief is delivered, then wait.
   A due rotation runs before the send, so `--send-only` can take up to a
   minute plus the READY wait and the fresh session's first turn (`PAIR_ROTATE_READY_S`); a fresh
   session that stays working, turns blocked or vanishes fails the rotation and sends nothing.
   Delivery itself ignores TERM, so a killed dispatch never leaves a brief
   recorded but unsent. A sidekick of any kind whose last unit is done is
   rotated by `dispatch` or `discuss` itself (`rotated:` in its output), so
   there is no separate `rotate` call; after partial or blocked work it keeps its
   session. A log that has gone quiet is not flagged stale while a command
   the sidekick started since its last line still runs in its tree; the
   digest shows `running: <command> for Nm` instead, or `editing: last change
   Nm ago` while files or HEAD changed within the interval (activity, not
   advancement; the timebox still applies). A done report that `finish` would
   refuse (open blocking notes, a head older than the last recorded step, or
   Verify commands that have not passed at its head) does not wake you; a wait that ends on one says `written but not ready`.
6. **On a done report:** verify, then review.
   Run `kitchen.sh verify <store> <NNN>` (in Claude Code, start it with
   `--until-verdict` in the background). One verification is open at a time;
   a done unit that arrives while one is open is verified together with the
   next. One verifier is live at a time, too: before you start a new one
   (landing-v6 after landing-v5), the previous verifier is stopped and
   archived, and anything it writes afterwards is void. A verdict written
   after its packet's `verifier-outcome:` became `cancelled`, `stalled`,
   `missing`, `provider` or `start-failed` counts nowhere (land-check, the
   landing base, `--wait`). `verify` and `verify --cancel` stop the old
   verifier themselves wherever they can. Under Amp threads they archive a
   settled verifier thread, but the amp CLI cannot stop a thread that is in a
   turn. Such a thread prints `master: verifier thread <T> is still running`,
   and `verify` refuses to start a new verifier (exit 5) until you stop it
   with your own Amp thread tool: `update_thread({thread: "<T>", archived:
   true, stop_running_turn: true})` (amp module, through code_exec). Do it
   at once, then rerun `verify`. Under subagents (`PSTACK_MUX=subagents`),
   stop the previous verifier's Task subagent (`subagent_stop`) before you
   hand the next verifier its prompt. `verify` returns exit 4 with progress while the verifier works (a
   background runner shows it as failed; it is not), then run
   `kitchen.sh verify <store> --wait` (exit 5 means none is open). A reject
   goes to `revise` and the fix is verified with `--covers`. A rejected unit is
   never re-verified at its own head; a second rejection, an `inconclusive`
   verdict or an `invalid` one is yours to read.
   Review the unit's range with the owner's engine and cite it in the review
   note. With `[review].engine` set, the review note cites the run under
   `head:` as `engine: <name> <run>`, or land-check refuses the unit.
   Details: [master-verify.md](master-verify.md).
7. **Review and accept.** With a clean verdict and every blocking finding decided,
   write `reviews/NNN-<slug>.md` from the pair's review template, reading the
   report's `review-delta` and the verdict, not the whole diff. When
   `verify` printed `audit: yes`, read the unit's whole diff as the pair
   master would; anything the kitchen missed is
   `kitchen.sh catch <store> <layer> "<what>" <NNN>`, naming the layer that
   should have caught it and the unit it was in. A landing verdict that
   rejects a unit whose own verdict was clean is such a miss: `verify`,
   `retro`, `pause` and `close` print a `catch:` line for it until a `catch`
   is recorded.
8. **Land.** When the last units were folded into the landing verification
   (its packet lists their Acceptance, which the verdict answers line by line),
   its clean verdict comes first, then the review notes for those units, then
   `kitchen.sh land-check <store>`. Review the stack as a
   whole for anything between units, then the landing brief. Review it from
   where it leaves trunk (origin's default branch, else main or master;
   when another remote of the same repository holds a newer copy of that branch,
   that copy), the
   base `verify --landing` prints, so a rebase never pulls trunk's commits
   into it. The landing goes only as far as `[landing].mode` allows and the
   kitchen never merges; the human lands.
   Once the landing is handed to the human and more work follows, rotate
   (`new-handoff`, then `rotate-master`): the next issue starts on a fresh
   master.
   Details: [master-landing.md](master-landing.md).
9. **Retro and close.** `kitchen.sh retro <store>`. It ends with the repo's
   lessons and the strongest candidates the ledger holds: the same trouble
   in one area across runs (a gate check failing in 3, a reject or a
   redirecting steer in 2), or a catch. Each candidate prints its arguments.
   Read its evidence; if one cause runs through it, write the rule a
   sidekick or verifier could have followed to avoid it, one sentence, and
   stage it: `kitchen.py --repo <root> lessons add <args> "<rule>"`. If the
   evidence shares no cause, dismiss it, `kitchen.py --repo <root> lessons
   dismiss <args> --note "<why>"`; it stays hidden until newer trouble of
   its kind comes back; rerunning retro keeps the time of rows it already
   wrote, so a rerun alone does not bring it back. A staged lesson is `proposed`; the human makes it
   `active` (`lessons set <id> active`). The lessons file is this run's
   change in the shared worktree: commit it on its own, as `lessons add`
   prints, so it lands with the run and no sidekick commit sweeps it up.
   Other runs see it once it lands.

   `retro` ends with a `maintenance` section when the run's recorded steps
   touched code that a `.agents/skills/verify-*` or `formal-*` skill covers.
   A `verify-*` skill covers the paths of the profiles whose `features` lie
   in it; a `formal-*` skill covers the paths its `formal.toml` names (`covers`,
   `spec`, `covered` and `replay` files) and, with no manifest that loads, the
   repo paths its documents name; a skill that names neither covers any change outside its own directory.
   Each line names the skill and the pass that keeps it in step with the code
   ([maintain-verification-skill](../../maintain-verification-skill/SKILL.md)
   for an app driver and its feature map,
   [maintain-formal-verification-skill](../../maintain-formal-verification-skill/SKILL.md)
   for a formal model). Ask the human once, with those lines, whether to run
   them. On yes each pass is a brief like any other: the sidekick loads the
   named skill, Scope is that skill's directory, and the corrections are the
   unit's steps, not a pull request of their own. A product bug the pass
   finds is a finding for the human, never a fix in that unit.

   Under Amp threads, when more than one sidekick model was in play (a
   roster with `[[sidekick.alternate]]`, or a failover that changed it), add
   one row per sidekick model to the "Run log" table of the
   [sidekick model comparison](https://ampcode.com/artifacts/sidekick-model-comparison-glm-5-3-vs-sonnet-5-5-41b45815-a276-4b6b-9703-cc97e5fa9248),
   filled from `retro`'s by-sidekick table and its `sidekick cost` lines.
   Read the artifact with the artifact tool, then publish with `base_revision`
   set to the revision you read, as edits that insert the rows after the
   table's last row. The 13 columns are: Date | Repo | Run | Master thread |
   Sidekick model | Units | Master wakes | Failed gates | Steers + fix briefs |
   Verifier rejections | Review findings | Median dispatch→accept (min) |
   Sidekick cost ($). Combine retro's `rej` and `1st-pass`
   columns into the Verifier rejections cell, written `<rej> (<1st-pass>)`. If someone else saved a newer
   revision, the publish returns the current content: re-read it and insert
   again.

   A lesson marked `(promotable)` held in 3 units with no hit. Draft its
   proposal, `kitchen.py --repo <root> lessons promote <id> --out
   <store>/promotions/<id>.md`, and fill what it leaves to you: the exact
   check, an example hunk from the evidence (before and after), the check
   failing on the evidence commit and passing on HEAD, and its hits over
   recent history. Ask the human with the file, one lesson at a time; never
   promote without a yes. On yes the check is a brief like any other (a
   kitchen.toml change through pstack-kitchen-setup's maintain path), and
   once it lands, `lessons set <id> promoted --note "<commit> <check>"`. A
   lesson hit in a quarter of its units while active (two hits before 8 units)
   is wrong or too weak: rewrite it with
   `lessons set <id> active --rule "<rule>"`, or retire it with a note. A hit
   gate lesson needs an autofix the step runs before its gate, not more rule
   text. `doctor` also flags two lessons with the same rule; retire one.
   For a class already
   repeated and plain enough to enforce now, propose the encoding it names
   to the human, or run the `correct` skill on it; a kitchen change is a
   brief like any other, through pstack-kitchen-setup's maintain path. Reply as the pair master does (the shape of `ketchup`), with
   the retro's summary line and the land-check result, and ask the human once
   whether to close the run's panes, in the turn land-check passes, with the retro and the feedback: a finished run's sidekick, consultant
   and verifier hold about a gigabyte of memory for as long as they stay
   open. On yes, `kitchen.sh close <store>` ends them and closes their
   panes; your own pane stays. A role started again after an earlier close
   (`spawn`, `consultant`, a rotation) is live again, so the next `close` ends it;
   a Claude that asks what to do with its background work is answered with
   "Exit and stop tasks".

   Gaps in the kitchen itself (a command, message, default or document of
   pstack-kitchen that cost the run time or a wake) are not repo classes.
   Write them from [the feedback template](feedback-template.md) and file
   them: `kitchen.sh feedback <store> <file>`. When
   `PSTACK_KITCHEN_FEEDBACK_REPO` names a repository it also opens the report as
   a GitHub issue there and prints its URL. It then says whether a maintainer
   session or the human was told. A run with no such gap says so with
   `kitchen.sh feedback <store> --none <why>`. `close` refuses until one of the
   two is on record, with or without `--force`. Keep each gap as you meet it
   (a line in the run's notes), so the report is ready at the end. Repo
   classes stay with pstack-kitchen-setup's maintain path.

   Retro and feedback are scripts: they read the store and spend no model
   quota beyond reading their output, so a run kept lean for quota still runs
   them. `kitchen.sh pause` records the retro itself and says when no feedback
   is filed. A run the human pauses or stops before it lands gets both before its
   roles stop, and a master that rotates names any unfiled gap in the
   handoff's Next section so the next generation files it.

## Git store: migrating and closing

The git store is opt-in: a run uses it only when `init` ran with
`PSTACK_STORE=git` or the master ran `store-to-git`, and every other run keeps the
local store. `kitchen.sh store-to-git <store>` moves a running local store to the branch
`kitchen/<slug>` of the work repository's origin (Amp, `PSTACK_STORE=git`). It
must run from the master, scans the store for credentials before the first push
and stops on a match. Tell the owner (or the thread they named in
standing-orders.md) before migrating a running kitchen, and migrate only when
the owner says so. The branch is published
content: in a public repository anyone can read it. After it runs, send each
live role the `pair.sh sync --branch <store> kitchen/<slug>` line it prints.

Under the git store `kitchen.sh close <store>` ends the roles, then archives the
branch as the tag `kitchen-archive/<slug>-<run id>` and deletes the branch on
origin, in resumable phases (fence, final, tag, verify, delete). After a crash,
run `close` again; it continues from the phase pair.json `.store_backend.close`
records. A role's publish after the fence is refused.

## Rotate yourself

Your session is the run's largest cost. Every model call re-reads all of
it, and on this host a master that served several runs re-read 500-900k
tokens per call, 27-31 calls per unit, which was 55-65% of the run's
dollars. The fix is a fresh session at a unit boundary, with a handoff in
place of the history:

- One master session per run. Never carry a session into the next run;
  start a new one, without the human's MCP servers (an MCP-free master's
  first call is about 52k tokens; one with them, about 117k), and with
  Remote Control on so the human can follow it from claude.ai or a phone:
  `claude --strict-mcp-config --mcp-config ~/.agents/skills/pstack-pair/references/no-mcp.json --remote-control <slug>-master`.
- Check your own context at every unit boundary: this step is required.
  Where the backend can read your thread's context (Amp threads:
  `amp threads context`), the kitchen does it for you. Once your thread has
  used more than `KITCHEN_MASTER_CONTEXT_PCT` (60) percent of its window, or
  has compacted at all, `dispatch`, `discuss` and `queue` refuse with exit 9,
  print the rotation commands and log one `rotate-due` event per
  generation; `verify` and a sidekick's `finish` print the same line.
  Write the handoff and run `rotate-master` at once. Under Amp threads pass
  `--model anthropic/opus` (the subscription-first roster); under
  Herdr and Rex pass a Claude alias or model id (`--model opus`) or none,
  which keeps this session's own model. The gate clears when the next master runs `take-master`.
  `KITCHEN_MASTER_CONTEXT_GATE=warn` turns the refusal into the printed line,
  for a master that must finish one more step. When the human says to keep
  this master, `kitchen.sh keep-master <store> "<why>"` does the same for every
  command of the run, a full or compacted thread included, until
  `rotate-master` or `keep-master <store> --clear`. Never run it on your own
  judgment.
- Besides that gate, from the `KITCHEN_MASTER_ROTATE_UNITS`-th (3) clean verdict on (a gates-mode unit and a landing verdict count too),
  every clean verdict's `verify` prints `master: N units verified since your last handoff`. At
  that boundary, with no dispatch you must answer this turn. A clean landing
  verdict is a boundary on its own, whatever the unit count: `verify --landing`
  says to rotate when a brief is queued or a unit is still out, and to
  rotate only if more work follows when nothing is. Where the backend
  reads your context, this is advice, and every `dispatch` and `discuss`
  repeats the landing reminder until `rotate-master` runs. Where it cannot
  (Herdr, Rex, subagents, or an Amp thread whose context read fails), the count stands in for your context: after a
  clean landing verdict, or from the `KITCHEN_MASTER_ROTATE_UNITS`-th
  verified unit, `dispatch`, `discuss` and `queue` refuse with exit 9 as
  above; the unit count never holds back a landing brief, since the master
  that verified an issue's units lands it. A unit that cannot wait for the handoff, such as the fix of a
  review finding in a chain of dependent units, goes out with
  `--defer-rotation "<why>"` on that one command, which logs a
  `rotate-deferred` event with the reason; a full or compacted thread is
  never deferred. To rotate:
  `kitchen.sh new-handoff <store>` writes `session-handoff.md` from
  [the template](handoff-template.md) with every unit's state filled in.
  Fill Goal, Decisions and Next, correct Units, then
  `kitchen.sh rotate-master <store>`. It starts the next generation in a
  pane beside yours (MCP-free, Remote Control on, your permission mode and
  model), points `pair.json` at it, and prompts it with the handoff. End
  your turn with no further commands, and act on no later prompt or task
  notification: the new master owns the run and closes your pane. If the
  next master does not start, `rotate-master` leaves its pane open (a
  folder-trust dialog closes it, and the refusal says to trust the folder in
  claude, rerun `rotate-master` and read the start-failed log), writes `sessions/master-g<n>-start-failed.log`
  with the launch command, herdr's error and the pane's screen, and changes
  nothing else; you stay the master and rotate at a later boundary.
  With no multiplexer, `rotate-master` starts nothing: it records the
  hand-over, writes the next generation's prompt to
  `sessions/master-g<n>-prompt.md` and says to end this session; the human
  gives that prompt to a new session in the same checkout.
- Before `new-handoff`, under Amp threads with more than one sidekick model
  in play, run `kitchen.sh retro <store>` and add its rows to the comparison
  artifact's "Run log" as step 9 describes. Rows written at a rotation cover
  the run so far and say `partial` in the Run column.
- Under Amp threads `rotate-master` also snapshots the host roster into
  `sessions/master-g<n>-roster.toml` (a roster that does not parse or holds a
  credential-shaped line refuses the rotation), and the next master's
  `take-master` installs it where that orb has none. Under the git store
  the snapshot is a local-only file the branch never holds, because the host
  roster stays on the host: `rotate-master` prints `relay: upload_thread_file
  path=... destination=.git/pstack-roster-g<n>.toml thread=...`; make that
  upload (the amp module's `upload_thread_file`, through code_exec) before you
  end your turn. `take-master` waits at most `KITCHEN_TAKEOVER_WAIT_S` (30 s by
  default) for your turn to end, so an upload made later is missed. When it
  does not arrive, `take-master` continues with the next orb's own roster.
- `rotate-master` records the session it closes under `pair.json`
  `.master.sessions`, so a human can `claude --resume <id>` it.
  `KITCHEN_MASTER_REMOTE_CONTROL=0` starts the next master without Remote
  Control.

On `pstack-kitchen MASTER <store>`: you are that next generation. Run
`kitchen.sh take-master <store>` first: it waits briefly for the old master
to end its turn, closes its pane (and the background waits it left
running), and gives you back the run's master name. Then read
`session-handoff.md`, `standing-orders.md` and `pair.json` (the dispatch
and verifying fields), then `kitchen.sh status` (its `queued:` line shows
`<store>/queue`), then the files the handoff points at, and
continue from its Next section; run `wait` or `verify --wait` on open
dispatches and verifications. Do not re-run `init` or `spawn`; the roles
are live. Under Amp threads `take-master` also makes you the run's anchor: it
prints `anchor: <thread> is the run's top-level anchor "<title>"`. Run
`kitchen.sh nest <store>` once, make the calls it lists (including
`update_thread` with `parent_thread: null` for yourself, and every other
thread of the run under you, earlier masters and archived threads included),
then `kitchen.sh nest <store> --done <thread>...`. The old master stays
unarchived until it is nested; a later sweep archives it.

## Delegation

The shared rules are in [the skill](../SKILL.md#delegation). Your children read
and advise; scope, review and the human stay with you.

What you read stays in your context for the rest of the session, and the
reads that fill it are diffs and files for review: `git show`, `git diff`,
`sed -n`, `cat`, `Read`, a few thousand tokens each, hundreds per run. Read
directly only what you act on in this turn (a verdict's Findings, a
report's review-delta, a digest). For everything else, delegate the read to
a subagent of your harness (Claude Code: the Agent tool, Explore type) with
a bounded question and a bounded answer: "read range A..B for unit NNN
against its Acceptance; report findings as file:line and one sentence each,
at most ten; say `none` otherwise". Only the answer enters your context; the
subagent's reading is discarded with it. The same holds for an audit read
(`audit: yes`), a landing review and a consultant's prototype.

## Briefs for a cheaper sidekick

The sidekick is the largest pool and often not the strongest model. A
precise brief costs you a few hundred tokens and saves it a wrong turn:
name the function to change and the one to leave alone, the test file to
add to, the existing pattern to copy (by path), and what done looks like as
a command's output. Put prior verdicts and findings in Context by path.

When a brief names several cases of one rule (a decision, a cap, a retry), it
asks for one parameterised table over those cases, not one test per case, and
names only the few behaviour-level tests that cannot share it.

## Reports and bookkeeping

`finish` refuses a done report without its `head:`, so a malformed report is
fixed in the sidekick's own turn, not by a brief. When a report must still
change after the fact, a brief whose Scope lists only store files is
bookkeeping: `classify` keeps it routine and gates-only, and it escalates
nothing. Prefer `--covers` over a brief that rewrites a report to say a later
unit met its acceptance.

Work superseded elsewhere (rebuilt on another branch, dropped in a rebase)
needs no command of its own. `kitchen.sh stop <store>` empties the queue even
when the sidekick is gone, a review note with `verdict: reject` saying what
superseded the unit keeps it out of land-check, and `pair.json` `.dispatch`
is replaced by the next dispatch; until then it only labels wake rows and the
handoff's `dispatched:` line. Log the decision with `kitchen.sh log`.

## Escalation mid-unit

A unit classified routine can turn out to need a design decision. When a
digest or a steer objection shows that, stop the unit (`kitchen.sh stop`),
start the consultant, and take it through a plan round before the next
brief. Record why with `kitchen.sh log`.

Under Amp threads, the master archives role threads the run no longer uses (a replaced sidekick or consultant after the new READY, a verifier after its verdict, the old master after `take-master`, the rest at `close`) unless the safety rule keeps them; it prints `kept <thread>: <reason>` for each it keeps. `kitchen.sh threads <store> --archive` (and `close`) also archive an idle sidekick whose last unit is done or a consultant with every consult answered; the role's next prompt starts a fresh thread, so run it between runs of units, not before a routine unit that should keep the sidekick's session. On an older store, run `kitchen.sh threads <store> --discover --archive` once to clear the leftovers. Register each helper thread you start outside the kitchen with `kitchen.sh threads <store> --register <T-id>`, so the sweep archives it; read the sweep's last line, `archive: <a> archived, <k> kept, <u> in use`, to see what it did.
