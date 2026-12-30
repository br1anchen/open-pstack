"""Acceptance lines, the proof each names and the break that proof must catch.

classify checks that each line names both, the verifier's packet lists the breaks to make, and verify reads the answers back."""

import os
import re
from dataclasses import dataclass

from pstack_core.store import read_text

from .landing import section

PROOF_KINDS = ('example test', 'generated inputs', 'model', 'driven flow')
BULLET = re.compile(r'(?:[-*+]|\d{1,9}[.)])[ \t]+(.*)')
FIELD = re.compile(r'\s+(?:[-*+][ \t]+)?(proof|break):[ \t]*(.*)')
NO_BREAK = re.compile(r'none\b[\s,:;.(—-]*(.*)', re.I)
SHOWN = 80


@dataclass
class Criterion:
    """One Acceptance line: its number in the section, its text, and its `proof:` and `break:` lines ('' for one it lacks)."""

    number: int
    text: str
    proof: str = ''
    broken_by: str = ''

    @property
    def breakable(self):
        return bool(self.broken_by) and not NO_BREAK.match(self.broken_by)

    @property
    def generated(self):
        return self.proof.lower().startswith('generated inputs')

    def gaps(self):
        """What the line lacks, in the words classify shows."""
        found = []
        if not self.proof:
            found.append('names no proof')
        elif not self.proof.lower().startswith(PROOF_KINDS):
            found.append(f'has a proof that is none of {", ".join(PROOF_KINDS)}')
        none = NO_BREAK.match(self.broken_by)
        if not self.broken_by:
            found.append('names no break')
        elif none and not none[1].strip(' )'):
            found.append('says break: none with no reason')
        return found


def criteria(text):
    """The Criterion of each top-level list item of a brief's Acceptance, in order. An indented `proof:` or `break:` line belongs to the item above
    it, and a further indented line continues what it follows. A section with no list is one criterion per paragraph."""
    lines = section(text, 'Acceptance').split('\n')
    listed = any(BULLET.match(line) for line in lines)
    found, into, blank = [], '', True
    for line in lines:
        item = BULLET.match(line)
        starts = item if listed else (blank and re.match(r'(\S.*)', line))
        blank = not line.strip()
        if starts:
            found.append(Criterion(len(found) + 1, starts[1].strip()))
            into = 'text'
        elif not found or blank:
            into = into if found else ''
        elif field := FIELD.match(line):
            into = 'proof' if field[1] == 'proof' else 'broken_by'
            setattr(found[-1], into, field[2].strip())
        elif line[0].isspace() or not listed:
            setattr(
                found[-1], into, f'{getattr(found[-1], into)} {line.strip()}'.strip()
            )
    return found


def unproved(text):
    """One line per Acceptance line that does not name its proof and its break."""
    return [
        f'Acceptance line {c.number} ({c.text[:SHOWN]}) {" and ".join(gaps)}'
        for c in criteria(text)
        if (gaps := c.gaps())
    ]


def wants_generated_inputs(text, paths):
    """The suggestion for a brief whose Scope covers a path a profile lists under generated_inputs when no Acceptance line is proved with them; ''
    when there is none to make."""
    lines = criteria(text)
    if not paths or not lines or any(c.generated for c in lines):
        return ''
    return f'Scope covers {paths[0]}, which the kitchen lists under generated_inputs, and no Acceptance line is proved with them; consider `proof: generated inputs`'


def breaks_of(brief):
    """(id, Criterion) for each Acceptance line of the brief that names a break to make; the id is `<unit>.<line number>`."""
    unit = os.path.basename(brief)[:3]
    try:
        text = read_text(brief)
    except OSError:
        return []
    return [(f'{unit}.{c.number}', c) for c in criteria(text) if c.breakable]


BREAKS_RULE = """After your own pass, show that each proof below can fail. Work in a second scratch, never in the one the gates use:

```bash
{scratch}
```

For each line make its break there, run only that line's proof, quote the failure in Evidence, and restore the files before the next. For
`the unit's parent`, put the unit's changed source files back to their parent version and keep the proof's own files. When the edit no longer
applies, make an equivalent one and say which. Answer every id in the verdict's Breaks section: `caught` when the proof fails at the broken
behaviour, `missed` when it still passes, which is a finding and a reject. Remove the second scratch when you are done."""


def breaks_section(briefs, scratch):
    """The packet's `## Breaks` section for these briefs, '' when none of their Acceptance lines names a break. scratch is the shell text that makes
    the second worktree."""
    listed = [found for brief in briefs for found in breaks_of(brief)]
    if not listed:
        return ''
    return (
        f'## Breaks\n\n{BREAKS_RULE.format(scratch=scratch)}\n\n'
        + ''.join(
            f'- {ident}: {c.text}\n  proof: {c.proof or "not named; choose the one that shows the line"}\n  break: {c.broken_by}\n'
            for ident, c in listed
        )
        + '\n'
    )


def break_ids(packet):
    """The ids the packet's Breaks section lists; none for a packet that is missing or has no such section."""
    try:
        text = read_text(packet)
    except OSError:
        return []
    return re.findall(r'(?m)^- ([0-9]{3}\.[0-9]+): ', section(text, 'Breaks'))


def unanswered(path, ids):
    """A `warning: breaks:` line for each id that the Breaks section of the verdict or report at path does not answer `caught`."""
    try:
        text = section(read_text(path), 'Breaks')
    except OSError:
        text = ''
    answers = dict(
        re.findall(
            r'(?m)^[ \t]*(?:[-*][ \t]+)?`?([0-9]{3}\.[0-9]+)`?:[ \t]*`?(\w+)', text
        )
    )
    lines = []
    for ident in ids:
        answer = answers.get(ident, '').lower()
        if answer == 'missed':
            lines.append(
                f'warning: breaks: {ident} was missed, so its proof cannot fail, yet {path} is clean; treat it as a finding\n'
            )
        elif answer != 'caught':
            lines.append(
                f'warning: breaks: {path} does not say whether the proof of {ident} caught its break\n'
            )
    return ''.join(lines)
