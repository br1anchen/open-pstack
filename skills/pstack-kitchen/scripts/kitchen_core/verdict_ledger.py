"""The verdict ledger: `<store>/verdicts.tsv`, one row per unit of each verdict the kitchen recorded, in the order it recorded them.

`verify` appends; nothing else does. The file's append order is the order of verdicts, so no reader infers it. This module imports nothing from
landing, verify or verify_wait."""

import calendar
import os
import time
from typing import NamedTuple

from pstack_core.commands.metrics import parse_event
from pstack_core.errors import PairError
from pstack_core.store import events, read_text

FILE = 'verdicts.tsv'
AT_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
HEADER = 'at\tunit\tverdict\tstatus\thead'
FIELDS = len(HEADER.split('\t'))
VOIDING = ('reject', 'invalid')


class LedgerError(PairError):
    """The ledger cannot be read or written: a row with the wrong field count (skipping it might lose a reject) or an append that failed."""


class Row(NamedTuple):
    at: str
    unit: str
    verdict: str
    status: str
    head: str


def path(store):
    return f'{store}/{FILE}'


def rel(store, verdict):
    """The verdict as the ledger names it: its path under the store (`verdicts/<file>`). Both are resolved to real absolute paths first, so a store
    spelled another way (a symlink, a trailing slash, a relative path) still matches. A verdict outside the store raises."""
    root = os.path.realpath(store)
    name = os.path.relpath(os.path.realpath(verdict), root)
    if name == os.pardir or name.startswith(os.pardir + os.sep):
        raise LedgerError(f'{verdict} is not under the store {store}')
    return name


def full(store, verdict):
    """The path of a ledger verdict under the store as the caller spells it."""
    return os.path.join(store, verdict)


def append(store, verdict, units, status, head):
    """One row per unit for the verdict, in one O_APPEND write; the header goes first when the file is new."""
    at = time.strftime(AT_FORMAT, time.gmtime())
    rows = ''.join(
        '\t'.join((at, unit, rel(store, verdict), status, head)) + '\n'
        for unit in units
    )
    fd = os.open(path(store), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        # The size is read on the open descriptor, so two writers meeting a new file at once cannot both claim to write its header; the worst case
        # is a repeated header line, which `load` skips.
        text = (HEADER + '\n' if os.fstat(fd).st_size == 0 else '') + rows
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def load(store):
    """The rows of the ledger in append order, [] when there is none. A row whose field count differs from the header's is refused, naming the line."""
    try:
        lines = read_text(path(store)).splitlines()
    except OSError:
        return []
    rows = []
    for number, line in enumerate(lines, 1):
        if line == HEADER or not line:
            continue
        fields = line.split('\t')
        if len(fields) != FIELDS:
            raise LedgerError(
                f'{path(store)} line {number} has {len(fields)} fields, not {FIELDS}: {line!r}'
            )
        rows.append(Row(*fields))
    return rows


def has_rows(rows, store, verdict):
    """True when a ledger row names the verdict."""
    name = rel(store, verdict)
    return any(r.verdict == name for r in rows)


def voided_by(rows, store, unit, verdict):
    """The path of the verdict of a reject or invalid row of the unit that follows the verdict's last row, '' when none does; with no verdict named,
    of the newest such row. A verdict with no row is older than every row; an inconclusive row voids nothing."""
    name = rel(store, verdict) if verdict else None
    last = -1
    for i, r in enumerate(rows):
        if r.verdict == name:
            last = i
    for r in reversed(rows[last + 1 :]):
        if r.unit == unit and r.status in VOIDING:
            return full(store, r.verdict)
    return ''


def newest_for(rows, unit):
    """The newest row of the unit, or None."""
    for r in reversed(rows):
        if r.unit == unit:
            return r
    return None


def newest_settled(rows, unit):
    """The newest row of the unit that settles something, or None: an inconclusive verdict settles neither a reject nor an invalid one before it."""
    return newest_for([r for r in rows if r.status != 'inconclusive'], unit)


def seq_of(unit):
    """The ledger's name for a unit: its sequence number, the part of `NNN-slug` before the first hyphen."""
    return unit.split('-', 1)[0]


def recorded_at(at):
    """The epoch of a ledger `at` (UTC, whole seconds), None when it does not parse."""
    try:
        return calendar.timegm(time.strptime(at, AT_FORMAT))
    except (ValueError, OverflowError):
        return None


def verified_step_lines(store):
    """The `verified-step: NNN since hh:mm` lines of `status`: a unit whose newest ledger row is clean and has a `verified-step` event at or after
    that row's `at` (a tie, or an `at` that does not parse, reads open). `since` is the earliest open event; an event with no whole-number time is
    skipped. A reminder from recorded order only, no git: a verdict whose verifier started before the step closes the line though it never saw the
    step, and under Amp a step logs no event while the sidekick's ledger copy lacks the clean row; land-check decides. A ledger that cannot be read
    lists nothing."""
    try:
        rows = load(store)
    except LedgerError:
        return ''
    stepped = {}
    for line in events(store):
        event = parse_event(line)
        if event and event.kind == 'verified-step' and event.time is not None:
            stepped.setdefault(seq_of(event.unit), []).append(event.time)
    out = ''
    for unit, times in stepped.items():
        row = newest_for(rows, unit)
        if row is None or row.status != 'clean':
            continue
        recorded = recorded_at(row.at)
        open_ = [t for t in times if recorded is None or t >= recorded]
        if open_:
            since = time.strftime('%H:%M', time.localtime(min(open_)))
            out += f'verified-step: {unit} since {since}\n'
    return out
