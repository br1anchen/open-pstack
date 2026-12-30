# Master: landing

The detail behind step 8 of [master.md](master.md).

   A malformed verdict (no command output under Evidence, or a status other
   than clean, reject or inconclusive) covers nothing in land-check, and
   `revise` refuses it; read it before a fix brief.
   The kitchen records the order of verdicts: `verify` appends one row per unit
   of each verdict it reads (`verify --wait`, the close of an unread verdict, a
   gates-mode verify) to `verdicts.tsv` in the store, a landing verdict as unit
   `landing`, and the append order is the order. A `reject` or `invalid` row of
   a unit that follows a clean verdict's last row voids that verdict for the
   unit: land-check refuses it (`its newest verdict <file> rejects it`) until a
   clean verdict recorded after the reject names it. An `inconclusive` row voids
   nothing. A verdict with no row is older than every row, so a hand-written
   reject voids nothing and land-check prints a `note:` line naming it
   (`is not in the ledger and voids nothing; read it`); a store with no ledger
   is the same case. A reject the verifier wrote and nobody has read yet voids
   nothing until `verify --wait` records it. A row with the wrong number of
   fields makes land-check refuse, naming its line.
   A gates-mode `verify` is refused (exit 5, naming the reject and `revise`)
   while any unit's newest row is a `reject`, at whatever head:
   the gates passing again is not a new look at what was rejected, so the fix
   goes to a verifier with `--covers`. A unit whose newest row is `invalid` was
   neither proved nor rejected: naming it again verifies it with a verifier. A fix that covers a unit whose newest
   row is a `reject` or `invalid` always goes to a verifier (escalated), even
   when its own paths route to the gates alone; the refusal applies only to
   the units the call names as its own.
   A reject names every unit of its batch, so each needs that clean verdict or
   a fix. An inconclusive verdict voids nothing.
   A clean verdict covers a unit only while every head the store recorded for
   it is inside the head the verdict proved: the report's `head:`, and the
   last step when it was recorded after that report (the first passing finish
   at the report's head: the earliest `finish-verify-pass` row for the brief in
   events.tsv whose head the report's `head:` begins with, so a repeat `notify`
   or a re-sent report moves nothing; with no such row, or a step with no time,
   the step counts). The verifier proves the report's head, so a step recorded
   after the report is one it did not see, whether it came before or after the
   verification started. A step recorded before the report never
   counts, whatever its sha: the report's head replaced it. No file time
   decides it.
   A unit stepped after it, an amend recorded with `step` included, fails
   land-check with `clean verdict <file> proved <head>; unit head <head> was
   recorded after it`: verify it again, or run `verify --landing`, which folds
   it in. A verdict that names no `range:` line proves no head, and land-check
   says so (`has no range: line`): verify the unit again. A head that does not
   resolve here is missing evidence, and the line names it and the bundle that
   carried it. A fix covers its rejected unit by the same rule, for the unit
   and each fix between. A commit made with no `step` and no report rewrite is
   not seen.
   A squash or rebase step touches no profile, so before the landing brief,
   `kitchen.sh verify <store> --landing` gives the stack tip a fresh verifier
   of the escalated class: every behavioral gate the stack touches, and each touched
   profile's `landing` commands (the deadline adds 3 x their measured time, or
   ten minutes for a landing gate never measured, and prints that part), from where it
   leaves trunk, and the main flows its briefs describe. land-check reports
   its result without requiring it. A landing verdict older than HEAD is
   reported as `landing verdict <file> at <short>, N commits behind HEAD` when
   its head is in HEAD's history, and as `not in HEAD's history (rebased or
   another branch)` when it is not (a `--head` branch, a verdict from before a
   rebase).
   A unit with no clean verdict of its own is credited to the newest clean
   landing verdict whose range holds it (`covered: unit NNN by the clean landing
   verdict <file>`), so a later landing does not uncover units an earlier one
   proved; the newest landing verdict alone sets the `landing verification:`
   line and the manifest warning. A unit that rejected and has a verified fix
   is covered by it too (`covered: unit NNN by its verified fix, unit MMM`, MMM the fix with the clean verdict):
   land-check reads the fix brief's `- verdict:` line and its `- original brief:`
   line (a unit's own fix covers the unit of that line, when the rejected
   verdict named it) or its `- unit brief:` lines (a landing fix covers each
   unit listed, when the rejected verdict was a landing verdict), which `revise`
   writes. The fix needs a clean verdict, or a fix of its own that has one, within
   5 links; a cycle, a missing line or a gone verdict covers nothing. A fix that
   carries one unit's acceptance does not cover the other units its verdict named.
   The check that a rebased unit was not reverted later in the stack
   compares patches without context lines, so a commit that deletes an
   identical line elsewhere in the same file reads as a revert and leaves the
   unit uncovered (`land-check: note: unit NNN's commits match by patch-id but
   <sha> reverts them`). That is a known limitation, and it fails closed:
   `verify --landing` covers the unit.
   When the stack does not leave trunk where the merge-base says (stacked on
   another branch), `verify --landing --parent REF` records that parent in
   `pair.json` (`.landing.parent`); later landings start there while it is an ancestor of the head being
   verified and print `landing base: recorded parent <ref> (<short>)` (otherwise
   they say it is no longer an ancestor and use the trunk merge-base);
   `--parent` must be an ancestor of the head (also with `--base`, which still
   wins for the call) and is recorded only once the scratch worktree exists,
   `--parent none` clears it, and land-check reports a recorded parent that is
   no longer an ancestor of HEAD. land-check judges the HEAD of the worktree
   it runs in when that is a worktree of the store's repository, so a stack
   rebased in a scratch worktree is checked there without moving the main
   checkout; it also warns of every line the stack adds that names a commit
   this repository holds outside the tip's history (`warning: <file>:<line>
   names commit <sha>, which is not in <tip>'s history (rebased away?)`), a
   sha a rebase left behind. A `sync` whose bundle comes from a role still at
   the pre-rebase head keeps the rebase here (`kept <sha>: it holds <role>'s
   <sha> rebased ...; nothing to take`) and offers no recipe that would undo
   it. The landing packet's `Stack` and `Goals` hold only the units the range
   contains, and land-check's `covered:` uses the same test: a unit landed before
   the verdict's base is neither (`land-check: note: unit NNN landed before the
   base of landing verdict ...; verify it on its own`). `verify --landing --head REV` proves that commit or branch
   instead of HEAD (the scratch checks out REV, the base comes from the same
   rule against REV, and the verdict's `range:` ends at REV); land-check
   counts that verdict for the units whose heads, or patch-ids, it holds. A unit rebased or cherry-picked into the stack counts as
   covered when every commit of its range has a patch-id among the stack's,
   or, where a rebase's conflict changed its patch, the author, author date
   and subject of a stack commit (`covered: unit NNN (rebased as <short>, its
   patch changed in the rebase)`; a unit's own verdict carries over a rebase
   only by patch-id), and no later stack commit reverts it (a commit with the patch-id of the
   inverse of the unit's net change or of one of its commits), so a later edit of
   its lines keeps it covered and a revert uncovers it (`land-check: note: unit
   NNN's commits match by patch-id but <short> reverts them`) (`covered: unit NNN (rebased as <short>)`; a range that
   holds a merge is never matched, and says so); `verify` accepts a rebased
   unit in its `--covers` list the same way and prints a `note:`; a squashed one prints a note and
   stays uncovered until the landing verification proves the stack. A unit built
   on top of a landing verdict's tip says it is newer than the verdict, and a
   verdict whose base does not resolve says so; the `(squashed?)` note is for
   neither. When the stack was rebased after the last landing verdict,
   land-check and `verify --landing` print `warning: dependency manifests
   changed since the verified base: <files>` for the kitchen's
   `escalate.manifests` that differ between the verdict's base
   (read, with its head, from its packet's `range:`, the same range coverage
   uses) and the current base, whichever side changed them; a verdict verified
   on a base inside the stack does not warn of the stack's own lower commits;
   re-verify the landing before trusting it. When the stack touches a formal
   property (the `formal:` reasons of [master-classify.md](master-classify.md)),
   run `kitchen.py formal run` at the landing head, last, after the final commit,
   and before `land-check`: a result describes one commit, so any later commit
   asks for a new run. Run every property the stack touched, a `scheduled` or
   `behavioral` one included, since no tier is exempt; a manifest edit touches
   each property of that manifest. Hand the paths `kitchen.py formal results
   --head HEAD` prints to joo (`--formal-result`) and to the landing verifier.
   Dispatching a landing brief refuses on any land-check problem, the formal
   pass among them (`landing refused: kitchen.sh land-check <store> fails`), so run
   `kitchen.py formal run` at the landing head before the landing brief's
   dispatch, and again if that brief commits.
   land-check then reads those files and runs nothing. Its `formal:` lines mean:
   `<id> pass <n>s of <m>s` (no `of <m>s` when the result has no budget) the property has a matching `pass` (with `(over
   target: <reason>)`, or a `warn:` line `over target with no reason`, when it
   ran past its target; neither refuses); `<id> has no result at <sha>` run it at
   this head; `<id> result at <sha> is unreadable (<path>)` the file is not a JSON
   object with the result keys and `runtime_s`, so run it again; `<id> result is
   <result> at <sha>` the run was not a `pass`, read its log; `<id> result at <sha>
   does not match the head (<parts>)` the file is for another tree, so run again;
   `manifest <path> does not parse at <sha>`, `manifest <path> property <n> is
   malformed at <sha>`, `property <id> is in <a> and <b> at <sha>` or `property <id>
   is defined twice in <path> at <sha>` fix the manifest at the head (the first
   definition of an id is the one read); `<id> new trusted marker ... (block = true)`
   remove the marker (lowering `block` or removing the property takes effect at
   the next landing, not in this stack); `no landing base` run `verify --landing
   --parent REF`. The landing's playbook
   (`opening-a-pr` or
   `shipping`) goes as far as `[landing].mode` allows. It stops before
   shipping's merge step (merging bottom-up, then freezing writes while the
   stack lands) whatever the playbook says, because `[landing].mode` caps it
   and the kitchen never merges. The human reviews and
   lands.

When the kitchen has an `[after_landing]` table, one check follows. Once the
human says the stack is landed, run `git fetch`, then `kitchen.sh verify
<store> --landed`. It finds the stack on trunk from the newest clean landing
verdict, also after a rebase or a squash. When a conflict changed the patches,
name the commit with `--head REV`; a run with no landing verdict names its
commits with `--base REV --head REV`. A landed verdict changes nothing in
land-check. On a reject, draft two things and push neither: the fix brief
(`kitchen.sh revise`) and a revert commit in a scratch worktree, both of which
`verify` prints as commands. Recommend one and ask the human. Never deploy,
push, merge or revert on trunk yourself. `retro` and `close` print an `after
landing: not checked` line until a clean or reject landed verdict exists; it
refuses nothing.
