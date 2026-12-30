"""catch and retro: the run's ledger rows, and the counts a retro prints.."""

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pstack_core import gates, git, mux
from pstack_core.commands import nest
from pstack_core.commands.metrics import parse_event
from pstack_core.errors import Die, Exit, PairError, ToolFailed
from pstack_core.steplog import StepLog
from pstack_core.store import (
    event,
    events,
    load,
    now,
    pair_file,
    read,
    read_text,
    who,
)

from . import kpy, verdict_ledger
from .landed import reminder
from .verify_packet import duration

LAYERS = ('gate', 'policy', 'self', 'verify', 'review', 'triage', 'escalation')
HINT = """encode a repeated class at the highest level that works (the correct skill):
  gate-fail <profile>  a sharper brief, or a lint whose error names the fix
  gate-flaky <profile> a suite that fails under load: related tests per step, the full suite in behavioral
  reject verify        acceptance the gates do not cover: add a behavioral command or test
  steer brief          briefs miss a decision the master keeps making: a standing order or plan template line
  catch <layer>        the layer that should have caught it gets the check
"""


def slug_of(store):
    return read(store, 'slug')


def state_ledger(store, abort=False):
    """The ledger path kitchen.py's `statedir` names, its stderr passing through. A failing `statedir` is not looked at by catch and ends the
    command with its status for abort (retro)."""
    try:
        state = kpy.kitchen_py.statedir(
            kpy.kitchen_py.Invocation(read(store, 'git_root'))
        )
    except kpy.KitchenError as e:
        kpy.explain(e)
        if abort:
            raise ToolFailed(e.code) from None
        state = ''
    return state + '/ledger.tsv'


def sync_state(store, push, files=None):
    """Merges the repo's ledger and timings with origin's state branch (kitchen.py state-sync), and returns the line that says how it went ('' for
    a run that names no state branch or a repo with no origin, which have nowhere to sync to). `files` names the state files to sync, both by
    default. A failure leaves the files on this machine and never fails the command."""
    k = kpy.kitchen_py
    try:
        r = k.state_sync(
            k.Invocation(read(store, 'git_root')),
            push=push,
            files=files or k.STATE_FILES,
        )
    except (k.KitchenError, subprocess.SubprocessError, OSError) as e:
        r = {'synced': False, 'why': str(e).strip().split(chr(10))[-1]}
    quiet = r.get('why') in (k.STATE_OFF, k.STATE_NO_ORIGIN)
    return '' if quiet else k.state_sync_text(r)


def push_role_state(store):
    """The line for a role handing work back under Amp threads, where its gates ran on an orb of its own: it publishes the timings that orb recorded
    to origin's state branch, so the master's `verify` can size the next verifier from them. Only the timings travel, never the ledger, which the
    master owns. Herdr, Rex and subagents share the master's state directory, so nothing is pushed there (''),
    nor in a run that names no state branch."""
    if not mux.get().remote_roles:
        return ''
    return sync_state(store, push=True, files=('timings.tsv',))


MAINTAIN = "maintenance (this run's steps touched the code these cover; ask the human once, then each pass is a brief scoped to the skill's directory):\n"


def run_changed(store, root):
    """The paths the run's recorded steps changed; a step whose commit is gone adds none."""
    changed = set()
    for log in StepLog.all(store):
        for step in log.rows():
            shown = git.run(
                root,
                'diff-tree',
                '--no-commit-id',
                '--name-only',
                '--root',
                '-r',
                '-z',
                step.sha,
                quiet=True,
            )
            if shown.returncode == 0:
                changed.update(shown.stdout.split('\0'))
    return sorted(changed - {''})


def catch(ctx, args):
    if len(args) not in (3, 4):
        raise Die('usage: kitchen.sh catch <store> <layer> <text> [<unit>]')
    store, layer, text = args[0], args[1], args[2]
    unit = args[3] if len(args) == 4 else ''
    if layer not in LAYERS:
        raise Die(
            'layer is gate, policy, self, verify, review, triage, or escalation: the one that should have caught it'
        )
    pair_file(store)
    if unit and not re.fullmatch(r'[0-9]{3}', unit):
        raise Die("unit is a brief's number, like 003")
    # Options first, then --, so a text that starts with - stays text.
    try:
        kpy.kitchen_py.ledger_catch(
            Path(store),
            Path(state_ledger(store)),
            slug_of(store),
            now(),
            layer,
            text,
            unit or None,
        )
    except kpy.KitchenError as e:
        kpy.explain(e)
        raise Exit(e.code) from None
    event(store, 'master', 'catch', '-', layer)
    sys.stdout.write(f'caught at {layer}: {text}\n')
    return 0


def uncaught(store):
    """[(verdict path, units)] of each rejected landing verdict over units whose own verdict was clean before it, with no `catch` recorded since: each
    is a miss a layer let through, which the ledger learns from only when the master names the layer."""
    caught = [
        e.time for e in map(parse_event, events(store)) if e and e.kind == 'catch'
    ]
    clean, found = set(), []
    for row in verdict_ledger.load(store):
        if row.unit != 'landing':
            if row.status.startswith('clean'):
                clean.add(row.unit[:3])
            continue
        verdict = verdict_ledger.full(store, row.verdict)
        units = sorted(clean & kpy.kitchen_py.packet_units(Path(verdict)))
        at = verdict_ledger.recorded_at(row.at)
        since = any(at is None or t is None or t >= at for t in caught)
        if row.status == 'reject' and units and not since:
            found.append((verdict, units))
    return found


def catch_lines(store):
    """One `catch:` line per miss that uncaught finds, with the command that records it."""
    return ''.join(
        f'catch: {verdict} rejects work whose own verdicts were clean ({", ".join(units)}); name the layer that should have caught it: '
        f'kitchen.sh catch {store} <{"|".join(LAYERS)}> "<what>" <NNN>\n'
        for verdict, units in uncaught(store)
    )


def counters(store):
    return kpy.kitchen_py.run_counters(Path(store))


def retro_line(store, c):
    """The one-line count of a run: units reported and verified (by no verdict that rejected them first, by a landing verdict alone), wakes,
    escalations, failovers."""
    landed = c['landing_only_units']
    by_landing = f', {landed} by a landing verdict alone' if landed else ''
    roles = ', '.join(f'{role} {n}' for role, n in c['failovers_by_role'].items())
    return (
        f'{who("run", slug_of(store))}: {json.dumps(c["done_units"])} unit reports, {json.dumps(c["verified_units"])} verified units '
        f'({json.dumps(c["clean_first_try"])} clean on the first try{by_landing}), {json.dumps(c["wakes"])} master wakes, '
        f'{json.dumps(c["escalations"])} escalations, {json.dumps(c["failovers"])} failovers{f" ({roles})" if roles else ""}'
    )


def repeated_rows(ledger):
    """The classes the ledger holds twice or more, as "count layer-ish area in N runs" rows, most frequent first."""
    count, seen, runs = {}, set(), {}
    try:
        lines = read_text(ledger).split('\n')
    except OSError:
        return []
    if lines and lines[-1] == '':
        lines.pop()
    for number, line in enumerate(lines, start=1):
        if number == 1:
            continue
        fields = line.split('\t')
        field = lambda n, fields=fields: fields[n - 1] if n <= len(fields) else ''
        if re.fullmatch(r'lesson|lesson-added|dismiss', field(3)):
            continue
        key = (field(3), field(4))
        count[key] = count.get(key, 0) + 1
        if (key, field(2)) not in seen:
            seen.add((key, field(2)))
            runs[key] = runs.get(key, 0) + 1
    rows = [
        (n, f'  {n:3d} {k[0]:<10s} {k[1]:<24s} in {runs[k]} runs')
        for k, n in count.items()
        if n >= 2
    ]
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return [r[1] for r in rows]


def sidekick_threads(store):
    """{sidekick model: the threads it ran in} (pair.json .sidekick_threads)."""
    threads = load(store).get('sidekick_threads')
    return threads if isinstance(threads, dict) else {}


def role_threads(store):
    """{role: its threads} for every thread the run started, archived ones and earlier masters included; {} where roles are not threads."""
    if not mux.get().remote_roles:
        return {}
    found = {r.thread: r.role for r in nest.rows(store)}
    found.update(nest.run_threads(store, archived=True))
    found.update(dict.fromkeys(nest.previous_masters(store), 'master'))
    roles = {}
    for thread, role in sorted(found.items()):
        roles.setdefault(role, []).append(thread)
    return roles


def read_usages(threads):
    """{thread: its Usage}, read a few at a time, since each is a call to the backend and a long run has dozens."""
    ids = list(dict.fromkeys(threads))
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(ids, pool.map(mux.get().thread_usage, ids), strict=True))


def total(values, shown):
    """The sum of the known values as `shown` prints it, with how many are unknown; 'unknown' when all are."""
    known = [v for v in values if v is not None]
    if not known:
        return 'unknown'
    missing = len(values) - len(known)
    return shown(sum(known)) + (f' ({missing} unknown)' if missing else '')


def over(ids):
    return f'over {len(ids)} thread{"" if len(ids) == 1 else "s"}'


def cost_of(used):
    return total([u.cost for u in used], '${:.2f}'.format)


def sidekick_costs(threads, usages):
    """One line per sidekick model with the threads it ran in and their cost so far, where the backend can say."""
    return [
        f'sidekick cost {label}: {cost_of([usages[t] for t in ids])} {over(ids)}: {" ".join(ids)}'
        for label, ids in sorted(threads.items())
    ]


SLOW_GATES = 'slow gates (timed beside whatever else the machine ran; time one alone before you act on it):\n'
ROLE_COSTS = (
    'cost by role (dollars are Amp credits: orbs and metered models; a model on your own subscription adds $0.00, so compare its output tokens; '
    'each thread counts whole):\n'
)


def role_costs(roles, usages):
    """One line per role with its threads' cost, output tokens and requests."""
    lines = []
    for role in sorted(roles):
        used = [usages[t] for t in roles[role]]
        tokens = total([u.output_tokens for u in used], '{:,}'.format)
        requests = total([u.requests for u in used], '{:,}'.format)
        lines.append(
            f'{role}: {cost_of(used)}, output tokens {tokens}, requests {requests} {over(used)}'
        )
    return lines


def slow_gate_lines(store, since):
    """One line per gate that ran over its budget or much slower than before this run, under a heading; '' when none did."""
    if since is None:
        return ''
    lines = []
    for g in kpy.kitchen_py.slow_gates(
        kpy.kitchen_py.Invocation(read(store, 'git_root')), since
    ):
        why = []
        if g['budget_s'] is not None:
            why.append(f'over its {duration(g["budget_s"])} budget')
        if g['earlier'] is not None:
            why.append(
                f'was {duration(g["earlier"])} over the {g["earlier_runs"]} runs before this one'
            )
        lines.append(
            f'  {g["gate"]}: median {duration(g["seconds"])} over {g["runs"]} run{"" if g["runs"] == 1 else "s"}, {"; ".join(why)}\n'
        )
    return SLOW_GATES + ''.join(lines) if lines else ''


def record_run(store):
    """Writes the run's rows into the repo's ledger, in place of the ones it wrote before: (the ledger's path, the run's counters)."""
    ledger = state_ledger(store, abort=True)
    sync_state(store, push=False)
    kpy.call(
        kpy.kitchen_py.ledger_retro, Path(store), Path(ledger), slug_of(store), now()
    )
    return ledger, counters(store)


def pause(ctx, args):
    """The pair's pause, then a snapshot of the retro: a paused run may never be closed, and its orb's ledger goes with the orb. The run is paused
    whatever becomes of the snapshot, and a later retro replaces its rows."""
    from .feedback import feedback_given

    code = gates.pause(ctx, args)
    store = args[0]
    out = sys.stdout
    try:
        out.write(f'retro: {retro_line(store, record_run(store)[1])}\n')
        out.write(catch_lines(store))
    except (Die, Exit, PairError, kpy.KitchenError, OSError) as e:
        out.write(f'retro: not recorded ({str(e) or "see above"}); the run is paused\n')
    if synced := sync_state(store, push=True):
        out.write(synced + '\n')
    if not feedback_given(store):
        out.write(
            f'feedback: none filed yet; file the gaps met so far: kitchen.sh feedback {store} <file>\n'
        )
    return code


def retro(ctx, args):
    if len(args) != 1:
        raise Die('usage: kitchen.sh retro <store>')
    store = args[0]
    pair_file(store)
    ledger, c = record_run(store)
    out = sys.stdout
    out.write(retro_line(store, c) + '\n')
    out.write(catch_lines(store))
    out.write(reminder(store))
    if c['verified_units'] != 0:
        out.write(
            f'master wakes per verified unit: {c["wakes"] / c["verified_units"]:.1f}\n'
        )
    models, roles = sidekick_threads(store), role_threads(store)
    usages = read_usages(t for ids in (*models.values(), *roles.values()) for t in ids)
    if c['by_sidekick']:
        out.write('by sidekick model:\n')
        for line in kpy.kitchen_py.sidekick_table(c['by_sidekick']):
            out.write(f'  {line}\n')
        for line in sidekick_costs(models, usages):
            out.write(f'  {line}\n')
    if roles:
        out.write(ROLE_COSTS)
        for line in role_costs(roles, usages):
            out.write(f'  {line}\n')
    out.write(
        'repeated across runs (the kitchen should catch these, not the master):\n'
    )
    for row in repeated_rows(ledger):
        out.write(row + '\n')
    out.write(HINT)
    out.flush()
    # one try: a kitchen that cannot be opened is said once
    root = read(store, 'git_root')
    try:
        sys.stdout.write(
            kpy.kitchen_py.lessons_text(
                kpy.kitchen_py.lessons_overview(kpy.kitchen_py.Invocation(root))
            )
            + '\n'
        )
        out.write(slow_gate_lines(store, c['started']))
        due = kpy.kitchen_py.maintenance(
            kpy.kitchen_py.Invocation(root), run_changed(store, root)
        )
    except kpy.KitchenError as e:
        kpy.explain(e)
        due = []
    if due:
        out.write(MAINTAIN)
        for skill, maintainer in due:
            out.write(f'  {skill}: {maintainer}\n')
    if synced := sync_state(store, push=True):
        out.write(synced + '\n')
    return 0
