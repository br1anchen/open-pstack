"""dispatch, queue and discuss: send a brief and wait quietly, hold the next brief, and run a plan round. The plan round with the consultant is pstack_core.consult's.

The core's dispatch_brief runs quiet and returns a DispatchResult. When its wait returned on a check-in with nothing flagged, the quiet wait's
status is the command's status, and the check-in is neither printed nor recorded as a wake."""

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

from pstack_core import git, mux, send
from pstack_core.argv import Spec, read
from pstack_core.checkin import scope_entries
from pstack_core.commands import snooze
from pstack_core.commands.report import require_pair
from pstack_core.commands.rotate import queue as core_queue
from pstack_core.commands.rotate import rotate_if_due, session_decision
from pstack_core.consult import discuss_with_consultant
from pstack_core.errors import Die, MissingStore, translate
from pstack_core.gates import PLAN_PLAYBOOKS
from pstack_core.mux import amp
from pstack_core.numbers import whole_number
from pstack_core.panes import agent_status
from pstack_core.store import (
    count,
    event,
    field,
    get,
    header_field,
    load,
    pair_file,
    peek,
    read_flag,
    risk_of,
    rotation_required,
    text_at,
    unit_name,
)
from pstack_core.wait import default_signals

from . import kpy
from .classify import brief_escalations, brief_kitchen, classify_brief
from .landing import is_landing, land_check_problems
from .master import (
    ROTATE_DUE_EXIT,
    deferrable,
    kept,
    master_context,
    master_rotate_reason,
    note_rotate_due,
    rotate_line,
)
from .playbook_delivery import (
    deliver,
    deliver_plan_blocks,
    lean_sections,
    record_sections,
)
from .units import RecordedUnit, carried, has_pair
from .wait import block, log_checkin_wake, quiet_wait, refused

NUMBER_FLAGS = {'--timeout': 'milliseconds', '--every': 'minutes', '--max': 'minutes'}
DEFER_FLAG = '--defer-rotation'
DISPATCH_SPEC = Spec(valued=(*NUMBER_FLAGS, DEFER_FLAG), unknown='collect')


def remind_landed(store):
    """Advisory only, where the master's context is read: once a clean landing verdict has been seen, every dispatch and discuss says to rotate
    until rotate-master clears it. Where the context cannot be read the gate has already spoken for the landing (rotate_gate)."""
    if (
        get(store, 'master.landed_since_handoff') is True
        and master_context(store) is not None
    ):
        sys.stdout.write(
            f'master: a landing was verified since your last handoff; rotate before the next issue: kitchen.sh new-handoff {store}, fill it, '
            f'kitchen.sh rotate-master {store}\n'
        )


def split_defer(args):
    """(the arguments less --defer-rotation and its value, that value or None)."""
    opts = read(args, Spec(valued=(DEFER_FLAG,), unknown='collect'))
    return opts.stripped(DEFER_FLAG), opts.last(DEFER_FLAG)


def rotate_gate(store, defer=None, landing=False):
    """The master's rotation gate in front of every unit it hands out: a master that is due (master_rotate_reason, the counted reasons included) is
    told to rotate and refused with ROTATE_DUE_EXIT, or, with KITCHEN_MASTER_CONTEXT_GATE=warn or while the human keeps this master (kept), told and let through. A counted reason lets one
    command through with `--defer-rotation "<why>"`, which logs a rotate-deferred event (a blank why defers nothing); a full or compacted thread is
    never deferred. The unit count never holds back a landing brief: the master that verified an issue's units lands it. 0 goes on."""
    if not has_pair(store):
        return 0
    reason = master_rotate_reason(store, counted=True)
    if not reason or (landing and reason.startswith('units:')):
        return 0
    why = ' '.join((defer or '').split())
    if why and deferrable(reason):
        event(store, 'master', 'rotate-deferred', '-', f'{reason}: {why}')
        sys.stdout.write(f'master: rotation deferred ({reason}): {why}\n')
        return 0
    note_rotate_due(store, reason)
    sys.stdout.write(rotate_line(reason, store))
    if keep := kept(store):
        sys.stdout.write(f'master: kept past its rotation: {keep}\n')
        return 0
    warn_only = os.environ.get('KITCHEN_MASTER_CONTEXT_GATE') == 'warn'
    return 0 if warn_only else ROTATE_DUE_EXIT


def warn_unplanned_escalation(brief):
    """Warn when an escalated brief with no plan will be delivered, since its playbook needs none."""
    playbook = header_field(brief, 'playbook')
    if (
        risk_of(brief) == 'escalated'
        and playbook not in PLAN_PLAYBOOKS
        and header_field(brief, 'plan') in ('', 'none')
    ):
        sys.stdout.write(
            f'warn: escalated {playbook} brief has plan: none; an escalated unit normally goes through a plan round (kitchen.sh new-plan, discuss)\n'
        )


def warn_missing_unit(store, brief):
    """Warn when the checkout, whose HEAD becomes the unit's recorded start, lacks the done commit of the unit dispatched before it, as it is or
    rebased: an orb's sync can leave the master on trunk. Only a warning, since the unit may not build on that one, or a squash may carry it."""
    before = text_at(peek(load(store), 'dispatch'), 'brief')
    if not before or unit_name(before) == unit_name(brief):
        return
    unit = RecordedUnit(store, before)
    head = git.out(unit.root, 'rev-parse', 'HEAD') or ''
    if unit.status != 'done' or not unit.head or not head:
        return
    if carried(unit, head).covered:
        return
    earlier, this, at = unit_name(before)[:3], unit_name(brief)[:3], unit.head[:9]
    sys.stdout.write(
        f"warn: unit {this} starts at {head[:9]}, which lacks unit {earlier}'s done commit {at}; if {this} builds on {earlier}, check {at} out here, "
        f'steer the sidekick to start from it, and verify with --base {at}\n'
    )


def keeps_session_for(store, brief):
    """Whether the sidekick would keep its session for brief once classify has stamped it, asked without stamping anything: the kitchen classifies the
    brief's Scope, and session_decision reads the risk and profiles that classification gives, written ahead of the brief's own lines. A brief or
    kitchen that cannot be classified here is not said to keep it; the guard in the send refuses it later."""
    globs = scope_entries(brief, 'may')
    cfg = brief_kitchen(brief)
    try:
        data = kpy.kitchen_py.classify_change(
            kpy.invocation(store, config=cfg[1] if cfg else None),
            paths=globs,
            escalate=tuple(brief_escalations(brief)),
            bookkeeping=(os.path.abspath(store),),
        )
    except kpy.KitchenError:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        stamped = Path(tmp, 'brief.md')
        stamped.write_text(
            f'risk: {data.get("risk") or ""}\nprofiles: {", ".join(data["profiles"])}\n'
            + Path(brief).read_text(encoding='utf-8', errors='replace')
        )
        return bool(session_decision(store, str(stamped))[0])


def rotates_before_sending(store, brief):
    """Whether this dispatch starts a fresh sidekick thread, as rotate_if_due will decide: a unit is done, the replacement is not still
    bootstrapping, and the sidekick failed over or does not keep its session for this brief."""
    if not rotation_required(store) or (
        read_flag(store, 'sidekick.bootstrap_pending') is True
        and not send.bootstrap_ready(store)
    ):
        return False
    if count(peek(load(store), 'sidekick'), 'chain_index') > 0:
        return True
    return not keeps_session_for(store, brief)


def require_sidekick_awake(store, brief):
    """Refuses a brief for a snoozed sidekick before classify, the playbook, the rotation check or the archive sweep print or change anything. A
    dispatch that rotates sends to a fresh thread, which was never snoozed, so it goes on."""
    thread = mux.get().role_thread(field(store, 'sidekick', 'name'))
    if (
        thread
        and snooze.state_of(store, thread) == snooze.SNOOZED
        and not rotates_before_sending(store, brief)
    ):
        amp.require_awake(store, thread)


def dispatch(ctx, args):
    default_signals()
    if len(args) < 2:
        raise Die(
            'usage: kitchen.sh dispatch <store> <brief-path> [--timeout MS | --every MIN] [--max MIN] [--defer-rotation WHY]'
        )
    store, brief = args[0], args[1]
    # every number flag is read before the command changes anything
    opts = read(args[2:], DISPATCH_SPEC)
    for flag, value in opts.occurrences:
        if flag in NUMBER_FLAGS:
            whole_number(value, flag, NUMBER_FLAGS[flag])
    # A brief path may be given relative to the store (briefs/NNN-x.md).
    if not os.path.isfile(brief) and os.path.isfile(f'{store}/{brief}'):
        brief = f'{store}/{brief}'
    if not os.path.isfile(brief):
        raise Die(f'brief not found: {brief}')
    if has_pair(store):
        require_sidekick_awake(store, brief)
    landing = is_landing(brief)
    if refused_status := rotate_gate(store, opts.last(DEFER_FLAG), landing):
        return refused_status
    if landing:
        if land_check_problems(store):
            raise Die(f'landing refused: kitchen.sh land-check {store} fails', 2)
    else:
        require_pair(ctx, store)
        classify_brief(store, brief)
        warn_unplanned_escalation(brief)
        delivered = deliver(store, brief)
        if delivered:
            parts, tokens, pending = delivered
            sys.stdout.write(
                f'playbook: {parts} parts, ~{tokens} tokens, {pending} pending\n'
            )
        remind_landed(store)
    # a landing brief that land-check passed on a store with no pair.json goes on to the core dispatch, which refuses it
    lean = None
    if has_pair(store):
        rotate_if_due(ctx, store, 'brief', brief)
        if not landing:
            # after the rotation: only then is it known which session reads this brief
            lean = lean_sections(store, brief)
            warn_missing_unit(store, brief)
    # --max belongs to the quiet wait, not to the pair's dispatch.
    held = []
    try:
        request = send.dispatch_request(
            ctx, [store, brief, *opts.stripped('--max', DEFER_FLAG)]
        )
        result = send.dispatch_brief(
            ctx,
            request.store,
            request.brief,
            timeout=request.timeout,
            send_only=request.send_only,
            quiet=True,
            out=held.append,
        )
    except Exception as e:
        return refused(ctx, e, held)
    # the brief is with the sidekick: only now does its session hold what the brief carried
    record_sections(store, lean)
    outcome = result.outcome
    if (
        outcome is not None
        and outcome.kind == 'checkin'
        and outcome.checkin is not None
    ):
        if not outcome.flagged:
            sys.stdout.write(block(''.join(held) + ''.join(outcome.checkin.notices)))
            return quiet_wait(ctx, store, opts.stripped(DEFER_FLAG))
        log_checkin_wake(ctx, store, outcome)
    sys.stdout.write(
        block(
            ''.join(result.sent_lines)
            + ''.join(held)
            + ('' if outcome is None else ''.join(outcome.digest))
        )
    )
    return result.status


def queue(ctx, args):
    if len(args) < 2:
        raise Die(
            'usage: kitchen.sh queue <store> <brief-path> [--replace] [--defer-rotation WHY] | kitchen.sh queue <store> --clear'
        )
    args = list(args)
    # A brief path may be given relative to the store (briefs/NNN-x.md), as for dispatch.
    pair_file(args[0])
    if (
        args[1] != '--clear'
        and not os.path.isfile(args[1])
        and os.path.isfile(f'{args[0]}/{args[1]}')
    ):
        args[1] = f'{args[0]}/{args[1]}'
    if args[1] != '--clear':
        tail, defer = split_defer(args[2:])
        args[2:] = tail
        landing = os.path.isfile(args[1]) and is_landing(args[1])
        if refused := rotate_gate(args[0], defer, landing):
            return refused
    if args[1] != '--clear' and os.path.isfile(args[1]) and not is_landing(args[1]):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            classify_brief(args[0], args[1])
        for line in captured.getvalue().splitlines(keepends=True):
            if line.startswith('warn: '):
                sys.stdout.write(line)
    return core_queue(ctx, args)


def discuss(ctx, args):
    if len(args) < 2:
        raise Die(
            'usage: kitchen.sh discuss <store> <plan-path> [--timeout MS] [--defer-rotation WHY]'
        )
    store, plan = args[0], args[1]
    tail, defer = split_defer(args[2:])
    args = [store, plan, *tail]
    if not os.path.isfile(plan):
        raise Die(f'plan not found: {plan}')
    if refused := rotate_gate(store, defer):
        return refused
    if risk_of(plan) not in ('routine', 'escalated'):
        raise Die(
            f'{plan}: risk: must start with routine or escalated, as kitchen.sh classify prints it',
            2,
        )
    escalated = risk_of(plan) == 'escalated'
    if escalated and not has_pair(store):
        sys.stderr.write(translate(MissingStore(store), ctx.prog)[0])
    if escalated and not (
        has_pair(store) and agent_status(field(store, 'consultant', 'name')) != 'absent'
    ):
        raise Die(
            f'an escalated plan goes to the consultant too; start it: kitchen.sh consultant {store} --reason TEXT',
            5,
        )
    delivered = deliver_plan_blocks(store, plan)
    if delivered:
        sys.stdout.write(
            f'playbook: {delivered[0]} plan blocks, ~{delivered[1]} tokens\n'
        )
    if not os.path.isfile(f'{store}/pair.json'):
        return send.discuss(ctx, list(args))
    remind_landed(store)
    if escalated:
        return discuss_with_consultant(ctx, args, one_wake=True)
    return send.discuss(ctx, list(args))
