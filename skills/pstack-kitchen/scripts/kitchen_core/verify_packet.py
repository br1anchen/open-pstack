"""The verifier's packet: what a fresh verifier is told, written from the units' briefs, the range's diff and the kitchen's gates."""

import glob
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from pstack_core import git, gitstore, mux
from pstack_core.commands.metrics import parse_event
from pstack_core.store import (
    events,
    expected_report,
    header_field,
    read,
    read_text,
    write_text,
)

from . import kpy, verdict_ledger
from .breaks import breaks_section
from .evidence import evidence_dir
from .landed import Landed, environment_section, landed_header, prove_landed
from .landing import clean_verdict_for, is_landing, playbooks
from .playbook_delivery import provenance, read_composition
from .units import RecordedUnit, StackIndex, inclusion, unit_brief


def fence_for(text):
    """A code fence for text: three backticks, or one more than the longest run of them in the text."""
    longest = max((len(m) for m in re.findall(r'`+', text)), default=0)
    return '`' * ((longest if longest >= 3 else 2) + 1)


def names_path(text, path):
    """Whether command text names path as a whole path: after a leading ~/, $HOME/ or ${HOME}/ is spelled out, path appears not inside a longer path and
    is followed by /, space, a quote, ), ;, &, | or the end."""
    home = os.environ.get('HOME', '')
    text = re.sub(
        r"""(^|[\s=:"'(])(~|\$HOME|\$\{HOME\}|"\$HOME"|"\$\{HOME\}")/""",
        lambda m: m.group(1) + home + '/',
        text,
        flags=re.M,
    )
    return (
        re.search(
            r"""(^|[^A-Za-z0-9_./-])""" + re.escape(path) + r"""(/|[\s"'`);&|]|$)""",
            text,
            flags=re.M,
        )
        is not None
    )


def brief_commands(store, root, brief, unit):
    """The brief's Verify commands for a verifier's packet, each in a block of its own, run from the scratch root in the shell `finish` ran them in
    ([run].wrap). A command that ends in
    `# master-only` (on its first or last line) writes the store, and one that names the main checkout or the store cannot run in the scratch; both are
    listed apart, in full, each with its reason. A Verify block the kitchen refuses is said so in the packet and warned of, not skipped."""
    inv = kpy.invocation(store, root)
    try:
        commands = kpy.kitchen_py.brief_verify_list(inv, Path(brief))
    except kpy.KitchenError as e:
        first = f'kitchen: {e}'.split('\n')[0]
        sys.stdout.flush()
        sys.stderr.write(f'warning: unit {unit or "?"}: brief-verify: {first}\n')
        return f'Brief commands: none (brief-verify: {first})\n\n'
    runnable, apart = partition(commands, store, root)
    text = ''
    for n, plain in enumerate(runnable, 1):
        command = kpy.kitchen_py.in_run_wrap(inv, plain)
        fence = fence_for(command)
        if n == 1:
            text += 'Brief commands:\n\nRun each command in a fresh shell from the scratch root.'
            if command != plain:
                text += " Each is wrapped in the repo's [run].wrap, the shell `finish` ran it in; run it as shown."
            text += '\n\n'
        text += f'Command {n}:\n\n{fence}bash\n{command}\n{fence}\n\n'
    return text + apart_text(apart)


def partition(commands, store, root):
    """The commands a verifier can run in the scratch, and the others as (reason, command): one ending in `# master-only` (on its first or last line)
    writes the store, and one naming the main checkout or the store cannot run in the scratch."""
    runnable, apart = [], []
    for command in commands:
        parts = command.split('\n')
        if re.search(r'# master-only[ \t\n\r\f\v]*$', parts[0]) or re.search(
            r'# master-only[ \t\n\r\f\v]*$', parts[-1]
        ):
            apart.append(('master-only', command))
        elif names_path(command, root) or names_path(command, store):
            apart.append(('absolute path', command))
        else:
            runnable.append(command)
    return runnable, apart


def apart_text(apart):
    """The commands partition set apart, each in full with its reason; '' when none."""
    if not apart:
        return ''
    return 'not for the verifier:\n\n' + ''.join(
        f'({why})\n{fence_for(c)}bash\n{c}\n{fence_for(c)}\n\n' for why, c in apart
    )


LIST_MARKER = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+')
PLACEHOLDER = re.compile(r'(?<!<)<[A-Za-z_][\w .|-]*>')
SHELL_FENCES = ('bash', 'sh', 'shell')


def plan_verification(plan):
    """A plan's `## Verification` split into (commands, obligations, problem). A command is a fenced block whose info string is bash, sh or shell, holds
    a non-comment line, and has no `<placeholder>`; the person wrote it as shell. Every other non-blank line, a fence of any other kind in full, and
    every inline code span is an obligation with its line number in the plan; no command is built from prose. problem is `no such file` or
    `no ## Verification section` when the plan gives nothing to read, else ''."""
    try:
        lines = read_text(plan).split('\n')
    except OSError:
        return [], [], 'no such file'
    commands, obligations, fenced, block, inside = [], [], False, [], False
    for number, line in enumerate(lines, 1):
        if not inside:
            inside = line.strip() == '## Verification'
            continue
        if line.startswith('## ') and not fenced:
            break
        if line.startswith('```') and not fenced:
            fenced, block = True, [(number, line)]
        elif fenced:
            block.append((number, line))
            if line.startswith('```'):
                fenced = False
                words = block[0][1][3:].split()
                body = [x for _, x in block[1:-1]]
                if (
                    words[:1]
                    and words[0].lower() in SHELL_FENCES
                    and any(x.strip() and not x.lstrip().startswith('#') for x in body)
                    and not PLACEHOLDER.search('\n'.join(body))
                ):
                    commands.append('\n'.join(body).strip())
                else:
                    obligations += [(n, x.strip()) for n, x in block if x.strip()]
        elif line.strip():
            obligations.append((number, LIST_MARKER.sub('', line.strip())))
    return commands, obligations, '' if inside else 'no ## Verification section'


def landing_plans(p):
    """For each distinct plan the landing's covered briefs name: (plan, runnable commands, apart, obligations, problem), in order of first mention."""
    found, seen = [], set()
    for brief in landing_covered_briefs(p.store, p.root, p.base, p.head):
        plan = header_field(brief, 'plan')
        if plan in ('', 'none') or plan in seen:
            continue
        seen.add(plan)
        commands, obligations, problem = plan_verification(plan)
        runnable, apart = partition(commands, p.store, p.root)
        found.append((plan, runnable, apart, obligations, problem))
    return found


def plan_sections(p):
    """The landing packet's `## Plan verification` section for each plan: the commands set apart, and the lines that are the master's to report on."""
    text = ''
    for plan, runnable, apart, obligations, problem in landing_plans(p):
        if problem:
            sys.stdout.flush()
            sys.stderr.write(f'warning: plan {plan}: {problem}\n')
            text += (
                f'## Plan verification: {plan}\n\nwarning: plan {plan}: {problem}\n\n'
            )
            continue
        text += f'## Plan verification: {plan}\n\n{len(runnable)} command{"" if len(runnable) == 1 else "s"} from it run in the Prove block below.\n\n'
        text += apart_text(apart)
        if obligations:
            text += 'Master obligations, not yours: report what evidence you see, or write "pending"\n\n'
            text += ''.join(f'- line {n}: {t}\n' for n, t in obligations) + '\n'
    return text


def brief_without_verify(brief):
    """The brief's text outside its `## Verify` section: the commands there are partitioned, not read."""
    lines = read_text(brief).split('\n')
    headings = set(playbooks().section_headings(lines))
    kept, skip = [], False
    for i, line in enumerate(lines):
        if i in headings:
            skip = line.strip() == '## Verify'
        if not skip:
            kept.append(line)
    return '\n'.join(kept)


def inputs_section(store, briefs):
    """`## Inputs (read-only)`: each existing path under the store that the briefs name outside their Verify section, once, in order of first mention.
    A path followed by a `<placeholder>` is cut short and left out, a trailing `:<line>` is dropped, and a glob counts when it matches a file.
    '' when they name none."""
    found = {}
    for brief in briefs:
        try:
            text = brief_without_verify(brief)
        except OSError:
            continue
        for m in re.finditer(re.escape(store) + r'/[^\s`\'"()<>\[\],;]+', text):
            if text[m.end() : m.end() + 1] in ('<', '>'):
                continue
            path = re.sub(r':\d+(:\d+)?$', '', m.group(0).rstrip('.:'))
            if glob.glob(path):
                found.setdefault(path, None)
    if not found:
        return ''
    return (
        '## Inputs (read-only)\n\n'
        + ''.join(f'- {path}: read it; do not write it\n' for path in found)
        + '\n'
    )


def landing_covered_briefs(store, root, base, head):
    """The done unit briefs a landing range holds: those whose head is in base..head, or whose commits were rebased into it."""
    covered, index = [], StackIndex.build(root, base, head)
    for brief in sorted(glob.glob(f'{glob.escape(store)}/briefs/[0-9][0-9][0-9]-*.md')):
        if (
            not os.path.exists(brief)
            or header_field(expected_report(store, brief), 'status') != 'done'
            or is_landing(brief)
        ):
            continue
        if inclusion(RecordedUnit(store, brief), index).covered:
            covered.append(brief)
    return covered


def tail_lines(text, count):
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return '\n'.join(lines[-count:])


def section_lines(path, pattern, keep_heading):
    """The lines under the brief's `## Goal` and `## Acceptance` headings, headings included with keep_heading, else the Goal section without its heading."""
    try:
        lines = read_text(path).split('\n')
    except OSError:
        return []
    if lines and lines[-1] == '':
        lines.pop()
    return playbooks().section_lines(lines, pattern, keep_heading)


PLAYBOOK_HEADING = '## Playbook (what to prove)'
LANDING_CAP = '[landing].mode is {mode}: the kitchen never merges; prove only what this mode allows.'
LANDING_WORKFLOWS = ('opening-a-pr', 'shipping')
EVIDENCE_STANDARD = (
    'The evidence standard for the Acceptance above; it adds no criteria. '
    'Answer Acceptance line by line, citing evidence of the kind these parts name.'
)


def composition_name(composition):
    ids = [o['id'] for o in composition['overlays']['selected']]
    return ' + '.join([composition['workflow'], *ids])


def verifier_parts(composition):
    return composition['roles'].get('verifier') or []


def parts_text(parts, shown, owner):
    """Each part whole under its id with its provenance line; a part already shown for another unit in this packet is named, not repeated."""
    text = ''
    for part in parts:
        if part['id'] in shown:
            text += f'### {part["id"]} (also {shown[part["id"]]})\n\n'
            continue
        shown[part['id']] = owner
        body = playbooks().demote_headings(part['text']).strip()
        text += f'### {part["id"]}\n\n{body}\n\n{provenance(part)}\n\n'
    return text


def unit_playbook_section(store, brief, unit, shown):
    """The unit's `## Playbook (what to prove)` section: its verifier parts whole, or for a unit with no stored composition its mapped label ('' when it has none)."""
    composition = read_composition(store, unit)
    if composition is None:
        label = header_field(brief, 'playbook').strip()
        if not label or label.startswith('{{'):
            return ''
        return f'{PLAYBOOK_HEADING}\n\nplaybook: {label} (not mapped)\n\n'
    parts = verifier_parts(composition)
    if not parts:
        return ''
    return (
        f'{PLAYBOOK_HEADING}\n\n{EVIDENCE_STANDARD}\n\n'
        f'unit {unit}: {composition_name(composition)}\n\n'
        + parts_text(parts, shown, f'unit {unit}')
    )


def landing_workflow_parts(workflow):
    """The verifier parts of a workflow mapped in playbook-roles.toml, composed with no overlays."""
    pb = playbooks()
    return verifier_parts(
        pb.compose(
            pb.load_map(pb.MAP_PATH),
            [],
            pb.default_roots(),
            workflow,
            [],
            lambda glob, path: False,
        )
    )


def landing_playbook_section(p, stacked):
    """The landing packet's `## Playbook (what to prove)` section: the verifier parts of each distinct composition among the stack's covered units, then those of opening-a-pr and shipping, under the cap `[landing].mode` sets."""
    mode = kpy.call(kpy.kitchen_py.validate, kpy.invocation(p.store, p.root)).landing
    text = f'{PLAYBOOK_HEADING}\n\n{LANDING_CAP.format(mode=mode)}\n\n{EVIDENCE_STANDARD}\n\n'
    shown, names = {}, set()
    for brief in stacked:
        unit = os.path.basename(brief)[:3]
        composition = read_composition(p.store, unit)
        if composition is None or composition_name(composition) in names:
            continue
        names.add(composition_name(composition))
        text += f'unit {unit}: {composition_name(composition)}\n\n' + parts_text(
            verifier_parts(composition), shown, f'unit {unit}'
        )
    for workflow in LANDING_WORKFLOWS:
        text += parts_text(landing_workflow_parts(workflow), shown, workflow)
    return text


@dataclass(frozen=True)
class Packet:
    """What the verifier's packet says: where the repo and the kitchen's scripts are, the range, the units, and the verifier it is for. `units` are all
    the units proved (the fix's covered ones first), `own` those named as the fix; `config` is the kitchen config the diff was classified under."""

    template: str
    tool_dir: str
    root: str
    store: str
    verdict: str
    scratch: str
    base: str
    head: str
    identity: str
    vclass: str
    timeout_m: int
    risk: str
    units: tuple
    own: tuple
    covered: tuple
    landing: bool
    landed: Landed | None
    last: str
    slug: str
    data: dict
    config: str


PACKET_RULE = (
    'Write rule: you write only your verdict file and the scratch worktree you were given; work only in that worktree and write nothing else but the verdict.\n\n'
    'Evidence rule: keep screenshots, logs and other evidence under `.verifier/` in your scratch worktree. When the verdict is sent or the verification closes, '
    'kitchen.sh copies it, and the screenshots you saved under `.amp/in/artifacts/` during this verification, into the `evidence:` directory above; '
    'cite them by their path in that directory: a file you kept as `.verifier/x.png` is `<evidence dir>/verifier/x.png`, a screenshot you saved as '
    '`.amp/in/artifacts/y.png` is `<evidence dir>/artifacts/y.png`. A file the git store keeps on one machine (`.pid`, `.tmp`, `.lock`, `.tgz`) and a file '
    'with a credential-shaped line are not kept.'
)


def scratch_section(p):
    """Under the git store the verifier's orb gets the store and the commits but no worktree, so the packet's first command makes the scratch; '' under
    any other store, whose scratch the verifier already has."""
    if not gitstore.is_git(p.store):
        return ''
    ident = os.path.basename(p.scratch)
    commit = p.landed.commit if p.landed else p.head
    return (
        '## Scratch\n\nYour orb has no scratch worktree yet. Make it before anything else:\n\n'
        f'```bash\n{p.tool_dir}/kitchen.sh scratch {p.store} {ident} --at {commit}\n```\n\n'
        'It prints the path. When that is not the `scratch:` path above, use the printed one in every command below. When it fails, write an\n'
        'inconclusive verdict that quotes the error: nothing was tested.\n\n'
    )


def disk_line(p):
    """The packet's `disk:` header: the free disk at the scratch when the packet was written, against the kitchen's floor. Under Amp threads the verifier
    runs in an orb of its own, so the reading is the master's machine's and says so."""
    kitchen = kpy.kitchen_py
    reading = kitchen.disk_reading(Path(p.scratch), p.data.get('min_free_gib') or 0)
    where = " (measured on the master's machine)" if mux.get().remote_roles else ''
    return f'{kitchen.disk_text(reading)}{where}'


def landing_sections(p, parts):
    """Adds the packet's opening for a landing to parts: the stack's header with the units verified on their own and those folded in, each covered unit's
    goal, the Acceptance of each folded unit, and the Verification of the plans the briefs name."""
    parts += [
        f'# Verify landing: the stack at {p.head[:9]}\n\nverdict: {p.verdict}\ntemplate: {p.template}\nscratch: {p.scratch}\nevidence: {evidence_dir(p.store, p.verdict)}/\n'
        f'range: {p.base}..{p.head}\nrisk: landing\nunits: landing\nverifier-agent: {p.identity}\nverifier-class: {p.vclass}\nverifier-outcome: prepared\n'
        f'deadline: {p.timeout_m}m from now\n{disk_line(p)}\n\n',
        f'{PACKET_RULE}\n\n',
        scratch_section(p),
        '## Stack\n\n',
    ]
    stacked = landing_covered_briefs(p.store, p.root, p.base, p.head)
    names = {b: os.path.basename(b)[:-3] for b in stacked}
    try:
        rows = verdict_ledger.load(p.store)
    except verdict_ledger.LedgerError as e:
        rows = []
        sys.stderr.write(
            f'warn: verdicts.tsv is torn ({e}); units it voids may read as covered here; land-check refuses until it is repaired\n'
        )
    folded = [
        b for b in stacked if not clean_verdict_for(p.store, names[b][:3], rows=rows)
    ]
    verified = ', '.join(names[b] for b in stacked if b not in folded) or 'none'
    parts.append(
        f'Verified on their own: {verified}.\nFolded into this landing, with no verdict of their own: '
        + (
            f'{", ".join(names[b] for b in folded)}; their Acceptance is below, and you prove it here.'
            if folded
            else 'none.'
        )
        + '\n\nProve that together, at this tip, they still hold: run every Prove command, then drive the main flows the\n'
        'briefs describe, and try the seams between units. Read a brief only for\nthe flow you are driving.\n\n'
    )
    parts += [f'- {b}\n' for b in stacked]
    parts += ['\n', *goal_parts(stacked)]
    for b in folded:
        parts.append(
            f'## Acceptance: unit {names[b]} (plan {header_field(b, "plan") or "none"})\n\n'
            + '\n'.join(section_lines(b, r'^## Acceptance', False)).strip('\n')
            + '\n\n'
        )
        parts.append(accepted_amendments(p.store, b))
    parts.append(breaks_section(folded, second_scratch(p)))
    parts.append(landing_playbook_section(p, stacked))
    parts.append(plan_sections(p))
    parts.append(inputs_section(p.store, stacked))


def goal_parts(briefs):
    """The `## Goals` section: each unit's Goal under a heading of its own."""
    parts = ['## Goals\n\n']
    for brief in briefs:
        name = os.path.basename(brief)[:-3]
        goal = '\n'.join(section_lines(brief, r'^## Goal', False)).strip('\n')
        parts.append(f'### Unit {name[:3]} {name[4:]}\n\n{goal}\n\n')
    return parts


def landed_sections(p, parts):
    """Adds the packet of a landed stack to parts: its header, the environment and what may be done there, the units' goals and the Prove block."""
    parts += [
        f'# Verify landed: the stack on trunk at {p.landed.commit[:9]}\n\nverdict: {p.verdict}\ntemplate: {p.template}\nscratch: {p.scratch}\n'
        f'evidence: {evidence_dir(p.store, p.verdict)}/\nrange: {p.base}..{p.head}\n{landed_header(p.landed)}risk: landed\nunits: landed\n'
        f'verifier-agent: {p.identity}\nverifier-class: {p.vclass}\nverifier-outcome: prepared\ndeadline: {p.timeout_m}m from now\n{disk_line(p)}\n\n',
        f'{PACKET_RULE}\n\n',
        scratch_section(p),
        environment_section(p.data['after_landing']),
        *goal_parts(landing_covered_briefs(p.store, p.root, p.base, p.head)),
    ]


REMEDY = 'name it with --covers, or verify --landing covers it'
CONTEXT_RULE = "These are decisions a review accepted; do not judge them again. Judge only the named units' Acceptance."
ACCEPTED_RULE = 'Accepted by the master ({review}), whatever the Acceptance above says: prove the Acceptance as these amend it, and do not reject on a departure listed here.'


def review_amendments(review):
    """The `## Amendments` lines of a review note, '' when the note is missing or the section is empty."""
    return '\n'.join(section_lines(review, r'^## Amendments', False)).strip('\n')


def accepted_amendments(store, brief):
    """The block a named unit's packet section ends with: the amendments its review note holds, under ACCEPTED_RULE. '' when the unit has
    no review note or its Amendments are empty or `none`."""
    name = os.path.basename(brief)[:-3]
    review = f'{store}/reviews/{name}.md'
    text = review_amendments(review)
    if text.strip().lower() in ('', 'none'):
        return ''
    return f'{ACCEPTED_RULE.format(review=f"reviews/{name}.md")}\n\n{text}\n\n'


def units_between(p):
    """The unit briefs not named whose recorded head lies in the packet's base..head, oldest name first."""
    index, found = StackIndex.build(p.root, p.base, p.head), []
    for brief in sorted(
        glob.glob(f'{glob.escape(p.store)}/briefs/[0-9][0-9][0-9]-*.md')
    ):
        name = os.path.basename(brief)[:-3]
        if name[:3] in p.units or is_landing(brief):
            continue
        if inclusion(RecordedUnit(p.store, brief), index).covered:
            found.append(name)
    return found


def not_accepted(p, name):
    """Whether the intervening unit `name` has no review note with verdict accept: its Acceptance is not proved."""
    return header_field(f'{p.store}/reviews/{name}.md', 'verdict') != 'accept'


def excluded_notice(p):
    """One line per intervening unit left out of a covers verification for want of an accepted review, naming both remedies."""
    return ''.join(
        f'excluded: unit {name[:3]} (in the range, no accepted review); {REMEDY}\n'
        for name in units_between(p)
        if not_accepted(p, name)
    )


def context_section(p):
    """The `## Context: units between` section of a covers packet: each intervening unit with its accepted review's Amendments, as context the
    verifier does not judge. '' when no unit lies between."""
    between = units_between(p)
    if not between:
        return ''
    text = f'## Context: units between\n\n{CONTEXT_RULE}\n\n'
    for name in between:
        review = f'{p.store}/reviews/{name}.md'
        if not_accepted(p, name):
            text += f'unit {name}: no accepted review; {REMEDY}\n\n'
            continue
        amendments = review_amendments(review) or 'none'
        text += f'unit {name}: accepted (reviews/{name}.md)\n\nAmendments:\n\n{amendments}\n\n'
    return text


def second_scratch(p):
    """The shell lines that make the worktree the verifier breaks things in, at the head it proves, and that take it away."""
    ident = '000-landing-breaks' if p.landing else f'{p.last}-{p.slug}-breaks'
    command = f'{p.tool_dir}/kitchen.sh scratch {p.store} {ident}'
    lines = [f'{command} --at {p.head} # prints its path']
    if p.data.get('scratch_setup') or []:
        config = f' --config {p.config}' if p.config else ''
        lines.append(
            f'python3 {p.tool_dir}/kitchen.py{config} --repo <that path> setup'
        )
    return '\n'.join([*lines, f'{command} --remove # last'])


def unit_sections(p, parts):
    """Adds the packet's opening for named units to parts: the header, then each unit's Goal and Acceptance, its commands, and the lessons that apply to the briefs."""
    parts += [
        f'# Verify {p.last}: {p.slug}\n\nverdict: {p.verdict}\ntemplate: {p.template}\nscratch: {p.scratch}\nevidence: {evidence_dir(p.store, p.verdict)}/\nrange: {p.base}..{p.head}\n'
        f'risk: {p.risk}\nunits: {" ".join(p.units)}\nverifier-agent: {p.identity}\nverifier-class: {p.vclass}\nverifier-outcome: prepared\n'
        f'deadline: {p.timeout_m}m from now\n{disk_line(p)}\n\n',
        f'{PACKET_RULE}\n\n',
        scratch_section(p),
    ]
    if p.covered:
        parts.append(
            f"Unit {' '.join(p.own)} fixes unit {' '.join(p.covered)}: prove every unit's Acceptance at this one head.\n\n"
        )
    shown = {}
    for u in p.units:
        b = unit_brief(p.store, u)
        parts.append(f'## Unit {u}\n\nbrief: {b}\n\n')
        parts += [
            line + '\n' for line in section_lines(b, r'^## (Goal|Acceptance)', True)
        ]
        parts.append('\n')
        parts.append(accepted_amendments(p.store, b))
        parts.append(unit_playbook_section(p.store, b, u, shown))
        parts.append(brief_commands(p.store, p.root, b, u))
    parts.append(
        breaks_section([unit_brief(p.store, u) for u in p.units], second_scratch(p))
    )
    if p.covered:
        parts.append(context_section(p))
    parts.append(inputs_section(p.store, [unit_brief(p.store, u) for u in p.units]))
    briefs = []
    for u in p.units:
        found = sorted(
            glob.glob(f'{glob.escape(p.store)}/briefs/{glob.escape(u)}-*.md')
        )
        briefs += found if found else [f'{p.store}/briefs/{u}-*.md']
    lessons = kpy.kitchen_py.lesson_packet([Path(b) for b in briefs]).rstrip('\n')
    if lessons:
        parts.append(f'{lessons}\n\n')


BACKGROUND_SECONDS = 8 * 60


def duration(seconds):
    """Whole seconds as `6m 12s`, or `45s` under a minute."""
    seconds = round(seconds)
    return f'{seconds // 60}m {seconds % 60}s' if seconds >= 60 else f'{seconds}s'


def gate_lines(p, profile, stage, merge_base, tool):
    """A gate's Prove line with its median time as a trailing comment (`unmeasured` below three passing runs), preceded by the line telling the verifier
    to run it in the background when the median is eight minutes or more."""
    median = kpy.call(
        kpy.kitchen_py.median_timing, kpy.invocation(p.store, p.root), [profile], stage
    )['profiles'].get(profile)
    note = (
        f'median {duration(median["seconds"])} over {median["runs"]} runs'
        if median
        else 'unmeasured'
    )
    line = f'python3 {tool} --repo {p.scratch} gate {profile} {stage} --role verifier --base {merge_base} # {note}\n'
    if median and median['seconds'] >= BACKGROUND_SECONDS:
        line = (
            '# over 8 minutes: run it in the background, wait for it to finish, then check its exit status\n'
            + line
        )
    return line


def prove_section(p, parts):
    """Adds the packet's Prove block to parts: the gates the verifier runs in the scratch worktree, then the feature map and the verification skills."""
    parts += [
        "## Prove\n\nYou share this machine with the sidekick. Run every repo command with\n`PSTACK_KITCHEN_ROLE=verifier` exported, so the repo's scripts give you\n"
        'your own ports, emulators, and data, and stop everything you start before\nyou end. Run these in the scratch worktree, then drive what they cannot reach:\n\n'
        '```bash\nexport PSTACK_KITCHEN_ROLE=verifier'
    ]
    parts.append(f' PSTACK_KITCHEN_RUN={read(p.store, "slug")}\n')
    tool = f'{p.tool_dir}/kitchen.py' + (f' --config {p.config}' if p.config else '')
    parts.append(
        f'python3 {tool} --repo {p.scratch} disk # first: exit 1 means write an inconclusive verdict that names the disk now\n'
    )
    if p.data.get('scratch_setup') or []:
        parts.append(f'python3 {tool} --repo {p.scratch} setup\n')
    forked = git.run(p.root, 'merge-base', p.base, p.head, quiet=True)
    merge_base = forked.stdout.rstrip('\n') if forked.returncode == 0 else p.base
    for profile in p.data.get('behavioral') or []:
        parts.append(gate_lines(p, profile, 'behavioral', merge_base, tool))
    # A landing verification also runs the touched profiles' landing commands.
    if p.risk == 'landing':
        for profile in p.data.get('landing') or []:
            parts.append(gate_lines(p, profile, 'landing', merge_base, tool))
        for plan, runnable, *_ in landing_plans(p):
            for n, command in enumerate(runnable, 1):
                parts.append(
                    f'# plan {plan}: Verification command {n}\n(set -e\ncd {p.scratch}\n{command}\n)\n'
                )
        if p.data.get('landing_plan'):
            listing = (
                p.data['landing_plan']
                .replace('{base}', merge_base)
                .replace('{head}', p.head)
            )
            parts.append(
                "# the repo's changed-path plan ([landing].plan): it lists the steps the repo's release gate runs for this range.\n"
                '# Run every step it selects, each in the scratch; a step that fails is a finding, and a step not run leaves the verdict inconclusive.\n'
                f'(cd {p.scratch} && {listing})\n'
            )
    features = p.data.get('features') or []
    parts.append(
        '```\n\nfeature map: '
        + ('none listed' if len(features) == 0 else ', '.join(features))
        + '\n'
    )
    skills = sorted(
        [
            d + '/'
            for d in glob.glob(f'{glob.escape(p.root)}/.agents/skills/verify-*')
            if os.path.isdir(d)
        ]
    )
    parts.append('verification skill: ' + ''.join(s + ' ' for s in skills) + '\n')


def commits_in_range(root, base, head):
    """The 9-character prefixes of the commits in base..head (gates.tsv's commit column); None when git cannot list them."""
    listed = git.run(root, 'rev-list', f'{base}..{head}', quiet=True)
    return {c[:9] for c in listed.stdout.split()} if listed.returncode == 0 else None


def untested_gates(store, root, units, base, head):
    """One line per command that the kitchen file allows to run no test and that ran none for these units, or, for a landing, which names no
    unit, at a commit of base..head: `unit 001: app fast: <command> (at <short>, ...)`."""
    in_range = (not units and commits_in_range(root, base, head)) or set()
    commits = {}
    for e in map(parse_event, events(store)):
        if e is None or e.kind != 'gate-no-tests':
            continue
        sha, _, command = e.detail.partition(' ')
        if e.unit[:3] in units or sha in in_range:
            commits.setdefault((e.unit[:3], command), {})[sha] = None
    return [
        f'unit {unit}: {command} (at {", ".join(shas)})'
        for (unit, command), shas in commits.items()
    ]


UNTESTED_RULE = (
    '## Gates that ran no tests\n\nThe kitchen file allows these commands to run no test, and they ran none, so their pass proves nothing here. '
    'Prove what they would have\ncovered another way, or name it under Not covered.'
)


def write_packet(path, packet):
    """The verifier's packet, written even when a step fails midway, so what was gathered stays."""
    p, parts = packet, []
    try:
        opening = (
            landed_sections
            if p.landed
            else landing_sections
            if p.landing
            else unit_sections
        )
        opening(p, parts)
        if os.path.isfile(f'{p.store}/standing-orders.md'):
            orders = read_text(f'{p.store}/standing-orders.md').rstrip('\n')
            if orders.startswith('# '):
                orders = orders.partition('\n')[2].lstrip('\n')
            parts.append(
                f"## Standing orders\n\nFrom {p.store}/standing-orders.md. An order about the verifier, or about running the repo's commands and tests, "
                f"binds you; one about the sidekick's scope, steps, commits or reports does not.\n\n{orders}\n\n"
            )
        if p.landed:
            config = f' --config {p.config}' if p.config else ''
            setup = (
                f'python3 {p.tool_dir}/kitchen.py{config} --repo {p.scratch} setup\n'
            )
            parts.append(prove_landed(p, setup if p.data['scratch_setup'] else ''))
            return
        diff = git.run(p.root, 'diff', '--stat', f'{p.base}...{p.head}').stdout
        parts.append(f'## Changed\n\n```\n{tail_lines(diff, 40)}\n```\n\n')
        untested = untested_gates(p.store, p.root, p.units, p.base, p.head)
        if untested:
            parts.append(
                f'{UNTESTED_RULE}\n\n' + ''.join(f'- {u}\n' for u in untested) + '\n'
            )
        prove_section(p, parts)
    finally:
        write_text(path, ''.join(parts))
    if p.covered:
        sys.stdout.write(excluded_notice(p))
