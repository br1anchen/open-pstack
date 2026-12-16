"""A unit's git position, as three things (plan 021, A1): the facts the store records (`RecordedUnit`), the target stack's commits and patch-ids
(`StackIndex`), and the answer for one against the other (`Inclusion`). `Verdict` reads a verdict file.

A failing git command is an empty answer and the function goes on; a git result is read for what it prints. A git stderr that is not dropped
(quiet) stays on stderr."""

import copy
import glob
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

from pstack_core import git
from pstack_core.errors import (
    BadLandingBase,
    BadRevision,
    HeadNotCarried,
    NoBrief,
    UnitNotCheckable,
    translate,
)
from pstack_core.review import range_floor, trunk_ref
from pstack_core.steplog import StepLog
from pstack_core.store import (
    events,
    expected_report,
    header_field,
    load,
    peek,
    read,
    read_text,
    text_at,
)
from pstack_core.variant import commit_of


def has_pair(store):
    """Whether the store has a pair.json."""
    return os.path.isfile(f'{store}/pair.json')


def repo_root(store):
    """`.git_root` of pair.json; a store with none is a MissingStore."""
    return read(store, 'git_root')


def recorded_head(store, unit):
    """A unit's recorded base: heads[unit], empty when there is none."""
    return text_at(peek(load(store), 'heads'), unit)


def is_ancestor(root, older, newer):
    """`git merge-base --is-ancestor older newer 2>/dev/null`: an empty or unknown name is not an ancestor."""
    return git.ok(root, 'merge-base', '--is-ancestor', older, newer)


def patch_id(root, commit, inverse=False, u0=False):
    """The patch-id of a commit's own change (or, inverse, of the diff from the commit to its parent: not `diff-tree -R`, which swaps the a/ and b/
    prefixes patch-id hashes). u0 is the same patch with no context lines, which a later edit near the change cannot alter."""
    args = [
        'diff-tree',
        '-p',
        '--binary',
        '--full-index',
        *(['-U0'] if u0 else []),
        commit,
        *([f'{commit}^'] if inverse else []),
    ]
    return first_field(git.run(root, *args).stdout)


def first_field(diff):
    """The patch-id (`git patch-id --stable`) of a diff, without trailing newlines."""
    out = git.run(None, 'patch-id', '--stable', stdin=diff).stdout
    return '\n'.join(line.split(' ')[0] for line in out.split('\n')).rstrip('\n')


def in_jj_workspace(root):
    """Whether root is inside a jj workspace: a `.jj` directory in it or above it."""
    path = os.path.abspath(root)
    while True:
        if os.path.isdir(f'{path}/.jj'):
            return True
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent


def follow_jj(root):
    """In a jj workspace whose .git is a linked worktree rather than a colocated repository (init links one in a workspace that has none), jj
    never moves git's HEAD: after a `jj commit` git still names the commit init saw. Moves HEAD and the index, never the files jj wrote, forward
    to the working copy's parent, so git's HEAD is the commit jj's working copy sits on."""
    if not (
        os.path.isdir(f'{root}/.jj') and os.path.isfile(f'{root}/.git')
    ) or not shutil.which('jj'):
        return
    parent = subprocess.run(
        ['jj', '-R', root, 'log', '--no-graph', '-r', '@-', '-T', 'commit_id ++ "\\n"'],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    # a merge working copy has several parents and names no one commit
    ids = parent.stdout.split() if parent.returncode == 0 else []
    head = git.out(root, 'rev-parse', 'HEAD')
    # only forward: a commit made with git in this worktree is ahead of jj, and moving HEAD back would undo it
    if len(ids) == 1 and head and ids[0] != head and is_ancestor(root, head, ids[0]):
        git.ok(root, 'reset', '-q', ids[0])


def named_commit(root, rev, flag):
    """The full sha of a revision named on the command line: a git revision, else in a jj workspace a jj revision (main@origin, a change id) that
    names exactly one commit. A BadRevision says which it is not."""
    found = commit_of(root, rev)
    if found is not None:
        return found
    if in_jj_workspace(root) and shutil.which('jj'):
        listed = subprocess.run(
            [
                'jj',
                '-R',
                root,
                'log',
                '--no-graph',
                '--ignore-working-copy',
                '-r',
                rev,
                '-T',
                'commit_id ++ "\\n"',
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        ids = listed.stdout.split() if listed.returncode == 0 else []
        if len(ids) > 1:
            raise BadRevision(f'{flag} {rev} names {len(ids)} commits in jj; name one')
        if ids and (found := commit_of(root, ids[0])) is not None:
            return found
    raise BadRevision(f'{flag} {rev} is not a commit')


def dispatch_head(store, brief):
    """The base recorded for the brief's unit; a heads that is not an object is damage."""
    name = os.path.basename(brief)
    return recorded_head(store, name[:-3] if name.endswith('.md') else name)


def unit_head(store, brief):
    """A unit's head: its report's head:, else its last recorded step; '' when neither names a commit."""
    root = repo_root(store)
    report = expected_report(store, brief)
    head = ''
    if os.path.isfile(report):
        head = commit_of(root, header_field(report, 'head')) or ''
    if not head:
        last = StepLog(store, brief).last()
        if last:
            head = commit_of(root, last.sha) or ''
    return head


def unit_brief(store, nnn):
    """The unit's brief path (the first by `ls`), or NoBrief."""
    found = sorted(glob.glob(f'{glob.escape(store)}/briefs/{glob.escape(nnn)}-*.md'))
    if not found:
        raise NoBrief(f'no brief for unit {nnn}')
    return found[0]


class RecordedUnit:
    """What the store records of a unit: its brief, the repo, and its head (`unit_head`). The dispatch head is read on each call: a `.heads` that is not an object
    is damage every time."""

    def __init__(self, store, brief):
        self.store = store
        self.brief = brief
        self.id = (
            os.path.basename(brief)[:-3]
            if brief.endswith('.md')
            else os.path.basename(brief)
        )
        self.root = repo_root(store)
        self.head = unit_head(store, brief)

    def base(self):
        """The head the unit was dispatched at ('' when none)."""
        return dispatch_head(self.store, self.brief)

    @property
    def status(self):
        return header_field(expected_report(self.store, self.brief), 'status')

    def at(self, head):
        """This unit judged at another head: a copy whose head is `head`."""
        moved = copy.copy(self)
        moved.head = head
        return moved


class StackIndex:
    """The commits of <base>..<head> (merges left out), oldest first, with each one's patch-id at the default context and with none. It reads git
    once, on first use, and caches only git's answers. A patch-id that two commits share belongs to the newer one."""

    def __init__(self, root, base, head):
        self.root, self.base, self.head = root, base, head
        self._loaded = False
        self.commits, self.position, self.id_of, self.id0_of, self.by_id = (
            [],
            {},
            {},
            {},
            {},
        )

    @classmethod
    def build(cls, root, base, head):
        return cls(root, base, head)

    def load(self):
        if self._loaded:
            return self
        self._loaded = True
        listed = git.run(
            self.root,
            'rev-list',
            '--reverse',
            '--no-merges',
            f'{self.base}..{self.head}',
        ).stdout
        for n, commit in enumerate(c for c in listed.split('\n') if c):
            ident = patch_id(self.root, commit)
            self.commits.append(commit)
            self.position[commit] = n
            self.id_of[commit] = ident
            self.id0_of[commit] = patch_id(self.root, commit, u0=True)
            if ident:
                self.by_id[ident] = commit
        return self


class Inclusion:
    """Where one unit stands against one stack. kind: 'direct' (its head is in the stack head and not in the base), 'ancestor' (its head is in the
    base: landed before it), 'rebased' (every commit matches by patch-id; sha is the stack commit carrying its tip), 'reverted' (they match, and by,
    a later stack commit, undoes them), 'merge' (its range holds a merge, which patch-ids do not cover) or 'missing'. reason is
    '', 'merge' or 'reverted'."""

    def __init__(self, kind, sha='', by='', reason=''):
        self.kind, self.sha, self.by, self.reason = kind, sha, by, reason

    @property
    def covered(self):
        return self.kind in ('direct', 'rebased')


def rebased_in(unit, index):
    """Whether the unit's commits were rebased into the stack. Every commit of the unit's range (its dispatch head to its head)
    has a patch-id among the stack's, and no stack commit after the one matching the unit's head reverts the unit: has, with no context lines, the
    patch-id of the inverse of the unit's net change or of one of its commits. A range that holds a merge is not matched; a unit with commits but
    no net change is covered by its patch-ids alone."""
    root, base, head = unit.root, unit.base(), unit.head
    if not base or not index.base:
        return Inclusion('missing')
    if not git.ok(root, 'rev-parse', '--verify', '--quiet', f'{base}^{{commit}}'):
        return Inclusion('missing')
    if any(
        git.run(root, 'rev-list', '--merges', f'{base}..{head}').stdout.split('\n')[:1]
    ):
        return Inclusion('merge', reason='merge')
    index.load()
    undo, tip_id, ids = set(), '', 0
    for commit in (
        c
        for c in git.run(
            root, 'rev-list', '--no-merges', f'{base}..{head}'
        ).stdout.split('\n')
        if c
    ):
        ident = patch_id(root, commit)
        if not ident:
            continue
        if not index.by_id.get(ident):
            return Inclusion('missing')
        ids += 1
        tip_id = tip_id or ident
        inverted = patch_id(root, commit, inverse=True, u0=True)
        if inverted:
            undo.add(inverted)
    if ids == 0:
        return Inclusion('missing')
    net = first_field(
        git.run(
            root, 'diff-tree', '-p', '--binary', '--full-index', '-U0', head, base
        ).stdout
    )
    if net:
        undo.add(net)
    sha = index.by_id[tip_id]
    for later in index.commits[index.position[sha] + 1 :]:
        if index.id0_of[later] and index.id0_of[later] in undo:
            return Inclusion('reverted', by=later, reason='reverted')
    return Inclusion('rebased', sha=sha)


def inclusion(unit, index):
    """Whether a unit is covered by a landing range: its head is in base..head, or its commits were rebased into it."""
    if not unit.head:
        return Inclusion('missing')
    if is_ancestor(unit.root, unit.head, index.head):
        return (
            Inclusion('ancestor')
            if is_ancestor(unit.root, unit.head, index.base)
            else Inclusion('direct')
        )
    return rebased_in(unit, index)


def stack_index(root, head, indexes=None):
    """The StackIndex of trunk's merge-base with head up to head; `indexes`, when given, keeps it by head for the caller's one pass."""
    if indexes is not None and (root, head) in indexes:
        return indexes[root, head]
    trunk = trunk_ref(root) or ''
    base = git.run(root, 'merge-base', trunk, head, quiet=True).stdout.rstrip('\n')
    index = StackIndex.build(root, base, head)
    if indexes is not None:
        indexes[root, head] = index
    return index


def carried(unit, head, indexes=None):
    """Whether the unit's head is in `head`: 'direct' when it is an ancestor, else what `rebased_in` says of the unit against head's stack."""
    if is_ancestor(unit.root, unit.head, head):
        return Inclusion('direct')
    return rebased_in(unit, stack_index(unit.root, head, indexes))


def heads_in(store, head, units):
    """unit_heads_in: every unit this verification names must be in the head it checks out, the last unit's. A unit is judged at its head, or for
    a covered unit with none, at its last recorded step; one with no usable head passes with a note. Notes go to stderr; a unit that is not in
    the head ends the command with exit 2."""
    last = units[-1]
    for unit in units:
        if unit == last:
            continue
        recorded = RecordedUnit(store, unit_brief(store, unit))
        uhead = recorded.head
        if not uhead:
            sys.stderr.write(
                f'note: unit {unit} has no usable head; its inclusion was not checked\n'
            )
            continue
        found = carried(recorded, head)
        if found.kind == 'direct':
            continue
        if found.kind == 'rebased':
            sys.stderr.write(
                f"note: unit {unit}'s head is not in {head[:9]}; its commits match by patch-id (rebased as {found.sha[:9]})\n"
            )
        elif found.reason == 'reverted':
            raise HeadNotCarried(
                f"unit {unit}'s commits match by patch-id but {found.by[:9]} reverts them in the checked-out head {head[:9]} (unit {last})"
            )
        else:
            raise HeadNotCarried(
                f"unit {unit}'s head {uhead[:9]} is not in the checked-out head {head[:9]} (unit {last}); name the unit that carries all the others last"
            )


@dataclass(frozen=True)
class Cover:
    """Whether a clean verdict still covers a unit: kind 'holds', 'stale' (`proved`, the head the verdict proved, is not where `recorded`, a head the
    store recorded for the unit afterwards, is) or 'unknown', whose `cause` is 'no range' (the verdict names no range head), 'range head unresolved'
    or 'unit head unresolved' (`unresolved` is the head this checkout does not have) or 'no brief' (`unresolved` is the unit). Kind 'rejected' is a
    unit whose newest verdict that names it rejects it (`reject` is that verdict's path), however clean an older one was."""

    kind: str
    proved: str = ''
    recorded: str = ''
    unresolved: str = ''
    cause: str = ''
    reject: str = ''

    @property
    def holds(self):
        return self.kind == 'holds'


def same_head(a, b):
    """Whether two names are one commit by their text: equal, or one the abbreviation of the other (7 or more characters)."""
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def report_time(store, brief):
    """The epoch of the first passing `finish` at the unit's report head, or None. `finish` writes a `finish-verify-pass` row (column 5 the brief's `NNN-slug`,
    column 6 the head's first 9 characters; `brief` is its path or that name) when the Verify commands pass at the report's `head:`, and refuses a head older
    than the last step, so the earliest row whose head is the report's head or its abbreviation (`same_head`) is when the report named this head. A repeat `notify` or a re-sent report
    adds rows later and moves nothing. The verifier proves that head, so a step recorded after this time is one it did not see. None when the report has no
    head, or no row names it (an older run, a report never finished at that head)."""
    name = os.path.basename(brief).removesuffix('.md')
    report = expected_report(store, brief)
    named = header_field(report, 'head') if os.path.isfile(report) else ''
    if not named:
        return None
    found = None
    for line in events(store):
        cols = line.split('\t')
        if (
            len(cols) >= 6
            and cols[3] == 'finish-verify-pass'
            and cols[4] == name
            and cols[5]
            and same_head(named, cols[5])
            and cols[1].isdigit()
        ):
            found = int(cols[1]) if found is None else min(found, int(cols[1]))
    return found


def recorded_heads(store, brief):
    """The heads the store recorded for a unit that a verdict has to hold, as named: its report's head:, always (the verifier's range head judges it),
    and its last step's sha when that step was recorded after the report named its head (`report_time`), whatever its shape. A step recorded before
    the report never counts: the report's head replaced it. A step with no epoch, or a unit with no passing finish at the report's head, counts."""
    report = expected_report(store, brief)
    named = header_field(report, 'head') if os.path.isfile(report) else ''
    heads = [named] if named else []
    last = StepLog(store, brief).last()
    if last and last.sha and last.sha not in heads:
        reported = report_time(store, brief)
        if last.epoch is None or reported is None or last.epoch > reported:
            heads.append(last.sha)
    return heads


def verdict_cover(store, seq, verdict, indexes=None):
    """The Cover of a clean verdict for unit seq: it holds while every head the store recorded for the unit is in the head the verdict proved (its
    range head), by ancestry or by patch-id as `heads_in` judges; a unit with no recorded head has nothing past the verdict."""
    try:
        brief = unit_brief(store, seq)
    except NoBrief:
        return Cover('unknown', unresolved=seq, cause='no brief')
    heads = recorded_heads(store, brief)
    if not heads:
        return Cover('holds')
    proved = verdict.refs()[1]
    if not proved:
        return Cover('unknown', cause='no range')
    if all(same_head(h, proved) for h in heads):
        return Cover('holds')
    root = repo_root(store)
    proved_commit = commit_of(root, proved)
    if not proved_commit:
        return Cover(
            'unknown', proved=proved, unresolved=proved, cause='range head unresolved'
        )
    unit = RecordedUnit(store, brief)
    for named in heads:
        commit = commit_of(root, named)
        if not commit:
            return Cover(
                'unknown',
                proved=proved_commit,
                unresolved=named,
                cause='unit head unresolved',
            )
        if carried(unit.at(commit), proved_commit, indexes).kind not in (
            'direct',
            'rebased',
        ):
            return Cover('stale', proved=proved_commit, recorded=commit)
    return Cover('holds')


# The outcomes a packet keeps when its verification closed with no verdict (verify_state.set_outcome).
CLOSED_WITHOUT_VERDICT = ('cancelled', 'stalled', 'missing', 'provider', 'start-failed')


def packet_of(verdict):
    return (verdict[:-3] if verdict.endswith('.md') else verdict) + '-packet.md'


def void_verdict(path):
    """Whether the verdict file was written after its verification closed without one: a cancelled, stalled or failed-over verifier that kept
    running. Such a verdict is void; nothing counts it, whatever its status."""
    return header_field(packet_of(path), 'verifier-outcome') in CLOSED_WITHOUT_VERDICT


def sidecar_start(path):
    """The start the kitchen wrote beside a verdict it wrote itself (`<verdict>-started`, a gates-mode verdict: it has no packet), '' when none. A
    verdict's own text is never read for it: the verifier writes that."""
    try:
        return read_text(path.removesuffix('.md') + '-started')
    except OSError:
        return ''


def packet_started(packet):
    """The `started:` value in the packet's header (the lines before its first `## ` heading, where the kitchen stamps it), '' when there is none: a
    `started:` line in the body, which carries the brief's and the plans' text, orders nothing."""
    try:
        header = read_text(packet).partition('\n## ')[0]
    except OSError:
        return ''
    for line in header.split('\n'):
        if line.startswith('started:'):
            return line[len('started:') :].lstrip(' \t\n\r\f\v')
    return ''


def started_at(text):
    """The epoch a `started:` header holds, or None when it is missing or not a whole number."""
    word = text.split(None, 1)[0] if text.strip() else ''
    return int(word) if word.isdigit() else None


class Verdict:
    """A verdict file: its status, the units it names, the range it was made over (the packet's, which the kitchen wrote, else the one the verifier
    copied into the verdict), when its verification started (`started`, from the packet the kitchen wrote, else, for a verdict with no packet file, the sidecar it wrote beside a gates-mode verdict; None when neither
    exists, and never from the verdict's own text) and whether it is a landing verdict. A malformed field is read lazily: `problem` says what is wrong, and nothing else
    looks at it."""

    def __init__(self, path, status, units, range_base, range_head, started=None):
        self.path, self.status, self.units = path, status, units
        self.range_base, self.range_head = range_base, range_head
        self.started = started

    @classmethod
    def parse(cls, path):
        packet = packet_of(path)
        # A verdict with a packet takes its order from the packet header or has none: the verifier is told the sidecar's path and could write it.
        started = (
            packet_started(packet) if os.path.exists(packet) else sidecar_start(path)
        )
        span = header_field(packet, 'range') or header_field(path, 'range')
        span = re.split(r'[ \t\n\v\f\r]', span, maxsplit=1)[0]
        return cls(
            path,
            header_field(path, 'status'),
            header_field(path, 'units'),
            span.split('..', 1)[0],
            span.rsplit('..', 1)[-1],
            started_at(started),
        )

    @property
    def landing(self):
        return self.units.startswith('landing')

    def refs(self):
        """`read -r base head <<<"<base> <head>"`: an empty base shifts the head into the first name."""
        parts = f'{self.range_base} {self.range_head}'.split(None, 1)
        return (parts[0] if parts else ''), (parts[1].strip() if len(parts) > 1 else '')

    @property
    def problem(self):
        """Empty when the verdict is well formed, else what is wrong."""
        if void_verdict(self.path):
            return 'void: its verification closed before this verdict was written'
        if self.status not in ('clean', 'reject', 'inconclusive'):
            return 'status is not clean, reject, or inconclusive'
        fences, evidence, fenced = 0, False, ''
        try:
            lines = read_text(self.path).split('\n')
        except OSError:
            return 'no command output under Evidence'
        for line in lines:
            # A heading inside a fence is command output, not the end of Evidence; ### subsections stay in it.
            marker = line.lstrip()[:3]
            if marker in ('```', '~~~') and fenced in ('', marker):
                fenced = '' if fenced else marker
                fences += evidence
                continue
            if fenced:
                continue
            if line.startswith('## Evidence'):
                evidence = True
            elif line.startswith('## '):
                evidence = False
        return '' if fences >= 2 else 'no command output under Evidence'


def trunk_merge_base(root, head):
    """The merge-base of the repo's trunk and head, or '' when trunk or the merge-base is unknown."""
    trunk = trunk_ref(root) or ''
    if not trunk:
        return ''
    merged = git.run(root, 'merge-base', trunk, head)
    return merged.stdout.rstrip('\n') if merged.returncode == 0 else ''


def landing_base(store, root, head, parent_override='', parent_label='', range_base=''):
    """Where a stack at head leaves trunk, or at the parent recorded in the store (the one `verify --landing --parent` recorded earlier, else the
    override of this call), while that parent is an ancestor of head. Prints the `landing base:` line and returns the revision; its refusals end
    the command. parent_override and parent_label are this call's `--parent` ('none' clears the recorded
    one); range_base is `--base`, which leaves the recorded parent unread."""
    parent, label = parent_override, parent_label
    if not parent and label != 'none':
        parent = read(store, 'landing.parent')
        label = read(store, 'landing.parent_ref')
    if parent and not range_base:
        found = commit_of(root, parent) or ''
        if found and found != head and is_ancestor(root, found, head):
            moved = '' if parent_override else trunk_merge_base(root, head)
            if moved and moved not in (found, head) and is_ancestor(root, found, moved):
                name = (trunk_ref(root) or '').removeprefix('refs/')
                sys.stdout.write(
                    f'landing base: recorded parent {label} ({found[:9]}) is behind {name}; using the merge-base of {name} and HEAD ({moved[:9]})\n'
                )
                return moved
            sys.stdout.write(f'landing base: recorded parent {label} ({found[:9]})\n')
            return found
        if parent_override:
            raise BadLandingBase(
                f'--parent {label} ({parent[:9]}) must be an ancestor of {head[:9]} and not the same commit; name where the stack starts'
            )
        sys.stdout.write(
            f'landing base: recorded parent {label} ({parent[:9]}) is no longer an ancestor of {head[:9]}; using the trunk merge-base\n'
        )
    trunk = trunk_ref(root) or ''
    if not trunk:
        raise BadLandingBase(
            "cannot tell this repo's trunk; pass --base <trunk ref or commit>"
        )
    merged = git.run(root, 'merge-base', trunk, head)
    base = merged.stdout.rstrip('\n')
    if merged.returncode != 0:
        raise BadLandingBase(f'no merge-base between {trunk} and HEAD; pass --base')
    name = trunk.removeprefix('refs/')
    if base == head:
        raise BadLandingBase(
            f'HEAD is already on {name}, so the landing range is empty; pass --base <where the stack starts>'
        )
    sys.stdout.write(f'landing base: merge-base of {name} and HEAD ({base[:9]})\n')
    return base


def brief_or_nothing(ctx, store, nnn):
    """The unit's brief: a missing brief says so on stderr and gives an empty path, and the command around it goes on."""
    try:
        return unit_brief(store, nnn)
    except NoBrief as e:
        sys.stdout.flush()
        sys.stderr.write(translate(e, ctx.prog)[0])
        return ''


def quiet_brief(store, nnn):
    """The unit's brief, or '' when there is none."""
    try:
        return unit_brief(store, nnn)
    except NoBrief:
        return ''


def oldest_base(store, briefs):
    """(dispatch head, unit) of the oldest unit by git ancestry, whatever order the units are named in: the head that is an ancestor of every other
    named head. A unit never dispatched ends the command when it is the first; later ones without a recorded base are left out. When no head is an
    ancestor of all the others, the first one the chosen head is not an ancestor of ends the command."""
    heads = [(unit, dispatch_head(store, brief)) for unit, brief in briefs.items()]
    if not heads[0][1]:
        raise UnitNotCheckable(f'unit {heads[0][0]} was never dispatched')
    heads = [(unit, base) for unit, base in heads if base]
    owner, oldest = heads[0]
    if len(heads) == 1:
        return oldest, owner
    root = repo_root(store)
    for unit, base in heads[1:]:
        if base != oldest and is_ancestor(root, base, oldest):
            owner, oldest = unit, base
    for unit, base in heads:
        if not is_ancestor(root, oldest, base):
            raise UnitNotCheckable(
                f'units {owner} and {unit} have no common order: pass --base REV'
            )
    return oldest, owner


def unit_range(ctx, store, units, covered=(), range_base=''):
    """(base, head) for the units from their dispatch heads and done reports: the base is the oldest unit's dispatch head, the head the last unit's
    report head. A unit named in covered needs no done report: a later
    fix unit carries it. A partial, blocked or failed unit can still be checked at the head its report names (a note says it is not done). The
    base moves up to where the unit's branch leaves trunk when trunk has replaced the recorded one (a note says so), unless range_base is given."""
    first, last = units[0], units[-1]
    brief_or_nothing(ctx, store, first)
    base, owner = oldest_base(
        store, {u: quiet_brief(store, u) for u in ([first] if range_base else units)}
    )
    for unit in units:
        if unit in covered:
            continue
        report = expected_report(store, brief_or_nothing(ctx, store, unit))
        if not os.path.isfile(report):
            raise UnitNotCheckable(f'unit {unit} has no report')
        status = header_field(report, 'status')
        if status == 'done':
            continue
        if status in ('partial', 'blocked', 'failed'):
            sys.stdout.flush()
            sys.stderr.write(
                f"note: unit {unit}'s report is {status}; checking the head it names\n"
            )
        elif status == '':
            raise UnitNotCheckable(f"unit {unit}'s report has no status:")
        else:
            raise UnitNotCheckable(
                f"unit {unit}'s report is {status}, not done, partial, blocked, or failed"
            )
    report = expected_report(store, brief_or_nothing(ctx, store, last))
    if not os.path.exists(report):
        sys.stdout.flush()
        sys.stderr.write(
            f'{ctx.prog}: cannot read {report}: No such file or directory\n'
        )
    head = header_field(report, 'head')
    if not head:
        raise UnitNotCheckable(f"unit {last}'s report has no head:")
    root = repo_root(store)
    resolved = commit_of(root, head)
    if resolved is None:
        raise UnitNotCheckable(f"unit {last}'s head is not a commit")
    head = resolved
    if range_base:
        base = named_commit(root, range_base, '--base')
    else:
        base, note = range_floor(root, base, head)
        if note:
            sys.stdout.flush()
            sys.stderr.write(f"note: unit {owner}'s {note}\n")
    return base, head
