"""Sending a message to the sidekick and, for a brief or a plan, waiting for the reply: the helpers behind dispatch and discuss, and
send_and_wait itself. The commands built on them are in commands/."""

import glob
import os
import re
import signal
import sys
import time
from dataclasses import dataclass

from . import git, gitstore, mux
from .argv import read
from .errors import (
    AgentBlocked,
    AgentBusy,
    AgentNotLive,
    DamagedStore,
    Die,
    FreshSessionRequired,
    MissingStore,
    PromptFailed,
    refuse_as,
)
from .gates import check_scope, require_not_paused
from .mux import DEVNULL, STALLED, TIMEOUT, amp
from .numbers import env_float
from .panes import agent_kind, agent_status, require_mux
from .ran_model import ran_label
from .replies import first3, pending, queued_brief
from .review import require_filled
from .store import (
    count,
    event,
    expected_report,
    load,
    member,
    names,
    peek,
    ready_file,
    revision,
    rotation_required,
    settle_ready,
    text_at,
    update,
    who,
)
from .wait import (
    TIMING,
    WaitOutcome,
    end_with_parent,
    print_outcome,
    timeout_ms,
    wait_for,
)


def prune_pending(store):
    """Before the master dispatches, the sidekick is idle and every earlier brief has ended: drop those whose report or review exists,
    since the master read them by some path, and only a brief still owed a report stays pending."""
    keep = []
    for brief in pending(store):
        if os.path.isfile(expected_report(store, brief)):
            continue
        if glob.glob(
            os.path.join(
                glob.escape(store), 'reviews', glob.escape(first3(brief)) + '-*.md'
            )
        ):
            continue
        keep.append(brief)
    update(store, lambda doc: doc.__setitem__('pending', keep))


def record_sent(store, file, kind, now=None):
    """The message the sidekick is answering: its report is the one a wait looks for, even when a newer brief already sits in the queue."""
    stamp = time.time() if now is None else now
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stamp))
    update(
        store,
        lambda doc: doc.__setitem__(
            'sent', {'file': file, 'kind': kind, 'at': at, 'epoch': int(stamp)}
        ),
    )


def never_started(name):
    """Whether the role's Amp thread was never created: its start registered the name, and the first prompt, which creates the thread, failed
    (an Amp 500 such as callback_timed_out). Only a mux that queues messages starts a thread with its first prompt."""
    m = mux.get()
    return m.queues_messages and not m.role_thread(name)


def bootstrap_ready(store):
    """Whether the sidekick's pending bootstrap has its READY on file: a bootstrap that finished after its spawn returned (a dialog held it, or
    the brief went behind it on a mux that queues messages) wrote READY with nothing to clear the flag. spawn moves an older READY aside, so one
    present belongs to the live generation."""
    sidekick = peek(load(store), 'sidekick')
    return (
        sidekick.get('bootstrap_pending') is True
        and os.path.isfile(f'{store}/{ready_file(store, "sidekick")}')
        and agent_status(text_at(sidekick, 'name')) != 'absent'
    )


def require_fresh_session(store, plan=False):
    """Refuses a task for a sidekick whose last unit is done and that was not rotated, or whose bootstrap is open. A plan goes to a sidekick that
    rotate_if_due kept for it, whose rotation stays due until the next brief."""
    if bootstrap_ready(store):
        settle_ready(store, 'sidekick')
    sidekick = peek(load(store), 'sidekick')
    kind = text_at(sidekick, 'kind')
    if sidekick.get('bootstrap_pending') is True and not rotation_required(store):
        if never_started(text_at(sidekick, 'name')):
            raise FreshSessionRequired(
                f'the {kind} sidekick thread was never created (its start failed); run spawn {store} to start it again. The queue is preserved.'
            )
        if mux.get().queues_messages:
            # The message waits behind the bootstrap turn and is read after READY.
            return
    kept_for_plan = plan and mux.get().reuses_sessions
    if (rotation_required(store) and not kept_for_plan) or sidekick.get(
        'bootstrap_pending'
    ) is True:
        raise FreshSessionRequired(
            f'the {kind} sidekick needs a fresh session or a successful bootstrap before another task; inspect READY and run pair.sh rotate '
            f'{store} after a completed task. The queue is preserved.'
        )


def visible_without_blanks(name):
    """The last 12 visible lines of the pane with its newlines, spaces and box bars removed."""
    return re.sub('[\n │]', '', mux.get().screen(name, 12)[1])


def submit_typed(name, marker):
    """Herdr can report a fresh agent working while a prompt still sits typed in its input, so the pane is read too: while its last lines
    still show the message's marker, Enter submits it, up to three times. A working Devin is left alone, since there Enter cancels the
    running command. Returns the number of Enters sent; none where no prompt is typed into a pane (subagents)."""
    if not mux.get().waits:
        return 0
    submitted = 0
    kind = agent_kind(name)
    tries = 0
    while tries < 3:
        time.sleep(env_float('PAIR_SUBMIT_CHECK_S', 5))
        if marker not in visible_without_blanks(name):
            return submitted
        if kind == 'devin' and agent_status(name) == 'working':
            return submitted
        mux.get().key(name, 'enter')
        tries += 1
        submitted = tries
    return submitted


def prompt_sidekick(name, text):
    """Sends one message and confirms the sidekick took it. A narrow pane can hide the working state, so a timeout or stall here is not an
    error; the wait that follows looks for the reply file either way."""
    r = mux.get().prompt(
        name, text, wait=True, until='working', timeout_ms=30000, stdout=DEVNULL
    )
    if not r.ok and r.error not in (TIMEOUT, STALLED):
        sys.stderr.write(r.err)
        raise PromptFailed(f'{mux.get().program} prompt failed for {name}')
    return submit_typed(
        name,
        os.path.basename(
            text.rsplit(' ', 1)[-1].rstrip('/') or text.rsplit(' ', 1)[-1]
        ),
    )


def took_a_brief(pair):
    """Whether the current sidekick generation was dispatched a brief: a generation that was not is still in the turn that wrote its READY."""
    return count(peek(pair, 'dispatch'), 'generation') == count(
        peek(pair, 'sidekick'), 'generation'
    )


def wait_out_ready_turn(name):
    """A replacement's READY reaches the store a moment before its turn ends, and a message sent in that moment waits behind the turn. Waits up
    to PAIR_ROTATE_READY_S (60) for the turn to end, looking every PAIR_READY_POLL_S (2) seconds; the status it ended in."""
    deadline = time.monotonic() + env_float('PAIR_ROTATE_READY_S', 60)
    status = agent_status(name)
    while status == 'working' and time.monotonic() < deadline:
        time.sleep(env_float('PAIR_READY_POLL_S', 2))
        status = agent_status(name)
    return status


def send_message(ctx, store, file, kind, now=None):
    """Refuse unfilled files and a sidekick that cannot take input, record the send and prompt the sidekick: its name."""
    require_filled(ctx, file)
    if not os.path.isfile(f'{store}/pair.json'):
        if kind == 'BRIEF':
            check_scope(file, '')
        raise MissingStore(store)
    pair = load(store)
    if kind == 'BRIEF':
        check_scope(file, text_at(pair, 'git_root') or text_at(pair, 'cwd'))
    name = text_at(peek(pair, 'sidekick'), 'name')
    amp.require_awake(store, mux.get().role_thread(name))
    require_fresh_session(store, plan=kind == 'PLAN')
    status = agent_status(name)
    if status == 'working' and not took_a_brief(pair):
        # A thread still in its bootstrap turn reads the queued message after its READY; one past READY is waited out.
        bootstrapping = (
            mux.get().queues_messages
            and peek(load(store), 'sidekick').get('bootstrap_pending') is True
        )
        status = 'idle' if bootstrapping else wait_out_ready_turn(name)
    if status not in ('idle', 'done'):
        if status == 'absent':
            raise AgentNotLive(
                f'{who("sidekick", name)} is not live; run: pair.sh spawn {store} --kind <kind>'
            )
        if status == 'blocked':
            raise AgentBlocked(
                f'{who("sidekick", name)} is blocked; inspect: {mux.get().inspect_agent(name, 60)}'
            )
        raise AgentBusy(
            f'{who("sidekick", name)} is {status}; run: pair.sh wait {store}'
        )
    # Read before delivery: it may ask amp for a thread export, which must stay interruptible.
    ran = dispatch_label(store) if kind == 'BRIEF' else ''
    # Delivery is not interruptible: a dispatch wrapped in a short timeout was killed after recording a brief and before sending it, and
    # the store waited on a sidekick that never got it. TERM, INT and HUP wait until the message is in; the wait that follows may be cut
    # short safely.
    held = {
        number: signal.signal(number, signal.SIG_IGN)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }
    try:
        if kind == 'BRIEF':
            if queued_brief(store) == file:
                try:
                    os.unlink(f'{store}/queue')
                except OSError:
                    pass
            prune_pending(store)
            record_dispatch(store, file, ran=ran)
        else:
            record_sent(store, file, kind, now)
        event(store, 'master', f'send-{kind.lower()}', file)
        prompt_sidekick(name, f'{ctx.skill} {kind} {file}')
        if kind == 'BRIEF':
            record_sidekick_thread(store, mux.get().role_thread(name))
    finally:
        # TERM and HUP go back to what the process inherited (an ignored one stays ignored), but INT goes to its default even if it was inherited
        # as ignored.
        for number, previous in held.items():
            signal.signal(
                number, signal.SIG_DFL if number == signal.SIGINT else previous
            )
    return name


def sent_line(kind, file):
    return f'sent: {kind} {file}; follow it with the wait command\n'


def send_and_wait(ctx, store, file, kind, timeout, send_only, now=None):
    """Shared by discuss and answer: send the message, then wait for the reply."""
    name = send_message(ctx, store, file, kind, now)
    if send_only:
        sys.stdout.write(sent_line(kind, file))
        return 0
    return print_outcome(wait_for(ctx, store, timeout=timeout, name=name, now=now))


@dataclass(frozen=True)
class DispatchResult:
    """A dispatched brief: the lines printed once it was sent, how its wait ended (None with send_only) and the status the command ends with."""

    sent_lines: tuple[str, ...]
    outcome: WaitOutcome | None
    status: int


def fresh_kind(kind):
    """Sidekick kinds whose sessions cannot be resumed, so spawn refuses a resume flag for them."""
    return kind in ('devin', 'pi', 'prime-agent')


def dispatch_label(store):
    """The sidekick as the metrics name it for a brief sent now: the model it ran up to here, else the one configured. Only a record: damaged
    fields give no label here, and verify reports the damage."""
    sidekick = peek(load(store), 'sidekick')
    try:
        kind, args = text_at(sidekick, 'kind'), names(sidekick, 'start_args')
        name = text_at(sidekick, 'name')
    except DamagedStore:
        return ''
    thread = mux.get().role_thread(name) if kind == 'amp' else ''
    return ran_label(kind, args, sidekick.get('session'), thread)


def record_dispatch(store, brief, now=None, ran=None):
    """The dispatch record: .dispatch (with .sidekick.generation), .sent (with .sent.seen when a report already exists), the unit's base head, and the pending list."""
    old = expected_report(store, brief)
    seen = f'{old}:{revision(old).stamp}' if os.path.isfile(old) else ''
    on_git = gitstore.is_git(store)
    # .sent.seen is moved on to every report the master is shown, so it cannot say which done report came before the dispatch; under git the
    # dispatch keeps that report's order itself (rotation_required compares against it).
    # Only a published report has an order a later one can be compared with (an unpublished file's order is above every commit), and one another
    # orb published is here only after a fetch.
    if on_git:
        gitstore.refresh(store)
    found = revision(old) if on_git and os.path.isfile(old) else None
    report_order = found.order if found and found.commit else 0
    pair = load(store)
    cwd = text_at(pair, 'cwd')
    head = (
        git.run(cwd, 'rev-parse', 'HEAD', quiet=True).stdout.rstrip('\n') if cwd else ''
    )
    stamp = time.time() if now is None else now
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stamp))
    epoch = int(stamp)

    # The agent that takes the brief, kept per unit so the metrics split a run by sidekick model after failover and rotation.
    label = dispatch_label(store) if ran is None else ran

    def mutate(doc):
        sidekick = peek(doc, 'sidekick')
        generation = count(sidekick, 'generation')
        doc['dispatch'] = {
            'brief': brief,
            'at': at,
            'head': head,
            'generation': generation,
            **({'sidekick': label} if label else {}),
            **({'report_order': report_order} if on_git else {}),
        }
        if on_git:
            sidekick.pop('rotation_cleared', None)
        doc['sent'] = {'file': brief, 'kind': 'BRIEF', 'at': at, 'epoch': epoch}
        if seen:
            doc['sent']['seen'] = seen
        heads = member(doc, 'heads')
        key = brief.split('/')[-1]
        key = key[:-3] if key.endswith('.md') else key
        if heads.get(key) is None:
            heads[key] = head
        if label:
            member(doc, 'sidekick_models')[key] = label
        doc['pending'] = sorted({*names(doc, 'pending'), *([] if seen else [brief])})

    update(store, mutate)


def record_sidekick_thread(store, thread):
    """.sidekick_threads: the threads each sidekick model ran in (a backend whose roles are threads names them), for the run's cost by model. A thread
    is under one label, the newest, since its cost is one figure."""
    if not thread:
        return

    def mutate(doc):
        label = text_at(peek(doc, 'dispatch'), 'sidekick')
        threads = member(doc, 'sidekick_threads')
        if not label:
            return
        for other in [key for key in threads if key != label]:
            held = names(threads, other)
            if thread in held:
                threads[other] = [t for t in held if t != thread]
                if not threads[other]:
                    del threads[other]
        if thread not in names(threads, label):
            threads[label] = [*names(threads, label), thread]

    update(store, mutate)


def discuss(ctx, args):
    require_mux()
    if len(args) < 2:
        raise Die(f'usage: {ctx.prog} discuss <store> <plan-path> [--timeout MS]')
    store, plan = args[0], args[1]
    end_with_parent()
    opts = read(args[2:], TIMING)
    timeout = timeout_ms(opts)
    opts.refuse_leftovers()
    send_only = opts.present('--send-only')
    if not os.path.isfile(plan):
        raise Die(f'plan not found: {plan}')
    require_not_paused(store)
    from .commands.rotate import rotate_if_due

    rotate_if_due(ctx, store, 'plan')
    try:
        return send_and_wait(
            ctx, store, os.path.realpath(plan), 'PLAN', timeout, send_only
        )
    except MissingStore as e:
        raise refuse_as(e, ctx.prog, 2) from None


def store_relative(store, path):
    """A brief path as given when it exists, else the same path under the store (briefs/NNN-x.md), else as given."""
    return (
        f'{store}/{path}'
        if not os.path.isfile(path) and os.path.isfile(f'{store}/{path}')
        else path
    )


def dispatch_brief(
    ctx, store, brief, *, timeout, send_only, owner=None, quiet=False, out=None
):
    """Send a brief and, unless send_only, wait for its reply (see wait_for for owner, quiet and out)."""
    try:
        name = send_message(ctx, store, brief, 'BRIEF')
        if send_only:
            return DispatchResult((sent_line('BRIEF', brief),), None, 0)
        outcome = wait_for(
            ctx, store, timeout=timeout, owner=owner, quiet=quiet, name=name, out=out
        )
    except MissingStore as e:
        raise refuse_as(e, ctx.prog, 2) from None
    return DispatchResult((), outcome, outcome.status)


@dataclass(frozen=True)
class DispatchRequest:
    store: str
    brief: str
    timeout: int
    send_only: bool


def dispatch_request(ctx, args):
    """The checks a dispatch makes before it sends anything, and what it was asked for."""
    require_mux()
    if len(args) < 2:
        raise Die(
            f'usage: {ctx.prog} dispatch <store> <brief-path> [--timeout MS | --every MIN]'
        )
    store, brief = args[0], store_relative(args[0], args[1])
    end_with_parent()
    opts = read(args[2:], TIMING)
    timeout = timeout_ms(opts)
    opts.refuse_leftovers()
    send_only = opts.present('--send-only')
    if not os.path.isfile(brief):
        raise Die(f'brief not found: {brief}')
    brief = os.path.realpath(brief)
    require_not_paused(store)
    ctx.variant.require_agreed_plan(ctx, store, brief)
    queued = queued_brief(store)
    if queued and queued != brief:
        raise Die(
            f'the queue holds {queued}; dispatch that first, or: pair.sh queue {store} --clear',
            5,
        )
    from .commands.rotate import rotate_if_due

    rotate_if_due(ctx, store, 'brief', brief)
    return DispatchRequest(store, brief, timeout, send_only)


def dispatch(ctx, args):
    request = dispatch_request(ctx, args)
    result = dispatch_brief(
        ctx,
        request.store,
        request.brief,
        timeout=request.timeout,
        send_only=request.send_only,
    )
    sys.stdout.write(''.join(result.sent_lines))
    return result.status if result.outcome is None else print_outcome(result.outcome)
