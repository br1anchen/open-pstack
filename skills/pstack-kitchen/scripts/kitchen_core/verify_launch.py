"""Starting the verifier: which agent verifies, its arguments and name as the start line shows them, its pane and session, and the packet's delivery."""

import contextlib
import io
import json
import os
import re
import sys
import time

from pstack_core import git, gitstore, mux
from pstack_core.agents import (
    current_no_mcp,
    has_mcp_arg,
    has_permission_arg,
    has_trust_arg,
    mcp_args,
    permission_args,
    trust_args,
)
from pstack_core.commands.scratch import scratch_root
from pstack_core.errors import (
    BadVerifierEntry,
    DamagedStore,
    PrimeFailed,
    ToolFailed,
    UnknownVerifierKind,
    VerifierStartFailed,
)
from pstack_core.mux import TRUST_RE
from pstack_core.panes import agent_kind, agent_status, new_pane
from pstack_core.permission import mode_of_this_shell
from pstack_core.providers import record_prime_session
from pstack_core.send import submit_typed
from pstack_core.spawn import (
    entry_label,
    entry_preflight,
    native_args,
    require_kind_runs,
    walk_chain,
)
from pstack_core.store import (
    count,
    event,
    field,
    json_type,
    listing,
    load,
    names,
    peek,
    read,
    text_at,
    update,
)

from . import kpy
from . import verify_state as vs
from .units import RecordedUnit, unit_brief


def shell_word(word):
    """A word as the verifier line shows it: backslashes before the characters a shell treats as special, $'...' for a word with control characters."""
    if word == '':
        return "''"
    if any(ord(c) < 32 or ord(c) == 127 for c in word):
        names = {
            '\n': '\\n',
            '\t': '\\t',
            '\r': '\\r',
            '\x1b': '\\E',
            '\x07': '\\a',
            '\x08': '\\b',
            '\x0c': '\\f',
            '\x0b': '\\v',
            "'": "\\'",
            '\\': '\\\\',
        }
        return (
            "$'"
            + ''.join(
                names.get(c, f'\\{ord(c):03o}' if ord(c) < 32 or ord(c) == 127 else c)
                for c in word
            )
            + "'"
        )
    escaped = re.sub(r'([ !"$&\'()*,;<>?\[\\\]^`{|}])', r'\\\1', word)
    if escaped[0] in '#~':
        escaped = '\\' + escaped
    return escaped


def verifier_entry(store, cls):
    """The verifier for a class: the host roster's entry, with the sidekick marker resolved from the run (so after a failover it is the agent now
    implementing) and the master sentinel resolved to the master's own kind. One object: kind, args, fallback and where it came from."""
    try:
        roster = kpy.kitchen_py.roster_data()[1]
    except kpy.KitchenError as e:
        kpy.explain(e)
        raise ToolFailed(2) from None
    verifiers = roster.get('verifier') if isinstance(roster, dict) else None
    entry = verifiers.get(cls) if isinstance(verifiers, dict) else None
    kind = entry.get('kind') if isinstance(entry, dict) else ''
    if isinstance(entry, dict) and entry.get('fallbacks'):
        entry = {**entry, 'fallback': fallback_link(entry['fallbacks'])}
    if kind == 'sidekick':
        sidekick = peek(load(store), 'sidekick')
        fallback = sidekick.get('fallback')
        if fallback is None:
            fallback = {}
        elif not isinstance(fallback, dict):
            raise DamagedStore(
                f'sidekick.fallback is {json_type(fallback)}, not an object'
            )
        chain = [e for e in listing(sidekick, 'chain') if isinstance(e, dict)]
        if chain:
            # Each verification starts from the top of the chain; the sidekick's own start arguments are the top's only while it runs it.
            top_runs = count(sidekick, 'chain_index') == 0
            return {
                'kind': sidekick.get('kind') if top_runs else chain[0].get('kind'),
                'args': current_no_mcp(names(sidekick, 'start_args'))
                if top_runs
                else names(chain[0], 'args'),
                'source': 'sidekick',
                'fallback': fallback_link(chain[1:]),
            }
        return {
            'kind': sidekick.get('kind'),
            'args': current_no_mcp(names(sidekick, 'start_args')),
            'source': 'sidekick',
            'fallback': {'kind': fallback['kind'], 'args': names(fallback, 'args')}
            if fallback.get('kind')
            else None,
        }
    if kind == 'master' and isinstance(entry, dict):
        return {
            **entry,
            'kind': agent_kind(field(store, 'master', 'pane_id')),
            'args': [],
            'source': 'master',
        }
    return entry


def fallback_link(fallbacks):
    """The agents a verifier steps down to, as the nested `fallback` of the entry before them: each {kind, args} carries the rest of the chain as its own
    `fallback`, so a retry that passes one entry on carries every later one with it. None when there are none."""
    if not fallbacks:
        return None
    first = {'kind': fallbacks[0].get('kind'), 'args': names(fallbacks[0], 'args')}
    rest = fallback_link(fallbacks[1:])
    return {**first, 'fallback': rest} if rest else first


def entry_chain(entry):
    """[{kind, args}, ...]: the entry and then each of its nested fallbacks, in order."""
    chain = []
    while isinstance(entry, dict) and entry.get('kind'):
        chain.append({'kind': entry['kind'], 'args': names(entry, 'args')})
        entry = entry.get('fallback')
    return chain


def step_down_on_preflight(store, entry):
    """The entry the verifier starts on: the first of the entry and its fallback chain whose preflight passes, each failed one a failover event and
    line. The entry returned carries the chain after the one that runs. A verifier that none of the chain can start is a VerifierStartFailed."""
    chain = entry_chain(entry)
    index, steps = walk_chain(chain, 0, entry_preflight)
    for failed, why in steps:
        if failed + 1 < len(chain):
            source, target = entry_label(chain[failed]), entry_label(chain[failed + 1])
            sys.stdout.write(f'failover: verifier {source} -> {target} ({why})\n')
            event(store, 'master', 'failover', '-', f'verifier:{source}:{target}')
    if index is None:
        raise VerifierStartFailed(
            f'every agent of the verifier chain failed its preflight ({", ".join(map(entry_label, chain))})'
        )
    if index == 0:
        return entry
    return {
        **entry,
        **chain[index],
        'fallback': fallback_link(chain[index + 1 :]),
    }


def parse_entry(text):
    """The roster or a retried call's entry as an object; text that is not JSON is the one error."""
    try:
        return json.loads(text)
    except ValueError as e:
        raise BadVerifierEntry(f'verifier entry is not JSON: {e}') from e


def verifier_identity(kind, args):
    """The verifier as configured, for the start line and the packet: the kind and its model arguments, shell-quoted, with the permission and trust
    arguments left out; "<kind> (model unspecified)" when no argument is left. It is what was asked of the CLI, not proof of the model that answered."""
    skip, shown = False, ''
    for a in args:
        if skip:
            skip = False
            continue
        if a in (
            '--permission-mode',
            '--respect-workspace-trust',
            '-a',
            '-s',
            '--ask-for-approval',
            '--sandbox',
            '--mcp-config',
        ):
            skip = True
            continue
        if a.startswith(
            (
                '--permission-mode=',
                '--respect-workspace-trust=',
                '--ask-for-approval=',
                '--sandbox=',
                '--mcp-config=',
            )
        ) or a in (
            '--approve',
            '--no-approve',
            '-na',
            '--strict-mcp-config',
            '--dangerously-skip-permissions',
            '--allow-dangerously-skip-permissions',
            '--dangerously-bypass-approvals-and-sandbox',
        ):
            continue
        shown += ' ' + shell_word(a)
    return f'{kind}{shown}' if shown else f'{kind} (model unspecified)'


def verifier_args(kind, entry, directory):
    """A verifier starts with its entry's arguments, then its kind's permission default, trust flag and MCP opt-out when they are missing; entry is the
    entry as an object (or None for a kind the class does not name), directory the repo the scratch is checked out from, whose MCP servers the
    opt-out names."""
    args = (
        list(entry['args'])
        if isinstance(entry, dict) and isinstance(entry.get('args'), list)
        else []
    )
    lines = []
    if not has_permission_arg(args):
        permission = 'bypassPermissions' if kind == 'devin' else mode_of_this_shell()
        lines += permission_args(kind, permission)
    if not has_trust_arg(args):
        lines += trust_args(kind)
    if not has_mcp_arg(args):
        lines += mcp_args(kind, directory)
    return [*lines, *native_args(kind, args)]


def orb_size_of(args):
    """The `--orb-size` value in an agent's arguments (`--orb-size X` or `--orb-size=X`), or '' when it names none."""
    for i, word in enumerate(args):
        if word == '--orb-size':
            return args[i + 1] if i + 1 < len(args) else ''
        if word.startswith('--orb-size='):
            return word.split('=', 1)[1]
    return ''


def orb_floor(kind, args_list, need):
    """(arguments, line) of an Amp verifier whose `--orb-size` is under the size the touched profiles need (`need` is classify's `min_orb_size`:
    {'size', 'profiles'}): the arguments with the size they name raised to the need, and the line that says why. Only an Amp-threads verifier has an
    orb; under a pane `amp` CLI the arguments never change. Never lowers a size and never adds one: an entry that names none starts at the Amp
    project's default, which the kitchen cannot read and which may be larger than the need, so it gets a warning line and its arguments back. Any
    other kind, no need, a size at or above the need, or one this build does not know, comes back unchanged with no line."""
    if kind != 'amp' or not need or not mux.get().remote_roles:
        return args_list, ''
    sizes = kpy.kitchen_py.ORB_SIZES
    wanted, have = need['size'], orb_size_of(args_list)
    if have and (have not in sizes or sizes.index(have) >= sizes.index(wanted)):
        return args_list, ''
    names = need['profiles']
    who = f'profile{"s" if len(names) > 1 else ""} {", ".join(names)}'
    needs = 'need' if len(names) > 1 else 'needs'
    if not have:
        line = (
            f"orb: the verifier names no --orb-size, so it starts at the project's default size; {who} {needs} {wanted}: "
            "name --orb-size in the roster's verifier entries"
        )
        return args_list, line
    line = f"orb: the verifier's --orb-size {have} is under {wanted}, which {who} {needs} (min_orb_size); it starts at {wanted}"
    raised = []
    for i, word in enumerate(args_list):
        previous = args_list[i - 1] if i else ''
        if word.startswith('--orb-size='):
            word = f'--orb-size={wanted}'
        elif previous == '--orb-size':
            word = wanted
        raised.append(word)
    return raised, line


def record_verifier_session(store, name):
    """The agent's own session log, so a verifier that died on its provider or never got its packet can still say why after its pane is gone. Herdr
    gives pi's as a path and Claude's as an id, whose transcript Claude keeps under ~/.claude/projects/ in a directory named for the working directory."""
    agent = mux.get().agent(name)
    if agent is None:
        return
    held = agent.session or {}
    session = text_at(held, 'value') if held.get('kind') == 'path' else ''
    if not session:
        ident = (
            text_at(held, 'value')
            if agent.kind == 'claude' and held.get('kind') == 'id'
            else ''
        )
        cwd = agent.cwd
        if not cwd:
            scratch = f'{store}/scratch/{read(store, "verifying.scratch")}'
            cwd = os.path.realpath(scratch) if os.path.isdir(scratch) else ''
        if ident and cwd:
            session = f'{os.environ.get("HOME", "")}/.claude/projects/{re.sub(r"[^A-Za-z0-9-]", "-", cwd)}/{ident}.jsonl'
    if session:
        update(store, lambda doc: vs.set_member(doc, 'verifying', 'session', session))


def choose_verifier(store, root, cls, o):
    """(entry, kind, arguments) of the verifier: the retried entry, else --kind's pick from the class's entry and its fallback, else the entry."""
    entry = verifier_entry(store, cls)
    if o.retry_entry:
        retried = parse_entry(o.retry_entry)
        kind = retried.get('kind') if isinstance(retried, dict) else ''
        picked = (
            {'kind': retried.get('kind'), 'args': retried.get('args')}
            if isinstance(retried, dict)
            else None
        )
        if isinstance(entry, dict) and isinstance(retried, dict):
            entry = {**entry, **retried, 'fallback': retried.get('fallback')}
            # A retry skips an entry whose preflight fails, as a fresh start does.
            if kind:
                entry = step_down_on_preflight(store, entry)
                kind, picked = entry['kind'], entry
    elif o.kind_override:
        kind = o.kind_override
        entry, picked = pick_entry(entry, kind)
    else:
        if isinstance(entry, dict) and entry.get('kind'):
            entry = step_down_on_preflight(store, entry)
        kind = entry.get('kind') if isinstance(entry, dict) else ''
        picked = entry
    args_list = verifier_args(kind, picked, root)
    if not kind or not isinstance(kind, str):
        raise UnknownVerifierKind(f'cannot tell which agent kind verifies ({cls})')
    return entry, kind, args_list


def pick_entry(entry, kind):
    """(entry, picked): the first of the entry's chain that names the kind, as the entry the verifier runs (the rest of the chain after it is its
    nested fallback, so a provider stop retries on the next agent and the running label names the one that started) and as {kind, args}; the
    entry unchanged and None when nothing in the chain names the kind."""
    chain = entry_chain(entry)
    for index, candidate in enumerate(chain):
        if candidate['kind'] == kind:
            return {
                **entry,
                **candidate,
                'fallback': fallback_link(chain[index + 1 :]),
            }, candidate
    return entry, None


def pin_evidence(v):
    """Keeps every commit the packet was built from reachable before the verifier starts (git.pin): the range's base and head, and each named
    unit's recorded head and dispatch base, which a later rewrite of the branch would otherwise leave to the garbage collector."""
    root, run = read(v.store, 'git_root'), read(v.store, 'slug')
    found = {v.base, v.head}
    for unit in v.units:
        recorded = RecordedUnit(v.store, unit_brief(v.store, unit))
        found |= {recorded.head, recorded.base()}
    for oid in sorted(found - {''}):
        git.pin(root, run, oid)


def publish_head(store, commit):
    """Under the git store the verifier's orb fetches the commit it checks out from origin, and a stack the master rebased is on no role's code ref: it
    goes to the master's before the verifier starts. A commit that cannot be published ends verify with nothing started."""
    if gitstore.is_git(store):
        gitstore.publish_code(store, gitstore.writer_of(store, 'master'), commit)


def launch_verifier(v):
    """The verifier's pane beside the sidekick (the master when it is gone) and its agent, started on the scratch. A start that fails closes the pane
    and the scratch and ends the command; a Prime verifier keeps both. (pane, whether the agent started)."""
    store = v.store
    require_kind_runs(v.kind)
    pin_evidence(v)
    v.name = field(store, 'verifier', 'name')
    anchor = field(store, 'sidekick', 'pane_id')
    if not (anchor and mux.get().pane_exists(anchor)):
        anchor = field(store, 'master', 'pane_id')
    if read(store, 'placement') == 'tab':
        field(
            store, 'master', 'pane_id'
        )  # a master that is no object ends verify before any multiplexer call
    with contextlib.redirect_stdout(io.StringIO()):
        pane = new_pane(
            store,
            'verifier',
            anchor,
            '',
            v.scratch,
            env=(
                'PSTACK_KITCHEN_ROLE=verifier',
                f'PSTACK_KITCHEN_RUN={read(store, "slug")}',
            ),
        )
    sys.stdout.flush()
    m = mux.get()
    started = m.start(v.name, v.kind, pane, v.args, stderr=None).ok
    if not started and v.kind != 'prime-agent':
        why = f'verifier start failed in {pane}'
        screen = re.sub(
            r'[\n\t ]+',
            ' ',
            m.pane_screen(pane, 40)[1],
        )
        if TRUST_RE.search(screen):
            why = (
                f'{v.kind} asks whether to trust {v.scratch}, and that decision is yours: trust the scratch root {scratch_root()} once '
                f'(open {v.kind} there and accept; every scratch under it is then trusted), or verify with another kind'
            )
            m.pane_key(pane, 'esc')
        if m.pane_close(pane):
            vs.remove_scratch(v.ctx, store, v.scratch_id)
        else:
            why += (
                f'; its pane {pane} did not close, so it and its scratch {v.scratch} stay: '
                f'close the pane, then run kitchen.sh scratch {store} {v.scratch_id} --remove'
            )
        vs.set_outcome(v.packet, 'start-failed')
        raise VerifierStartFailed(why)
    return pane, started


def record_start(v, pane, started):
    """The verifier and the open verification, in pair.json, once the agent has started; a Prime verifier must also have reported its session."""
    store = v.store
    start_epoch = int(time.time())
    sample = 0 if v.stack else v.data.get('sample')
    unit_label = v.stack or f'{v.last}-{v.slug}'
    v.units_label = ' '.join(v.units) if v.units else v.stack

    def mutate(doc):
        # .verifier.pane_id and .verifier.kind; for a prime-agent also .verifier.start_args, .verifier.session, .verifier.session_stopped, .verifier.closed and .verifier.launch_cwd
        vs.set_member(doc, 'verifier', 'pane_id', pane)
        vs.set_member(doc, 'verifier', 'kind', v.kind)
        if v.kind == 'prime-agent':
            verifier = doc['verifier']
            (
                verifier['start_args'],
                verifier['session'],
                verifier['session_stopped'],
                verifier['closed'],
                verifier['launch_cwd'],
            ) = list(v.args), None, False, False, v.scratch
        doc['verifying'] = {
            'verdict': v.verdict,
            'packet': v.packet,
            'brief': v.brief,
            'scratch': v.scratch_id,
            'units': v.units_label,
            'risk': v.risk,
            'sample': sample,
            'unit': unit_label,
            'started': start_epoch,
            'deadline': start_epoch + v.timeout_m * 60,
            'class': v.cls,
            'entry': v.entry,
            'retried': v.retried,
            'argv': v.argv,
            'delivered': False,
        }

    update(store, mutate)
    vs.set_outcome(v.packet, 'running')
    if v.kind == 'prime-agent':
        if not started:
            vs.set_outcome(v.packet, 'start-failed')
            raise PrimeFailed(
                f'Prime verifier start failed in {pane}; its pane and scratch stay for inspection'
                + prime_recovery(store, pane, record_prime_session(store, 'verifier'))
            )
        if not record_prime_session(store, 'verifier'):
            raise PrimeFailed(
                'Prime verifier did not report its session; its pane and scratch stay for inspection'
            )
    event(store, 'master', 'send-verify', v.brief, f'{v.kind}:{v.units_label}')
    record_verifier_session(store, v.name)
    sys.stdout.write(
        f'verifier {v.name} ({v.identity}) in {pane} on {v.base[:9]}..{v.head[:9]}\n'
    )


def prime_recovery(store, pane, session_recorded):
    """The one recovery for a Prime verifier whose start failed: `--cancel` ends it, after its pane is closed when no session was recorded."""
    if session_recorded:
        return f'; kitchen.sh verify {store} --cancel ends the verification'
    return f'; no Prime session was recorded: close the pane {pane}, then kitchen.sh verify {store} --cancel'


def deliver_packet(v):
    """A just-started agent can take the text before it takes the Enter (pi drawing its startup screen), so the prompt must be seen working; an idle
    agent gets one more Enter, which submits the typed text. A startup screen can also swallow the prompt whole: an agent never seen working, with
    nothing typed and no verdict, still idle, gets the packet once more."""
    sys.stdout.flush()
    took = (
        mux.get()
        .prompt(
            v.name,
            vs.verify_prompt(v.ctx, v.packet, mux.get().reads_skill_file(v.name)),
            wait=True,
            until='working',
            timeout_ms=30000,
        )
        .ok
    )
    submitted = submit_typed(v.name, os.path.basename(v.packet))
    if not took and submitted == 0 and not os.path.isfile(v.verdict):
        if agent_status(v.name) in ('idle', 'done'):
            vs.redeliver_packet(
                v.ctx, v.store, 'the verifier sat idle without the packet'
            )
    update(v.store, lambda doc: vs.set_member(doc, 'verifying', 'delivered', True))
    record_verifier_session(v.store, v.name)
