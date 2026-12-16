"""land-check and revise: whether the stack may land, and the brief that fixes a rejected verdict.

A failing read inside land-check is an empty answer and the check goes on."""

import fnmatch
import functools
import glob
import os
import re
import sys
import tempfile

from pstack_core import git
from pstack_core.errors import Die
from pstack_core.numbers import int_or_none
from pstack_core.review import trunk_ref
from pstack_core.steplog import StepLog
from pstack_core.store import (
    expected_report,
    field,
    header_field,
    new_from_template,
    pair_file,
    read_text,
)
from pstack_core.variant import commit_of

from . import kpy
from .units import (
    Cover,
    RecordedUnit,
    StackIndex,
    Verdict,
    dispatch_head,
    first_field,
    has_pair,
    inclusion,
    is_ancestor,
    packet_of,
    patch_id,
    recorded_heads,
    repo_root,
    unit_brief,
    unit_head,
    verdict_cover,
    void_verdict,
)


def out(text):
    sys.stdout.write(text)


def is_landing(brief):
    return (
        header_field(brief, 'playbook') in ('opening-a-pr', 'shipping')
        or header_field(brief, 'landing') == 'yes'
    )


def review_engine(store):
    """The kitchen's [review].engine, stderr dropped and any failure read as no engine."""
    return validated_engine(store)[1]


def validated_engine(store):
    """(ok, engine): the kitchen's [review].engine from `validate`; not ok when kitchen.py fails, which land-check says."""
    try:
        found = kpy.kitchen_py.validate(
            kpy.invocation(store) if has_pair(store) else kpy.kitchen_py.Invocation()
        )
    except kpy.KitchenError:
        return False, ''
    return True, found.review_engine


def cites_engine(review, engine):
    """Whether a review note cites a run of the required engine: `engine: <name> <run id or artifact path>`."""
    cited = header_field(review, 'engine')
    return cited.partition(' ')[0] == engine and ' ' in cited


def unit_adds_no_lines(store, brief):
    """Whether the unit's range only deletes: every changed path is deleted, or modified by removing lines only, with its mode unchanged. It reads
    `git diff --raw -z --no-renames` and `--numstat -z` from the merge-base of the dispatch head and the unit head, NUL-separated so a path is never
    quoted; a rename is a delete plus an add; a modified binary is a change; any failing git command refuses."""
    root = repo_root(store)
    base, head = dispatch_head(store, brief), unit_head(store, brief)
    if not base or not head:
        return False
    if not git.ok(root, 'rev-parse', '--verify', '--quiet', f'{base}^{{commit}}'):
        return False
    with tempfile.TemporaryFile() as names, tempfile.TemporaryFile() as nums:
        if not (
            git.ok(
                root,
                'diff',
                '--raw',
                '-z',
                '--no-renames',
                f'{base}...{head}',
                stdout=names,
            )
            and git.ok(
                root,
                'diff',
                '--numstat',
                '-z',
                '--no-renames',
                f'{base}...{head}',
                stdout=nums,
            )
        ):
            return False
        names.seek(0)
        nums.seek(0)
        raw, numstat = (
            names.read().decode('utf-8', 'replace'),
            nums.read().decode('utf-8', 'replace'),
        )
    ok, modified, counted = True, set(), set()
    parts = raw.split('\0')
    for i in range(0, len(parts) - 1, 2):
        record, path = parts[i], parts[i + 1]
        fields = record.lstrip(':').split(' ') + ['', '', '', '', '']
        old_mode, new_mode, status = fields[0], fields[1], fields[4]
        if status == 'D':
            continue
        if status == 'M':
            if old_mode != new_mode:
                ok = False
            modified.add(path)
        else:
            ok = False
    for record in numstat.split('\0'):
        if not record:
            continue
        added, _, rest = record.partition('\t')
        deleted, _, path = rest.partition('\t')
        if path not in modified:
            continue
        counted.add(path)
        if not (
            added.isdigit()
            and deleted.isdigit()
            and int(added) == 0
            and int(deleted) > 0
        ):
            ok = False
    return ok and modified <= counted


def unit_engine(brief, engine):
    """The engine a unit's review note must cite: the one classify stamped on its brief (`review-engine:`, `none` for none), so an engine named
    after the unit was dispatched does not reach back to it. A brief never stamped (classified before the stamp existed, or still holding the
    template's `set by kitchen.sh classify` text) is held to the kitchen's engine now."""
    stamped = header_field(brief, 'review-engine')
    if not stamped or ' ' in stamped:
        return engine
    return '' if stamped == 'none' else stamped


def engine_met(store, brief, review, engine):
    """(met, gap): the review cites a run of the engine, or says `engine: skipped (deletion-only, proof: ...)` over a range that only deletes."""
    if cites_engine(review, engine):
        return True, ''
    if re.fullmatch(
        r'skipped \(deletion-only, proof: .+\)', header_field(review, 'engine')
    ):
        if unit_adds_no_lines(store, brief):
            return True, ''
        return False, '; skipped is only for a deletion-only range'
    return False, ''


def manifest_warning(store, verified_base, current_base, head=''):
    """The warning line, or '' for none. When the stack was rebased off the base a landing was verified on, the dependency manifests
    (kitchen.toml escalate.manifests, matched by kitchen.py) that differ between that base and the current one. A verified base above the current
    one and in the head's history (a --base inside the stack) is the stack's own lower commits, not a moved trunk: no warning."""
    if not verified_base or not current_base or verified_base == current_base:
        return ''
    root = repo_root(store)
    if is_ancestor(root, current_base, verified_base) and is_ancestor(
        root, verified_base, head or 'HEAD'
    ):
        return ''
    listed = git.run(
        root,
        'diff',
        '--name-only',
        '-z',
        '--no-renames',
        verified_base,
        current_base,
        quiet=True,
    ).stdout
    try:
        files = ', '.join(
            kpy.kitchen_py.manifests(kpy.invocation(store, root), listed.split('\0'))
        )
    except kpy.KitchenError:
        files = ''
    return (
        f'warning: dependency manifests changed since the verified base: {files}\n'
        if files
        else ''
    )


def landing_field(store, key):
    """`field "$store" '.landing.<key> // empty'`."""
    return field(store, 'landing', key)


def current_landing_base(store, announce=True):
    """Where the stack at HEAD leaves trunk now (the recorded landing parent, else the merge-base with trunk), or nothing. A recorded parent that
    is no longer an ancestor is said on stderr, unless `announce` is false."""
    root = repo_root(store)
    head = git.run(root, 'rev-parse', 'HEAD', quiet=True).stdout.rstrip('\n')
    parent = landing_field(store, 'parent')
    if parent:
        pc = commit_of(root, parent) or ''
        if pc and pc != head and is_ancestor(root, pc, head):
            return pc
        if announce:
            sys.stdout.flush()
            sys.stderr.write(
                f'landing base: recorded parent {landing_field(store, "parent_ref")} ({parent[:9]}) is no longer an ancestor of '
                f'{head[:9]}; using the trunk merge-base\n'
            )
    trunk = trunk_ref(root)
    if not trunk:
        return ''
    found = git.run(root, 'merge-base', trunk, 'HEAD', quiet=True)
    return found.stdout.rstrip('\n') if found.returncode == 0 else ''


def landing_unmatched_note(
    store, seq, brief, uhead, landing_verdict, base, head, found
):
    """Why a unit outside a clean landing verdict's range could not be matched by patch-id, as one land-check note line."""
    root = repo_root(store)
    ubase = dispatch_head(store, brief)
    if base and is_ancestor(root, uhead, base):
        note = f'unit {seq} landed before the base of landing verdict {landing_verdict}; verify it on its own'
    elif found.reason == 'merge':
        note = f"unit {seq}'s range holds a merge commit, so patch-ids do not cover it; verify --landing covers it"
    elif found.reason == 'reverted':
        note = f"unit {seq}'s commits match by patch-id but {found.by[:9]} reverts them"
    elif not base:
        note = f'landing verdict {landing_verdict} has no base that resolves; unit {seq} cannot be matched by patch-id; verify --landing covers it'
    elif ubase and is_ancestor(root, head, ubase):
        note = f'unit {seq} is newer than landing verdict {landing_verdict}; verify --landing again'
    else:
        note = f"unit {seq}'s head is not in the stack and its commits do not match by patch-id (squashed?); verify --landing covers it"
    return f'land-check: note: {note}\n'


def latest_landing_verdict(store):
    """The newest landing verdict file in the store that is not void (its number as `[ -le ]` compares it), or ''."""
    best, found = 0, ''
    for f in sorted(glob.glob(f'{glob.escape(store)}/verdicts/landing-v[0-9]*.md')):
        if not os.path.exists(f) or f.endswith('-packet.md') or void_verdict(f):
            continue
        number = f.rpartition('-v')[2]
        number = number[:-3] if number.endswith('.md') else number
        n = int_or_none(number)
        if n is None or best is None or n > best:
            best, found = n, f
    return found


def landing_verdicts(store):
    """Every landing verdict file in the store that is not void, newest first: the numbered ones, highest number first."""
    numbered = []
    for f in glob.glob(f'{glob.escape(store)}/verdicts/landing-v[0-9]*.md'):
        number = f.rpartition('-v')[2]
        n = int_or_none(number[:-3] if number.endswith('.md') else number)
        if (
            n is not None
            and os.path.exists(f)
            and not f.endswith('-packet.md')
            and not void_verdict(f)
        ):
            numbered.append((n, f))
    return [f for n, f in sorted(numbered, reverse=True)]


class LandingRange:
    """A clean landing verdict whose range resolves, with the stack it names built on first use."""

    def __init__(self, path, root, base, head):
        self.path, self.root, self.base, self.head = path, root, base, head
        self._index = None

    @property
    def index(self):
        if self._index is None:
            self._index = StackIndex.build(self.root, self.base, self.head)
        return self._index


def accepted_units(store):
    """(review, seq, brief) for each accepted review of a unit that commits and is not a landing brief, in glob order."""
    for review in sorted(
        glob.glob(f'{glob.escape(store)}/reviews/[0-9][0-9][0-9]-*.md')
    ):
        if not os.path.exists(review) or header_field(review, 'verdict') != 'accept':
            continue
        seq = os.path.basename(review)[:3]
        briefs = sorted(glob.glob(f'{glob.escape(store)}/briefs/{seq}-*.md'))
        brief = briefs[0] if briefs else ''
        if not brief or header_field(brief, 'commit')[:3] != 'yes' or is_landing(brief):
            continue
        yield review, seq, brief


def verdict_series(path):
    """(prefix, k) of a verdict file named `<NNN>-<slug>-v<k>.md`, or None when its name has no numeric `-v<k>` end."""
    stem = os.path.basename(path).removesuffix('.md')
    prefix, sep, number = stem.rpartition('-v')
    return (prefix, int(number)) if sep and prefix and number.isdigit() else None


def same_head(a, b):
    """Whether two verdicts were made at one commit: their range heads are hex names of 7 or more digits, one a prefix of the other."""
    x, y = a.range_head.lower(), b.range_head.lower()
    return (
        min(len(x), len(y)) >= 7
        and re.fullmatch(r'[0-9a-f]+', x) is not None
        and re.fullmatch(r'[0-9a-f]+', y) is not None
        and (x.startswith(y) or y.startswith(x))
    )


def reject_stands(newest_reject, verdict):
    """Whether the newest reject naming a unit (a Verdict, or None) is newer than a clean verdict of it. By when each verification started (the packet's
    `started:`), the reject wins a tie. A reject at the same head as a gates-mode clean verdict (no packet) stands whatever the dates: the gates proof is not a fresh look at the commit the verifier rejected. A reject with no start (written before starts were stamped) is older than a clean verdict that has one; a clean
    verdict with no start loses to a reject that has one. With neither started, version order decides when both files share one `<NNN>-<slug>-v<k>`
    prefix (the higher k is newer); under different prefixes the reject stands, which fails closed."""
    if newest_reject is None:
        return False
    if same_head(newest_reject, verdict) and not os.path.exists(
        packet_of(verdict.path)
    ):
        return True
    if newest_reject.started is not None:
        return verdict.started is None or newest_reject.started >= verdict.started
    if verdict.started is not None:
        return False
    rejected, cleaned = verdict_series(newest_reject.path), verdict_series(verdict.path)
    if rejected and cleaned and rejected[0] == cleaned[0]:
        return rejected[1] > cleaned[1]
    return True


def reject_order(reject):
    """Sort key of a reject: its start (none first), then its numeric `-v<k>`, then its name."""
    series = verdict_series(reject.path)
    return (
        -1 if reject.started is None else reject.started,
        series[1] if series else -1,
        reject.path,
    )


def standing_reject(rejects, verdict):
    """The newest of the rejects that stand over a clean verdict (`reject_stands`), or None."""
    standing = [r for r in rejects if reject_stands(r, verdict)]
    return max(standing, key=reject_order) if standing else None


def passed_over_reject_note(store, seq, clean_path):
    """land-check's note lines, one for each unstarted reject naming the unit that is passed over for the clean verdict that covers it, else ''."""
    clean, rejects = unit_verdicts(store, seq)
    covering = [parsed for parsed in clean if parsed.path == clean_path]
    if not covering:
        return ''
    return ''.join(
        f'land-check: note: unit {seq}: reject {r.path} has no start and was passed over for {clean_path}; read it\n'
        for r in rejects
        if r.started is None and not reject_stands(r, covering[0])
    )


def loose_reject(status):
    """Whether a status line reads as a reject: it starts, case-insensitively and stripped, with `reject` or `rejected` as a whole word (`Reject`,
    `reject\\r`, `rejected`, `reject: tests fail`, `reject.`, `rejected-ish`); `rejection` is not one. Fail closed."""
    return re.match(r'reject(ed)?\b', status.strip(), re.IGNORECASE) is not None


def unit_verdicts(store, seq):
    """([clean Verdicts], [reject Verdicts]) of the verdicts whose units: line names the unit, in file order. A reject counts when it is not void
    and its status reads as a reject (`loose_reject`), malformed or not; an inconclusive verdict counts for nothing. A clean verdict is checked against every reject."""
    pattern = re.compile(rf'^units:(.* )?{seq}( |$)')
    clean, rejects = [], []
    for f in sorted(glob.glob(f'{glob.escape(store)}/verdicts/*-v[0-9]*.md')):
        if not os.path.exists(f) or f.endswith('-packet.md'):
            continue
        try:
            named = any(pattern.search(line) for line in read_text(f).splitlines())
        except OSError:
            named = False
        if named:
            parsed = Verdict.parse(f)
            if parsed.status == 'clean' and not parsed.problem:
                clean.append(parsed)
            elif loose_reject(parsed.status) and not void_verdict(f):
                rejects.append(parsed)
    return clean, rejects


def clean_cover(store, seq, indexes=None):
    """(path, Cover) of the newest well-formed clean, non-packet verdict whose units: line names the unit and whose cover holds, among the clean
    verdicts no reject of the unit stands over (`reject_stands`, checked against every reject); with none that holds, the newest clean one and its
    stale or unknown Cover; with clean verdicts that a standing reject voided all, ('', Cover('rejected', reject=<the newest reject's path>)); ('',
    Cover('none')) when no clean verdict names the unit (`unit_verdicts` says which verdicts count)."""
    clean, rejects = unit_verdicts(store, seq)
    standing = [parsed for parsed in clean if standing_reject(rejects, parsed) is None]
    newest = ('', Cover('none'))
    for parsed in reversed(standing):
        cover = verdict_cover(store, seq, parsed, indexes)
        if cover.holds:
            return parsed.path, cover
        if not newest[0]:
            newest = (parsed.path, cover)
    if rejects and clean and not standing:
        return '', Cover('rejected', reject=max(rejects, key=reject_order).path)
    return newest


def clean_verdict_for(store, seq, indexes=None):
    """The path of the newest clean verdict that names the unit and still covers it (`clean_cover`), '' when none does."""
    path, cover = clean_cover(store, seq, indexes)
    return path if cover.holds else ''


def clean_landing_ranges(store, root, verdict, landing_verdict, say):
    """A LandingRange for each clean landing verdict whose head resolves, in the order landing_verdicts gives them. The newest verdict's own unresolvable head is said."""
    ranges = []
    for path in landing_verdicts(store):
        found = verdict if path == landing_verdict else Verdict.parse(path)
        if found.status != 'clean' or found.problem:
            continue
        base_rev, head_rev = (commit_of(root, ref) or '' for ref in found.refs())
        if head_rev:
            ranges.append(LandingRange(path, root, base_rev, head_rev))
        elif path == landing_verdict:
            say(
                f'land-check: note: landing verdict {path} range head does not resolve; no unit is covered by it\n'
            )
    return ranges


FIX_LINKS = 5


def context_values(text, key):
    """The values of a brief's `- key: value` lines under its Context heading."""
    return re.findall(rf'(?m)^- {key}: (.+)$', section(text, 'Context'))


def fix_covers(store):
    """{unit: the fix briefs that cover it}, from the Context lines `revise` writes and no others. A fix brief names the rejected verdict it was drafted
    from (`- verdict:`). A unit's own fix names the unit whose acceptance it carries (`- original brief:`), which the verdict must name; a landing fix
    lists the units it carries (`- unit brief:`), and its verdict must be a landing verdict. Either verdict must have rejected. A brief missing its
    lines, or whose verdict is gone, covers nothing."""
    covers = {}
    for brief in sorted(glob.glob(f'{glob.escape(store)}/briefs/[0-9][0-9][0-9]-*.md')):
        try:
            text = read_text(brief)
        except OSError:
            continue
        verdicts = context_values(text, 'verdict')
        own = context_values(text, 'original brief')
        listed = context_values(text, 'unit brief')
        if not verdicts or bool(own) == bool(listed):
            continue
        verdict = verdicts[0]
        rejected = Verdict.parse(verdict)
        if rejected.status != 'reject' or rejected.problem:
            continue
        units = rejected.units
        if own:
            carried = [os.path.basename(own[0])[:3]]
            carried = [u for u in carried if u in re.findall(r'[0-9]{3}', units)]
        elif units.startswith('landing'):
            carried = [os.path.basename(path)[:3] for path in listed]
        else:
            carried = []
        fix = os.path.basename(brief)[:3]
        for unit in carried:
            if unit != fix and re.fullmatch(r'[0-9]{3}', unit):
                covers.setdefault(unit, []).append(fix)
    return covers


def verified_fix(store, seq, covers, links=1, seen=(), indexes=None):
    """The seq of the fix with the clean verdict that covers unit seq, directly or through fixes of fixes within FIX_LINKS links. The verdict must
    still cover the fix, and every unit on the way to it (the rejected unit and each fix between) must be in the head it proved. A cycle, a chain
    longer than that and a last fix with no such verdict give ''."""
    seen = (*seen, seq)
    for fix in covers.get(seq, ()):
        if fix in seen:
            continue
        path = clean_verdict_for(store, fix, indexes)
        if path and all(
            verdict_cover(store, unit, Verdict.parse(path), indexes).holds
            for unit in seen
        ):
            return fix
        if links < FIX_LINKS:
            deeper = verified_fix(store, fix, covers, links + 1, seen, indexes)
            if deeper:
                return deeper
    return ''


def commit_tree(root, rev):
    """The tree of a commit, '' when it names none."""
    return git.run(
        root, 'rev-parse', '--verify', '--quiet', f'{rev}^{{tree}}'
    ).stdout.rstrip('\n')


def landing_range_covering(store, seq, brief, ranges, landing_verdict, say):
    """The path of the first clean landing verdict whose range holds the unit and every head the store recorded for it, or '' with the note for a
    unit the newest one does not match."""
    unit = RecordedUnit(store, brief)
    if not unit.head:
        return ''
    root = unit.root
    later = []
    for named in recorded_heads(store, brief):
        commit = commit_of(root, named)
        if not commit:
            return ''
        if commit != unit.head:
            later.append(unit.at(commit))

    def holds_later(held):
        return all(
            inclusion(moved, held.index).covered
            or commit_tree(root, moved.head) == commit_tree(root, held.head)
            for moved in later
        )

    newest = None
    for held in ranges:
        found = inclusion(unit, held.index)
        newest = newest or found
        if found.covered and holds_later(held):
            if found.sha:
                say(
                    f'covered: unit {seq} (rebased as {found.sha[:9]}) by the clean landing verdict {held.path}\n'
                )
            else:
                say(f'covered: unit {seq} by the clean landing verdict {held.path}\n')
            return held.path
    # A history rewritten after the unit (a squash, a dropped pair of commits) leaves its tree under a sha it does not know; only the range head's
    # tree was verified, so only that one covers it.
    tree = commit_tree(unit.root, unit.head)
    for held in ranges:
        if tree and tree == commit_tree(unit.root, held.head) and holds_later(held):
            say(
                f"covered: unit {seq} (its head's tree is the landing head {held.head[:9]}'s, rewritten) by the clean landing verdict {held.path}\n"
            )
            return held.path
    if ranges[0].path == landing_verdict:
        say(
            landing_unmatched_note(
                store,
                seq,
                brief,
                unit.head,
                landing_verdict,
                ranges[0].base,
                ranges[0].head,
                newest,
            )
        )
    return ''


def landed_as(root, base, head):
    """(how, trunk) when trunk carries the landing verdict's range base..head under other shas: how is 'rebased' when every commit's patch-id is
    among the commits trunk added since the two forked, 'squashed' when one of those carries the range's whole change. A stack rebased onto a newer
    trunk but not merged is not landed: HEAD alone proves nothing. ('', '') otherwise."""
    trunk = trunk_ref(root) or ''
    if not base or not trunk:
        return '', ''
    forked = git.run(root, 'merge-base', head, trunk, quiet=True).stdout.rstrip('\n')
    if not forked:
        return '', ''
    index = StackIndex.build(root, forked, trunk).load()
    ours = [
        c
        for c in git.run(
            root, 'rev-list', '--no-merges', f'{base}..{head}'
        ).stdout.split('\n')
        if c
    ]
    if ours and all(index.by_id.get(patch_id(root, c)) for c in ours):
        return 'rebased', trunk
    net = first_field(
        git.run(root, 'diff-tree', '-p', '--binary', '--full-index', base, head).stdout
    )
    if net and index.by_id.get(net):
        return 'squashed', trunk
    return '', ''


def say_landing_verification(
    store, root, verdict, landing_verdict, verdict_base_rev, verdict_head_rev, say
):
    """The `landing verification:` lines. A landing verification is reported, not required."""
    if landing_verdict:
        say(manifest_warning(store, verdict_base_rev, current_landing_base(store)))
        if verdict.problem:
            say(
                f'landing verification: invalid ({verdict.problem}) ({landing_verdict})\n'
            )
        else:
            say(f'landing verification: {verdict.status} ({landing_verdict})\n')
        if verdict_head_rev:
            if is_ancestor(root, verdict_head_rev, 'HEAD'):
                counted = git.run(
                    root, 'rev-list', '--count', f'{verdict_head_rev}..HEAD', quiet=True
                ).stdout.rstrip('\n')
                behind = counted or '0'
                try:
                    behind_n = int(behind)
                except ValueError:
                    behind_n = 0
                if behind_n != 0:
                    say(
                        f'landing verdict {landing_verdict} at {verdict_head_rev[:9]}, {behind} commit{"" if behind_n == 1 else "s"} behind HEAD\n'
                    )
            elif (landed := landed_as(root, verdict_base_rev, verdict_head_rev))[0]:
                say(
                    f'landing verdict {landing_verdict} at {verdict_head_rev[:9]}, landed ({landed[0]}): {landed[1]} carries its commits under other shas\n'
                )
            else:
                say(
                    f"landing verdict {landing_verdict} at {verdict_head_rev[:9]}, not in HEAD's history (rebased or another branch); verify --landing "
                    'again\n'
                )
    else:
        say(
            f'landing verification: none; kitchen.sh verify {store} --landing proves the stack tip with a fresh verifier\n'
        )


def packet_lists_unit(verdict_path, seq):
    """Whether the packet of a landing verdict names the unit among the stack it was asked to prove (its `### Unit <seq>` goal): the one thing that
    says a landing range held the unit once its head no longer resolves."""
    packet = (
        verdict_path[:-3] if verdict_path.endswith('.md') else verdict_path
    ) + '-packet.md'
    try:
        return re.search(rf'^### Unit {seq} ', read_text(packet), re.M) is not None
    except OSError:
        return False


def missing_evidence(store, root, brief):
    """(which, sha) of the first thing a unit's proof rests on that no longer resolves in this checkout, None when all of it does: the head its
    report or last step names, the base it was dispatched at, or the head of a clean landing verdict whose packet lists the unit (which covers a
    unit by its range; a landing verdict that never held the unit is not blamed for it)."""
    unit = RecordedUnit(store, brief)
    if not unit.head:
        report = expected_report(store, brief)
        last = StepLog(store, brief).last()
        named = (header_field(report, 'head') if os.path.isfile(report) else '') or (
            last.sha if last else ''
        )
        if named:
            return 'unit head', named
    for named in recorded_heads(store, brief):
        if not commit_of(root, named):
            return 'unit head', named
    base = unit.base()
    if base and not commit_of(root, base):
        return 'dispatch base', base
    seq = os.path.basename(brief)[:3]
    for path in landing_verdicts(store):
        found = Verdict.parse(path)
        if found.status == 'clean' and not found.problem:
            head = found.refs()[1]
            if head and not commit_of(root, head) and packet_lists_unit(path, seq):
                return 'landing verdict head', head
    return None


def carries_change(root, lost, other):
    """Whether the head of unit `other` holds the change of the unit `lost` (both RecordedUnit): `lost`'s head is in it, or its commits were rebased
    into the stack that ends at it. A lost unit whose head is gone is carried by nothing that can be shown."""
    trunk = trunk_ref(root) or ''
    base = (
        git.run(root, 'merge-base', trunk, other.head, quiet=True).stdout.rstrip('\n')
        if trunk
        else ''
    )
    return inclusion(lost, StackIndex.build(root, base, other.head)).kind in (
        'direct',
        'ancestor',
        'rebased',
    )


def recovery_command(store, root, seq):
    """(the verify command that proves unit `seq` again, whether a unit carries it): the newest other accepted unit whose head resolves and holds
    the change of `seq` (carries_change), on that unit's dispatch base when that resolves. With none, what cannot be filled in is left as
    <current-unit> or <live-base>."""
    units = {
        other: RecordedUnit(store, brief) for _, other, brief in accepted_units(store)
    }
    lost = units.get(seq)
    live = {
        other: unit
        for other, unit in units.items()
        if other != seq and unit.head and lost and carries_change(root, lost, unit)
    }
    current, base = '<current-unit>', '<live-base>'
    if live:
        current = max(live)
        if live[current].base() and commit_of(root, live[current].base()):
            base = live[current].base()
    return f'kitchen.sh verify {store} {current} --covers {seq} --base {base}', bool(
        live
    )


def unverified_line(store, root, seq, brief, cover, path):
    """The problem line for a unit nothing covers: that its clean verdict is stale (the unit moved after it) or says nothing of a head (no range, no
    brief), what evidence of it is gone and how to prove it again, else that it has no clean verdict. `cover` is the Cover of the unit's newest clean
    verdict (`Cover('none')` when it has none) and `path` that verdict's file (both always given, so no line names an empty verdict)."""
    unknown = cover.kind == 'unknown'
    if cover.kind == 'rejected':
        return f'unverified: unit {seq}: its newest verdict {cover.reject} rejects it (kitchen.sh revise {store} {cover.reject}); an older clean verdict does not outweigh it\n'
    if unknown and cover.cause == 'no range':
        return (
            f'unverified: unit {seq}: clean verdict {path} has no range: line, so it proves no head '
            f'(kitchen.sh verify {store} {seq}, or verify --landing)\n'
        )
    if unknown and cover.cause == 'no brief':
        return f'unverified: unit {seq} has no brief under {store}/briefs, so no verdict can cover it\n'
    gone = missing_evidence(store, root, brief)
    if cover.kind == 'stale' and not gone:
        return (
            f'unverified: unit {seq}: clean verdict {path} proved {cover.proved[:9]}; unit head {cover.recorded[:9]} was recorded after it '
            f'(kitchen.sh verify {store} {seq}, or verify --landing)\n'
        )
    if gone is None and unknown:
        gone = (
            'verdict range head'
            if cover.cause == 'range head unresolved'
            else 'unit head',
            cover.unresolved,
        )
    if not gone:
        return f'unverified: unit {seq} has no clean verdict (kitchen.sh verify {store} {seq})\n'
    command, carried = recovery_command(store, root, seq)
    again = (
        f'prove its Acceptance again with {command}'
        if carried
        else f"no other accepted unit's head can be shown to carry its change; prove its Acceptance again with a unit that does: {command}"
    )
    restore = 'restore it from the bundle that carried it' + (
        ', or ' if carried else '; '
    )
    return f'unverified: unit {seq}: its evidence is missing ({gone[0]}: {gone[1]}); {restore}{again}\n'


def formal_pass(store, say):
    """The formal pass of land-check: one `formal: <id> pass ...` line per property the stack touched, `warn:` lines, and the problem lines (kitchen.py
    `formal_landing`, which reads the result files at HEAD and runs nothing). A repo with no formal manifest says nothing, and neither does a store with no pair.json."""
    if not os.path.isfile(os.path.join(store, 'pair.json')):
        return []
    root = repo_root(store)
    head = git.run(root, 'rev-parse', 'HEAD', quiet=True).stdout.rstrip('\n')
    if not head:
        return []
    base = current_landing_base(store, announce=False)
    try:
        found = kpy.kitchen_py.formal_landing(kpy.invocation(store, root), base, head)
    except kpy.KitchenError as e:
        text = str(e)
        found = {
            'lines': [],
            'warnings': [],
            'problems': [text if text.startswith('formal') else f'formal: {text}'],
        }
    for line in found['lines']:
        say(f'{line}\n')
    for warning in found['warnings']:
        say(f'warn: {warning}\n')
    problems = [f'{problem}\n' for problem in found['problems']]
    for problem in problems:
        say(problem)
    return problems


def land_check(store, say=out):
    """Says what it finds line by line and returns the problem lines, none when the stack may land. A unit with no clean verdict of its own is
    covered by the newest clean landing verdict whose range holds it (head contained, or rebased by patch-id with no revert after); the newest landing
    verdict still decides the `landing verification:` line, the manifest warning and the note for a unit nothing holds. Each accepted unit's review note
    cites a run of the engine its brief was classified under (`unit_engine`): `engine: <name> <run id or artifact path>`."""
    problems = []
    ok, engine = validated_engine(store)
    if not ok:
        problem = 'kitchen: validate fails (kitchen.py validate shows why)\n'
        say(problem)
        return [problem]
    root = ''
    landing_verdict = latest_landing_verdict(store)
    verdict_base_rev = verdict_head_rev = ''
    verdict = None
    ranges = []
    if landing_verdict:
        root = repo_root(store)
        verdict = Verdict.parse(landing_verdict)
        verdict_base_rev, verdict_head_rev = (
            commit_of(root, ref) or '' for ref in verdict.refs()
        )
        ranges = clean_landing_ranges(store, root, verdict, landing_verdict, say)
    fixes = fix_covers(store)
    indexes = {}
    for review, seq, brief in accepted_units(store):
        required = unit_engine(brief, engine)
        if required:
            met, gap = engine_met(store, brief, review, required)
            if not met:
                problems.append(
                    f'unreviewed: unit {seq} cites no {required} run; review its range with {required} and add "engine: {required} <run id or artifact path>" '
                    f'to {review}{gap}\n'
                )
                say(problems[-1])
        security = header_field(brief, 'review-security')
        if security not in ('', 'none') and not header_field(review, 'security'):
            say(
                f'warning: unit {seq} touches {security}; {review} has no "security:" line saying how its change was reviewed for security\n'
            )
        verdict_path, cover = clean_cover(store, seq, indexes)
        covering = verdict_path if cover.holds else ''
        if covering:
            note = passed_over_reject_note(store, seq, covering)
            if note:
                say(note)
        if not covering and ranges:
            # A landing verdict a standing reject of the unit is newer than covers nothing.
            rejects = unit_verdicts(store, seq)[1]
            holding = [
                r
                for r in ranges
                if standing_reject(rejects, Verdict.parse(r.path)) is None
            ]
            if holding:
                covering = landing_range_covering(
                    store, seq, brief, holding, landing_verdict, say
                )
            elif cover.kind != 'rejected':
                cover = Cover('rejected', reject=max(rejects, key=reject_order).path)
        if not covering:
            fix = verified_fix(store, seq, fixes, indexes=indexes)
            if fix:
                say(f'covered: unit {seq} by its verified fix, unit {fix}\n')
                covering = fix
        if not covering:
            problems.append(
                unverified_line(
                    store, repo_root(store), seq, brief, cover, verdict_path
                )
            )
            say(problems[-1])
    say_landing_verification(
        store, root, verdict, landing_verdict, verdict_base_rev, verdict_head_rev, say
    )
    problems += formal_pass(store, say)
    if problems:
        return problems
    say(f'land-check: pass (review engine: {engine or "none"})\n')
    return problems


def land_check_problems(store):
    """land_check's problem lines with nothing said."""
    return land_check(store, lambda text: None)


def land_check_command(ctx, args):
    if len(args) != 1:
        raise Die('usage: kitchen.sh land-check <store>')
    pair_file(args[0])
    return 2 if land_check(args[0]) else 0


@functools.cache
def playbooks():
    """playbooks.py, loaded once: its brief-section readers skip a `## ` line inside a code fence."""
    return kpy.kitchen_py.playbooks_module()


def section(text, name):
    return playbooks().brief_section(text, name)


def header(text, key):
    m = re.search(rf'^{key}: (.*)$', text, re.M)
    return m.group(1) if m else ''


def union(lines):
    return list(dict.fromkeys(lines))


def entry_path(entry):
    return entry[2:].split(' — ', 1)[0].strip()


def scope(texts):
    may, mustnot = [], []
    for t in texts:
        cur = None
        for line in section(t, 'Scope').splitlines():
            if line.startswith('may write:'):
                cur = may
            elif line.startswith('must not write:'):
                cur = mustnot
            elif cur is not None and line.startswith('- '):
                cur.append(line)
    may = union(may)
    paths = [entry_path(m) for m in may]
    mustnot = [
        m
        for m in union(mustnot)
        if not any(fnmatch.fnmatchcase(p, entry_path(m)) for p in paths)
    ]
    return (
        '\nmay write:\n'
        + '\n'.join(may)
        + '\n\nmust not write:\n'
        + '\n'.join(mustnot or ['- none'])
        + '\n\n'
    )


def lines(texts, name):
    body = union(
        l for t in texts for l in section(t, name).strip('\n').splitlines() if l.strip()
    )
    return '\n' + '\n'.join(body) + '\n\n'


def finding_lines(verdict):
    """One Acceptance line per numbered finding in the verdict's Findings, each with the finding's first sentence."""
    found = []
    for line in section(read_text(verdict), 'Findings').splitlines():
        m = re.match(r'\s*(\d+)\.\s+(.*\S)', line)
        if m:
            first = re.match(r'.*?[.!?](?=\s|$)', m[2])
            found.append(
                f'- Finding {m[1]} of {verdict} no longer holds: {first[0] if first else m[2]}'
            )
    return found


LANDING_VERIFY = '\n{{name the targeted check for each finding of the verdict, one command per line}}\n\n'


def fix_brief_fills(verdict, store, briefs, olds, landing):
    """The section bodies of a fix brief by section name: for a landing verdict the units' Scope and Forbidden merged, one Acceptance line per
    finding, and a Verify left for the master; for a unit's own verdict the last brief's sections as they stand."""
    steps = '\n1. One commit per finding in the verdict: the change, and the check that shows the finding is gone.\n\n'
    if landing:
        fills = {
            'Goal': f'\nFix every finding in the landing verdict {verdict}, so a fresh `kitchen.sh verify {store} --landing` of the stack passes.\n\n',
            'Steps': steps,
            'Context': f'\n- verdict: {verdict}\n'
            + ''.join(f'- unit brief: {b}\n' for b in briefs)
            + '\n',
            'Acceptance': '\n'
            + '\n'.join(
                [
                    *finding_lines(verdict),
                    '- Every Acceptance line of the unit briefs in Context still holds at the new head.',
                ]
            )
            + '\n\n',
            'Verify': LANDING_VERIFY,
        }
        if olds:
            fills['Scope'] = scope(olds)
            fills['Forbidden'] = lines(olds, 'Forbidden')
        return fills
    fills = {
        'Goal': f"\nFix every finding in the verifier's verdict {verdict}, so a fresh verification of the same acceptance passes.\n\n",
        'Steps': steps,
        'Context': f'\n- verdict: {verdict}\n- original brief: {briefs[0]}\n\n',
    }
    for name in ('Scope', 'Acceptance', 'Verify', 'Forbidden'):
        fills[name] = section(olds[-1], name)
    return fills


def revise(ctx, args):
    """The fix brief for a rejected verdict: a unit's own, or for a landing verdict one over the units its `units:` header lists, else the unit
    briefs its `range:` holds. It carries their Scope and Forbidden, an Acceptance line per finding and a Verify for the master to fill."""
    if len(args) != 2:
        raise Die('usage: kitchen.sh revise <store> <verdict-path>')
    store, verdict = args[0], os.path.abspath(args[1])
    if not os.path.isfile(verdict):
        raise Die(f'verdict not found: {verdict}')
    if header_field(verdict, 'status') != 'reject':
        raise Die('only a rejected verdict needs a fix brief')
    problem = Verdict.parse(verdict).problem
    if problem:
        raise Die(f'verdict is invalid ({problem}); read it before a fix brief')
    units = header_field(verdict, 'units')
    landing = units.startswith('landing')
    if landing:
        briefs = [unit_brief(store, u) for u in re.findall(r'[0-9]{3}', units)]
        if not briefs:
            from .verify_packet import (
                landing_covered_briefs,
            )  # verify_packet imports this module

            base, head = (
                commit_of(repo_root(store), ref)
                for ref in Verdict.parse(verdict).refs()
            )
            if head:
                briefs = landing_covered_briefs(
                    store, repo_root(store), base or '', head
                )
        slug = 'landing-fix'
    else:
        numbers = re.findall(r'[0-9]{3}', units)
        if not numbers:
            raise Die(f'{verdict} names no unit (units: {units})')
        briefs = [unit_brief(store, numbers[-1])]
        name = (
            os.path.basename(briefs[0])[:-3]
            if briefs[0].endswith('.md')
            else os.path.basename(briefs[0])
        )
        slug = re.sub(r'-fix[0-9]*$', '', name[4:]) + '-fix'
    path = new_from_template(ctx, store, slug, 'briefs', 'brief-template.md')
    olds, new = [open(b).read() for b in briefs], open(path).read()
    last = olds[-1] if olds else ''
    new = re.sub(r'^playbook: .*$', 'playbook: review-fix', new, count=1, flags=re.M)
    for key in ('timebox', 'commit') if olds else ():
        new = re.sub(
            rf'^{key}: .*$', f'{key}: {header(last, key)}', new, count=1, flags=re.M
        )
    new = re.sub(
        r'^plan: .*$',
        f'plan: {"none" if landing else header(last, "plan")}',
        new,
        count=1,
        flags=re.M,
    )
    fills = fix_brief_fills(verdict, store, briefs, olds, landing)
    for name, body in fills.items():
        new = playbooks().replace_brief_section(new, name, body)
    with open(path, 'w') as f:
        f.write(new)
    out(f'{path}\n')
    return 0
