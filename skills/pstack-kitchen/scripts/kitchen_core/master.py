"""close, rotate-master and take-master: the end of a run, and the hand-over between master generations. Ported from kitchen.sh at 9f0f6e5."""

import errno
import os
import re
import shlex
import shutil
import sys
import time
import tomllib
from pathlib import Path

from pstack_core import git, gitstore, mux, procinfo, secrets
from pstack_core.agents import claude_args, mcp_args, permission_args
from pstack_core.argv import Spec
from pstack_core.argv import read as read_options
from pstack_core.commands import close as close_store
from pstack_core.commands import nest
from pstack_core.commands.rotate import archive_retired
from pstack_core.commands.stop import require_roles_awake
from pstack_core.errors import (
    DamagedStore,
    Die,
    Exit,
    HandoffNotReady,
    NextMasterNotStarted,
    PairError,
    RotateRefused,
    ToolFailed,
)
from pstack_core.exits import end_agent, exit_deadline, stop_prime_role
from pstack_core.mux import amp, amp_routing
from pstack_core.numbers import env_float, env_int
from pstack_core.panes import (
    agent_kind,
    agent_session,
    agent_status,
    new_pane,
    refuse_untrusted,
    require_mux,
)
from pstack_core.permission import caller_pid, mode_of_this_shell
from pstack_core.review import require_filled
from pstack_core.send import submit_typed
from pstack_core.spawn import entry_label, entry_preflight, load_skill, walk_chain
from pstack_core.store import (
    count,
    event,
    field,
    json_type,
    listing,
    load,
    member,
    pair_file,
    peek,
    read,
    read_flag,
    read_int,
    read_text,
    text_at,
    update,
    who,
)
from pstack_core.variant import load_skill_variant

from . import kpy
from .feedback import feedback_given
from .landing import playbooks
from .ledger import counters, retro_line, sync_state
from .verify_wait import warn_unreviewed


def master_context(store):
    """The share (0 to 1; 1 once it compacted) of its context window the master's own thread has used, or None where the backend cannot say."""
    return mux.get().context_used(field(store, 'master', 'name'))


def master_rotate_reason(store, counted=False):
    """Why the master must rotate before it hands out the next unit: its thread has compacted (context_used reports 1.0 for any compaction, and a
    fresh master thread starts with none) or has used more than KITCHEN_MASTER_CONTEXT_PCT (60) percent of its window. Where the backend cannot
    say (Herdr, Rex, subagents, or an Amp thread whose context read fails) and `counted` is set, the work verified since the last handoff stands in for the context (handoff_reason). ''
    when it need not."""
    used = master_context(store)
    if used is None:
        return handoff_reason(store) if counted else ''
    if used >= 1:
        return 'compacted'
    percent = round(used * 100)
    if percent > env_int('KITCHEN_MASTER_CONTEXT_PCT', 60):
        return f'context:{percent}%'
    return ''


def rotate_units():
    """KITCHEN_MASTER_ROTATE_UNITS (3, at least 1): how many verified units since its last handoff make the master due."""
    return max(env_int('KITCHEN_MASTER_ROTATE_UNITS', 3), 1)


def handoff_reason(store):
    """The counted reason to rotate: a clean landing verdict since the last handoff ('landed'), or KITCHEN_MASTER_ROTATE_UNITS (3) or more
    verified units since it ('units:N'), the two states verify tells the master about (verify_state.handoff_due). '' when neither."""
    if read_flag(store, 'master.landed_since_handoff') is True:
        return 'landed'
    units = read_int(store, 'master.units_since_handoff') or 0
    if units >= rotate_units():
        return f'units:{units}'
    return ''


def deferrable(reason):
    """Whether --defer-rotation may let this reason through: a counted reason may wait for a boundary, a full or compacted thread may not."""
    return reason == 'landed' or reason.startswith('units:')


ROTATE_DUE_EXIT = 9


def kept(store):
    """Why the human keeps this master past its rotation (`keep-master`), '' when it is not kept. The record names a generation, so it ends with it."""
    master = peek(load(store), 'master')
    keep = peek(master, 'keep')
    if count(keep, 'generation') != (count(master, 'generation') or 1):
        return ''
    return text_at(keep, 'why')


def keep_master(ctx, args):
    """keep-master <store> <why> | --clear: the rotation gate prints its line and lets this master's units through, in every command of the run, until
    it hands over or the record is cleared."""
    why = ' '.join(args[1].split()) if len(args) == 2 else ''
    if not why or (why.startswith('-') and why != '--clear'):
        raise Die('usage: kitchen.sh keep-master <store> <why> | <store> --clear')
    store = args[0]
    pair_file(store)

    def mutate(doc):
        master = member(doc, 'master')
        if why == '--clear':
            master.pop('keep', None)
        else:
            master['keep'] = {
                'why': why,
                'generation': count(master, 'generation') or 1,
            }

    update(store, mutate)
    event(store, 'master', 'keep-master', '-', why)
    sys.stdout.write(
        'master: the rotation gate refuses again\n'
        if why == '--clear'
        else f'master: kept past its rotation ({why}); the gate warns and lets units through until rotate-master or keep-master --clear\n'
    )
    return 0


def note_rotate_due(store, reason):
    """Records .master.rotate_due ({at, reason, generation}) and logs one rotate-due event per master generation, however often (or at once) the
    kitchen refuses in it: the check and the write are one update, and the event is the writer's. rotate-master clears the record (record_handover);
    take-master does not."""
    set_here = []

    def mutate(doc):
        master = member(doc, 'master')
        generation = count(master, 'generation') or 1
        if count(peek(master, 'rotate_due'), 'generation') == generation:
            return
        master['rotate_due'] = {
            'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'reason': reason,
            'generation': generation,
        }
        set_here.append(True)

    update(store, mutate)
    if set_here:
        event(store, 'master', 'rotate-due', '-', reason)


def rotate_notice(store, audience='master'):
    """The line about the master's rotation, or '' when it need not rotate. audience is who reads it: the master, whose thread runs the command, or
    a role, whose thread runs a command that only reports it. The counted reasons are not said here: verify words them itself
    (verify_state.handoff_due) and the gate reads them (dispatch.rotate_gate)."""
    reason = master_rotate_reason(store)
    return rotate_line(reason, store, audience) if reason else ''


def rotate_line(reason, store, audience='master'):
    """The line the kitchen says when the master is due: what happened to its thread and, for the master, the rotation commands; a role is told only
    that the note is for the master."""
    if reason == 'compacted':
        what = 'has compacted'
    elif reason == 'landed':
        what = 'has verified a landing since its last handoff'
    elif reason.startswith('units:'):
        what = (
            f'has verified {reason.removeprefix("units:")} units since its last handoff'
        )
    else:
        what = f'has used {reason.removeprefix("context:")} of its context'
    if audience != 'master':
        return f"note for the master (the {audience} does nothing): the master's thread {what}; its next dispatch is refused until it rotates\n"
    defer = (
        '; a unit that cannot wait for the handoff goes out with --defer-rotation "<why>", which is logged'
        if deferrable(reason)
        else ''
    )
    model = '<provider/model>' if mux.get().master_threads else '<model>'
    return (
        f'master: your thread {what}; rotate before dispatching: kitchen.sh new-handoff {store}, fill it, '
        f'kitchen.sh rotate-master {store} [--model {model}]{defer}\n'
    )


def close_role(store, role):
    """Ends a role's agent and closes its pane, for a run that is over: the exit command, then up to fifteen seconds for the agent to go (a
    Claude asking what to do with its background tasks is told to stop them and exit). The pane closes only once the agent is gone; an agent
    that stays keeps its pane and the function returns False. A role never spawned, or already closed, is skipped (True)."""
    name = field(store, role, 'name')
    pane = field(store, role, 'pane_id')
    if not name or not pane:
        return True
    if read_flag(store, f'{role}.closed') is True:
        return True
    kind = field(store, role, 'kind')
    if kind == 'prime-agent':
        if not stop_prime_role(store, role):
            return False
    if agent_status(name) != 'absent':
        end_agent(name, kind, exit_deadline())
    if agent_status(name) != 'absent':
        sys.stderr.write(f'{role} {name} did not exit; its pane {pane} stays open\n')
        return False
    mux.get().pane_close(pane)
    update(store, lambda doc: member(doc, role).__setitem__('closed', True))
    event(store, 'master', 'close', '-', f'{role}:{kind}')
    sys.stdout.write(f'closed {role} {name} ({pane})\n')
    sys.stdout.flush()
    return True


def stop(ctx, args):
    """The trio's stop, after a check that no role it will message is snoozed: the refusal comes before the queue is cleared or an event is
    logged, and names every snoozed thread."""
    if args and os.path.isfile(f'{args[0]}/pair.json'):
        opts = read_options(args[1:], Spec(valued=('--only', '--timeout', '--every')))
        require_roles_awake(ctx, args[0], opts.last('--only', ''))
    trio = load_skill_variant(Path(ctx.skill_root).parent, 'pstack-trio')
    return trio.commands['stop'](ctx, args)


def close(ctx, args):
    require_mux()
    if not args:
        raise Die('usage: kitchen.sh close <store> [--force]')
    store = args[0]
    force = read_options(
        args[1:], Spec(flags=('--force',), slots={'--force': 0}, unknown='collect')
    ).present('--force')
    pair_file(store)
    if not feedback_given(store):
        raise Die(
            f'the run has filed no kitchen feedback; file its gaps first (kitchen.sh feedback {store} <file>, '
            f'from references/feedback-template.md), or say there were none: kitchen.sh feedback {store} --none <why>',
            5,
        )
    if not force:
        if field(store, 'verifying', 'verdict'):
            raise Die(
                f'a verification is open ({field(store, "verifying", "units")}); finish it (kitchen.sh verify {store} --wait) or pass --force',
                5,
            )
        if agent_status(field(store, 'sidekick', 'name')) == 'working':
            raise Die(
                f'the sidekick is working; kitchen.sh stop {store} first, or pass --force',
                5,
            )
    amp.require_awake(
        store,
        *(
            mux.get().role_thread(field(store, role, 'name'))
            for role in ('verifier', 'consultant', 'sidekick')
        ),
    )
    sys.stdout.write(f'retro: {retro_line(store, counters(store))}\n')
    if synced := sync_state(store, push=True):
        sys.stdout.write(synced + '\n')
    failed = False
    for role in ('verifier', 'consultant', 'sidekick'):
        if not close_role(store, role):
            failed = True
    archive_retired(ctx, store, 'the run is closed', retired_only=False)
    if failed:
        raise Exit(5)
    if gitstore.is_git(store):
        close_store.archive(store)
    return 0


def detect_model_arg():
    """The --model of the Claude session this shell runs under, found by walking up the process tree (at most twelve parents): the parent,
    name and arguments for each pid; node or bun running a claude script count as claude. '' when none."""
    pid, depth = caller_pid(), 0
    while pid > 1 and depth < 12:
        proc = procinfo.read(pid, procinfo.proc_root())
        if proc is None:
            break
        comm, args = os.path.basename(proc.comm), proc.args
        if comm in ('node', 'bun') and 'claude' in args:
            comm = 'claude'
        if comm == 'claude':
            m = re.match(r'.*--model[= ]([^ ]+).*', args)
            return m.group(1) if m else ''
        pid, depth = proc.ppid, depth + 1
    return ''


def section_has_text(path, heading):
    """Whether the section under the `## <heading>` line holds a line with any text."""
    inside = found = False
    lines = read_text(path).split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    headings = set(playbooks().section_headings(lines))
    for i, line in enumerate(lines):
        if i in headings:
            inside = line == heading
            continue
        if inside and line.split():
            found = True
    return found


def tracked_session(name):
    """The session value the multiplexer tracks for the agent NAME, '' when it tracks none."""
    return agent_session(mux.get().agent(name))


def check_handoff(ctx, store):
    """The handoff the next master reads: written from the template, filled, with text under Goal and Next. Returns its path."""
    handoff = f'{store}/session-handoff.md'
    if not os.path.isfile(handoff):
        raise HandoffNotReady(
            f'no handoff; write one first: kitchen.sh new-handoff {store}'
        )
    require_filled(ctx, handoff)
    for heading in ('Goal', 'Next'):
        if not section_has_text(handoff, f'## {heading}'):
            raise HandoffNotReady(f'{handoff}: the {heading} section is empty')
    return handoff


def rotatable_master(store):
    """(name, pane) of the master that hands over: no hand-over may be open, and it must be a live Claude."""
    name = field(store, 'master', 'name')
    pane = field(store, 'master', 'pane_id')
    if read(store, 'master.previous.name'):
        raise RotateRefused(
            f'a hand-over is open: {name} has not taken over yet; it runs kitchen.sh take-master {store} first'
        )
    if agent_status(name) == 'absent':
        raise RotateRefused(
            f'{who("master", name)} is not live'
            + (f' in {pane}' if pane else '')
            + "; run this from the master's own session"
        )
    kind = agent_kind(name)
    if kind != 'claude':
        raise RotateRefused(f'rotate-master restarts a Claude master; {name} is {kind}')
    return name, pane


def master_generation(store, session):
    """The generation handing over. A rotation that never finished already recorded this session; it keeps that generation instead of skipping one."""
    gen = read(store, 'master.generation', '1')
    sessions = listing(peek(load(store), 'master'), 'sessions')
    if sessions and not isinstance(sessions[-1], dict):
        raise DamagedStore(
            f'master.sessions holds {json_type(sessions[-1])}, not an object'
        )
    if session and sessions and session == text_at(sessions[-1], 'session'):
        gen = text_at(sessions[-1], 'generation')
    return int(gen)


def next_master_argv(store, temp, model):
    """(argv, whether remote control is on) the next Claude master starts with: the master's permission, the model, the MCP opt-out and, unless
    KITCHEN_MASTER_REMOTE_CONTROL is 0, remote control under the generation's name."""
    permission = read(store, 'master.permission_mode') or mode_of_this_shell()
    argv = list(permission_args('claude', permission))
    if model:
        argv += claude_args(['--model', model])
    argv += mcp_args('claude')
    remote = os.environ.get('KITCHEN_MASTER_REMOTE_CONTROL', '1') != '0'
    if remote:
        argv += ['--remote-control', temp]
    return argv, remote


def write_start_failure_log(store, next_gen, argv, err, pane):
    """sessions/master-g<n>-start-failed.log: the launch command, the multiplexer's error and the pane's screen, which a closed pane or a read that fails
    says in place of raising. Returns its path."""
    m = mux.get()
    code, screen = m.pane_screen(pane, 80)
    screen = (
        screen
        if code == 0
        else f'(the pane could not be read: {m.program} exit {code})\n'
    )
    os.makedirs(f'{store}/sessions', exist_ok=True)
    path = f'{store}/sessions/master-g{next_gen}-start-failed.log'
    with open(path, 'w') as f:
        f.write(
            f'## launch\n\n{shlex.join(argv)}\n\n## {m.program}\n\n{err}\n\n## pane screen\n\n{screen}'
        )
    return path


def start_next_master(store, pane, temp, argv, gen_n):
    """The next master's pane beside the old one, with its agent started. A start that fails leaves the old master in charge and the new pane open,
    with sessions/master-g<n>-start-failed.log saying why; a folder-trust dialog closes the pane."""
    cwd = read(store, 'cwd')
    new_pane_id = new_pane(store, 'master', pane, '', cwd)
    sys.stdout.flush()
    started = mux.get().start(temp, 'claude', new_pane_id, argv)
    if started.ok:
        return new_pane_id
    err = started.err or ''
    next_gen = gen_n + 1
    log = write_start_failure_log(store, next_gen, argv, err, new_pane_id)
    event(
        store,
        'master',
        'rotate-failed',
        '-',
        f'generation:{next_gen}:{started.error}',
    )
    refuse_untrusted(
        new_pane_id,
        'claude',
        cwd,
        True,
        then=f'open claude there once and trust the folder, then rerun kitchen.sh rotate-master {store}; the log is {log}; you stay the master (generation {gen_n})',
    )
    raise NextMasterNotStarted(
        f'the next master did not start in {new_pane_id}; its pane stays open and the log is {log}; '
        f'you stay the master (generation {gen_n}), so carry on and rotate at a later boundary'
    )


def record_handover(store, handoff, gen_n, session, old, new, roster=None):
    """Keeps the handoff under sessions/ and records the hand-over in pair.json: .master.previous is the old master (name, pane), .master the new
    one at the next generation, and the closed generation joins .master.sessions. `old` and `new` are (name, pane) pairs. `roster` is the store-relative
    path of the roster snapshot the next master installs, '' when the old master had none; None records nothing. Returns the copy's path."""
    os.makedirs(f'{store}/sessions', exist_ok=True)
    copy = f'{store}/sessions/master-{gen_n}-handoff.md'
    shutil.copyfile(handoff, copy)
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

    def mutate(doc):
        # the hand-over: .master.previous, .master.name, .master.pane_id, .master.registered_at, .master.generation, .master.units_since_handoff, .master.landed_since_handoff, .master.sessions
        master = member(doc, 'master')
        listed = listing(master, 'sessions')
        for each in listed:
            if not isinstance(each, dict):
                raise DamagedStore(f'sessions holds {json_type(each)}, not an object')
        kept = [e for e in listed if session == '' or e.get('session') != session]
        master['previous'] = {'name': old[0], 'pane_id': old[1], 'session': session}
        if roster is not None:
            master['previous']['roster'] = roster
        master['name'], master['pane_id'], master['registered_at'] = new[0], new[1], now
        master['generation'] = gen_n + 1
        master['units_since_handoff'] = 0
        master['landed_since_handoff'] = False
        master.pop('rotate_due', None)
        master['sessions'] = kept + [
            {'generation': gen_n, 'session': session, 'handoff': copy, 'at': now}
        ]

    update(store, mutate)
    return copy


def master_prompt(ctx, store, gen, as_file=False):
    """The prompt that makes an agent the master of generation `gen`; as_file tells it to read the skill's file (an Amp thread that runs Claude Code)."""
    skill = ctx.skill
    return (
        f'{load_skill(skill, as_file)} and take the master role: {skill} MASTER {store} (generation {gen}). '
        f'Run ~/.agents/skills/{skill}/scripts/kitchen.sh take-master {store} first, then read '
        f'~/.agents/skills/{skill}/references/master.md and {store}/session-handoff.md, '
        'each in a read of its own (a file-read tool, not one cat of several files).'
    )


def hand_to_next_session(ctx, store, handoff):
    """The rotation when the master is the one session (no multiplexer): nothing can start beside it, so the hand-over is recorded with the
    same name and pane, the next generation's prompt is written to sessions/master-g<n>-prompt.md, and the human starts a new session with it."""
    if read(store, 'master.previous.name'):
        start = (
            f'{store}/sessions/master-g{field(store, "master", "generation")}-prompt.md'
        )
        how = f'start it with {start}, or ' if os.path.isfile(start) else ''
        raise RotateRefused(
            f'a hand-over is open: generation {field(store, "master", "generation")} has not taken over yet; '
            f'{how}run kitchen.sh take-master {store} here to keep going'
        )
    name = field(store, 'master', 'name')
    pane = field(store, 'master', 'pane_id')
    gen_n = master_generation(store, '')
    next_gen = gen_n + 1
    prompt = master_prompt(ctx, store, next_gen)
    os.makedirs(f'{store}/sessions', exist_ok=True)
    start = f'{store}/sessions/master-g{next_gen}-prompt.md'
    with open(start, 'w') as f:
        f.write(prompt + '\n')
    copy = record_handover(store, handoff, gen_n, '', (name, pane), (name, pane))
    event(store, 'master', 'handoff', '-', f'generation:{gen_n}')
    out = sys.stdout
    out.write(f'handoff recorded: {copy} (generation {gen_n})\n')
    out.write(f'next master prompt: {start}\n')
    out.write(
        f'next: end this session with no further commands; the human opens a new coding-agent session in {read(store, "cwd")}, '
        f'outside any multiplexer as this one, and gives it the prompt in {start}: generation {next_gen} owns the run\n'
    )
    return 0


def require_master_thread(store):
    """Where every role is a thread (Amp), only the master's own thread rotates the master: a role that runs rotate-master from its own thread would hand
    the run to a new master while the real one still works. Threads are compared, never counter panes, which mean different agents in different
    orbs; a caller or a master whose thread is not known keeps the command."""
    m = mux.get()
    here = m.own_thread()
    master = m.thread_of_pane(field(store, 'master', 'pane_id')) or m.role_thread(
        field(store, 'master', 'name')
    )
    if here and master and here != master:
        raise RotateRefused(
            f"rotate-master: this thread is not the run's master ({here}); only the master rotates"
        )


def args_model(args):
    """The model the arguments of a roster entry name (the last of --model, -m or --mode), '' when none does."""
    model = ''
    for flag, value in zip(args, args[1:], strict=False):
        if flag in ('--model', '-m', '--mode'):
            model = value
    return model


def next_master_model(store, model):
    """The model the next master thread starts on: --model when given, else the first amp entry (where every role is an Amp thread) of the roster's [master] chain whose preflight passes (each
    entry that fails is a failover event, `master:<from>:<to>`), else '' (this thread's own mode), which is also what a chain with no amp entry gives. An amp chain with
    no passing entry refuses the rotation."""
    if model:
        return model
    entry = kpy.call(kpy.kitchen_py.roster_data)[1].get('master')
    if not entry or not entry.get('kind'):
        return ''
    chain = [{'kind': entry['kind'], 'args': entry['args']}, *entry['fallbacks']]
    # The next master is an Amp thread, so an agent of another kind cannot be it.
    for each in [e for e in chain if e['kind'] != 'amp']:
        sys.stdout.write(f'skip: master {entry_label(each)} is not an amp agent\n')
    chain = [e for e in chain if e['kind'] == 'amp']
    if not chain:
        sys.stdout.write(
            "skip: no amp entry in the master chain; the next master runs on this thread's mode\n"
        )
        return ''
    index, steps = walk_chain(chain, 0, entry_preflight)
    for failed, why in steps:
        if failed + 1 < len(chain):
            source, target = entry_label(chain[failed]), entry_label(chain[failed + 1])
            sys.stdout.write(f'failover: master {source} -> {target} ({why})\n')
            event(store, 'master', 'failover', '-', f'master:{source}:{target}')
    if index is None:
        raise RotateRefused(
            f'every agent of the master chain failed its preflight ({", ".join(map(entry_label, chain))}); pass --model to start the next master anyway'
        )
    return args_model(chain[index]['args'])


def publish_master(store):
    """Under git, what the master wrote since its last publication goes to the branch, so a master or role in a clone with an empty state home
    reads the hand-over from there. Nothing under another backend."""
    if gitstore.is_git(store):
        gitstore.publish_role(store, 'master')


def snapshot_roster(store, next_gen):
    """The old master's host roster, kept in the store for the next master's orb: its bytes go to sessions/master-g<next_gen>-roster.toml and
    the store-relative path is returned, '' when this orb has no roster. A roster that cannot be read, does not parse or holds a credential-shaped
    line refuses the rotation with its path and the kind, never its contents, and nothing is written."""
    path = kpy.kitchen_py.roster_path()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ''
    except OSError as err:
        raise RotateRefused(
            f'rotate-master: cannot read the roster {path}: {err.strerror}'
        ) from None
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise RotateRefused(
            f'rotate-master: the roster {path} is not UTF-8 text'
        ) from None
    found = secrets.scan([(str(path), text)])
    if found:
        kinds = ', '.join(sorted({f.kind for f in found}))
        raise RotateRefused(
            f'rotate-master: the roster {path} holds a credential-shaped line ({kinds}); nothing was snapshotted'
        )
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise RotateRefused(
            f'rotate-master: the roster {path} does not parse: {err}'
        ) from None
    rel = f'sessions/master-g{next_gen}-roster.toml'
    os.makedirs(f'{store}/sessions', exist_ok=True)
    with open(f'{store}/{rel}.tmp', 'wb') as f:
        f.write(data)
    os.replace(f'{store}/{rel}.tmp', f'{store}/{rel}')
    return rel


def drop_snapshot(store, roster):
    """Removes the roster snapshot of a rotation that did not happen; a file already gone is nothing to report, and must not hide the error that ended
    the rotation."""
    if roster:
        Path(f'{store}/{roster}').unlink(missing_ok=True)


def relay_name(roster):
    """The repo-relative file the old master uploads the snapshot to on the next master's orb, whose store sits at a path of its own:
    .git/pstack-roster-g<n>.toml, beside the .git/pstack-relay-<id>.tgz of a steer relay."""
    generation = re.search(r'master-g(\d+)-roster', roster)
    assert generation is not None
    return f'.git/pstack-roster-g{generation[1]}.toml'


def relay_roster(store, roster, thread):
    """Under the git store the roster snapshot is a local-only file, so the old master uploads it to the next master's thread itself: the two lines
    that say how, in the form steer's relay uses (the destination repo-relative, the source this orb's snapshot)."""
    path = os.path.abspath(f'{store}/{roster}')
    wait = env_int('KITCHEN_TAKEOVER_WAIT_S', 30)
    sys.stdout.write(
        f'relay: upload_thread_file path={path} destination={relay_name(roster)} thread={thread}\n'
        f'relay: upload it before you end this turn; take-master on the next master waits at most {wait} s for your turn to end, '
        'and keeps its own roster when the file is not there\n'
    )


def fetch_uploaded_roster(store, rel):
    """The snapshot the old master uploaded to the repo's .git (relay_name) moved to its place in the store: whether it was there. The repository
    is the one the store is a worktree of on this orb, never pair.json's git_root or cwd, which hold the old master's paths. A move across
    filesystems copies and then removes the upload."""
    common = git.out(store, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    uploaded = Path(common).parent / relay_name(rel) if common else None
    if uploaded is None or not uploaded.is_file():
        return False
    snapshot = Path(store, rel)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(uploaded, snapshot)
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise ToolFailed(
                1,
                f'take-master: cannot move the uploaded roster {uploaded}: {err.strerror}',
            ) from None
        shutil.copyfile(uploaded, snapshot)
        uploaded.unlink()
    return True


def restore_roster(store):
    """take-master on a thread hand-over: the roster the old master snapshotted is installed at this orb's roster path when nothing is there; a
    file that is there stays, and is reported when it differs. Contents are never printed. A store from before snapshots gets a notice. Under the
    git store the snapshot is uploaded by the old master and may not have arrived: the take-over goes on with this orb's own roster."""
    if not mux.get().master_threads:
        return
    previous = peek(peek(load(store), 'master'), 'previous')
    out = sys.stdout
    if 'roster' not in previous:
        out.write('roster: none recorded by the previous master\n')
        return
    rel = text_at(previous, 'roster')
    if not rel:
        return
    snapshot = f'{store}/{rel}'
    if gitstore.is_git(store) and not os.path.exists(snapshot):
        fetch_uploaded_roster(store, rel)
    try:
        data = Path(snapshot).read_bytes()
    except OSError as err:
        if isinstance(err, FileNotFoundError) and gitstore.is_git(store):
            out.write(
                f'roster: {snapshot} did not arrive from the previous master; this orb keeps its own roster\n'
            )
            return
        raise ToolFailed(
            1,
            f'take-master: cannot read the roster snapshot {snapshot}: {err.strerror}',
        ) from None
    target = kpy.kitchen_py.roster_path()
    held = held_roster(target)
    if held is None:
        held = install_roster(target, data)
        if held is None:
            out.write(f'roster: installed {target} from {snapshot}\n')
            return
    if held != data:
        out.write(f'roster: kept {target}; it differs from {snapshot}\n')


def held_roster(target):
    """The bytes of the roster at target, None when nothing is there. A file that cannot be read, or a link to nothing, ends take-master."""
    try:
        return target.read_bytes()
    except FileNotFoundError:
        if os.path.islink(target):
            raise ToolFailed(
                1,
                f'take-master: cannot read the roster {target}: a link to a file that is not there',
            ) from None
        return None
    except OSError as err:
        raise ToolFailed(
            1, f'take-master: cannot read the roster {target}: {err.strerror}'
        ) from None


def install_roster(target, data):
    """Installs data at target, which held nothing a moment ago, with a hard link from a temporary file, so a file created meanwhile is never
    replaced: its bytes are returned then, else None."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise ToolFailed(
            1,
            f'take-master: cannot create {target.parent} for the roster: {err.strerror}',
        ) from None
    temp = target.with_name(f'.{target.name}.{os.getpid()}.tmp')
    try:
        with open(temp, 'wb') as f:
            f.write(data)
        os.link(temp, target)
    except FileExistsError:
        return held_roster(target)
    except OSError as err:
        raise ToolFailed(
            1, f'take-master: cannot install the roster at {target}: {err.strerror}'
        ) from None
    finally:
        temp.unlink(missing_ok=True)
    return None


def hand_to_next_thread(ctx, store, handoff, model):
    """The rotation when every role is a thread of its own (Amp): the next master starts as a new thread, on --model or this thread's own
    mode, with the store's bundle and the master prompt; its take-master takes the run over there. The hand-over is recorded before the bundle
    is packed, so the new thread reads it, and put back when the thread does not start. This name then means the new master: a role's reply that
    still reaches this thread is forwarded to it."""
    gitstore.refresh_saying_when_unknown(store)
    if read(store, 'master.previous.name'):
        raise RotateRefused(
            f'a hand-over is open: generation {field(store, "master", "generation")} has not taken over yet; '
            f'its thread runs kitchen.sh take-master {store} first'
        )
    require_master_thread(store)
    model = next_master_model(store, model)
    m = mux.get()
    name = field(store, 'master', 'name')
    pane = field(store, 'master', 'pane_id')
    gen_n = master_generation(store, '')
    next_gen = gen_n + 1
    temp = f'{read(store, "slug")}-master-g{next_gen}'
    # Read before this thread's title says it handed over, so the next master takes the anchor's own title.
    nest.anchor_title(store)
    roster = snapshot_roster(store, next_gen)
    try:
        # The events this master wrote so far are in the file of its generation, which it may publish only until the hand-over changes it.
        publish_master(store)
        before = read_text(f'{store}/pair.json')
        new_pane_id = m.new_master(temp)
        copy = record_handover(
            store, handoff, gen_n, '', (name, pane), (temp, new_pane_id), roster
        )
    except BaseException:
        drop_snapshot(store, roster)
        raise
    try:
        publish_master(store)
        as_file = m.mode_reads_skill_file(model or m.thread_mode())
        thread = m.launch_master(
            store, temp, master_prompt(ctx, store, next_gen, as_file), model
        )
    except PairError:
        with open(f'{store}/pair.json', 'w') as f:
            f.write(before)
        event(store, 'master', 'rotate-failed', '-', f'generation:{next_gen}')
        drop_snapshot(store, roster)
        # The hand-over went out before the launch; the branch must not keep one that did not happen. A failed publish must not hide the launch error.
        try:
            publish_master(store)
        except PairError as err:
            sys.stderr.write(f'warning: the rollback could not be published: {err}\n')
        raise
    # The pane the next master was given before its thread existed is an orb-local counter; every orb knows the thread's own pane.
    update(
        store,
        lambda doc: member(doc, 'master').__setitem__('pane_id', m.thread_pane(thread)),
    )
    m.hand_over(name, temp)
    mark_handed(m.own_thread(), thread)
    event(store, 'master', 'handoff', '-', f'generation:{gen_n}')
    event(store, 'master', 'spawn', '-', f'amp:generation:{next_gen}')
    publish_master(store)
    out = sys.stdout
    out.write(f'handoff recorded: {copy} (generation {gen_n})\n')
    out.write(
        f'next master: {temp} (generation {next_gen}) in thread {thread}; it runs take-master there\n'
    )
    if roster and gitstore.is_git(store):
        relay_roster(store, roster, thread)
    out.write(
        f'next: end your turn now, with no further commands: generation {next_gen} owns the run, and a role reply that still reaches this '
        'thread names a sync that forwards it there\n'
    )
    return 0


def mark_handed(own, thread):
    """This thread's title says the run went to `thread`, so a role whose notify still names it sends there (follow_master). A rename that failed
    is a warning: such a reply wakes this thread, whose sync forwards it."""
    if not own:
        return
    renamed, why = amp.rename_thread(
        own, amp.handed_title(amp.thread_title(own), thread)
    )
    if not renamed:
        sys.stderr.write(
            f'warn: amp threads rename {own} failed: {why}; a role reply that reaches this thread is forwarded by its sync\n'
        )


def rotate_master(ctx, args):
    require_mux()
    if not args:
        raise Die('usage: kitchen.sh rotate-master <store> [--model MODEL]')
    store = args[0]
    model = read_options(args[1:], Spec(valued=('--model',))).last('--model', '')
    pair_file(store)
    handoff = check_handoff(ctx, store)
    if mux.get().master_threads:
        return hand_to_next_thread(ctx, store, handoff, model)
    if not mux.get().starts_master:
        return hand_to_next_session(ctx, store, handoff)
    name, pane = rotatable_master(store)
    model = model or detect_model_arg()
    session = tracked_session(name)
    gen_n = master_generation(store, session)
    next_gen = gen_n + 1
    # Agent names are unique, so the new master holds a generation name until take-master frees the run's own.
    temp = f'{read(store, "slug")}-master-g{next_gen}'
    argv, remote = next_master_argv(store, temp, model)
    new_pane_id = start_next_master(store, pane, temp, argv, gen_n)
    copy = record_handover(
        store, handoff, gen_n, session, (name, pane), (temp, new_pane_id)
    )
    event(store, 'master', 'handoff', '-', f'generation:{gen_n}')
    event(store, 'master', 'spawn', '-', f'claude:generation:{next_gen}')
    mux.get().prompt(
        temp,
        master_prompt(ctx, store, next_gen),
        wait=True,
        until='working',
        timeout_ms=30000,
    )
    submit_typed(temp, 'take-master')
    out = sys.stdout
    out.write(
        f'handoff recorded: {copy} (generation {gen_n}, session {session or "unknown"})\n'
    )
    out.write(
        f'next master: {temp} (generation {next_gen}) in {new_pane_id}{", remote control on" if remote else ""}; it closes this pane with take-master\n'
    )
    out.write(
        f'next: end your turn now, with no further commands, and act on no later prompt or task notification: generation {next_gen} owns the run. '
        f'Resume this session later with: claude --resume {session or "<id>"}\n'
    )
    return 0


def own_master_pane():
    """The pane the calling master is in. A master that is a thread is known by it: the registry's own pane for it is a counter of one orb."""
    m = mux.get()
    if m.master_threads and m.own_thread():
        return m.thread_pane(m.own_thread())
    return m.own_pane()


def adopt_thread_pane(store, pane, here):
    """(pane, adopted) the new master of a thread hand-over holds. Its bundle was packed when its thread started, before the old master recorded that thread's
    pane, so the store it synced may still hold the counter pane the next master had until then (the counter of the old master's orb). Only the thread the
    hand-over prompt went to runs take-master with a hand-over open, so a counter pane is that thread's to take: it is recorded as the thread's own pane. The pane
    of another thread is left, and refuses the caller."""
    m = mux.get()
    if (
        not m.master_threads
        or not m.own_thread()
        or pane == here
        or m.thread_of_pane(pane)
    ):
        return pane, False
    update(store, lambda doc: member(doc, 'master').__setitem__('pane_id', here))
    return here, True


def new_session_takes_run(store, here, pane):
    """With no multiplexer the next master is a new session, in a pane of its own: one in the run's checkout takes the run where it is. A master that
    is a thread is placed by its thread, never by where it runs."""
    m = mux.get()
    return (
        not m.starts_master
        and not m.master_threads
        and here != pane
        and bool(read(store, 'cwd'))
        and os.path.realpath(os.getcwd()) == os.path.realpath(read(store, 'cwd'))
    )


def take_anchor(store):
    """Under a mux whose masters are threads, the calling master takes the run's anchor (nest.take_anchor): the line telling it to run `nest`, ''
    elsewhere. A rename that failed is a warning, never a failure."""
    m = mux.get()
    if not (m.master_threads and m.own_thread()):
        return ''
    title, warning = nest.take_anchor(store, m.own_thread())
    if warning:
        sys.stderr.write(f'warn: {warning}\n')
        return f"anchor: {m.own_thread()} is the run's top-level anchor; run kitchen.sh nest {store}\n"
    return f'anchor: {m.own_thread()} is the run\'s top-level anchor "{title}"; run kitchen.sh nest {store}\n'


def close_old_pane(prev, prev_pane, pane):
    """(what became of the old master's pane: closed, same, gone or kept, the agent that pane hosts now). The pane is closed only while it still
    holds the old master, or nothing."""
    m = mux.get()
    hosted = m.agent(prev_pane)
    host = hosted.name if hosted else ''
    if prev_pane == pane:
        # One session handed to the next in the same place (no multiplexer): there is no old pane to close.
        return 'same', host
    if not m.pane_exists(prev_pane):
        return 'gone', host
    if (not host or host == prev) and m.pane_close(prev_pane):
        return 'closed', host
    return 'kept', host


def wait_for_old_master(prev):
    """Gives the old master up to KITCHEN_TAKEOVER_WAIT_S to end its turn before its pane is closed."""
    deadline = int(time.time()) + env_int('KITCHEN_TAKEOVER_WAIT_S', 30)
    while agent_status(prev) == 'working' and int(time.time()) < deadline:
        time.sleep(env_float('KITCHEN_ROTATE_POLL_S', 2))


def take_master(ctx, args):
    require_mux()
    if len(args) != 1:
        raise Die('usage: kitchen.sh take-master <store>')
    store = args[0]
    pair_file(store)
    gitstore.refresh_saying_when_unknown(store)
    amp_routing.routing(store)
    name = field(store, 'master', 'name')
    pane = field(store, 'master', 'pane_id')
    prev = read(store, 'master.previous.name')
    here = own_master_pane()
    if not prev:
        if here and here != pane:
            raise Die(
                f'no hand-over open; {name} is the master in {pane}, not {here}', 5
            )
        sys.stdout.write(f'no hand-over open; {name} is the master in {pane}\n')
        return 0
    pane, adopted = adopt_thread_pane(store, pane, here)
    moved = new_session_takes_run(store, here, pane)
    if moved:
        update(store, lambda doc: member(doc, 'master').__setitem__('pane_id', here))
        pane = here
    if here != pane:
        raise Die(
            f"take-master runs from the new master's pane {pane}, not {here or 'an unknown pane'}",
            5,
        )
    prev_pane = read(store, 'master.previous.pane_id')
    wait_for_old_master(prev)
    restore_roster(store)
    m = mux.get()
    closed, host = close_old_pane(prev, prev_pane, pane)
    base = f'{read(store, "slug")}-master'
    if (name != base or moved or adopted) and m.rename(pane, base):
        name = base

    def mutate(doc):
        master = member(doc, 'master')
        master['name'] = name
        master.pop('previous', None)

    update(store, mutate)
    m.retire(m.thread_of_pane(prev_pane), prev, store)
    anchor_line = take_anchor(store)
    archive_retired(ctx, store, 'take-master has run')
    event(
        store,
        'master',
        'takeover',
        '-',
        f'generation:{field(store, "master", "generation")}',
    )
    out = sys.stdout
    if moved and closed == 'closed':
        out.write(f'took over from {prev}, whose session was {prev_pane}\n')
    elif closed == 'closed':
        out.write(f'closed the old master {prev} ({prev_pane})\n')
    elif closed == 'same':
        out.write(f'took over from {prev} in the same place ({pane})\n')
    elif closed == 'gone':
        out.write(f'the old master pane {prev_pane} is already gone\n')
    else:
        out.write(
            f'left pane {prev_pane} open: it now holds {host}, not the old master {prev}\n'
        )
    out.write(
        f'master: {name} in {pane} (generation {field(store, "master", "generation")})\n'
    )
    out.write(anchor_line)
    out.flush()
    publish_master(store)
    warn_unreviewed(store)
    return 0
