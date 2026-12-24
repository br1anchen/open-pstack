"""Under Amp threads a run reads as one tree in the thread list: the current master thread is the anchor, a top-level thread that holds the
anchor title, and every role thread of the run is its child. A rotation moves the anchor to the new master (take-master), which becomes top-level;
a master is never nested under another master. The amp CLI cannot set a parent, so the kitchen records each thread it starts as nest-pending,
and the master sets the parents with its own Amp thread tool (`nest`). A row whose anchor is `-` says the thread is to be top-level."""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from ..errors import Die
from ..store import event, listing, load, member, pair_file, peek, text_at, update
from ..variant import load_variant_class

TSV = 'nest-pending.tsv'
PENDING, NESTED = 'pending', 'nested'
# An archived thread takes no parent, so `nest` unarchives it (reopened) and `nest --done` archives it again (rearchived). The rows are in the store,
# so the next master still archives a thread the last one reopened.
REOPENED, REARCHIVED = 'reopened', 'rearchived'
TOP_LEVEL = '-'
# Set to a thread id, `nest` tells the master to ask that thread to set the parents instead of calling update_thread itself.
VIA = 'PSTACK_NEST_VIA'


@dataclass(frozen=True)
class Row:
    thread: str
    role: str
    anchor: str
    state: str


def rows(store):
    """The rows of nest-pending.tsv (time, thread, role, anchor, state). The file only grows: a thread is nested by a later `nested` row, so the
    union of lines a bundle merge makes of two copies never brings a pending row back to life."""
    found = []
    try:
        with open(f'{store}/{TSV}', encoding='utf-8') as f:
            for line in f:
                cells = line.rstrip('\n').split('\t')
                if len(cells) == 5:
                    found.append(Row(*cells[1:]))
    except OSError:
        pass
    return found


def pending(store):
    """The rows still to nest, in the order they were recorded: a thread's newest pending row, unless a nested row for the same anchor follows
    it. A thread that moved to a new anchor has a row for each, and only the newest counts."""
    every = rows(store)
    nested = {(r.thread, r.anchor) for r in every if r.state == NESTED}
    todo = {}
    for r in every:
        if r.state == PENDING:
            todo.pop(r.thread, None)
            todo[r.thread] = r
    return [r for r in todo.values() if (r.thread, r.anchor) not in nested]


def anchor(store, besides=''):
    """The run's anchor thread, `pair.json` `.anchor.thread`: the master that holds the run's top-level row. `init` records the first master's own
    thread and its title; take-master moves it to the next master. A store from before that takes the oldest master thread recorded for the run
    other than `besides`, else the master's own thread."""
    found = text_at(peek(load(store), 'anchor'), 'thread')
    if found:
        return found
    from ..mux import amp

    path = os.path.realpath(store)
    started = sorted(
        (int(e.get('started') or 0), t)
        for t, e in amp.load_json(amp.threads_path()).items()
        if e.get('role') == 'master'
        and e.get('store') == path
        and e.get('started')
        and t != besides
    )
    thread = started[0][1] if started else amp.own_thread()
    if not thread:
        return ''

    def record(doc):
        holder = doc.get('anchor')
        if not isinstance(holder, dict):
            holder = doc['anchor'] = {}
        holder.setdefault('thread', thread)

    update(store, record)
    return text_at(peek(load(store), 'anchor'), 'thread')


def anchor_title(store):
    """The anchor thread's title, `pair.json` `.anchor.title`; a store without one reads it from the thread now and keeps it. '' when amp cannot say."""
    holder = peek(load(store), 'anchor')
    title = text_at(holder, 'title')
    thread = text_at(holder, 'thread')
    from ..mux import amp

    if title or not thread:
        return amp.unhanded(title)
    title = amp.unhanded(amp.thread_title(thread))
    if title:
        update(store, lambda doc: doc['anchor'].update(title=title))
    return title


def take_anchor(store, thread):
    """The next master `thread` takes over the run's anchor: `.anchor.thread` moves to it and the old anchor is added to `.anchor.previous`; the thread
    is renamed to the anchor title and made top-level; every other thread of the run, archived ones and the earlier masters included, is
    nest-pending under it, so no thread stays under an old anchor. (the title, '' when there is none; the warning, '' when the rename worked.)"""
    from ..mux import amp

    old = anchor(store, thread)
    title = anchor_title(store)

    def move(doc):
        holder = doc.setdefault('anchor', {})
        if holder.get('thread') != thread:
            if old and old != thread:
                holder['previous'] = [*(holder.get('previous') or []), old]
            holder['thread'] = thread

    update(store, move)
    warning = ''
    if not title:
        warning = f'the anchor has no title; {thread} was not renamed'
    else:
        renamed, why = amp.rename_thread(thread, title)
        if not renamed:
            warning = f'amp threads rename {thread} failed: {why}'
    add_pending(store, thread, 'master', TOP_LEVEL)
    every = {
        t: amp.role_of(name)
        for t, name in amp.live_threads(load(store)).items()
        if amp.role_of(name) != 'master'
    }
    every.update(run_threads(store, archived=True))
    every.update(dict.fromkeys(previous_masters(store), 'master'))
    for role_thread, role in sorted(every.items()):
        if role_thread != thread:
            add_pending(store, role_thread, role, thread)
    return title, warning


def previous_masters(store):
    """The threads of the masters that held the run before the current one: `.anchor.previous` and the `.master.sessions` threads."""
    doc = load(store)
    sessions = [
        e.get('session')
        for e in listing(peek(doc, 'master'), 'sessions')
        if isinstance(e, dict)
    ]
    previous = listing(peek(doc, 'anchor'), 'previous')
    return [
        t for t in (*previous, *sessions) if isinstance(t, str) and t.startswith('T-')
    ]


def current_master(store):
    """The current master's thread: its pane in pair.json when that is a thread's, else the newest generation of `.master.sessions` that names a
    thread. '' when neither does."""
    master = peek(load(store), 'master')
    pane = text_at(master, 'pane_id')
    if pane.startswith('amp:T-'):
        return pane[len('amp:') :]
    sessions = sorted(
        (int(e.get('generation') or 0), e['session'])
        for e in listing(master, 'sessions')
        if isinstance(e, dict) and str(e.get('session') or '').startswith('T-')
    )
    return sessions[-1][1] if sessions else ''


def run_threads(store, archived=False):
    """{thread: role} of every thread the run's records name, unarchived ones only unless `archived`: threads.json entries for this store, the
    sidekick threads and master sessions of pair.json, and the registry's agents titled for the run."""
    from ..mux import amp

    doc = load(store)
    path = os.path.realpath(store)
    found = {
        t: e.get('role') or amp.role_of(e.get('name') or '')
        for t, e in amp.load_json(amp.threads_path()).items()
        if e.get('store') == path and (archived or not e.get('archived'))
    }
    for by_model in (peek(doc, 'sidekick_threads') or {}).values():
        found.update({t: 'sidekick' for t in by_model if isinstance(t, str)})
    master = peek(doc, 'master')
    for e in listing(master, 'sessions'):
        if isinstance(e, dict) and str(e.get('session') or '').startswith('T-'):
            found.setdefault(e['session'], 'master')
    pane = text_at(master, 'pane_id')
    if pane.startswith('amp:T-'):
        found.setdefault(pane[len('amp:') :], 'master')
    ours = amp.run_titles(text_at(doc, 'slug'))
    for name, e in amp.load(amp.Amp().path())['agents'].items():
        if e.get('thread') and ours.fullmatch(name):
            found.setdefault(e['thread'], amp.role_of(name))
    return found


def discover(store):
    """Records every thread the run knows (the same search `threads --discover` makes, then run_threads) that has no row yet as nest-pending, and
    sets the anchor to the current master, top-level, when pair.json has none. A master that is not the anchor is left out: a master is never nested
    under another. A second run records nothing."""
    from ..mux import amp

    amp.Amp().discover(store)
    if not text_at(peek(load(store), 'anchor'), 'thread') and (
        first := current_master(store)
    ):

        def record(doc):
            member(doc, 'anchor').setdefault('thread', first)

        update(store, record)
        add_pending(store, first, 'master', TOP_LEVEL)
    for thread, role in sorted(run_threads(store).items()):
        if role != 'master':
            record_pending(store, thread, role)


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def record_pending(store, thread, role):
    """A thread the kitchen started for the run: one pending row and a `nest-pending` event, unless it is the anchor or already has a row.
    Whether a row was added."""
    if not os.path.isfile(f'{store}/pair.json'):
        return False
    here = anchor(store, thread)
    if not here or thread == here:
        return False
    return add_pending(store, thread, role, here)


def add_pending(store, thread, role, parent):
    """A pending row for `thread` under `parent` (TOP_LEVEL for none), unless it has a row for that parent already. Whether a row was added."""
    if any(r.thread == thread and r.anchor == parent for r in rows(store)):
        return False
    append(store, Row(thread, role, parent, PENDING))
    event(store, 'master', 'nest-pending', '-', f'{thread} {under(parent)}')
    return True


def append(store, row):
    with open(f'{store}/{TSV}', 'a', encoding='utf-8') as f:
        f.write(f'{stamp()}\t{row.thread}\t{row.role}\t{row.anchor}\t{row.state}\n')


def reopened(store):
    """{thread: its row} of the threads `nest` unarchived and has not archived again."""
    found = {}
    for r in rows(store):
        if r.state == REOPENED:
            found[r.thread] = r
        elif r.state == REARCHIVED:
            found.pop(r.thread, None)
    return found


def reopen(store):
    """Unarchives each pending thread that is archived, so update_thread can set its parent. What this side recorded or Amp says counts: another
    master's orb may have archived it, or a person."""
    from ..mux import amp

    known, open_now = amp.load_json(amp.threads_path()), reopened(store)
    todo = [r for r in pending(store) if r.thread not in open_now]

    def archived(row):
        return bool(
            (known.get(row.thread) or {}).get('archived')
            or amp.export(row.thread).get('archived')
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        shelved = [
            r for r, yes in zip(todo, pool.map(archived, todo), strict=True) if yes
        ]
    for r in shelved:
        # Recorded first: a command killed in between leaves a thread that is archived once more, never one left open.
        append(store, replace(r, state=REOPENED))
        ran = amp.run(['amp', 'threads', 'archive', '--unarchive', r.thread])
        if ran.returncode:
            append(store, replace(r, state=REARCHIVED))
            sys.stdout.write(
                f'warn: amp threads archive --unarchive {r.thread} failed: {(ran.stderr or ran.stdout).strip()}; '
                f'call update_thread(thread={r.thread}, archived=false) before its parent call and archived=true after it\n'
            )


def rearchive(store, threads):
    """Archives again each of threads that `nest` unarchived; one that amp refuses stays recorded as reopened, and the next `nest` tries it again."""
    from ..mux import amp

    open_now = reopened(store)
    for r in [open_now[t] for t in dict.fromkeys(threads) if t in open_now]:
        ran = amp.run(['amp', 'threads', 'archive', r.thread])
        if ran.returncode:
            sys.stdout.write(
                f'warn: amp threads archive {r.thread} failed: {(ran.stderr or ran.stdout).strip()}; the next nest tries it again\n'
            )
            continue
        amp.record_thread(r.thread, {'role': r.role, 'archived': int(time.time())})
        append(store, replace(r, state=REARCHIVED))
        sys.stdout.write(f'archived again: {r.thread}\n')


def under(parent):
    return 'top-level' if parent == TOP_LEVEL else f'under {parent}'


def status_line(store):
    """`nest-pending: N threads` for status, '' when none waits."""
    count = len(pending(store))
    return f'nest-pending: {count} thread{"" if count == 1 else "s"}\n' if count else ''


def nest(ctx, args):
    """nest <store> [--discover | --done <thread>...]: the threads waiting for a parent and how to set it; --discover first records the run's
    threads that have no row (a run migrated or started before nesting) and its anchor; --done marks threads nested. An archived thread is
    unarchived before it is listed and archived again by --done."""
    usage = f'usage: {ctx.prog} nest <store> [--discover | --done <thread>...]'
    if not args:
        raise Die(usage)
    store, rest = args[0], args[1:]
    pair_file(store)
    if rest and rest[0] == '--done' and len(rest) > 1:
        unknown = [t for t in rest[1:] if t not in {r.thread for r in rows(store)}]
        if unknown:
            raise Die(f'not recorded for nesting: {" ".join(unknown)}')
        return done(store, rest[1:])
    if rest == ['--discover']:
        discover(store)
    elif rest:
        raise Die(usage)
    waiting = {r.thread for r in pending(store)}
    rearchive(store, [t for t in reopened(store) if t not in waiting])
    reopen(store)
    text = instructions(store, ctx.prog)
    sys.stdout.write(text or 'nest: nothing pending\n')
    return 0


def instructions(store, prog):
    """The `nest-pending:` line of each thread still waiting for a parent and the update_thread call that sets it; '' when none waits."""
    from ..mux import amp

    todo = pending(store)
    shelved = {
        t for t, e in amp.load_json(amp.threads_path()).items() if e.get('archived')
    } - reopened(store).keys()
    # Only a command that starts a thread lists an archived one: `nest` has unarchived it by now.
    note = f', archived: run {prog} nest {store} first'
    lines = [
        f'nest-pending: {r.thread} ({r.role}{note if r.thread in shelved else ""}) {under(r.anchor)}'
        for r in todo
    ]
    who = f'ask {os.environ[VIA]} to ' if os.environ.get(VIA) else ''
    then = f'then {prog} nest {store} --done <thread>...'
    if any(r.anchor != TOP_LEVEL for r in todo):
        lines.append(
            f'nest: {who}call update_thread(thread=<T>, parent_thread=<anchor>) for each, {then}'
        )
    if any(r.anchor == TOP_LEVEL for r in todo):
        lines.append(
            f'nest: {who}call update_thread(thread=<T>, parent_thread=null) for each top-level row, {then}'
        )
    return ''.join(f'{line}\n' for line in lines)


def process_prog():
    """The command name this process was started as (kitchen.sh or pair.sh), read from its skill root, for text printed where no Context is at hand."""
    argv = sys.argv
    if '--skill-root' not in argv[:-1]:
        return 'pair.sh'
    return load_variant_class(argv[argv.index('--skill-root') + 1]).PAIR_PROG


def done(store, threads):
    """Marks each of threads (all recorded for the run) nested and archives again those `nest` unarchived; one that is nested already stays so."""
    waiting = {r.thread: r for r in pending(store)}
    for thread in dict.fromkeys(threads):
        r = waiting.get(thread)
        if r is None:
            sys.stdout.write(f'nested: {thread} (already)\n')
            continue
        append(store, replace(r, state=NESTED))
        event(store, 'master', 'nest', '-', f'{thread} {under(r.anchor)}')
        sys.stdout.write(f'nested: {thread} {under(r.anchor)}\n')
    rearchive(store, threads)
    return 0
