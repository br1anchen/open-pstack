import functools
import importlib.util
import os
import sys
import zlib
from pathlib import Path
from typing import NamedTuple

from pstack_core import consult, gitstore
from pstack_core.errors import reason
from pstack_core.gates import no_gate, require_agreed_plan
from pstack_core.store import (
    dispatched_brief,
    expected_report,
    header_field,
    read,
    read_text,
    risk_of,
)
from pstack_core.variant import ReportReadiness, commit_of, load_skill_variant

TrioVariant = load_skill_variant(Path(__file__).resolve().parents[2], 'pstack-trio')

KITCHEN_CORE_DIR = Path(__file__).resolve().parent / 'kitchen_core'


def load_kitchen_core():
    """The kitchen_core package, registered in sys.modules as a real package (search locations set) so relative imports and dataclasses work,
    loaded by path from the directory beside this file: whatever the working directory, and only for a command that needs it."""
    module = sys.modules.get('kitchen_core')
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(
        'kitchen_core',
        KITCHEN_CORE_DIR / '__init__.py',
        submodule_search_locations=[str(KITCHEN_CORE_DIR)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f'cannot load {KITCHEN_CORE_DIR}')
    module = importlib.util.module_from_spec(spec)
    sys.modules['kitchen_core'] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules['kitchen_core']
        raise
    return module


@functools.cache
def playbooks():
    """playbooks.py, loaded once by path: its section readers skip a `## ` line inside a code fence."""
    spec = importlib.util.spec_from_file_location(
        'playbooks', Path(__file__).with_name('playbooks.py')
    )
    if spec is None or spec.loader is None:
        raise ImportError('cannot load playbooks.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_block(ctx, brief):
    """The lines of the brief's Verify section, each ending in a newline."""
    try:
        records = read_text(brief).split('\n')
    except OSError as e:
        sys.stderr.write(f'{ctx.prog}: cannot read {brief}: {reason(e)}\n')
        return ''
    if records[-1] == '':
        records.pop()
    return ''.join(
        line + '\n' for line in playbooks().section_lines(records, r'^## Verify')
    )


def verify_job(ctx, store, brief, head):
    """Where finish keeps the run of the brief's Verify block at commit head: one per head and block, so an amended block runs again. The block's
    key is its crc32; a job directory under the old POSIX cksum key is never read, so the first finish after the switch runs a fresh Verify."""
    unit = os.path.basename(brief)
    unit = unit[:-3] if unit.endswith('.md') and unit != '.md' else unit
    key = zlib.crc32(verify_block(ctx, brief).encode('utf-8'))
    return f'{store}/steps/jobs/{unit}-verify-{head[:12]}-{key}'


class Moved(NamedTuple):
    """A run whose checkout moved: the HEAD it ended on, the tracked files changed (one status line each, '' when none), and, when HEAD ended where it
    started but its reflog says it was updated meanwhile, what that was (`2 HEAD updates`), else ''."""

    ended: str
    changed: str
    returned: str


def reflog_pair(text):
    """(count, newest line) from the first two lines of a witness file, or (0, '') when it holds none."""
    count, _, rest = text.partition('\n')
    return (int(count), rest.partition('\n')[0]) if count.isdigit() else (0, '')


def reflog_commits(text):
    """The commits of the entries a run added to HEAD's reflog, from the `commits:` line `checkout-reflog` may hold, or None when it names none (git
    could not list them, or older entries expired while new ones came)."""
    for line in text.split('\n')[2:]:
        if line.startswith('commits: '):
            return line[len('commits: ') :].split()
    return None


def checkout_moved(job, head, tree=True):
    """Whether the checkout moved while the job's checks ran, from the files worker.py writes: `checkout-start` as they begin (HEAD, then HEAD's reflog
    entry count and newest line) and `checkout` and `checkout-reflog` as they end (HEAD, then the tracked files changed; the reflog count and newest
    line). None when HEAD ended at head, no tracked file changed (or tree is false) and, where HEAD keeps a reflog, every entry it gained recorded head itself (a `git reset --hard HEAD` is not a move; HEAD leaving and
    returning is); else a Moved. When the entries cannot be named, any new entry is a move.
    Where HEAD keeps no reflog, or a job's worker wrote no `checkout-start`, only the end HEAD is compared; a run that began on another HEAD than
    head counts as moved. Entries that expire at the old end of the reflog are not a move; a reflog that vanished is."""
    try:
        ended, _, changed = read_text(f'{job}/checkout').partition('\n')
    except OSError:
        return None
    changed = changed.rstrip('\n') if tree else ''
    try:
        start_head, _, start_log = read_text(f'{job}/checkout-start').partition('\n')
    except OSError:
        return None if ended == head and not changed else Moved(ended, changed, '')
    if start_head != head:
        return Moved(ended if ended != head else start_head, changed, '')
    if ended != head:
        return Moved(ended, changed, '')
    try:
        end_log = read_text(f'{job}/checkout-reflog')
    except OSError:
        end_log = ''
    (was, was_newest), (now, now_newest) = reflog_pair(start_log), reflog_pair(end_log)
    if was and not now:
        return Moved(ended, changed, 'its reflog is gone')
    if now and (now > was or now_newest != was_newest):
        commits = reflog_commits(end_log)
        if commits is not None and all(c == head for c in commits):
            return Moved(ended, changed, '') if changed else None
        n = now - was
        return Moved(
            ended,
            changed,
            f'{n} HEAD update{"s" * (n != 1)}' if n > 0 else 'HEAD updated',
        )
    return Moved(ended, changed, '') if changed else None


USAGE = """usage: kitchen.sh <command> [args]

The pair's commands (pstack-pair's pair.sh help) work unchanged: init, rotate, failover, permission,
new-plan, new-brief, wait, queue, notes, new-note, note, finish, next, progress, new-steer, steer,
report, notify, stop, scratch, resume, status, log, metrics, scan-secrets, and the consultant's new-consult,
consult, advice. These differ or are new:

  log <store> <phase> <decision> <why> <evidence> <result>
                                            append one row to decisions.tsv and a log event for the master
  log <store> "[<phase>: ]<text>"           the same with one text: the phase is note unless the text names one

  spawn <store> [--kind KIND] [--fallback KIND [--fallback-arg ARG]...] [--tab | --split] [--permission MODE|none] [-- args...]
                                            start the sidekick; kind, args, and fallback default to the
                                            host roster (~/.config/pstack/kitchen.toml); --tab gives every role
                                            (sidekick, consultant, verifier) its own tab instead of a split
  consultant <store> --reason TEXT [--kind KIND] [-- args...]
                                            start the consultant for an escalated unit (roster kind by default)
  classify <store> <brief-path>             map the brief's may-write Scope to profiles and a risk class and
                                            stamp risk:, profiles:, verify: into its header
  threads <store> [--archive]               Amp threads: every thread the store named, with its role, state and in use,
                                            archivable or kept (why); --archive archives the archivable ones and logs each
  nest <store> [--done <thread>...]         Amp threads: the threads waiting for a parent under the run's anchor, and how to
                                            set it (update_thread); --done marks threads nested;
                                            archived ones are unarchived for it and archived again by --done
  snooze <store> [--done <thread>... | --wake <thread>...]
                                            Amp threads: the idle role threads with nothing open to snooze (update_thread);
                                            --done records threads snoozed, --wake awake
  playbook-part <store> <NNN> <role> <part-id>
                                            print one stored part of the unit's playbook composition and where
                                            it came from (a Pending read in the brief's Playbook section)
  discuss <store> <plan-path>               a routine plan goes to the sidekick; risk: escalated to both
  dispatch <store> <brief-path> [...] [--max MIN] [--send-only]
                                            classify, then the pair's dispatch; escalated units need an agreed
                                            plan with advice, landing units need land-check to pass; waits quietly,
                                            or returns once the brief is delivered with --send-only; a due
                                            rotation runs first, up to a minute plus the READY wait
  queue <store> <brief-path> [--replace] [--defer-rotation WHY] | <store> --clear
                                            the pair's queue; refused while the master's rotation is due unless
                                            --defer-rotation says why this brief cannot wait for it
                                            (a full or compacted master thread is never deferred)
  wait <store> [...] [--max MIN]            the pair's wait, quiet through check-ins with nothing flagged; returns
                                            for a report, steps, a block, a flagged check-in, or after --max (60)
  step <store> <sha> <summary> [--resolves n1,n2 | 001-n1]
                                            sidekick: run the touched profiles' fast gates and policy on the
                                            step's commits, then record it; exit 2 when they fail. The checks run
                                            detached: exit 4 "still running" after ~2 minutes, run it again to wait
  finish <store> <report>                   the pair's finish; a done report first reruns the brief's Verify
                                            commands as written at its head: (the checkout, clean), and goes to
                                            the master only when every one exits 0 (exit 2 otherwise, 4 while
                                            they run: run it again to wait)
  verify <store> <NNN>... [--covers NNN]... [--base REV] [--every MIN | --until-verdict] [--timeout MIN] [--kind KIND]
                                            verify one unit, or several as a batch, or a fix with the unit it
                                            fixes (--covers): gates only, or a fresh verifier in a scratch
                                            worktree at the head; returns at the interval with its progress
                                            (exit 4; --until-verdict never returns at the interval, only on
                                            the verdict, the deadline, a stall or a provider error), and with
                                            the verdict and whether to audit when it lands.
                                            A verifier stopped by its provider is retried on the sidekick's
                                            fallback; the deadline defaults to 3x the measured gate time
  verify <store> --landing [--base REV] [--parent REF|none] [--head REV]
                                            a fresh verifier at the stack tip: every behavioral gate the stack
                                            touches, from where it leaves trunk, or from the parent --parent
                                            records for later landings (--parent none clears it; --base wins
                                            for one call and may be combined with --parent);
                                            --head REV proves that commit or branch instead of HEAD
  verify <store> --landed [--head REV [--base REV]]
                                            after the stack landed, a fresh verifier checks its goals where it runs
                                            ([after_landing] in kitchen.toml; exit 5 without it). It finds the
                                            commit on trunk by the newest clean landing verdict; --head names it
                                            when a conflict changed it, --base too when there is no such verdict
  verify <store> --wait [--every MIN | --until-verdict]
                                            wait again for the open verification: exit 4 while it runs, 5 when none
                                            is open
  verify <store> --cancel                   stop the open verification that has no verdict yet: its verifier, pane
                                            and scratch go (exit 5 when none is open); a verdict written but
                                            unread is closed by the next verify (`closed:`)
  revise <store> <verdict-path>             draft the fix brief for a rejected verdict
  land-check <store>                        every accepted unit verified
  catch <store> <layer> <text> [<unit>]     record a miss found later (audit, human review): layer is
                                            gate, policy, self, verify, review, triage, or escalation;
                                            the unit (e.g. 003) gives the ledger row its area; retro, pause, close
                                            and a rejected landing print `catch:` for each miss none names yet
  pause <store> [--reason TEXT]             the pair's pause, then the run's retro rows go into the repo's ledger,
                                            as retro writes them, and it says when no feedback is filed
  new-handoff <store>                       write session-handoff.md from the template, with every unit's state
  rotate-master <store> [--model M]         record the filled handoff and this master's session, and start the
                                            next generation in a pane beside this one (MCP-free, remote control
                                            on, same permission mode and model); nudged by verify after
                                            KITCHEN_MASTER_ROTATE_UNITS (3) verified units and at every clean landing verdict
                                            and, where the master's context cannot be read, dispatch, discuss and
                                            queue then refuse (exit 9) unless given --defer-rotation WHY
  keep-master <store> <why> | --clear       the human keeps this master: dispatch, discuss and queue print that a rotation
                                            is due and go on, until rotate-master or --clear
  take-master <store>                       the new master's first command: close the old master's pane and
                                            take back the run's master name
  close <store> [--force]                   end a finished run's sidekick, consultant and verifier and close
                                            their panes; refuses while a verification is open or the sidekick
                                            works (--force overrides); the master's own pane stays. A git store
                                            is then archived: writers fenced, final state published, tag
                                            kitchen-archive/<slug>-<run id> pushed and checked, branch deleted;
                                            a rerun continues after a crash
  store-to-git <store>                      move a running local store to the branch kitchen/<slug> of origin
                                            (master only; secret scan first; a rerun changes nothing)
  retro <store>                             where the master was needed, and what repeated, from this run
                                            and the repo's ledger
  feedback <store> <file>                   file the master's kitchen gaps (see references/feedback-template.md)
                                            into the host inbox; tells the registered maintainer, else the human
  feedback --inbox                          open reports, oldest first
  feedback --close <id> <commit|none> <note>
                                            retire a report (closing twice is harmless)
  maintainer on [--pane ID] | off | status  register this session to receive FEEDBACK pointers
  fleet [--since YYYY-MM-DD] [--runs DIR] [--json]
                                            one row per run on the host (verified units, wakes, failovers,
                                            provider stops, catches, open feedback), then one per skills build;
                                            read-only, no store needed

exit codes: the pair's, plus 2 for a failed gate, a rejected or invalid verdict, or a failed land-check, and 9 for a dispatch, discuss or queue
refused because the master's thread is due to rotate (over KITCHEN_MASTER_CONTEXT_PCT percent of its context, or compacted)
"""


class KitchenVariant(TrioVariant):
    PAIR_SKILL = 'pstack-kitchen'
    PAIR_PROG = 'kitchen.sh'
    STATE_DIR = 'kitchen/runs'
    sidekick_spawn = ('--kind',)
    store_label = 'Kitchen'
    roles = ('sidekick', 'verifier', 'consultant')
    store_dirs = (
        'plans',
        'briefs',
        'reports',
        'reviews',
        'progress',
        'steers',
        'consults',
        'advice',
        'scratch',
        'verdicts',
    )
    event_dedupe = True
    usage = USAGE
    # Its own table, as every variant has one: stop is the trio's, which loops over the kitchen's roles (the verifier too). Spawn
    # stays the pair's, under kitchen.sh's wrapper.
    commands = {'stop': TrioVariant.commands['stop']}
    subagents_fallback = True

    def startup(self, ctx, words):
        """Every command word stamps the skills build on a store named as its second word: a run keeps the list of skills directories its
        commands ran from."""
        if len(words) >= 2 and os.path.isfile(f'{words[1]}/pair.json'):
            load_kitchen_core()
            from kitchen_core.setup import record_skill_build

            record_skill_build(ctx, words[1])
            if gitstore.is_git(words[1]):
                # git keeps no empty directory, so a store checked out from its branch lacks those nobody has written to yet.
                for name in ctx.store_dirs:
                    os.makedirs(f'{words[1]}/{name}', exist_ok=True)

    def before_notify(self, ctx, store, file):
        """A verdict sent to the master takes its evidence with it: the verifier's `.verifier/` files and the screenshots it saved are copied beside
        the verdict (verdicts/<stem>-evidence/) before the bundle is packed or the branch published. Under Amp threads every hand-back, whatever
        the file, first pushes the role's gate timings to origin's state branch and prints how that went."""
        load_kitchen_core()
        from kitchen_core import ledger

        if line := ledger.push_role_state(store):
            print(line)
        if os.path.dirname(file) != f'{store}/verdicts' or file.endswith('-packet.md'):
            return []
        from kitchen_core import evidence

        written = evidence.keep(store, file)
        for line in evidence.summary(store, file):
            print(line)
        return written

    def status_lines(self, store):
        """`verified-step: NNN since hh:mm` for each unit stepped after a clean verdict that no later verdict has replaced."""
        load_kitchen_core()
        from kitchen_core.verdict_ledger import verified_step_lines

        return verified_step_lines(store)

    verify_job = staticmethod(
        verify_job
    )  # finish (kitchen_core.step) keeps its Verify run where report_ready looks for it
    checkout_moved = staticmethod(checkout_moved)

    def require_agreed_plan(self, ctx, store, brief):
        """Routine units run on the brief alone; an escalated one needs the agreed plan with the consultant's advice, as in the trio. A
        routine brief that names a plan still needs it agreed. The gate to apply is an argument, as the bash passed it in a global."""
        if risk_of(brief) == 'escalated':
            require_agreed_plan(
                ctx,
                store,
                brief,
                lambda *args: TrioVariant.plan_gate_extra(self, *args),
            )
            return
        if header_field(brief, 'plan') in ('', 'none'):
            return
        require_agreed_plan(ctx, store, brief, no_gate)

    def steps_due(self, ctx, store, brief):
        """The master reads every step of an escalated unit unless its brief says `steps: gates` (escalated only by its plan); a routine
        unit's steps are proved by their gates."""
        if not brief or risk_of(brief) != 'escalated':
            return False
        if header_field(brief, 'steps') == 'gates':
            return False
        return super().steps_due(ctx, store, brief)

    def report_ready(self, ctx, store, report):
        """A done report for the dispatched unit also needs the brief's Verify commands to have passed at its head,
        rerun by the kitchen: a wait never shows the master a done report that finish refused."""
        base = super().report_ready(ctx, store, report)
        if not base.ready:
            return base
        if header_field(report, 'status') != 'done':
            return base
        brief = dispatched_brief(store)
        if not brief or os.path.realpath(report) != expected_report(store, brief):
            return base
        head = commit_of(read(store, 'git_root'), header_field(report, 'head'))
        if head is None:
            return ReportReadiness(False, '', 'its head: is not a commit')
        job = verify_job(ctx, store, brief, head)
        try:
            rc = read_text(f'{job}/rc').rstrip('\n')
        except OSError:
            rc = ''
        if rc == '0' and not checkout_moved(
            job, head, not header_field(brief, 'commit').startswith('no')
        ):
            return base
        return ReportReadiness(
            False,
            '',
            f"the brief's Verify commands have not passed at {head[:9]} (kitchen.sh finish runs them)",
        )


class KitchenCommand:
    """A command of kitchen_core, loaded when it runs: the package is imported for a kitchen command that needs it and not before."""

    def __init__(self, module, function):
        self.__name__ = function
        self.command = (module, function)

    def __call__(self, ctx, args):
        module, function = self.command
        load_kitchen_core()
        import importlib

        return getattr(importlib.import_module(f'kitchen_core.{module}'), function)(
            ctx, args
        )


KitchenVariant.commands = {
    **KitchenVariant.commands,
    'new-consult': KitchenCommand('consult_delivery', 'new_consult'),
    'consult': KitchenCommand('consult_delivery', 'consult'),
    'advice': consult.advice,
    'catch': KitchenCommand('ledger', 'catch'),
    'retro': KitchenCommand('ledger', 'retro'),
    'pause': KitchenCommand('ledger', 'pause'),
    'new-handoff': KitchenCommand('handoff', 'new_handoff'),
    'feedback': KitchenCommand('feedback', 'feedback'),
    'maintainer': KitchenCommand('feedback', 'maintainer'),
    'close': KitchenCommand('master', 'close'),
    'stop': KitchenCommand('master', 'stop'),
    'rotate-master': KitchenCommand('master', 'rotate_master'),
    'take-master': KitchenCommand('master', 'take_master'),
    'keep-master': KitchenCommand('master', 'keep_master'),
    'land-check': KitchenCommand('landing', 'land_check_command'),
    'revise': KitchenCommand('landing', 'revise'),
    'verify': KitchenCommand('verify', 'verify'),
    'classify': KitchenCommand('classify', 'classify'),
    'playbook-part': KitchenCommand('playbook_delivery', 'playbook_part'),
    'queue': KitchenCommand('dispatch', 'queue'),
    'discuss': KitchenCommand('dispatch', 'discuss'),
    'init': KitchenCommand('setup', 'init'),
    'spawn': KitchenCommand('setup', 'spawn'),
    'consultant': KitchenCommand('setup', 'consultant'),
    'fleet': KitchenCommand('setup', 'fleet'),
    'wait': KitchenCommand('wait', 'wait'),
    'dispatch': KitchenCommand('dispatch', 'dispatch'),
    'step': KitchenCommand('step', 'step'),
    'finish': KitchenCommand('step', 'finish'),
}

VARIANT = KitchenVariant
