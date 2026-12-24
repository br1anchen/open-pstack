"""Starting a role's agent in a pane and bootstrapping it: spawn_role and the recovery of a bootstrap prompt that a first-run screen swallowed.
Returns 0, 3 (the bootstrap did not settle) or 4 (it settled without the ready file); a die is a Die."""

import io
import os
import shlex
import sys
import time
import uuid
from dataclasses import dataclass, replace

from . import agents, mux
from .argv import Spec, read
from .errors import (
    AgentStartFailed,
    BadModelId,
    BadPlacement,
    Die,
    FreshStartOnly,
    KindRequired,
    NoFallback,
    PrimeFailed,
)
from .mux import DEVNULL, MERGED, PIPE, STALLED
from .numbers import env_float, env_int, exit_code, whole_number
from .panes import (
    agent_status,
    await_file,
    new_pane,
    pane_tail,
    refuse_untrusted,
    require_mux,
)
from .permission import mode_of_this_shell
from .providers import provider_hint, record_prime_session
from .secrets import REDACT_RULE
from .send import (
    fresh_kind,
    never_started,
    submit_typed,
    visible_without_blanks,
)
from .store import (
    count,
    event,
    field,
    is_git_store,
    listing,
    load,
    mark_ready,
    member,
    names,
    pair_file,
    peek,
    ready_file,
    settle_ready,
    text_at,
    update,
    update_role,
    who,
)
from .wait import end_with_parent

FRESH_SESSION_FLAGS = (
    '-c',
    '--continue',
    '-r',
    '--resume',
    '--session',
    '--session-id',
    '--fork',
)

# Claude arguments that name or resume a session, so a start adds no --session-id of its own.
CLAUDE_SESSION_FLAGS = (
    '--session-id',
    '--resume',
    '-r',
    '--continue',
    '-c',
    '--from-pr',
    '--fork-session',
    '--teleport',
)


def stderr_of(text):
    sys.stderr.write(text)


def bootstrap_recover(ctx, store, name, role, pane, ready, bootstrap, generation):
    """After a bootstrap prompt stalled and no ready file exists: an idle or done agent in this pane gets the Enter its input still waits for, or
    the bootstrap sent once more when nothing was typed (a blocked agent needs the human); otherwise state detection lagged on a narrow pane while
    the agent works. False only for a blocked agent."""
    time.sleep(env_float('PAIR_SUBMIT_CHECK_S', 5))
    if os.path.isfile(f'{store}/{ready}'):
        return True
    agent = mux.get().agent(name)
    if agent is None or agent.pane != pane:
        return True
    if field(store, role, 'generation') != generation:
        return True
    state = agent_status(name)
    if state in ('idle', 'done'):
        if os.path.basename(ready) in visible_without_blanks(name):
            mux.get().key(name, 'enter')
        else:
            mux.get().prompt(
                name,
                bootstrap,
                wait=True,
                timeout_ms=240000,
                stdout=DEVNULL,
                stderr=DEVNULL,
            )
    elif state == 'blocked':
        stderr_of(
            f'{name} is blocked on a dialog that needs the human; no keys were sent. Read it with: {mux.get().inspect_agent(name, 60)}\n'
        )
        return False
    return True


@dataclass(frozen=True)
class SpawnRequest:
    """How to start a role's agent: its kind and permission ('' for the kind's default), the pane to split from, the start timeout in milliseconds, the
    split direction, the pane to reuse, the agent's own arguments, and the {kind, args} entries after the recorded fallback that a sidekick steps
    down to (see walk_chain)."""

    kind: str
    permission: str = ''
    anchor: str = ''
    timeout: str = '60000'
    direction: str = ''
    pane: str = ''
    args: tuple = ()
    fallbacks: tuple = ()


def start_permission(kind, permission, master_mode, args):
    """(permission, permission flags): the permission named, else bypassPermissions for devin and the master's mode for the rest; native-args when the
    caller's own arguments carry one or it is 'none', and untranslated (with a warning) when the kind has no flags for it."""
    if not permission:
        permission = 'bypassPermissions' if kind == 'devin' else master_mode
    if permission == 'none' or agents.has_permission_arg(args):
        return 'native-args', []
    flags = agents.permission_args(kind, permission)
    if not flags and not agents.asks_no_approvals(kind, permission):
        stderr_of(
            f'no permission translation for kind {kind}; pass native flags after -- to match the master ({master_mode})\n'
        )
        permission = 'untranslated'
    return permission, flags


def native_args(kind, args):
    """ARGS as the agent's own CLI takes them: a claude's --model is a Claude model id, where a backend that starts no CLI (Amp, subagents) keeps the provider/model."""
    if kind == 'claude' and mux.get().launches_cli:
        return agents.claude_args(args)
    return args


def start_arguments(kind, flags, args, cwd):
    """The agent's start arguments: the permission flags, then the trust and MCP flags when the caller's arguments carry none, then the caller's own.
    A kind whose tasks start fresh refuses an argument that resumes a session."""
    if not agents.has_trust_arg(args):
        flags += agents.trust_args(kind)
    if not agents.has_mcp_arg(args):
        flags += agents.mcp_args(kind, cwd)
    args = [*flags, *args]
    if fresh_kind(kind):
        for arg in args:
            if arg in FRESH_SESSION_FLAGS or arg.startswith(
                ('--resume=', '--session=')
            ):
                raise FreshStartOnly(
                    f'{kind} task sessions start fresh; recover partial work from the store instead of passing {arg}'
                )
    return args


def report_live(store, role, name, status, ready):
    """A role whose agent is already live: a pending bootstrap is settled when its ready file is there (0) or reported missing (4)."""
    if peek(load(store), role).get('bootstrap_pending') is True:
        if not os.path.isfile(f'{store}/{ready}'):
            stderr_of(f'{role} bootstrap still pending: {ready} is missing\n')
            return 4
        print(f'ready: {store}/{ready}')
        settle_ready(store, role)
    pane = field(store, role, 'pane_id')
    print(
        f'{who(role, name)} already live ({status})' + (f' in {pane}' if pane else '')
    )
    return 0


def session_args(kind, args):
    """(args, session id) for one start attempt: a claude that a backend launches gets a fresh --session-id, so its transcript can be found later;
    '' and the arguments as they are otherwise, or when they already name or resume a session."""
    if (
        kind != 'claude'
        or not mux.get().launches_cli
        # -r also takes its id attached (-r<id>).
        or any(
            arg.split('=', 1)[0] in CLAUDE_SESSION_FLAGS or arg.startswith('-r')
            for arg in args
        )
    ):
        return args, ''
    session = str(uuid.uuid4())
    return [*args, '--session-id', session], session


def start_agent(store, role, name, request, args, cwd):
    """(pane, whether a prime-agent failed to start, the session id the started claude was given or ''): the agent starts in the pane asked for, else the role's recorded pane when the multiplexer still has it,
    else in a new pane. A failed start in a given pane falls back to a new one, except for a prime-agent, whose pane and launch stay for inspection."""
    kind, pane, prime_start_failed = request.kind, request.pane, False
    if not pane:
        previous = field(store, role, 'pane_id')
        if previous and mux.get().pane_exists(previous):
            pane = previous
    if pane:
        attempt, session = session_args(kind, args)
        r = mux.get().start(
            name, kind, pane, attempt, request.timeout, stdout=PIPE, stderr=MERGED
        )
        if r.ok:
            print(f'reused pane {pane}')
        else:
            refuse_untrusted(pane, kind, cwd)
            stderr_of(
                f'pane {pane} unavailable for agent start: {r.out.rstrip(chr(10))}\n'
            )
            if kind == 'prime-agent':
                prime_start_failed = True
            else:
                pane = ''
    if not pane:
        pane = new_pane(store, role, request.anchor, request.direction, cwd)
        attempt, session = session_args(kind, args)
        r = mux.get().start(name, kind, pane, attempt, request.timeout, stderr=None)
        if not r.ok:
            if kind == 'prime-agent':
                prime_start_failed = True
            else:
                refuse_untrusted(pane, kind, cwd, True)
                stderr_of(pane_tail(pane))
                raise AgentStartFailed(
                    f'agent start failed in {pane}; inspect: {mux.get().inspect_pane(pane)}',
                    pane,
                )
    return pane, prime_start_failed, session


def record_started(store, role, kind, pane, args, permission, master_mode, session):
    """The role's entry in pair.json once its agent started: pane, kind, start arguments, the next generation, and the permission both agents run with."""
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

    def started(doc):
        entry = member(doc, role)
        entry['pane_id'], entry['kind'], entry['started_at'], entry['start_args'] = (
            pane,
            kind,
            now,
            list(args),
        )
        entry['generation'] = count(entry, 'generation') + 1
        if session:
            entry['session'] = {'kind': 'id', 'value': session}
        else:
            entry.pop('session', None)
        entry['bootstrap_pending'] = True
        # Where a spawn does not wait for READY (Amp threads, subagents) the replacement is what a finished unit asked for, so the flag goes with the
        # generation it asked to replace; bootstrap_pending still keeps the next task away until READY. Where it waits, READY clears it (mark_ready).
        if not mux.get().waits:
            entry['rotation_required'] = False
        entry['permission_mode'] = permission
        entry['closed'] = False
        member(doc, 'master')['permission_mode'] = master_mode

    update(store, started)


def record_prime_start(store, role, name, pane, cwd, start_failed):
    """A prime-agent's launch: its session fields reset and its session recorded; a start that failed, or that reported no session, is a PrimeFailed."""
    update_role(
        store,
        role,
        {'session': None, 'session_stopped': False, 'closed': False, 'launch_cwd': cwd},
    )
    if start_failed:
        record_prime_session(store, role)
        raise PrimeFailed(
            f'Prime start failed in {pane}; its pane and recorded launch stay for inspection'
        )
    if not record_prime_session(store, role):
        raise PrimeFailed(
            f'Prime did not report its session; inspect {name} before prompting'
        )


def load_skill(skill, as_file):
    """How a prompt tells an agent to take up a skill: load it by name, or, for an Amp thread that runs Claude Code (as_file), which may not load
    Amp skills, read its file."""
    if as_file:
        return f'Read the file ~/.agents/skills/{skill}/SKILL.md (the {skill} skill; read it as a file if your harness does not load Amp skills)'
    return f'Load the {skill} skill from ~/.agents/skills/{skill}/SKILL.md'


def role_started(store, role):
    """Whether the role's agent is there to talk to. A role whose start registered its name but never made its thread is not, and starts afresh."""
    entry = peek(load(store), role)
    name = text_at(entry, 'name')
    return agent_status(name) != 'absent' and not (
        entry.get('bootstrap_pending') is True and never_started(name)
    )


def spawn_words(ctx, store, request):
    """The spawn options that start the sidekick again as the request's agent: its kind, the fallback recorded after it (the roster's would take its
    place otherwise) and its own arguments, which name its model."""
    words = [*ctx.variant.sidekick_spawn, request.kind]
    if request.permission:
        words += ['--permission', request.permission]
    chain, index = sidekick_chain(peek(load(store), 'sidekick'), '')
    for entry in chain[index + 1 : index + 2]:
        words += ['--fallback', entry['kind']]
        words += [w for arg in entry['args'] for w in ('--fallback-arg', arg)]
    if request.args:
        words += ['--', *request.args]
    return shlex.join(words)


def bootstrap_role(ctx, store, role, request, name, pane, ready):
    """Sends the bootstrap prompt and waits for the ready file: 0 once it is there, 3 when the prompt never settled and 4 when it settled without it. A
    ready file left by the generation before is kept aside first (under git the generation is in the file's name, so nothing is moved)."""
    kind = request.kind
    generation = field(store, role, 'generation')
    if not is_git_store(store) and os.path.isfile(f'{store}/{ready}'):
        os.makedirs(f'{store}/sessions', exist_ok=True)
        os.replace(
            f'{store}/{ready}',
            f'{store}/sessions/{role}-{generation}-previous-ready.md',
        )
    bootstrap = (
        f'{load_skill(ctx.skill, mux.get().reads_skill_file(name))} and take the {role} role (generation '
        f'{generation}, pane {pane}). {ctx.store_label} store: {store}. Follow its bootstrap steps, write {ready}, and reply READY. {REDACT_RULE}'
    )
    r = mux.get().prompt(name, bootstrap, wait=True, timeout_ms=240000)
    code, err = exit_code(r.code), r.err.rstrip('\n')
    if not os.path.isfile(f'{store}/{ready}'):
        submitted = submit_typed(name, os.path.basename(ready))
        if submitted != 0 and code == 0:
            await_file(f'{store}/{ready}', 240000)
    if code != 0 and r.error == STALLED:
        # A first-run screen (pi's changelog after an update, a trust prompt, Claude's update banner) can take the Enter that submits the bootstrap,
        # or swallow the prompt whole. bootstrap_recover acts only on a live idle agent in this pane; otherwise state detection lagged on a narrow
        # pane while the agent works. Either way the ready file is the signal.
        if bootstrap_recover(
            ctx, store, name, role, pane, ready, bootstrap, generation
        ):
            print(f'{role} prompt looked stalled; waiting for {ready} instead')
            if await_file(
                f'{store}/{ready}', env_int('PAIR_BOOTSTRAP_WAIT_MS', 240000)
            ):
                code = 0
    if code != 0:
        stderr_of(f'{role} bootstrap did not settle: {err}\n')
        if never_started(name):
            stderr_of(
                f'{role} thread was never created; `{ctx.prog} spawn {store} {spawn_words(ctx, store, request)}` starts it again\n'
                if role == 'sidekick'
                else f'{role} thread was never created; the command that started it starts it again\n'
            )
        stderr_of(f'inspect: {mux.get().inspect_agent(name, 60)}\n')
        event(store, role, 'spawn', '-', f'{kind}:failed')
        if role == 'sidekick' and kind == 'prime-agent':
            stderr_of(provider_hint(store, 'bootstrap'))
        return 3
    if os.path.isfile(f'{store}/{ready}'):
        mark_ready(store, role)
        print(f'ready: {store}/{ready}')
        event(store, role, 'spawn', '-', f'{kind}:ready')
        return 0
    if not mux.get().waits:
        return handed_off(store, role, kind)
    stderr_of(
        f'{role} settled but {ready} is missing; state={agent_status(name)}. Read the pane before prompting again.\n'
    )
    # A startup dialog (a hook to review, a trust prompt) is the other cause, and it shows only in the pane: the human approves it there.
    stderr_of(pane_tail(pane))
    # A provider stop (a rate limit) is the usual cause, and it shows only in the pane or the agent's session log.
    if role == 'sidekick':
        stderr_of(provider_hint(store, 'bootstrap'))
    event(store, role, 'spawn', '-', f'{kind}:unready')
    return 4


def handed_off(store, role, kind):
    """A bootstrap prompt a subagent or an Amp thread carries out after spawn returns: 4 until its ready file is on file."""
    event(store, role, 'spawn', '-', f'{kind}:handed-off')
    stderr_of(mux.get().handoff_next)
    return 4


def require_kind_runs(kind):
    """A Prime role needs a multiplexer that reports its daemon session, which its stop, rotation and failover go through."""
    m = mux.get()
    if kind == 'prime-agent' and not m.tracks_sessions:
        raise AgentStartFailed(
            f'prime-agent cannot run under {m.label}: it reports no Prime session to stop the role by; use another kind or Herdr'
        )


def spawn_role(ctx, store, role, request):
    """Starts the role's agent and bootstraps it: 0 once it is ready, 3 when the bootstrap did not settle and 4 when it settled without the ready file."""
    kind, master_mode = request.kind, mode_of_this_shell()
    permission, flags = start_permission(
        kind, request.permission, master_mode, request.args
    )
    cwd = text_at(load(store), 'cwd')
    args = start_arguments(kind, flags, native_args(kind, list(request.args)), cwd)
    name = field(store, role, 'name')
    require_kind_runs(kind)
    status = agent_status(name)
    if role_started(store, role):
        return report_live(store, role, name, status, ready_file(store, role))
    if status != 'absent':
        print(f'{who(role, name)} has no thread (its start failed); starting it again')
    pane, prime_start_failed, session = start_agent(
        store, role, name, request, args, cwd
    )
    record_started(store, role, kind, pane, args, permission, master_mode, session)
    if kind == 'prime-agent':
        record_prime_start(store, role, name, pane, cwd, prime_start_failed)
    print(
        f'{role} {name} ({kind}) started in {pane} with permission {permission} (master: {master_mode})'
    )
    return bootstrap_role(
        ctx, store, role, request, name, pane, ready_file(store, role)
    )


def set_placement(store, want=''):
    """How roles get their panes: --tab or --split from spawn, else what the store has, else PSTACK_PLACEMENT, else split."""
    if not want and not text_at(load(store), 'placement'):
        want = os.environ.get('PSTACK_PLACEMENT') or 'split'
    if not want:
        return
    if want not in ('split', 'tab'):
        raise BadPlacement(f'placement must be split or tab, not {want}')

    def mutate(doc):
        doc['placement'] = want

    update(store, mutate)


def record_failover(store, source, target, reason):
    """The sidekick's failover from one agent to another, each named by its label (agents.model_label): .sidekick.failovers, the master's failover
    event, and the line it prints."""
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

    def mutate(doc):
        entry = member(doc, 'sidekick')
        entry['failovers'] = listing(entry, 'failovers') + [
            {'from': source, 'to': target, 'reason': reason, 'at': now}
        ]

    update(store, mutate)
    event(store, 'master', 'failover', '-', f'{source}:{target}')
    print(f'failover: {source} -> {target} ({reason})')


def record_fallback(store, kind, args):
    """The sidekick's fallback from the spawn options; an empty kind keeps any recorded one."""
    if not kind:
        return

    def mutate(doc):
        member(doc, 'sidekick')['fallback'] = {'kind': kind, 'args': list(args)}

    update(store, mutate)


def preflight_reason(kind, args):
    """(status, text): preflight_kind with its stderr captured."""
    seen, sys.stderr = sys.stderr, io.StringIO()
    try:
        code = agents.preflight_kind(kind, args)
        return code, sys.stderr.getvalue().rstrip('\n')
    finally:
        sys.stderr = seen


def entry_label(entry):
    """A chain entry ({kind, args}) as the metrics name it."""
    return agents.model_label(text_at(entry, 'kind'), names(entry, 'args'))


def entry_preflight(kind, args):
    """(status, text) of a chain entry's preflight: a kind with none passes."""
    return preflight_reason(kind, args) if agents.has_preflight(kind) else (0, '')


def start_preflight(kind, args):
    """entry_preflight, and a claude model id the backend would refuse fails it too, so a sidekick chain steps down past it."""
    try:
        native_args(kind, list(args))
    except BadModelId as e:
        return 1, str(e)
    return entry_preflight(kind, args)


def walk_chain(chain, start, preflight):
    """(index, steps): the first entry of chain from `start` whose preflight passes, and the steps down the chain on the way, each (index of the entry
    that failed, why). preflight(kind, args) is (status, text) as preflight_reason; the index is None when every entry from `start` failed."""
    steps = []
    for index in range(start, len(chain)):
        code, reason = preflight(chain[index]['kind'], list(chain[index]['args']))
        if code == 0:
            return index, steps
        steps.append((index, f'preflight: {reason or "no answer"}'))
    return None, steps


def sidekick_chain(sidekick, running_label):
    """(chain, index) of the sidekick entry of pair.json: the chain it was started with and the entry it runs. A sidekick started before chains
    existed has the agent it runs and its recorded fallback."""
    chain = [e for e in listing(sidekick, 'chain') if isinstance(e, dict)]
    if chain:
        return chain, count(sidekick, 'chain_index')
    fallback = peek(sidekick, 'fallback')
    if not text_at(fallback, 'kind'):
        return [], 0
    running = {'kind': text_at(sidekick, 'kind'), 'args': names(sidekick, 'start_args')}
    chain = [running, {'kind': fallback['kind'], 'args': names(fallback, 'args')}]
    return chain, int(running_label == entry_label(chain[1]))


def record_chain(store, chain, index):
    """.sidekick.chain (the agents the sidekick starts on and steps down to, each {kind, args}), .sidekick.chain_index (the one it runs) and
    .sidekick.fallback, the entry after the running one (the last entry keeps it)."""

    def mutate(doc):
        entry = member(doc, 'sidekick')
        entry['chain'] = chain
        entry['chain_index'] = index
        if index + 1 < len(chain):
            entry['fallback'] = chain[index + 1]

    update(store, mutate)


def report_steps(store, chain, steps):
    """The steps `walk_chain` took: each entry that failed is said on stderr and, when an entry follows it, recorded as a failover to that one."""
    for failed, reason in steps:
        sys.stderr.write(f'{chain[failed]["kind"]} failed {reason}\n')
        if failed + 1 < len(chain):
            record_failover(
                store,
                entry_label(chain[failed]),
                entry_label(chain[failed + 1]),
                reason,
            )


def start_chain(ctx, store, request, chain, start):
    """Starts the sidekick on the first entry of chain from `start` whose preflight passes, with a failover event and line for each entry that failed.
    The first entry takes the request's own permission and arguments; a later one starts with its kind's default permission and its own arguments.
    A kind with no preflight, or a live sidekick, starts without one."""
    live = role_started(store, 'sidekick')
    index, steps = (
        (start, [])
        if live
        else walk_chain(
            chain,
            start,
            start_preflight,
        )
    )
    report_steps(store, chain, steps)
    if index is None:
        if len(chain) == 1:
            raise NoFallback(
                f'no fallback recorded for a failed {chain[start]["kind"]}; pass --fallback KIND or fix the agent'
            )
        raise NoFallback(
            f'every agent of the sidekick chain failed its preflight ({", ".join(map(entry_label, chain[start:]))})'
        )
    if len(chain) > 1:
        record_chain(store, chain, index)
    if index == start:
        return spawn_role(ctx, store, 'sidekick', request)
    return spawn_role(
        ctx,
        store,
        'sidekick',
        replace(
            request,
            kind=chain[index]['kind'],
            permission='',
            args=tuple(chain[index]['args']),
        ),
    )


def spawn_sidekick(ctx, store, request):
    """Starts the sidekick on its chain: the request's agent, then the recorded fallback, then the entries the request names after it (start_chain).
    A sidekick whose thread was never made, started again as the agent it was to run, keeps its place in the chain: the entries above it stay, and
    the fallbacks named now follow it. Returns spawn_role's 0, 3 or 4."""
    sidekick = peek(load(store), 'sidekick')
    was, index = sidekick_chain(sidekick, '')
    asked = entry_label({'kind': request.kind, 'args': list(request.args)})
    again = (
        sidekick.get('bootstrap_pending') is True
        and not role_started(store, 'sidekick')
        and index < len(was)
        and entry_label(was[index]) == asked
    )
    recorded = peek(sidekick, 'fallback')
    chain = [{'kind': request.kind, 'args': list(request.args)}]
    if text_at(recorded, 'kind'):
        chain.append(
            {'kind': text_at(recorded, 'kind'), 'args': names(recorded, 'args')}
        )
    chain += [{'kind': e['kind'], 'args': list(e['args'])} for e in request.fallbacks]
    if not again:
        return start_chain(ctx, store, request, chain, 0)
    tried = {entry_label(e) for e in was[: index + 1]}
    below = [e for e in chain[1:] if entry_label(e) not in tried]
    if (
        not request.fallbacks
        and below
        and entry_label(below[0]) in map(entry_label, was[index + 1 : index + 2])
    ):
        below = was[index + 1 :]
    return start_chain(ctx, store, request, [*was[:index], chain[0], *below], index)


def spawn_consultant(ctx, store, request):
    """The consultant splits from the sidekick's pane, so the master keeps its height; the master's pane when the sidekick's is gone."""
    anchor = field(store, 'sidekick', 'pane_id')
    if not anchor or not mux.get().pane_exists(anchor):
        anchor = field(store, 'master', 'pane_id')
    return spawn_role(ctx, store, 'consultant', replace(request, anchor=anchor))


def usage(ctx):
    return (
        f'usage: {ctx.prog} spawn <store> --kind KIND [--fallback KIND [--fallback-arg ARG]...] [--direction right|down] [--pane ID] [--timeout MS] '
        '[-- agent-args...]'
    )


VALUED = {
    '--kind': 'kind',
    '--fallback': 'fallback',
    '--permission': 'permission',
    '--direction': 'direction',
    '--pane': 'pane',
    '--timeout': 'timeout',
}
SPEC = Spec(
    valued=(*VALUED, '--fallback-arg'), flags=('--tab', '--split'), dashdash=True
)


@dataclass(frozen=True)
class SpawnOptions:
    """What `spawn` reads from its words after the store; the empty string is an option not given."""

    kind: str = ''
    fallback: str = ''
    fallback_args: tuple = ()
    permission: str = ''
    direction: str = ''
    pane: str = ''
    timeout: str = '60000'
    placement: str = ''
    native: tuple = ()
    chain_rest: tuple = ()


def spawn_options(words):
    """The SpawnOptions of the words after the store; the last of a repeated option wins, and an option that takes a value takes the next word."""
    parsed = read(words, SPEC)
    given = {}
    placement = ''
    for flag, value in parsed.occurrences:
        if flag in VALUED:
            given[VALUED[flag]] = value
        elif flag in ('--tab', '--split'):
            placement = flag[2:]
    return SpawnOptions(
        **given,
        fallback_args=tuple(parsed.all('--fallback-arg')),
        placement=placement,
        native=tuple(parsed.after_dashdash),
    )


def start_sidekick(ctx, store, options):
    """Starts the sidekick (or its recorded fallback) in a pane: 0, 3 (the bootstrap did not settle) or 4 (it settled without the ready file)."""
    whole_number(options.timeout, '--timeout', 'milliseconds')
    if not options.kind:
        raise KindRequired()
    native_args(options.kind, list(options.native))
    pair_file(store)
    set_placement(store, options.placement)
    record_fallback(store, options.fallback, options.fallback_args)
    return spawn_sidekick(
        ctx,
        store,
        SpawnRequest(
            options.kind,
            options.permission,
            field(store, 'master', 'pane_id'),
            options.timeout,
            options.direction,
            options.pane,
            options.native,
            options.chain_rest,
        ),
    )


def spawn(ctx, args):
    end_with_parent()
    require_mux()
    if not args:
        raise Die(usage(ctx))
    return start_sidekick(ctx, args[0], spawn_options(args[1:]))
