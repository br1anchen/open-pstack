import hashlib
import os

from .. import gitstore, mux, procinfo
from ..errors import Die, MissingStore, refuse_as
from ..mux import DEVNULL, amp_routing
from ..panes import agent_status, require_mux
from ..store import (
    event,
    events,
    expected_report,
    field,
    header_field,
    load,
    member,
    open_steers,
    peek,
    rotation_required,
    steer_number,
    text_at,
    unit_name,
    update,
)
from ..wait import mark_report_seen, read_wait_owner, wait_owner_path
from .status import latest

# What a role runs finish on declares one of these: a report (done, partial, blocked, failed: report-template), a steer or plan objection
# (object: steer-response-template, plan-response-template), a plan agreement (agree: plan-response-template), a guided ask (asking:
# ask-template). Advice (answered) goes through notify, not finish.
FINISH_STATUSES = ('done', 'partial', 'blocked', 'failed', 'object', 'agree', 'asking')


def require_pair(ctx, store):
    """The check of the commands that end a store with no pair.json with status 2."""
    if not os.path.isfile(f'{store}/pair.json'):
        raise refuse_as(MissingStore(store), ctx.prog, 2)


def report(ctx, args):
    if len(args) < 1:
        raise Die(f'usage: {ctx.prog} report <store> [NNN]')
    path = latest(args[0], 'reports', args[1] if len(args) > 1 and args[1] else None)
    if path is None:
        raise Die('no report found', 4)
    print(path)
    return 0


def quoted_header(file):
    """The lines of the file the master can act on before it syncs: its status, brief, head and units, and a digest of its content, so a file
    rewritten under the same path is a message of its own. A field is read from the header, above the first `## ` heading, so a body line that
    opens with `head: ` is not quoted."""
    with open(file, 'rb') as f:
        data = f.read()
    digest = hashlib.sha256(data).hexdigest()[:12]
    keys = ('status', 'brief', 'head', 'units')
    found = {}
    for line in data.decode('utf-8', errors='replace').split('\n'):
        if line.startswith('## '):
            break
        key = next((k for k in keys if line.startswith(f'{k}:')), None)
        if key and key not in found:
            found[key] = line[len(key) + 1 :].lstrip(' \t\n\r\f\v').removesuffix('\r')
    lines = [f'{key}: {found[key]}' for key in keys if found.get(key)]
    return '\n'.join([*lines, f'sha256: {digest}'])


def send_to_master(ctx, store, word, file, master, status):
    """A backend whose roles keep copies of the store sends every file as a message to the master's thread, where it queues behind a turn: a
    file only left in the sender's copy never reaches the master. A verdict or advice is also printed as one last line (file_line), from which
    the master takes it before the message arrives."""
    text = f'{ctx.skill} {word} {file}\n{quoted_header(file)}'
    reply = mux.get().prompt(master, text, stdout=DEVNULL, stderr=None)
    if reply.code:
        return reply.code
    line = mux.get().file_line(store, file)
    if mux.get().skipped:
        print(
            f'not sent again: {file} is still pending for master {master}; it reads it when its turn ends'
        )
    else:
        print(
            f'sent {word} {file} to master {master} (was {status}); it reads it when its turn ends'
        )
    # Last, so a `| tail` keeps it: the master's verify --wait or discuss takes the file from here while this message waits behind its turn.
    if line:
        print(line)
    return 0


def notify(ctx, args):
    require_mux()
    if len(args) != 2:
        raise Die(f'usage: {ctx.prog} notify <store> <report-or-advice-path>')
    store = os.path.realpath(args[0])
    file = os.path.realpath(args[1])
    if not os.path.isfile(file):
        raise Die(f'file not found: {file}')
    word = 'ADVICE' if file.startswith(f'{store}/advice/') else 'REPORT'
    require_pair(ctx, store)
    travelling = ctx.variant.before_notify(ctx, store, file)
    on_git = gitstore.is_git(store)
    role = gitstore.owner_role(os.path.relpath(file, store)) if on_git else ''
    if on_git and role:
        publish_terminal(
            store,
            role,
            file,
            word.lower(),
            header_field(file, 'status'),
            travelling,
        )
    else:
        event(
            store,
            'consultant' if word == 'ADVICE' else 'sidekick',
            word.lower(),
            file,
            header_field(file, 'status'),
        )
    master = field(store, 'master', 'name')
    if mux.get().remote_roles:
        moved = mux.get().follow_master(master)
        if moved:
            print(f'master {master} handed the run to {moved}; sending there')
    status = agent_status(master)
    if mux.get().remote_roles:
        return send_to_master(ctx, store, word, file, master, status)
    owner = read_wait_owner(store)
    if status in ('idle', 'done') and word == 'REPORT' and procinfo.alive(owner):
        print(
            f'master {master} is {status}; the wait that owns the store returns {file}'
        )
    elif status in ('idle', 'done'):
        code = (
            mux.get()
            .prompt(master, f'{ctx.skill} {word} {file}', stdout=DEVNULL, stderr=None)
            .code
        )
        if code:
            return code
        print(f'prompted master {master} (was {status}) with {word} {file}')
        # The master has the message. With no wait.pid the next wait would return the report again, so it is marked seen. A wait.pid whose process
        # is gone, left by a killed wait, is not marked: one duplicate wake, never a missed report.
        if word == 'REPORT' and not os.path.exists(wait_owner_path(store)):
            mark_report_seen(store, file)
    else:
        print(
            f'master {master} is {status}; left {file} for its next wait or status check'
        )
    return 0


def publish_terminal(store, role, file, name, status, travelling=()):
    """The terminal publication of a role's report or advice under git (A7): its code first (A5), then the file, its event row and the drain
    receipts in one commit, and no store write after it. A refused publication leaves no receipt on the remote and no receipt that only waits in
    the tree for another command to publish. A push the remote refused keeps the commit with the row, so the retry writes no row again and the
    tree never deletes one against HEAD; a row no commit holds is taken back."""
    extra, code = gitstore.report_code(store, role, file)
    log = gitstore.event_file(store, role)
    before = open(log, 'rb').read() if os.path.exists(log) else None
    if not gitstore.holds_event_row(store, role, name, file, status):
        event(store, role, name, file, status)
    receipts = []
    try:
        receipts = amp_routing.drain(store, role, file, extra, code)
        gitstore.publish_role(store, role, [file, *extra, *travelling, *receipts])
    except Exception:
        if os.path.relpath(log, store) in gitstore.dirty(store):
            if before is None:
                if os.path.exists(log):
                    os.unlink(log)
            else:
                with open(log, 'wb') as f:
                    f.write(before)
        gitstore.discard(store, [r for r in receipts if r in gitstore.dirty(store)])
        raise


def next_brief(ctx, args):
    if len(args) != 1:
        raise Die(f'usage: {ctx.prog} next <store>')
    pair = load(args[0])
    kind = text_at(peek(pair, 'sidekick'), 'kind')
    raise Die(
        f'a {kind} sidekick leaves the queue for the master to dispatch after a fresh session',
        5,
    )


def finish(ctx, args):
    require_mux()
    if len(args) != 2:
        raise Die(f'usage: {ctx.prog} finish <store> <report-path>')
    store = os.path.realpath(args[0])
    report = os.path.realpath(args[1])
    if not os.path.isfile(report):
        raise Die(f'report not found: {report}; write it first')
    status = header_field(report, 'status')
    if status not in FINISH_STATUSES:
        raise Die(
            f'{report} has no valid status: line (one of {", ".join(FINISH_STATUSES)})',
            2,
        )
    require_pair(ctx, store)
    pair = load(store)
    dispatched = text_at(peek(pair, 'dispatch'), 'brief', '-')
    if status == 'done' and report == expected_report(store, dispatched):
        head = header_field(report, 'head')
        if head == '' or head.startswith('<'):
            raise Die(
                f"{os.path.basename(report)}: a done report needs the report template's header, with head: <the unit's commit> "
                '(HEAD when the brief says commit: no); add it and run finish again',
                1,
            )
    if status == 'done':
        ready = ctx.variant.report_ready(ctx, store, report)
        if not ready.ready:
            if ready.open:
                raise Die(
                    f'blocking review notes are still open on {unit_name(report)}:\n{ready.open}\n'
                    f'Resolve each as a fixup commit, record it with pair.sh step {store} <sha> <summary> --resolves <n-ids>, then finish again',
                    7,
                )
            raise Die(
                f"{unit_name(report)}: {ready.why}; rewrite the report at the unit's last commit (head:), then finish again",
                7,
            )
    pair = load(store)
    sidekick, dispatch = peek(pair, 'sidekick'), peek(pair, 'dispatch')
    current = text_at(dispatch, 'brief')
    generation = text_at(sidekick, 'generation', '0')
    if (
        status == 'done'
        and current
        and report == expected_report(store, current)
        and text_at(dispatch, 'generation', '0') == generation
    ):
        record_rotation_required(store, report, sidekick, generation)
    code = notify(ctx, [store, report])
    if code:
        return code
    for late in open_steers(store):
        if late:
            print(
                f'late steer: {late} arrived after this report; record pair.sh progress {store} "steer s{steer_number(late)} late: reported" '
                'and the master folds it into the next brief'
            )
    pair = load(store)
    if status == 'done' and rotation_required(store):
        print(
            f'rotation: required before the next task; leave the queue for the master to dispatch after pair.sh rotate {store}'
        )
    print(f'next: end the turn with the single line: {ctx.skill} REPORT {report}')
    return 0


def record_rotation_required(store, report, sidekick, generation):
    """A done report of the current dispatch: under local the flag in pair.json and one event, until a rotation clears it. Under git the master
    derives the fact from the report itself (rotation_required), so the sidekick writes only its event, once for each content of the report."""
    detail = f'generation:{generation}'
    if not gitstore.is_git(store):
        if sidekick.get('rotation_required') is not True:
            update(
                store,
                lambda doc: member(doc, 'sidekick').__setitem__(
                    'rotation_required', True
                ),
            )
            event(store, 'sidekick', 'rotation-required', report, detail)
        return
    detail += f' sha256:{gitstore.digest_of(report)}'
    written = ['sidekick', 'rotation-required', unit_name(report), detail]
    if not any(row.split('\t')[2:] == written for row in events(store)):
        event(store, 'sidekick', 'rotation-required', report, detail)


def pair_report_ready(ctx, store, report):
    """Whether the pair's own checks let the report through. The base hook, not the variant's: kitchen.sh finish asks it before running its
    own Verify rerun."""
    from ..variant import Variant

    return Variant().report_ready(ctx, store, report).ready
