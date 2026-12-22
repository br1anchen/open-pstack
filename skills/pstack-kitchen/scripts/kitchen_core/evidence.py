"""A verifier's evidence, kept beside its verdict. The scratch is removed when the verification closes, and under Amp threads it never reaches the
master at all, so the files a verdict cites are copied into the store: `verdicts/<verdict stem>-evidence/`, with an index of every file seen."""

import hashlib
import os
from typing import NamedTuple

from pstack_core.store import read

PER_FILE = 4 << 20
TOTAL = 8 << 20
INDEX = 'index.tsv'
HEADER = 'source\tkept\tbytes\tsha256\tnote'
VERIFIER_DIR = '.verifier'
ARTIFACTS = '.amp/in/artifacts'


class Seen(NamedTuple):
    """One file the verification left: where it was, and where in the evidence directory it goes (`artifacts/...` only when it is newer than
    `after`)."""

    source: str
    dest: str
    after: int | None


class Row(NamedTuple):
    """One line of index.tsv; `data` is what was read from a kept file."""

    source: str
    kept: str
    size: int
    digest: str
    note: str
    data: bytes | None


def evidence_dir(store, verdict):
    """The directory beside a verdict file that holds its evidence."""
    stem = os.path.basename(verdict).removesuffix('.md')
    return f'{store}/verdicts/{stem}-evidence'


def listing(root):
    """(path, path below root) of every entry under root, files and links alike, sorted. A directory that is a link, or a dot-directory, is one
    entry: it is never walked into."""
    found = []
    for top, dirs, names in os.walk(root):
        dirs.sort()
        walkable = []
        for d in dirs:
            if os.path.islink(os.path.join(top, d)) or d.startswith('.'):
                names.append(d)
            else:
                walkable.append(d)
        dirs[:] = walkable
        for name in sorted(names):
            path = os.path.join(top, name)
            found.append((path, os.path.relpath(path, root)))
    return found


def seen(store):
    """What a verification may leave: everything under the scratch's `.verifier/`, and what was saved under `.amp/in/artifacts/` of the scratch
    and of the repo since the verification started."""
    ident = read(store, 'verifying.scratch')
    if not ident:
        return []
    scratch = os.path.realpath(f'{store}/scratch/{ident}')
    started = int(read(store, 'verifying.started') or 0)
    found = []
    if os.path.isdir(f'{scratch}/{VERIFIER_DIR}'):
        found += [
            Seen(path, f'verifier/{rel}', None)
            for path, rel in listing(f'{scratch}/{VERIFIER_DIR}')
        ]
    for root in (scratch, read(store, 'git_root')):
        if root and os.path.isdir(f'{root}/{ARTIFACTS}'):
            found += [
                Seen(path, f'artifacts/{rel}', started)
                for path, rel in listing(f'{root}/{ARTIFACTS}')
            ]
    return found


def numbered(dest, taken):
    """dest, or dest with -2, -3 before its suffix, whichever is not taken yet."""
    stem, suffix = os.path.splitext(dest)
    candidate, n = dest, 1
    while candidate in taken:
        n += 1
        candidate = f'{stem}-{n}{suffix}'
    return candidate


def skipped(source, size, why):
    return Row(source, '-', size, '-', f'skipped: {why}', None)


def rows_for(found, prefix):
    """A Row for every file seen, in order, within the per-file and total limits; `prefix` is the store-relative evidence directory."""
    rows, taken, total = [], set(), 0
    for item in found:
        try:
            info = os.lstat(item.source)
        except OSError:
            continue
        if item.after is not None and info.st_mtime < item.after:
            continue
        below = item.dest.split('/', 1)[1].split('/')
        if os.path.islink(item.source):
            rows.append(skipped(item.source, info.st_size, 'symlink'))
        elif any(p.startswith('.') for p in below):
            rows.append(skipped(item.source, info.st_size, 'dotfile'))
        elif not os.path.isfile(item.source):
            continue
        elif info.st_size > PER_FILE:
            rows.append(skipped(item.source, info.st_size, 'over 4 MiB'))
        elif total + info.st_size > TOTAL:
            rows.append(skipped(item.source, info.st_size, 'over the 8 MiB total'))
        else:
            try:
                with open(item.source, 'rb') as f:
                    data = f.read()
            except OSError as e:
                rows.append(skipped(item.source, info.st_size, e.strerror))
                continue
            total += len(data)
            dest = numbered(item.dest, taken)
            taken.add(dest)
            digest = hashlib.sha256(data).hexdigest()
            rows.append(
                Row(item.source, f'{prefix}/{dest}', len(data), digest, 'kept', data)
            )
    return rows


def digest_of(path):
    """The sha256 of a file, or '' when it is not there."""
    try:
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ''


def write_atomically(path, data):
    """Writes data to a temporary name beside path and renames it over path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f'{os.path.dirname(path)}/.{os.path.basename(path)}.tmp'
    with open(temporary, 'wb') as f:
        f.write(data)
    os.replace(temporary, path)


def keep(store, verdict):
    """Copies the verification's evidence beside `verdict` and writes its index. Returns the store-relative paths it wrote (the index included),
    `[]` when there was nothing to copy or nothing differed from what an earlier call kept. A packet has no evidence of its own."""
    if os.path.basename(verdict).endswith('-packet.md'):
        return []
    prefix = os.path.relpath(evidence_dir(store, verdict), store)
    rows = rows_for(seen(store), prefix)
    if not rows:
        return []
    written = []
    for row in rows:
        if row.data is not None and digest_of(f'{store}/{row.kept}') != row.digest:
            write_atomically(f'{store}/{row.kept}', row.data)
            written.append(row.kept)
    lines = [HEADER] + [
        '\t'.join([r.source, r.kept, str(r.size), r.digest, r.note]) for r in rows
    ]
    index = ('\n'.join(lines) + '\n').encode()
    path = f'{store}/{prefix}/{INDEX}'
    try:
        with open(path, 'rb') as f:
            current = f.read()
    except OSError:
        current = None
    if current != index:
        write_atomically(path, index)
        written.append(f'{prefix}/{INDEX}')
    return written


def summary(store, verdict):
    """The lines that say what the evidence beside a verdict holds: how many files, how big, and how many were skipped. Empty when it holds
    nothing."""
    where = os.path.relpath(evidence_dir(store, verdict), store)
    try:
        with open(f'{store}/{where}/{INDEX}') as f:
            rows = [line.split('\t') for line in f.read().splitlines()[1:]]
    except OSError:
        return []
    kept = [r for r in rows if r[-1] == 'kept']
    kib = -(-sum(int(r[2]) for r in kept) // 1024)
    lines = [f'evidence: kept {len(kept)} files ({kib} KiB) in {where}/']
    if len(rows) > len(kept):
        lines.append(f'evidence: skipped {len(rows) - len(kept)} (see {INDEX})')
    return lines
