"""A verifier's evidence, kept beside its verdict. The scratch is removed when the verification closes, and under Amp threads it never reaches the
master at all, so the files a verdict cites are copied into the store: `verdicts/<verdict stem>-evidence/`, with an index of every file seen."""

import hashlib
import os
from typing import NamedTuple

from pstack_core import gitstore, secrets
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


def credential(source, data):
    """The first credential-shaped finding in a file's lines as `(line, kind)`, or None. Every file is read as text with undecodable bytes replaced,
    binaries too, as the git store's publish scan reads it: a token in a binary would otherwise pass here and make the publish refuse the verdict."""
    text = data.decode('utf-8', errors='replace')
    found = secrets.scan([(source, text)])
    return (found[0].line, found[0].kind) if found else None


def rows_for(found, prefix):
    """A Row for every file seen, in order, within the per-file and total limits; `prefix` is the store-relative evidence directory. A file the
    git store keeps on one machine (a .pid, .tmp, .lock or .tgz name) or one with a credential-shaped line is listed as skipped, never copied:
    publishing either would fail the verdict's notify."""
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
        elif (rule := gitstore.classify(f'{prefix}/{item.dest}')) and (
            rule.kind == gitstore.LOCAL
        ):
            rows.append(
                skipped(item.source, info.st_size, f'stays home ({rule.label})')
            )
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
            if hit := credential(item.source, data):
                rows.append(
                    skipped(
                        item.source,
                        info.st_size,
                        f'credential-shaped line {hit[0]} ({hit[1]})',
                    )
                )
                continue
            total += len(data)
            dest = numbered(item.dest, taken)
            taken.add(dest)
            digest = hashlib.sha256(data).hexdigest()
            rows.append(
                Row(item.source, f'{prefix}/{dest}', len(data), digest, 'kept', data)
            )
    return rows


def write_atomically(path, data):
    """Writes data to a temporary name beside path and renames it over path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f'{os.path.dirname(path)}/.{os.path.basename(path)}.tmp'
    with open(temporary, 'wb') as f:
        f.write(data)
    os.replace(temporary, path)


def earlier_copy(store, row):
    """The row of a file whose destination already holds a copy: the store copy's size and sha256, noted when the source has changed since."""
    with open(f'{store}/{row.kept}', 'rb') as f:
        held = f.read()
    digest = hashlib.sha256(held).hexdigest()
    note = 'kept' if digest == row.digest else 'kept (earlier copy; source changed)'
    return row._replace(size=len(held), digest=digest, note=note)


def keep(store, verdict):
    """Copies the verification's evidence beside `verdict` and writes its index. Returns the store-relative paths it wrote (the index included),
    `[]` when there was nothing to copy or every file already has its copy. A packet has no evidence of its own."""
    if os.path.basename(verdict).endswith('-packet.md'):
        return []
    prefix = os.path.relpath(evidence_dir(store, verdict), store)
    rows = rows_for(seen(store), prefix)
    if not rows:
        return []
    written, described = [], []
    for row in rows:
        # The store's copy wins: a file already there stays as it is, even when its source changed, so a copy the verifier redacted in the store is
        # never overwritten by the next notify. The index describes the file the store holds.
        if row.data is None:
            described.append(row)
        elif os.path.exists(f'{store}/{row.kept}'):
            described.append(earlier_copy(store, row))
        else:
            write_atomically(f'{store}/{row.kept}', row.data)
            written.append(row.kept)
            described.append(row)
    rows = described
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
    kept = [r for r in rows if r[-1].startswith('kept')]
    kib = -(-sum(int(r[2]) for r in kept) // 1024)
    lines = [f'evidence: kept {len(kept)} files ({kib} KiB) in {where}/']
    if len(rows) > len(kept):
        lines.append(f'evidence: skipped {len(rows) - len(kept)} (see {INDEX})')
    return lines
