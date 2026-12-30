"""verify: starts a verification (a fresh verifier on a scratch worktree, or the gates alone) and waits for it.

It is built on units.py (ranges, inclusion, verdicts), verify_options.py (its words), verify_launch.py (which agent verifies and its start), verify_packet.py
(what the verifier is told), verify_state.py (the claim, the compare-and-set, the close, the cancel) and verify_wait.py (the wait); nothing calls back into
it. A command that fails ends it with an Exit or a Die. This file holds the command, the verdict a gates-mode verification writes itself, and the close of a
verdict nobody read.

kitchen.py is reached through kpy: the queries verify makes (roster_data, snapshot, classify_change, timing, deadline, brief_verify_list and lesson_packet)
are its functions, read the repo's kitchen and git and return data; none of them writes os.environ or builds a child's command line (`child_args`,
`child_env`): those belong to `gate` and to `brief-verify` without --list, which verify never runs. test_verify_kpy_calls_leave_the_environment_alone pins
that."""

import contextlib
import glob
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

from pstack_core import mux
from pstack_core.commands.report import require_pair
from pstack_core.commands.scratch import make_scratch, scratch_root
from pstack_core.errors import (
    BadRevision,
    CloseHeld,
    Die,
    PairError,
    ToolFailed,
    translate,
)
from pstack_core.panes import require_mux
from pstack_core.store import (
    event,
    header_field,
    pair_file,
    peek,
    read,
    read_text,
    risk_of,
    update,
    wake,
    write_text,
)
from pstack_core.variant import commit_of

from . import breaks, kpy, verdict_ledger
from . import verify_state as vs
from .classify import brief_kitchen, kitchen_snapshot
from .landed import landed_stack
from .landing import latest_landing_verdict, manifest_warning
from .ledger import sync_state
from .units import (
    Verdict,
    brief_or_nothing,
    follow_jj,
    heads_in,
    is_ancestor,
    landing_base,
    named_commit,
    repo_root,
    unit_brief,
    unit_head,
    unit_range,
)
from .verify_launch import (
    choose_verifier,
    deliver_packet,
    launch_verifier,
    orb_floor,
    orb_size_of,
    pin_evidence,
    publish_head,
    record_start,
    verifier_identity,
)
from .verify_options import parse_options
from .verify_packet import Packet, commits_in_range, untested_gates, write_packet
from .verify_wait import (
    CLOSED_BY_ANOTHER_CALL,
    Waiter,
    WaiterOutcome,
    warn_unreviewed,
)

USAGE = (
    'usage: kitchen.sh verify <store> <NNN>... [--covers NNN]... [--base REV] [--every MIN | --until-verdict] [--timeout MIN] [--kind KIND] | '
    'kitchen.sh verify <store> --landing [--base REV] [--parent REF|none] [--head REV] [...] | kitchen.sh verify <store> --landed [--head REV [--base REV]] [...] | kitchen.sh verify <store> --wait '
    '[--every MIN | --until-verdict] | kitchen.sh verify <store> --cancel'
)


def out(text):
    sys.stdout.write(text)


def warn(text):
    sys.stdout.flush()
    sys.stderr.write(text)


def next_index(directory, prefix, letter):
    """The next k for files <prefix>-<letter><k>.* in directory."""
    k = 0
    for path in sorted(
        glob.glob(f'{glob.escape(directory)}/{glob.escape(prefix)}-{letter}[0-9]*')
    ):
        if not os.path.exists(path):
            continue
        m = re.match(rf'.*-{letter}([0-9]+)', os.path.basename(path))
        if m and int(m.group(1)) > k:
            k = int(m.group(1))
    return k + 1


def classify_landing(store, root, o):
    """The landing's range and class: the head, the parent the stack starts from (--parent, or the last landing's), the kitchen as it is now, and
    the diff's classification."""
    follow_jj(root)
    head = named_commit(root, o.land_head or 'HEAD', '--head')
    override = label = ''
    if o.parent_ref == 'none':
        label = 'none'
    if o.parent_ref and o.parent_ref != 'none':
        override = named_commit(root, o.parent_ref, '--parent')
        label = o.parent_ref
        if not (override != head and is_ancestor(root, override, head)):
            raise BadRevision(
                f'--parent {o.parent_ref} ({override[:9]}) must be an ancestor of {head[:9]} and not the same commit; name where the stack starts'
            )
    if o.range_base:
        base = named_commit(root, o.range_base, '--base')
    else:
        base = landing_base(store, root, head, override, label, o.range_base)
    # A rebase since the last landing verdict may have moved a dependency manifest.
    prior = latest_landing_verdict(store)
    if prior:
        sys.stdout.write(
            manifest_warning(
                store, commit_of(root, Verdict.parse(prior).refs()[0]) or '', base, head
            )
        )
    # The stack lands under the kitchen as it is now.
    snap = kitchen_snapshot(store, root)
    cfg = ['--config', snap] if snap else []
    data = kpy.call(
        kpy.kitchen_py.classify_change,
        kpy.invocation(store, root, snap or None, head),
        base=base,
        head=head,
    )
    return SimpleNamespace(
        base=base,
        head=head,
        override=override,
        label=label,
        cfg=cfg,
        data=data,
        risk='landing',
        mode='unit',
        cls='escalated',
    )


def classify_landed(store, root, o):
    """The landed stack's range and class, under the kitchen at the commit of trunk that carries it. Refuses a kitchen with no [after_landing]."""
    follow_jj(root)
    snap = kitchen_snapshot(store, root)
    if not kpy.call(
        kpy.kitchen_py.after_landing, kpy.invocation(store, root, snap or None)
    ):
        raise ToolFailed(
            5,
            'the kitchen has no [after_landing] table, so nothing says where a landed stack runs; references/kitchen-toml.md describes it',
        )
    landed = landed_stack(store, root, o.land_head, o.range_base)
    out(
        f'landed: {landed.commit[:9]} ({landed.how}) on {landed.trunk.removeprefix("refs/")}\n'
    )
    data = kpy.call(
        kpy.kitchen_py.classify_change,
        kpy.invocation(store, root, snap or None),
        base=landed.base,
        head=landed.head,
    )
    return SimpleNamespace(
        base=landed.base,
        head=landed.head,
        landed=landed,
        cfg=['--config', snap] if snap else [],
        data=data,
        risk='landed',
        mode='unit',
        cls='escalated',
    )


def standing_rejects(store, covered):
    """One escalate reason per covered unit whose newest ledger row voids it: its fix goes to a verifier, never to the gates alone."""
    rows = verdict_ledger.load(store)
    reasons = []
    for unit in covered:
        newest = verdict_ledger.newest_settled(rows, unit)
        if newest and newest.status in verdict_ledger.VOIDING:
            reasons.append(
                f'unit {unit} has a standing {newest.status} ({newest.verdict}); its fix is verified by a verifier'
            )
    return tuple(reasons)


def standing_invalids(store, units):
    """One escalate reason per unit whose newest ledger row is invalid: its verifier's verdict proved nothing, and the gates alone cannot settle it."""
    rows = verdict_ledger.load(store)
    newest = {unit: verdict_ledger.newest_settled(rows, unit) for unit in units}
    return tuple(
        f'unit {unit} has an invalid verdict ({row.verdict}); a verifier proves it'
        for unit, row in newest.items()
        if row and row.status == 'invalid'
    )


def gates_unit_name(ctx, store, unit):
    """The unit's name in gates.tsv: its brief's basename without .md."""
    name = os.path.basename(brief_or_nothing(ctx, store, unit))
    return name[:-3] if name.endswith('.md') else name


def gates_rows(store):
    """gates.tsv's rows as field lists, in file order; none when the file is unreadable."""
    try:
        text = read_text(f'{store}/gates.tsv')
    except OSError:
        return []
    return [f for f in (line.split('\t') for line in text.split('\n')) if len(f) >= 4]


def gates_evidence(ctx, store, unit, in_range):
    """(the unit's newest gates.tsv row whose commit is in `in_range`, the 9-character prefixes of base..head the caller listed, or None; whether it
    passed at the unit's report head). Passing means the row is `pass` or `none` and its commit is the unit's head, on the 9-character prefix gates.tsv uses."""
    wanted = gates_unit_name(ctx, store, unit)
    newest = None
    for fields in gates_rows(store):
        if fields[1] == wanted and fields[2][:9] in in_range:
            newest = fields
    if newest is None:
        return None, False
    at = unit_head(store, brief_or_nothing(ctx, store, unit))
    return newest, newest[3] in ('pass', 'none') and bool(at) and newest[2][:9] == at[
        :9
    ]


def missing_gates_evidence(ctx, store, units, base, head):
    """One escalate reason per unit with no passing step row at its own head: a gates verdict would carry no evidence for it, so a verifier proves it."""
    in_range = commits_in_range(repo_root(store), base, head)
    reasons = []
    for unit in units:
        at = unit_head(store, brief_or_nothing(ctx, store, unit))
        h9 = at[:9] or 'unknown'
        row, passed = gates_evidence(ctx, store, unit, in_range or set())
        if passed:
            continue
        if in_range is None:
            why = f'git cannot list {base[:9]}..{head[:9]}'
        elif row is None:
            why = f'no step in {base[:9]}..{head[:9]} is recorded for it'
        elif row[3] not in ('pass', 'none'):
            why = f'its newest step in range failed ({row[2][:9]})'
        else:
            why = f'its newest passing step is {row[2][:9]}, not its head'
        reasons.append(
            f'unit {unit} has no passing step at its head {h9} ({why}); a verifier proves it'
        )
    return tuple(reasons)


def classify_units(ctx, store, root, o, allunits):
    """The named units' range and class. A unit dispatched as escalated is verified as escalated, whatever its diff touches, and so is a fix that
    covers a unit whose newest ledger row is a reject or invalid."""
    base, head = unit_range(ctx, store, allunits, o.covered, o.range_base)
    heads_in(store, head, allunits)
    escalate = tuple(
        f'unit {u} was dispatched as escalated'
        for u in allunits
        if risk_of(brief_or_nothing(ctx, store, u)) == 'escalated'
    ) + standing_rejects(store, o.covered)
    cfg = brief_kitchen(brief_or_nothing(ctx, store, allunits[-1]))

    def classified(reasons):
        return kpy.call(
            kpy.kitchen_py.classify_change,
            kpy.invocation(store, root, cfg[1] if cfg else None, head),
            base=base,
            head=head,
            escalate=reasons,
        )

    data = classified(escalate)
    if (data.get('verify') or {}).get('mode') == 'gates':
        missing = missing_gates_evidence(
            ctx, store, allunits, base, head
        ) + standing_invalids(store, allunits)
        if missing:
            out(''.join(f'verify: {reason}\n' for reason in missing))
            data = classified(escalate + missing)
    verify_class = data.get('verify') or {}
    return SimpleNamespace(
        base=base,
        head=head,
        override='',
        label='',
        cfg=cfg,
        data=data,
        risk=data.get('risk') or '',
        mode=verify_class.get('mode') or '',
        cls=verify_class.get('kind') or '',
    )


def verdict_paths(store, stack, allunits):
    """(last unit, its brief, its slug, verdict path, packet path) for the verification this call starts."""
    if stack:
        k = next_index(f'{store}/verdicts', stack, 'v')
        return (
            stack,
            '-',
            '',
            f'{store}/verdicts/{stack}-v{k}.md',
            f'{store}/verdicts/{stack}-v{k}-packet.md',
        )
    last = allunits[-1]
    brief = unit_brief(store, last)
    slug = (
        os.path.basename(brief)[:-3][4:]
        if brief.endswith('.md')
        else os.path.basename(brief)[4:]
    )
    k = next_index(f'{store}/verdicts', f'{last}-{slug}', 'v')
    return (
        last,
        brief,
        slug,
        f'{store}/verdicts/{last}-{slug}-v{k}.md',
        f'{store}/verdicts/{last}-{slug}-v{k}-packet.md',
    )


def deadline_minutes(store, root, data, o):
    """The deadline in minutes: --timeout, else 3 x the slowest recent passing behavioral gates, plus the last recorded setup run when the repo
    declares one, scaled by the machine's load at the start (capped at 3x), and never under 45 minutes plus 15 for each behavioral profile after the first. The parts are printed. A landing also gets
    3 x the touched profiles' measured landing commands, and a fixed ten minutes for each that has no measured run."""
    if o.timeout_m is not None:
        out(f'deadline {o.timeout_m}m (--timeout)\n')
        return o.timeout_m
    if o.landed:
        minutes = data['after_landing']['timeout']
        out(f'deadline {minutes}m ([after_landing].timeout)\n')
        return minutes
    inv = kpy.invocation(store, root)
    deadline = kpy.call(
        kpy.kitchen_py.deadline, inv, data['behavioral'], bool(data['scratch_setup'])
    )
    minutes = deadline['minutes']
    out(kpy.kitchen_py.deadline_text(deadline) + '\n')
    profiles = data.get('landing') or [] if o.landing else []
    if profiles:
        timed = kpy.call(kpy.kitchen_py.timing, inv, profiles, 'landing')
        seconds = timed.get('seconds') or 0
        unmeasured = len(timed['unmeasured'])
        added = int((3 * seconds + 59) / 60) + 10 * unmeasured
        minutes += added
        out(
            f'deadline +{added}m for the landing gates of {" ".join(profiles)}: 3 x {seconds / 60:.0f}m measured'
            f'{"" if unmeasured == 0 else f", {unmeasured} unmeasured at 10m each"}; now {minutes}m\n'
        )
    if o.landing and data.get('landing_plan'):
        minutes += 10
        out(
            f"deadline +10m for the steps of the repo's changed-path plan; now {minutes}m\n"
        )
    return minutes


def record_landing_parent(store, o, c):
    """The last point verify can die before it starts the verifier: only now is the stack's parent recorded or cleared."""
    if o.parent_ref == 'none':

        def clear(doc):
            section = peek(doc, 'landing')
            section.pop('parent', None)
            section.pop('parent_ref', None)

        update(store, clear)
    elif c.override:

        def record(doc):
            vs.set_member(doc, 'landing', 'parent', c.override)
            vs.set_member(doc, 'landing', 'parent_ref', c.label)

        update(store, record)


def refuse_after_reject(store, units):
    """A gates verdict is the step gates passing again, never a new look at what a verifier rejected: it is refused (exit 5) while a named unit's
    newest settled ledger row is a reject, whatever its head (an inconclusive verdict after it clears nothing); one whose row is invalid never gets here (standing_invalids). A covered unit is not checked: its
    fix is classified escalated and goes to a verifier. The fix is named with `--covers`."""
    rows = verdict_ledger.load(store)
    for unit in units:
        newest = verdict_ledger.newest_settled(rows, unit)
        if newest and newest.status == 'reject':
            raise ToolFailed(
                5,
                f'verify: unit {unit} was {newest.status} at {newest.head[:9]} by {verdict_ledger.full(store, newest.verdict)}; a gates verdict cannot clear it: '
                f'kitchen.sh revise {store} {verdict_ledger.full(store, newest.verdict)}, then verify the fix unit with a verifier: kitchen.sh verify {store} <fix unit> --covers {unit}',
            )


def warn_unbroken(ctx, store, units):
    """A gates-mode unit has no verifier, so its sidekick makes the breaks: warns for each its report does not answer."""
    for unit in units:
        brief = brief_or_nothing(ctx, store, unit)
        ids = [ident for ident, _ in breaks.breaks_of(brief)]
        out(breaks.unanswered(f'{store}/reports/{os.path.basename(brief)}', ids))


def refuse_under_disk_floor(c):
    """A verifier on this machine under the repo's free-disk floor fails for want of space, not for the code, so refuse before anything is recorded or
    started. A gates-mode verdict starts no verifier, and under Amp threads the verifier's orb is its own: the packet's first command checks that one."""
    floor = c.data.get('min_free_gib') or 0
    if floor <= 0 or c.mode == 'gates' or mux.get().remote_roles:
        return
    kitchen = kpy.kitchen_py
    root = scratch_root()
    free = kpy.call(kitchen.free_gib, Path(root))
    if free < floor:
        raise ToolFailed(
            5,
            f'verify: {free:.1f} GiB free at {root}, under the {kitchen.disk_floor_text(floor)} floor ([resources].min_free_gib); '
            'free disk space, then run verify again',
        )


def chosen_verifier(store, root, c, brief, o):
    """(entry, kind, arguments) of the verifier (choose_verifier), its Amp `--orb-size` raised to what the touched profiles need (orb_floor), the
    reason printed and, when the arguments changed, logged. A provider-stop retry calls `verify` again and so comes through here too: the roster's fallback entries get the same
    floor."""
    entry, kind, args_list = choose_verifier(store, root, c.cls, o)
    raised, line = orb_floor(kind, args_list, c.data.get('min_orb_size'))
    if line:
        out(f'{line}\n')
    if raised != args_list:
        change = f'{orb_size_of(args_list)}->{orb_size_of(raised)}'
        event(store, 'master', 'orb-size', brief, change)
    return entry, kind, raised


def pulled_deadline_minutes(store, root, data, o):
    """The deadline in minutes, sized from the freshest timings. Under Amp threads the gates ran on the roles' orbs and their timings reach this machine
    only through origin's state branch, so it is pulled first and the deadline and the packet's gate medians read it, whatever --timeout says. Says so when the
    pull failed."""
    if mux.get().remote_roles:
        pulled = sync_state(store, push=False)
        if pulled.startswith('state: not synced'):
            out(f'{pulled}\n')
    return deadline_minutes(store, root, data, o)


def verify_by_gates(ctx, store, o, allunits, c):
    """The verdict a gates-mode verification writes at once, with no verifier; returns its status."""
    last, brief, slug, verdict, _ = verdict_paths(store, o.stack, allunits)
    refuse_after_reject(store, [u for u in allunits if u not in o.covered])
    pin_evidence(SimpleNamespace(store=store, base=c.base, head=c.head, units=allunits))
    gates_verdict(ctx, store, verdict, last, slug, allunits, c.base, c.head)
    verdict_ledger.append(store, verdict, allunits, 'clean', c.head)
    event(store, 'master', 'verify', brief, 'gates:clean')
    wake(ctx, store, brief, 'verify:clean')
    out(f'verdict: {verdict}\nstatus: clean (gates only; mode gates)\n')
    warn_unbroken(ctx, store, allunits)
    warn_unreviewed(store)
    vs.handoff_due(store, landing=o.landing)
    return 0


def packet_or_no_scratch(v, packet):
    """Writes the verifier's packet; a failure takes the scratch back, since the next verify would reuse it at the commit it holds now."""
    try:
        write_packet(v.packet, packet)
    except Exception:
        vs.remove_scratch(v.ctx, v.store, v.scratch_id)
        raise


def start_verification(ctx, store, argv, o, root, allunits, c):
    """Everything after the units are classified: a gates-mode verdict written at once, or the verifier started with its packet, then the wait for its
    verdict. The status of the wait is the exit code."""
    last, brief, slug, verdict, packet = verdict_paths(store, o.stack, allunits)
    if c.mode == 'gates':
        return verify_by_gates(ctx, store, o, allunits, c)
    # The verifier is chosen first, so a bad entry (a model id its agent refuses) exits with the earlier verifier untouched; that one, if still running, is then stopped or this call refuses.
    refuse_under_disk_floor(c)
    entry, kind, args_list = chosen_verifier(store, root, c, brief, o)
    landed = c.landed if o.landed else None
    commit = landed.commit if landed else c.head
    publish_head(store, commit)
    vs.stop_old_verifiers(ctx, store)
    timeout_m = pulled_deadline_minutes(store, root, c.data, o)
    scratch_id = f'000-{o.stack}-verify' if o.stack else f'{last}-{slug}-verify'
    v = SimpleNamespace(
        ctx=ctx,
        store=store,
        argv=argv,
        stack=o.stack,
        units=allunits,
        last=last,
        slug=slug,
        brief=brief,
        base=c.base,
        head=c.head,
        cls=c.cls,
        risk=c.risk,
        data=c.data,
        verdict=verdict,
        packet=packet,
        timeout_m=timeout_m,
        entry=entry,
        kind=kind,
        args=args_list,
        identity=verifier_identity(kind, args_list),
        scratch_id=scratch_id,
        retried=bool(o.retry_entry),
        scratch=scratch_path(ctx, store, scratch_id, commit),
    )
    if o.landing:
        record_landing_parent(store, o, c)
    packet_or_no_scratch(
        v,
        Packet(
            template=f'{ctx.skill_root}/references/verdict-template.md',
            tool_dir=f'{ctx.skill_root}/scripts',
            root=root,
            store=store,
            verdict=verdict,
            scratch=v.scratch,
            base=c.base,
            head=c.head,
            identity=v.identity,
            vclass=o.stack or c.cls,
            timeout_m=timeout_m,
            risk=c.risk,
            units=tuple(allunits),
            own=tuple(o.units),
            covered=tuple(o.covered),
            landing=o.landing,
            landed=landed,
            last=last,
            slug=slug,
            data=c.data,
            config=c.cfg[1] if len(c.cfg) > 1 else '',
        ),
    )
    pane, started = launch_verifier(v)
    record_start(v, pane, started)
    deliver_packet(v)
    return (
        Waiter(ctx, store, o.every_m, retry=lambda again: verify(ctx, again)).run().rc
    )


def verify(ctx, args):
    """Start a verification of the named units or the landing and wait for its verdict; the status is the exit code."""
    require_mux()
    if len(args) < 2:
        raise Die(USAGE)
    store, argv = args[0], list(args[1:])
    o = parse_options(argv)

    def retry(again):
        return verify(ctx, again)

    pair_file(store)
    if o.cancel:
        if o.wait or o.units or o.stack:
            raise Die('--cancel takes no units, --landing, --landed or --wait')
        return vs.verify_cancel(ctx, store)
    if o.wait:
        if not read(store, 'verifying.verdict'):
            raise Die(
                f'no verification is open; start one with kitchen.sh verify {store} <NNN>',
                5,
            )
        packet = read(store, 'verifying.packet')
        if vs.start_failed(packet):
            raise Die(f'{vs.START_FAILED}; kitchen.sh verify {store} --cancel', 5)
        return Waiter(ctx, store, o.every_m, retry=retry).run().rc
    if not o.stack and not o.units:
        raise Die('name at least one unit NNN, or --landing')
    if (o.covered or o.parent_ref) and o.landed:
        raise Die('--landed takes --head and --base, not --covers or --parent')
    if o.landing and o.landed:
        raise Die('--landing and --landed are alternatives')
    if o.stack and o.units:
        raise Die(f'--{o.stack} verifies the whole stack; name no units')
    close_unread(ctx, store, o.covered, [o.stack] if o.stack else o.units)
    if read(store, 'verifying.verdict'):
        packet = read(store, 'verifying.packet')
        if vs.start_failed(packet):
            raise Die(
                f'a verification is open ({read(store, "verifying.units")}) and its start failed; kitchen.sh verify {store} --cancel',
                5,
            )
        raise Die(
            f'a verification is open ({read(store, "verifying.units")}); kitchen.sh verify {store} --wait',
            5,
        )
    allunits = [*o.covered, *o.units]
    require_pair(ctx, store)
    root = repo_root(store)
    if o.land_head and not o.stack:
        raise Die('--head goes with --landing or --landed')
    if o.parent_ref and not o.landing:
        raise Die('--parent goes with --landing')
    c = (
        classify_landing(store, root, o)
        if o.landing
        else classify_landed(store, root, o)
        if o.landed
        else classify_units(ctx, store, root, o, allunits)
    )
    data = c.data
    # A batch of independent units has a size cap; a fix verified with the unit it fixes does not, since splitting it would re-reject the first.
    if (
        not o.covered
        and len(o.units) > 1
        and is_number(data.get('diff_lines'))
        and is_number(data.get('max_batch_diff'))
        and data['diff_lines'] > data['max_batch_diff']
    ):
        raise Die(
            f'batch of {json.dumps(data["diff_lines"])} diff lines is over review.max_batch_diff; verify each unit',
            2,
        )
    untested = () if o.landed else untested_gates(store, root, allunits, c.base, c.head)
    for line in untested:
        out(f'warn: no tests ran (allowed): {line}\n')
    return start_verification(ctx, store, argv, o, root, allunits, c)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def scratch_path(ctx, store, scratch_id, head):
    """The scratch worktree's path at head; the scratch command's refusal ends verify with its status."""
    try:
        return make_scratch(ctx, store, scratch_id, at=head)
    except PairError as e:
        text, code = translate(e, ctx.prog)
        warn(text)
        raise ToolFailed(code) from None


def gates_verdict(ctx, store, verdict, last, slug, allunits, base, head):
    """The verdict a gates-mode verification writes itself: every step passed its profiles' fast gates and the policy check."""
    text = (
        f'# Verdict {last}: {slug}\n\nstatus: clean\nunits: {" ".join(allunits)}\nrange: {base}..{head}\nverifier: gates\n\n'
        "## Findings\n\nnone\n\n## Evidence\n\nEvery step passed its profiles' fast gates and the policy check:\n\n```\n"
    )
    in_range = commits_in_range(repo_root(store), base, head) or set()
    for u in allunits:
        row, passed = gates_evidence(ctx, store, u, in_range)
        if passed:
            text += '\t'.join(row) + '\n'
    text += '```\n'
    write_text(verdict, text)


class Sink:
    """A text stream whose writes go to a callable, for the one sink a close says its stdout and stderr to."""

    def __init__(self, say):
        self.say = say

    def write(self, text):
        self.say(text)
        return len(text)

    def flush(self):
        pass


def close_wait(ctx, store, say):
    """The WaiterOutcome of closing the verdict nobody read. Everything the wait says on either stream goes to `say` in the order it was said: what
    the wait writes to its sinks, and what the code under it writes to sys.stderr (the Prime cleanup's reasons, the daemon's reply problems), which
    stands in for the sink here; a child process on the close path has its stderr piped to sys.stderr by the code that runs it. A failure ends
    the outcome with its message after what was said, and the status of the verdict the wait had already shown."""
    waiter = Waiter(
        ctx,
        store,
        0,
        closing=True,
        retry=lambda again: verify(ctx, again),
        out=say,
        err=say,
    )
    try:
        with contextlib.redirect_stderr(Sink(say)):
            return waiter.run()
    except CloseHeld:
        raise
    except Exception as e:
        text, rc = translate(e, ctx.prog)
        say(text)
        return WaiterOutcome(rc, waiter.status)


def close_unread(ctx, store, covers=(), named=()):
    """A verdict written but never read closes the verification it belonged to; the new one starts after it. A verdict that is not clean stops
    the call there, unless the call names every one of its units with --covers: that is the fix verified with the units it fixes; or the verdict
    is inconclusive or invalid and the call names every one of its units (as units or --covers), or is a landing after a landing: that is the
    master verifying again.
    named is the call's units, or ['landing'] for --landing and ['landed'] for --landed."""
    open_verdict = read(store, 'verifying.verdict')
    if not (
        open_verdict
        and os.path.isfile(open_verdict)
        and header_field(open_verdict, 'status')
    ):
        return
    closed_brief = read(store, 'verifying.brief')
    closed_units = (read(store, 'verifying.units') or '').split()
    if read(store, 'verifying.verdict') != open_verdict:
        closed, closed_status = '', CLOSED_BY_ANOTHER_CALL
        closed_rc = 0 if Waiter.verdict_status(open_verdict)[1] == 'clean' else 2
    else:
        lines = []
        ended = close_wait(ctx, store, lines.append)
        closed, closed_rc, closed_status = (
            ''.join(lines).rstrip('\n'),
            ended.rc,
            ended.status,
        )
        if not closed_status:
            warn(f'closing the unread verdict {open_verdict} failed:\n{closed}\n')
            raise ToolFailed(closed_rc if closed_rc > 0 else 5)
    out(f'closed: {open_verdict} ({closed_status})\n{closed}\n')
    # A verdict that is not clean is the master's to act on before another verification starts; a call that covers all its units has acted,
    # and so has one that names again every unit of an inconclusive or invalid one. A reject is read first, also one that is invalid because it
    # shows no command output.
    fixed = closed_units and all(u.isdigit() and u in covers for u in closed_units)
    kind = (
        Waiter.verdict_status(open_verdict)[1]
        if closed_status == CLOSED_BY_ANOTHER_CALL
        else closed_status.split(' ')[0]
    )
    again = (
        closed_rc == 2
        and kind in ('inconclusive', 'invalid')
        and not header_field(open_verdict, 'status').startswith('reject')
        and closed_units
        and all(u in (*named, *covers) for u in closed_units)
    )
    if closed_rc != 0 and fixed:
        out(
            f'--covers {" ".join(closed_units)}: verifying the fix with the units it fixes now\n'
        )
    elif closed_rc != 0 and again:
        out(f'{" ".join(closed_units)}: verifying again now\n')
    elif closed_rc != 0:
        wake(ctx, store, closed_brief, f'verify:{closed_status.split(" ")[0]}')
        raise ToolFailed(closed_rc)
