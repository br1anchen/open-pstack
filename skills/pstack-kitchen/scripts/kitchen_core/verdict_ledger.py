"""The verdict ledger: `<store>/verdicts.tsv`, one row per unit of each verdict the kitchen recorded, in the order it recorded them.

`verify` appends; nothing else does. The file's append order is the order of verdicts, so no reader infers it. This module imports nothing from
landing, verify or verify_wait."""

import os
import time
from typing import NamedTuple

from pstack_core.errors import PairError
from pstack_core.store import read_text

FILE = 'verdicts.tsv'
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
    """The verdict as the ledger names it: its path under the store (`verdicts/<file>`), so a store spelled another way (a symlink, a trailing slash, a
    relative path) still matches. A name that is not absolute is already relative."""
    if not os.path.isabs(verdict):
        return verdict
    return os.path.relpath(os.path.realpath(verdict), os.path.realpath(store))


def full(store, verdict):
    """The path of a ledger verdict under the store as the caller spells it."""
    return os.path.join(store, verdict)


def append(store, verdict, units, status, head):
    """One row per unit for the verdict, in one O_APPEND write; the header goes first when the file is new."""
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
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


def at_head(row, head):
    """Whether the row was made at head: one of the two names is a prefix of the other and both hold 7 or more characters."""
    a, b = row.head.lower(), head.lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))
