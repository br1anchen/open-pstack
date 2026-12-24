"""init, spawn, consultant and fleet: the commands that set a kitchen run up.

The pair's init and spawn are called as the core's functions.
kitchen.py is reached through kpy: `roster`, `validate`, `fleet` and `run_setup` are its functions. `run_setup` runs the repo's commands as a child
process with a copy of the environment; none of them writes os.environ. test_setup_kpy_calls_leave_the_environment_alone pins that."""

import os
import re
import sys
from dataclasses import replace
from pathlib import Path

from pstack_core import git, gitstore, mux
from pstack_core import spawn as pair_spawn
from pstack_core.argv import Spec, read
from pstack_core.commands import init as core_init
from pstack_core.commands.report import require_pair
from pstack_core.errors import AgentStartFailed, DamagedStore, Die, Exit, SetupFailed
from pstack_core.panes import agent_status, require_mux
from pstack_core.spawn import spawn_options, start_sidekick
from pstack_core.store import (
    event,
    field,
    json_type,
    listing,
    load,
    member,
    names,
    now,
    pair_file,
    peek,
    read_text,
    text_at,
    update,
)
from pstack_core.wait import end_with_parent

from . import kpy
from .ledger import sync_state
from .units import has_pair, repo_root


def last_build_path(builds):
    last = builds[-1]
    if not isinstance(last, dict):
        raise DamagedStore(f'skill_builds holds {json_type(last)}, not an object')
    return text_at(last, 'path')


def record_skill_build(ctx, store):
    """A run stamped at init lists the skills directories its commands ran from; a command from a different one adds a row. A run from before
    stamps stays unstamped. Under the git store pair.json is the master's alone, so a role's command leaves the list as it is."""
    skills_dir = os.path.dirname(ctx.skill_root)
    if not has_pair(store):
        return
    if gitstore.is_git(store) and not gitstore.caller_is_master(store):
        return
    raw = load(store).get('skill_builds')
    if raw is None or raw is False:
        return
    builds = listing(load(store), 'skill_builds')
    if builds and last_build_path(builds) == skills_dir:
        return

    def mutate(doc):
        current = doc.get('skill_builds')
        if not isinstance(current, list):
            raise DamagedStore(f'skill_builds is {json_type(current)}, not an array')
        doc['skill_builds'] = current + [{'path': skills_dir, 'at': stamp}]

    stamp = now()
    update(store, mutate)


def stamp_skill_builds(ctx, store):
    skills_dir = os.path.dirname(ctx.skill_root)
    stamp = now()

    def mutate(doc):
        doc['skill_builds'] = [{'path': skills_dir, 'at': stamp}]

    update(store, mutate)


def choose_alternate(store):
    """With [[sidekick.alternate]] entries in the host roster, a run records the entry it starts in pair.json .sidekick_choice, picked among the runs of the
    same runs directory by kitchen.py's pick_alternate. A run that has one keeps it, and says it again."""
    entries = host_roster()['sidekick']['alternate']
    if not entries:
        return
    chosen = peek(load(store), 'sidekick_choice')
    if not chosen:
        index = kpy.kitchen_py.pick_alternate(
            entries, Path(store).parent, text_at(load(store), 'slug')
        )
        entry = entries[index]
        chosen = {
            'policy': 'alternate',
            'index': index,
            'kind': entry['kind'],
            'args': entry['args'],
            'label': kpy.kitchen_py.model_label(entry['kind'], entry['args']),
        }
        update(store, lambda doc: doc.update(sidekick_choice=chosen))
    sys.stdout.write(
        f'sidekick: alternate picks {text_at(chosen, "label")} (entry {int(chosen.get("index", 0)) + 1} of {len(entries)})\n'
    )


def validated(store):
    """What kitchen.py validate finds in the run's repo, or None when it names no valid kitchen (the reason is dropped)."""
    try:
        return kpy.kitchen_py.validate(kpy.invocation(store))
    except kpy.KitchenError:
        return None


def init(ctx, args):
    lines = []
    made = core_init.init_store(
        ctx, core_init.init_request(ctx, list(args)), lines.append
    )
    sys.stdout.write(''.join(lines))
    store, orders = made.store, made.orders
    stamp_skill_builds(ctx, store)
    host, used = kpy.kitchen_py.roster_path(), kpy.kitchen_py.roster_source()
    if used != host:
        sys.stdout.write(
            f'roster: none at {host}; using the Amp default {used} (copy it there to change a role)\n'
        )
    choose_alternate(store)
    found = validated(store)
    if found is None:
        sys.stdout.flush()
        sys.stderr.write(
            'kitchen: none valid in this repo; run pstack-kitchen-setup before dispatching\n'
        )
        return 0
    if synced := sync_state(store, push=False):
        sys.stdout.write(synced + '\n')
    text = read_text(orders)
    # The appended orders continue the template's numbering.
    n = max((int(m) for m in re.findall(r'(?m)^(\d+)\. ', text)), default=0)
    if 'kitchen.toml review.self' not in text and found.review_self:
        n += 1
        with open(orders, 'a') as f:
            f.write(
                f'{n}. Before reporting done, the sidekick runs these skills on its diff and fixes what they find: {", ".join(found.review_self)} (kitchen.toml review.self).{amp_self_review(store, found.review_self)}\n'
            )
    if 'kitchen.toml landing.mode' not in text:
        n += 1
        with open(orders, 'a') as f:
            f.write(
                f'{n}. Landing goes as far as `{found.landing}` (kitchen.toml landing.mode) and never merges.\n'
            )
    worktree_setup(ctx, store, found)
    return 0


def amp_self_review(store, skills):
    """What the review.self order adds when the roles are Amp threads: how to run no-comments, whose subagent type Amp's Task lacks. A skill that is
    neither in the repo, nor in this orb's skills, nor in this build is warned about, since a role's orb starts from the same three."""
    if not kpy.kitchen_py.under_amp(os.environ):
        return ''
    roots = (
        Path(repo_root(store), '.agents/skills'),
        Path.home() / '.agents/skills',
        Path(__file__).resolve().parents[3],
    )
    for name in skills:
        if not any((r / name / 'SKILL.md').is_file() for r in roots):
            sys.stdout.write(
                f"warn: review.self names {name}, which is not in {', '.join(map(str, roots))}; the sidekick's orb may lack it too: "
                "commit it to the repo's .agents/skills or drop it from review.self\n"
            )
    if 'no-comments' not in skills:
        return ''
    return (
        " Amp's Task has no `comment-sicko` type: for no-comments, give a Task subagent the text of "
        '~/.agents/skills/pstack/references/agents/comment-sicko.md and the scope as its prompt.'
    )


def worktree_setup(ctx, store, found):
    """A run in a linked worktree (git worktree add, a jj workspace) starts without the main checkout's untracked dependencies, so its gates would run
    whatever tool the PATH has instead of the repo's pinned one. init prepares it once the way verifier scratches are prepared: the repo's
    [scratch].setup, as the sidekick. A failed setup stops init with its log. found is validate's result."""
    require_pair(ctx, store)
    root = repo_root(store)
    if not found.setup:
        return
    if git.run(root, 'rev-parse', '--path-format=absolute', '--git-dir').stdout.rstrip(
        '\n'
    ) == git.run(
        root, 'rev-parse', '--path-format=absolute', '--git-common-dir'
    ).stdout.rstrip('\n'):
        return
    kitchen_py = kpy.kitchen_py
    try:
        result = kitchen_py.run_setup(kpy.invocation(store), 'sidekick')
        passed, out = result['passed'], kitchen_py.setup_text(result)
    except kitchen_py.KitchenError as e:
        passed, out = False, f'kitchen: {e}'
    event(store, 'master', 'setup', '-', 'pass' if passed else 'fail')
    if not passed:
        raise SetupFailed(
            f'this run is in a linked worktree and its [scratch].setup failed:\n{out}'
        )
    sys.stdout.write(f'worktree: prepared with [scratch].setup ({out})\n')


def host_roster():
    """The host roster: which agents fill the roles, each with its arguments."""
    return kpy.call(kpy.kitchen_py.roster_data)[1]


def roster_text(roster, *keys):
    """The string at keys in kitchen.py's roster, which prints each role as an object and every args as a list of strings; '' when it is null."""
    value = roster
    for key in keys:
        value = value[key]
    return value or ''


def roster_lines(roster, *keys):
    """The list at keys in kitchen.py's roster."""
    value = roster
    for key in keys:
        value = value[key]
    return list(value)


def spawn(ctx, args):
    require_mux()
    if len(args) < 1:
        raise Die(
            'usage: kitchen.sh spawn <store> [--kind KIND] [--fallback KIND [--fallback-arg ARG]...] [-- agent-args...]'
        )
    store, fb_args = args[0], []
    opts = read(
        args[1:],
        Spec(
            valued=('--kind', '--fallback', '--fallback-arg'),
            dashdash=True,
            unknown='collect',
        ),
    )
    kind, fallback = opts.last('--kind', ''), opts.last('--fallback', '')
    native = list(opts.after_dashdash)
    roster = host_roster()
    chosen = peek(load(store), 'sidekick_choice')
    main_kind = text_at(chosen, 'kind') or roster_text(roster, 'sidekick', 'kind')
    if not kind:
        kind = main_kind
        if not kind:
            raise Die(
                'no --kind and no [sidekick] kind in the host roster (~/.config/pstack/kitchen.toml)'
            )
        if not native:
            native = (
                names(chosen, 'args')
                if chosen
                else roster_lines(roster, 'sidekick', 'args')
            )
    chain_rest = ()
    if not fallback and kind == main_kind:
        fallback = roster_text(roster, 'sidekick', 'fallback', 'kind')
        fb_args = roster_lines(roster, 'sidekick', 'fallback', 'args')
        chain_rest = tuple(roster_lines(roster, 'sidekick', 'fallbacks')[1:])
    given = spawn_options(list(opts.leftovers))
    end_with_parent()
    return start_sidekick(
        ctx,
        store,
        replace(
            given,
            kind=kind,
            fallback=fallback,
            native=tuple(native),
            fallback_args=(*opts.all('--fallback-arg'), *fb_args),
            chain_rest=chain_rest,
        ),
    )


def consultant_chain(kind, native):
    """The agents the consultant starts on and steps down to, each {kind, args}: a kind the roster names, given or not, starts with that entry's
    arguments unless the command passes its own, and the main entry keeps its fallback chain. The first kind is '' when neither --kind nor the
    roster names one."""
    roster = host_roster()
    main_kind = roster_text(roster, 'consultant', 'kind')
    kind = kind or main_kind
    if kind and kind == main_kind:
        chain = []
        for entry in (
            {
                'kind': kind,
                'args': native or roster_lines(roster, 'consultant', 'args'),
            },
            *roster_lines(roster, 'consultant', 'fallbacks'),
        ):
            # An entry the same as the one before it would preflight the agent that just failed.
            if not chain or pair_spawn.entry_label(entry) != pair_spawn.entry_label(
                chain[-1]
            ):
                chain.append(entry)
        return chain
    if kind == roster_text(roster, 'consultant', 'fallback', 'kind'):
        native = native or roster_lines(roster, 'consultant', 'fallback', 'args')
    return [{'kind': kind, 'args': native}]


def consultant(ctx, args):
    """The consultant joins only when a unit escalates: the scarcest quota is spent on design questions that warrant it."""
    require_mux()
    if len(args) < 1:
        raise Die(
            'usage: kitchen.sh consultant <store> --reason TEXT [--kind KIND] [--permission MODE|none] [-- agent-args...]'
        )
    store = args[0]
    opts = read(
        args[1:], Spec(valued=('--reason', '--kind', '--permission'), dashdash=True)
    )
    reason, kind, permission = (
        opts.last('--reason', ''),
        opts.last('--kind', ''),
        opts.last('--permission', ''),
    )
    native = list(opts.after_dashdash)
    pair_file(store)
    if not reason:
        raise Die('--reason is required: the escalation that warrants the consultant')
    chain = consultant_chain(kind, native)
    if not chain[0]['kind']:
        raise Die('no --kind and no [consultant] kind in the host roster')
    # A consultant whose kind has a preflight (Muse, Amp, pi, Prime) is checked before its pane starts, as the sidekick is: a logged-out account or a
    # spent plan steps down the roster's [[consultant.fallback]] chain, and a start that fails steps down it as well.
    end_with_parent()
    index = 0
    while True:
        if agent_status(field(store, 'consultant', 'name')) == 'absent':
            index, steps = pair_spawn.walk_chain(
                chain, index, pair_spawn.entry_preflight
            )
            step_down_consultant(store, chain, steps)
            if index is None:
                tried = ', '.join(map(pair_spawn.entry_label, chain))
                why = steps[-1][1].removeprefix('preflight: ')
                raise Die(
                    f'consultant {tried} failed its preflight and the roster names no other fallback: {why}',
                    2,
                )
        entry = chain[index]
        try:
            code = pair_spawn.spawn_consultant(
                ctx,
                store,
                pair_spawn.SpawnRequest(
                    entry['kind'], permission, args=tuple(entry['args'])
                ),
            )
            break
        except AgentStartFailed as e:
            # An agent that never starts (a broken config, a start timeout) steps down as a failed preflight does; its pane holds nothing else.
            if index + 1 >= len(chain):
                raise
            # its pane is closed next, so neither line names a pane to inspect
            failed = e.message.split('; inspect: ')[0]
            sys.stderr.write(f'{failed}\n')
            if e.pane:
                mux.get().pane_close(e.pane)
            step_down_consultant(store, chain, [(index, f'start: {failed}')])
            index += 1
    # The escalation is recorded once the consultant is up, so a start that fails (a trust prompt) and is retried counts it once.
    if code:
        raise Exit(code)
    stamp = now()

    def mutate(doc):
        doc['escalations'] = listing(doc, 'escalations') + [
            {'reason': reason, 'at': stamp}
        ]

    update(store, mutate)
    event(store, 'master', 'escalate', '-', reason)
    return 0


def step_down_consultant(store, chain, steps):
    """consultant_failover for each (index, why) step of the chain: the entry that failed to the one after it."""
    for failed, why in steps:
        if failed + 1 < len(chain):
            consultant_failover(
                store,
                pair_spawn.entry_label(chain[failed]),
                pair_spawn.entry_label(chain[failed + 1]),
                why,
            )


def consultant_failover(store, source, target, why):
    """The consultant's move from an agent that failed to the next of its chain, each named by its label: the line it prints, .consultant.failovers
    and the master's event."""
    shown = (why.replace('\n', ' ') + ' ')[:200]
    sys.stdout.write(f'failover: consultant {source} -> {target} ({shown.rstrip()})\n')
    record_consultant_failover(store, source, target, why)
    event(store, 'master', 'failover', '-', f'consultant:{source}:{target}')


def record_consultant_failover(store, source, target, reason):
    """Appends {from, to, reason, at} to .consultant.failovers."""
    stamp = now()

    def mutate(doc):
        entry = member(doc, 'consultant')
        entry['failovers'] = listing(entry, 'failovers') + [
            {'from': source, 'to': target, 'reason': reason, 'at': stamp}
        ]

    update(store, mutate)


def fleet(ctx, args):
    """Every run on the host and each skills build; read-only and repo-free."""
    kp = kpy.kitchen_py
    try:
        parsed = kp.build_parser().parse_args(
            ['fleet', *args]
        )  # kitchen.py's own parser answers a bad option, as it does on a terminal
    except SystemExit as stopped:
        raise Exit(stopped.code) from None
    sys.stdout.write(
        kp.fleet_text(
            kp.fleet(parsed.runs or kp.pstack_state() / 'kitchen/runs', parsed.since)
        )
        + '\n'
    )
    return 0
