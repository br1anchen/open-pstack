"""The optional check after a stack lands ([after_landing] in kitchen.toml): which commit of trunk carries the stack, and what the verifier is told.

`verify --landed` runs it. The kitchen never lands, deploys or reverts; a landed verdict counts for nothing in land-check."""

import os
from dataclasses import dataclass

from pstack_core import git
from pstack_core.errors import ToolFailed
from pstack_core.review import trunk_ref
from pstack_core.store import header_field, read
from pstack_core.variant import commit_of

from . import kpy
from .landing import (
    accepted_units,
    clean_landing_ranges,
    landed_as,
    landing_verdicts,
)
from .units import Verdict, is_ancestor, named_commit, repo_root


@dataclass(frozen=True)
class Landed:
    """A stack on trunk: base..head, the range its units are found by; the trunk commit to check out and
    the commits that carry the stack, oldest first; how they do and on which ref."""

    base: str
    head: str
    commit: str
    commits: tuple
    how: str
    trunk: str


def commits_of(root, base, head):
    listed = git.run(root, 'rev-list', '--reverse', '--no-merges', f'{base}..{head}')
    return tuple(listed.stdout.split())


def newest_clean_landing(store, root):
    """The LandingRange of the newest clean landing verdict, or None."""
    ranges = clean_landing_ranges(store, root, None, '', lambda _: None)
    return ranges[0] if ranges else None


def landed_stack(store, root, head='', base=''):
    """The Landed stack: the newest clean landing verdict's range, found on trunk as it is or under other shas. `head` names the trunk commit that
    carries it when a conflict changed its patches, and `base` with it names the trunk range of a run with no landing verdict."""
    trunk = trunk_ref(root) or ''
    if not trunk:
        raise ToolFailed(5, "verify --landed: cannot tell this repo's trunk")
    named = named_commit(root, head, '--head') if head else ''
    if named and not is_ancestor(root, named, trunk):
        raise ToolFailed(
            5,
            f'verify --landed: --head {head} is not on {trunk}; git fetch, or land it',
        )
    if base:
        start = named_commit(root, base, '--base')
        commits = commits_of(root, start, named) if named else ()
        if not commits:
            raise ToolFailed(
                5,
                'verify --landed: --base goes with --head, and the two name the landed commits on trunk',
            )
        return Landed(start, named, named, commits, 'named', trunk)
    found = newest_clean_landing(store, root)
    if found is None:
        raise ToolFailed(
            5,
            'verify --landed: no clean landing verdict names the stack; name its commits on trunk with --base REV --head REV',
        )
    if named:
        return Landed(found.base, found.head, named, (named,), 'named', trunk)
    if is_ancestor(root, found.head, trunk):
        commits = commits_of(root, found.base, found.head)
        return Landed(found.base, found.head, found.head, commits, 'as it was', trunk)
    how, _, commits = landed_as(root, found.base, found.head)
    if not how:
        raise ToolFailed(
            5,
            f'verify --landed: {trunk} does not carry the stack of {found.path}; land it and git fetch, or, when a conflict changed it, name its commit there with --head REV',
        )
    return Landed(found.base, found.head, commits[-1], commits, how, trunk)


RULES = """This stack has landed. You check it where it runs, and you change nothing there: never deploy, push, merge, revert, or run a migration.
{writes} Production credentials should be read-only; if yours can write, say so in the verdict."""
READ_ONLY = 'Create, edit and delete no data in this environment. A goal you cannot check by reading goes under Not covered.'
MAY_WRITE = "You may create data, only through this environment's test accounts, and remove what you create."


def landed_header(landed):
    return (
        f'landed: {landed.commit} ({landed.how}) on {landed.trunk}\n'
        f'landed-commits: {" ".join(landed.commits)}\n'
    )


def environment_section(settings):
    writes = MAY_WRITE if settings['allow_writes'] else READ_ONLY
    return f'## Environment\n\n{settings["environment"]}\n\n{RULES.format(writes=writes)}\n\n'


def prove_landed(p, setup):
    """The Prove block of a landed packet: the wait until the environment runs the landed commit, then the repo's commands and the feature files.
    setup is the line that prepares the scratch, '' when the repo declares none."""
    settings, inv = p.data['after_landing'], kpy.invocation(p.store, p.root)
    wrapped = lambda command: kpy.kitchen_py.in_run_wrap(inv, command)
    features = ', '.join(settings['features']) or 'none listed'
    return (
        '## Prove\n\nWait for the environment first. The loop ends when the commit that `ready` prints on its last line holds the landed one. When it '
        f'ends without that, or the\ndeadline comes first, write an inconclusive verdict, never a reject: nothing was tested.\n\n```bash\ncd {p.scratch}\n'
        f'export PSTACK_KITCHEN_ROLE=verifier PSTACK_KITCHEN_RUN={read(p.store, "slug")}\n{setup}'
        f'(\n  end=$((SECONDS + {settings["timeout"] * 60}))\n'
        f'  until at="$({wrapped(settings["ready"])} | tail -n 1)" && git merge-base --is-ancestor {p.landed.commit} "$at"; do\n'
        '    [ $SECONDS -lt $end ] || exit 1\n    sleep 20\n    git fetch -q origin\n  done\n  echo "ready: $at"\n)\n```\n\n'
        'When it runs a later commit, a goal may fail because of work that landed after this stack: say which commit you tested.\n\n'
        + ''.join(
            f'```bash\n{wrapped(command)}\n```\n\n' for command in settings['commands']
        )
        + 'Then check each Goal above in the environment, through these feature-map files when they are listed.\n\n'
        f'feature map: {features}\n'
    )


def reject_next(store, packet, verdict):
    """What the master does with a rejected landed verdict: two drafts and a question. Nothing here pushes."""
    commits = header_field(packet, 'landed-commits').split()
    trunk = header_field(packet, 'landed').rpartition(' on ')[2]
    return (
        f'next: draft both, recommend one and ask the human; push, deploy and merge nothing:\n'
        f'  fix: kitchen.sh revise {store} {verdict}\n'
        f'  revert: kitchen.sh scratch {store} 000-landed-revert --at {trunk}, then in it: git revert --no-edit {" ".join(reversed(commits))}\n'
    )


def checked(store, head):
    """Whether a landed verdict settled (clean or reject) for the stack at head."""
    directory = f'{store}/verdicts'
    names = os.listdir(directory) if os.path.isdir(directory) else []
    for name in names:
        if name.startswith('landed-v') and not name.endswith('-packet.md'):
            found = Verdict.parse(f'{directory}/{name}')
            if (
                found.status in ('clean', 'reject')
                and not found.problem
                and (not head or found.range_head == head)
            ):
                return True
    return False


def reminder(store):
    """The line retro and close print while the kitchen has [after_landing] and the run's newest verified stack has no landed verdict, else ''."""
    root = repo_root(store)
    try:
        settings = kpy.kitchen_py.after_landing(kpy.invocation(store, root))
    except kpy.KitchenError:
        return ''
    if not settings:
        return ''
    if landing_verdicts(store):
        found = newest_clean_landing(store, root)
        if found is None or checked(store, commit_of(root, found.head)):
            return ''
    elif checked(store, '') or not any(accepted_units(store)):
        return ''
    return (
        f'after landing: not checked in {settings["environment"]}; once the stack is on trunk: '
        f'kitchen.sh verify {store} --landed\n'
    )
