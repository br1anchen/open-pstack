import glob
import os
import re
import subprocess
import sys
import time

from .. import gitstore
from ..errors import Die, MissingStore, reason, translate
from ..mux import amp
from ..panes import agent_status
from ..store import (
    event,
    header_field,
    load,
    names,
    newest,
    pair_file,
    pause_notice,
    paused_reason,
    peek,
    progress_path,
    read_text,
    steer_notice,
    suffix_number,
    text_at,
    unit_name,
)
from . import nest, snooze


class Tee:
    """The pipe into tee: every line goes to stdout and to status.md as it is produced."""

    def __init__(self, ctx, path):
        self.failed = False
        try:
            self.file = open(path, 'w', encoding='utf-8')
        except OSError as e:
            sys.stderr.write(f'{ctx.prog}: cannot write {path}: {reason(e)}\n')
            sys.stderr.flush()
            self.file, self.failed = None, True

    def write(self, text):
        sys.stdout.write(text)
        sys.stdout.flush()
        if self.file:
            self.file.write(text)
            self.file.flush()

    def close(self):
        if self.file:
            self.file.close()


def latest(store, directory, seq=None):
    """latest_report and latest_advice: the newest NNN-*.md in the directory, optionally for one NNN."""
    pattern = f'{glob.escape(seq)}-*.md' if seq else '[0-9][0-9][0-9]-*.md'
    return newest(glob.glob(os.path.join(glob.escape(store), directory, pattern)))


def unit_row(store, f, consultant):
    """The status table line of one plan or brief file: its newest report, review verdict and, with a consultant, advice."""
    base = os.path.basename(f)
    seq, slug = base[:3], base.removesuffix('.md')[4:]
    kind = re.sub(r's$', '', os.path.basename(os.path.dirname(f)))
    rstatus = 'none'
    report = latest(store, 'reports', seq)
    if report:
        rstatus = header_field(report, 'status') or 'unlabelled'
    verdict = 'none'
    reviews = sorted(
        glob.glob(
            os.path.join(glob.escape(store), 'reviews', glob.escape(seq) + '-*.md')
        )
    )
    if reviews:
        verdict = header_field(reviews[0], 'verdict') or 'unlabelled'
    if not consultant:
        return f'| {seq} | {kind} | {slug} | {rstatus} | {verdict} |\n'
    astatus = 'none'
    advice = latest(store, 'advice', seq)
    if advice:
        astatus = header_field(advice, 'status') or 'unlabelled'
        n = len(
            glob.glob(
                os.path.join(
                    glob.escape(store), 'advice', glob.escape(seq) + '-*-c[0-9]*.md'
                )
            )
        )
        if n > 0:
            astatus = f'{astatus} (c{n})'
    return f'| {seq} | {kind} | {slug} | {rstatus} | {astatus} | {verdict} |\n'


def unanswered_asks(store):
    """How many sidekick asks (reports named NNN-<slug>-q<k>) have no answer file yet."""
    asks = 0
    for f in glob.glob(
        os.path.join(glob.escape(store), 'reports', '[0-9][0-9][0-9]-*-q[0-9]*.md')
    ):
        if not os.path.exists(f):
            continue
        base = os.path.basename(f)
        k = suffix_number(unit_name(f), 'q') or unit_name(f)
        if not glob.glob(
            os.path.join(
                glob.escape(store),
                'answers',
                f'{glob.escape(base[:3])}-*-a{glob.escape(k)}.md',
            )
        ):
            asks += 1
    return asks


def lines(ctx, store, out):
    consultant = 'consultant' in ctx.roles
    out.write(f'# {ctx.store_label} status\n\n')
    out.write(f'generated: {time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}\n')
    if not os.path.isfile(f'{store}/pair.json'):
        raise MissingStore(store)
    fresh = gitstore.refreshed(store)
    pair = load(store)
    master = peek(pair, 'master')
    name = text_at(master, 'name')
    if not fresh:
        out.write(gitstore.UNKNOWN_FRESHNESS)
    out.write(f'master: {name} ({text_at(master, "pane_id")}) {agent_status(name)}\n')
    for role in ctx.roles:
        name = text_at(peek(pair, role), 'name')
        pane = text_at(peek(pair, role), 'pane_id', 'unassigned')
        out.write(
            f'{role}: '
            + ' '.join(filter(None, [name, f'({pane})', agent_status(name)]))
            + '\n'
        )
    out.write('\n')
    if consultant:
        out.write(
            '| seq | kind | unit | report | advice | review |\n|---|---|---|---|---|---|\n'
        )
    else:
        out.write('| seq | kind | unit | report | review |\n|---|---|---|---|---|\n')
    units = []
    for d in ('plans', 'briefs'):
        for f in glob.glob(os.path.join(glob.escape(store), d, '[0-9][0-9][0-9]-*.md')):
            if os.path.exists(f) and not f.endswith('.direction.md'):
                units.append(f'{os.path.basename(f)}\t{f}')
    for entry in sorted(units):
        out.write(unit_row(store, entry.split('\t', 1)[1], consultant))
    report = latest(store, 'reports')
    if report:
        out.write(f'\nlatest report: {report}\n')
    if consultant:
        advice = latest(store, 'advice')
        if advice:
            out.write(f'latest advice: {advice}\n')
    if os.path.isfile(f'{store}/queue'):
        out.write(f'queued: {read_text(f"{store}/queue").rstrip(chr(10))}\n')
    if os.path.isfile(f'{store}/paused'):
        out.write(f'paused: {paused_reason(store)}\n')
    for record in reversed(amp.relay_records(store)):
        if record.get('state') == amp.PENDING and not amp.Amp().relay_is_stale(record):
            since = time.strftime('%H:%M', time.localtime(int(record.get('at') or 0)))
            out.write(
                f'relay-pending: {record["id"]} for {record["name"]} since {since}\n'
            )
    out.write(nest.status_line(store))
    out.write(snooze.status_lines(store))
    out.write(ctx.variant.status_lines(store))
    scratch = [w for line in names(pair, 'scratch') for w in line.split()]
    if scratch:
        out.write(
            '\nopen scratch worktrees (remove with pair.sh scratch <store> <id> --remove):\n'
        )
        for w in scratch:
            out.write(f'  {w}\n')
    if os.path.isdir(f'{store}/answers'):
        asks = unanswered_asks(store)
        if asks > 0:
            out.write(f'unanswered asks: {asks}\n')
    gates = f'{store}/gates.md'
    if os.path.isfile(gates) and os.path.getsize(gates) > 0:
        open_gates = sum(
            1 for line in read_text(gates).split('\n') if line.startswith('- ')
        )
        if open_gates:
            out.write(f'\nopen gates: {open_gates}\n')


def run(ctx, args):
    if len(args) != 1:
        raise Die(f'usage: {ctx.prog} status <store>')
    store = args[0]
    out = Tee(ctx, f'{store}/status.md')
    code = 0
    try:
        # Every part of the report that asks amp about a thread's state shares one answer for it.
        with amp.exports_cached():
            lines(ctx, store, out)
    except MissingStore as e:
        sys.stderr.write(translate(e, ctx.prog)[0])
        sys.stderr.flush()
        code = 2
    finally:
        out.close()
    return 1 if out.failed else code


def free_text_row(text):
    """(phase, decision) of a one-text log entry: a leading `word:` names the phase (`review: accept 001`), else it is a note."""
    named = re.fullmatch(r'([A-Za-z][\w-]*):\s+(\S.*)', text, re.S)
    return named.groups() if named else ('note', text)


def log(ctx, args):
    # One word is a call that lost its other arguments, not a sentence to record.
    if len(args) == 2 and len(args[1].split()) > 1:
        args = [args[0], *free_text_row(args[1].strip()), '', '', '']
    if len(args) != 6:
        raise Die(
            f'usage: {ctx.prog} log <store> <phase> <decision> <why> <evidence> <result> | log <store> "[<phase>: ]<text>"'
        )
    store, phase, decision, *rest = args
    helper = f'{ctx.skill_root}/../show-me-your-work/scripts/log.sh'
    if not (os.path.isfile(helper) and os.access(helper, os.X_OK)):
        raise Die(f'show-me-your-work log helper not found at {helper}')
    code = subprocess.run(
        [helper, f'{store}/decisions.tsv', phase, decision, *rest], check=False
    ).returncode
    if code:
        return code
    event(store, 'master', 'log', '-', f'{phase}: {decision}')
    return 0


def progress(ctx, args):
    if len(args) != 2:
        raise Die(f'usage: {ctx.prog} progress <store> <text>')
    store, text = args
    pair_file(store)
    path = progress_path(store)
    if path is None:
        raise Die('no brief dispatched yet; progress belongs to a running brief')
    os.makedirs(f'{store}/progress', exist_ok=True)
    with open(path, 'a', encoding='utf-8') as f:
        f.write(f'{time.strftime("%H:%M")} {text}\n')
    event(store, 'sidekick', 'progress', path)
    sys.stdout.write(f'{path}\n{pause_notice(store)}{steer_notice(ctx, store)}')
    return 0
