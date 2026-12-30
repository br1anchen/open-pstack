#!/usr/bin/env python3
"""Deterministic half of pstack-kitchen: a repo's .agents/kitchen.toml (or
its host kitchen) read as data. It classifies a change into profiles and a risk class, runs a
profile's gate commands, checks added lines against the repo's policy, and
diagnoses the kitchen itself. Nothing here calls a model.

Exit codes: 0 ok, 1 usage or config error, 2 a gate or policy check failed,
3 doctor found a problem.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, TypedDict, TypeGuard

CONFIG = '.agents/kitchen.toml'
STAGES = ('fast', 'behavioral', 'landing')
VERIFY_MODES = ('gates', 'batch', 'unit')  # cheapest first
ORB_SIZES = (
    'a1.tiny',
    'a1.small',
    'a1.medium',
    'a1.large',
    'a1.xxlarge',
    'a1.3xlarge',
)  # Amp orb sizes, smallest first
VERIFY_KINDS = ('sidekick', 'master')
LANDING_MODES = ('commit', 'branch', 'stack', 'pr')
NAME = re.compile(r'^[a-z][a-z0-9-]*$')


class KitchenError(Exception):
    """A failure a caller reports instead of a bug: the message kitchen.py prints after `kitchen: `, and the exit status that goes with it."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


# Globs match repo-relative paths. `**` crosses directories, `*` and `?` do
# not, and a pattern never matches a basename alone: `*.py` is top-level only,
# `**/*.py` is everywhere.
def glob_regex(pattern: str) -> re.Pattern:
    out, i = '', 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            out, i = out + '(?:.*/)?', i + 3
        elif pattern.startswith('**', i):
            out, i = out + '.*', i + 2
        elif pattern[i] == '*':
            out, i = out + '[^/]*', i + 1
        elif pattern[i] == '?':
            out, i = out + '[^/]', i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r'\Z')


def matches(path: str, patterns: list[re.Pattern]) -> bool:
    return any(p.match(path) for p in patterns)


@dataclass
class Profile:
    name: str
    paths: list[str]
    commands: dict[str, list[str]]
    features: list[str]
    tests: list[str]
    require_tests: bool
    verify: str
    sample: float
    heavy: frozenset[str]
    wrap: str | None
    retry_under_load: bool = True
    min_orb_size: str = ''
    allow_no_tests: list[str] = field(default_factory=list)
    budget_s: dict[str, float] = field(default_factory=dict)
    path_res: list[re.Pattern] = field(default_factory=list)
    test_res: list[re.Pattern] = field(default_factory=list)
    generated_input_res: list[re.Pattern] = field(default_factory=list)


@dataclass
class Rule:
    id: str
    pattern: re.Pattern
    message: str
    paths: list[re.Pattern]
    source: str


@dataclass(frozen=True)
class Generated:
    sources: tuple[str, ...]
    outputs: tuple[str, ...]
    command: str
    source_res: tuple[re.Pattern, ...]
    output_res: tuple[re.Pattern, ...]


@dataclass
class Kitchen:
    profiles: dict[str, Profile]
    escalate: dict
    rules: list[Rule]
    review: dict
    verify: dict
    landing: str
    coverage_ignore: list[re.Pattern]
    max_parallel_heavy: int
    wrap: str
    scratch_setup: list[str] = field(default_factory=list)
    generated: list[Generated] = field(default_factory=list)
    playbook_target_tokens: int = 1500
    landing_plan: str = ''
    min_free_gib: float = 0.0
    after_landing: dict | None = None


def _check_keys(table: dict, where: str, allowed: set[str]) -> None:
    unknown = set(table) - allowed
    if unknown:
        raise KitchenError(f'{where}: unknown key {", ".join(sorted(unknown))}')


def _strings(value, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise KitchenError(f'{where}: expected a list of non-empty strings')
    return value


def _choice(value, where: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise KitchenError(
            f'{where}: expected one of {", ".join(choices)}, got {value!r}'
        )
    return value


def _int(value, where: str, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise KitchenError(f'{where}: expected an integer >= {minimum}')
    return value


def _gib(value, where: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value < 0
    ):
        raise KitchenError(f'{where}: expected a number of GiB, 0 or more')
    return float(value)


def _bool(value, where: str) -> bool:
    if not isinstance(value, bool):
        raise KitchenError(f'{where}: expected true or false')
    return value


def _heavy_stages(value, where: str) -> frozenset[str]:
    """true is every stage, false none, a list only the stages it names."""
    if isinstance(value, bool):
        return frozenset(STAGES) if value else frozenset()
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v in STAGES for v in value
    ):
        raise KitchenError(
            f'{where}: expected true, false, or a list of stages from {", ".join(STAGES)}'
        )
    return frozenset(value)


def _budgets(value, where: str, commands: dict[str, list[str]]) -> dict[str, float]:
    """Seconds per stage: { fast = 120, behavioral = 600 }, each for a stage that has commands."""
    if not isinstance(value, dict):
        raise KitchenError(f'{where}: expected a table such as {{ fast = 120 }}')
    _check_keys(value, where, set(STAGES))
    for stage, seconds in value.items():
        if not _number(seconds) or not math.isfinite(seconds) or seconds <= 0:
            raise KitchenError(
                f'{where}.{stage}: expected a positive number of seconds'
            )
        if not commands[stage]:
            raise KitchenError(f'{where}.{stage}: the profile has no {stage} commands')
    return {stage: float(seconds) for stage, seconds in value.items()}


def _after_landing(table) -> dict:
    """[after_landing]: where a landed stack runs, how to tell that it runs there, and what checks it."""
    where = 'after_landing'
    if not isinstance(table, dict):
        raise KitchenError(f'{where}: expected a table')
    _check_keys(
        table,
        where,
        {'environment', 'ready', 'commands', 'features', 'timeout', 'allow_writes'},
    )
    for key in ('environment', 'ready'):
        if not isinstance(table.get(key), str) or not table[key].strip():
            raise KitchenError(f'{where}.{key}: expected a non-empty string')
    found = {
        'environment': table['environment'],
        'ready': table['ready'],
        'commands': _strings(table.get('commands', []), f'{where}.commands'),
        'features': _strings(table.get('features', []), f'{where}.features'),
        'timeout': _int(table.get('timeout', 30), f'{where}.timeout', 1),
        'allow_writes': _bool(
            table.get('allow_writes', False), f'{where}.allow_writes'
        ),
    }
    if not found['commands'] and not found['features']:
        raise KitchenError(f'{where}: list at least one of commands or features')
    return found


def parse(data: dict) -> Kitchen:
    _check_keys(
        data,
        'kitchen.toml',
        {
            'version',
            'profile',
            'escalate',
            'policy',
            'review',
            'verify',
            'landing',
            'after_landing',
            'coverage',
            'resources',
            'run',
            'scratch',
            'generated',
            'playbooks',
        },
    )
    if data.get('version') != 1:
        raise KitchenError('version: expected 1')
    raw_profiles = data.get('profile')
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        raise KitchenError('profile: define at least one [profile.<name>]')
    profiles = {}
    for name, p in raw_profiles.items():
        where = f'profile.{name}'
        if not NAME.match(name):
            raise KitchenError(f'{where}: name must match {NAME.pattern}')
        _check_keys(
            p,
            where,
            {
                'paths',
                *STAGES,
                'features',
                'tests',
                'require_tests',
                'verify',
                'sample',
                'heavy',
                'wrap',
                'retry_under_load',
                'min_orb_size',
                'allow_no_tests',
                'budget_s',
                'generated_inputs',
            },
        )
        wrap = p.get('wrap')
        if wrap is not None and not isinstance(wrap, str):
            raise KitchenError(
                f'{where}.wrap: expected a string ("" runs this profile unwrapped)'
            )
        paths = _strings(p.get('paths'), f'{where}.paths')
        if not paths:
            raise KitchenError(f'{where}.paths: list at least one glob')
        sample = p.get('sample', 0.1)
        if (
            not isinstance(sample, (int, float))
            or isinstance(sample, bool)
            or not 0 <= sample <= 1
        ):
            raise KitchenError(f'{where}.sample: expected a number from 0 to 1')
        tests = _strings(p.get('tests', []), f'{where}.tests')
        require_tests = _bool(p.get('require_tests', False), f'{where}.require_tests')
        if require_tests and not tests:
            raise KitchenError(f'{where}: require_tests needs tests globs')
        heavy = _heavy_stages(p.get('heavy', False), f'{where}.heavy')
        commands = {s: _strings(p.get(s, []), f'{where}.{s}') for s in STAGES}
        allow_no_tests = _strings(
            p.get('allow_no_tests', []), f'{where}.allow_no_tests'
        )
        for cmd in allow_no_tests:
            if not any(cmd in listed for listed in commands.values()):
                raise KitchenError(
                    f'{where}.allow_no_tests: {cmd!r} is not a command of this profile; copy one exactly'
                )
        profiles[name] = Profile(
            name=name,
            paths=paths,
            commands=commands,
            allow_no_tests=allow_no_tests,
            budget_s=_budgets(p.get('budget_s', {}), f'{where}.budget_s', commands),
            features=_strings(p.get('features', []), f'{where}.features'),
            tests=tests,
            require_tests=require_tests,
            verify=_choice(p.get('verify', 'batch'), f'{where}.verify', VERIFY_MODES),
            sample=float(sample),
            heavy=heavy,
            wrap=wrap,
            retry_under_load=_bool(
                p.get('retry_under_load', True), f'{where}.retry_under_load'
            ),
            min_orb_size=(
                _choice(p['min_orb_size'], f'{where}.min_orb_size', ORB_SIZES)
                if 'min_orb_size' in p
                else 'a1.medium'
                if 'behavioral' in heavy
                else ''
            ),
            path_res=[glob_regex(g) for g in paths],
            test_res=[glob_regex(g) for g in tests],
            generated_input_res=[
                glob_regex(g)
                for g in _strings(
                    p.get('generated_inputs', []), f'{where}.generated_inputs'
                )
            ],
        )

    escalate = data.get('escalate', {})
    _check_keys(
        escalate,
        'escalate',
        {'paths', 'manifests', 'max_profiles', 'max_diff_lines', 'unmapped'},
    )
    esc = {
        'paths': [
            glob_regex(g) for g in _strings(escalate.get('paths', []), 'escalate.paths')
        ],
        'manifests': [
            glob_regex(g)
            for g in _strings(escalate.get('manifests', []), 'escalate.manifests')
        ],
        'max_profiles': _int(escalate['max_profiles'], 'escalate.max_profiles', 1)
        if 'max_profiles' in escalate
        else None,
        'max_diff_lines': _int(
            escalate.get('max_diff_lines', 600), 'escalate.max_diff_lines', 1
        ),
        'unmapped': _bool(escalate.get('unmapped', True), 'escalate.unmapped'),
    }

    policy = data.get('policy', {})
    _check_keys(policy, 'policy', {'forbid'})
    rules, seen = [], set()
    for i, r in enumerate(policy.get('forbid', [])):
        where = f'policy.forbid[{i}]'
        if not isinstance(r, dict):
            raise KitchenError(f'{where}: expected a table')
        _check_keys(r, where, {'id', 'pattern', 'message', 'paths', 'source'})
        rid = r.get('id')
        if not isinstance(rid, str) or not NAME.match(rid) or rid in seen:
            raise KitchenError(
                f'{where}.id: expected a unique name matching {NAME.pattern}'
            )
        seen.add(rid)
        if not isinstance(r.get('message'), str) or not r['message']:
            raise KitchenError(f'{where}.message: say what to do instead')
        try:
            pattern = re.compile(r.get('pattern', ''))
        except re.error as e:
            raise KitchenError(f'{where}.pattern: {e}') from None
        if not r.get('pattern'):
            raise KitchenError(f'{where}.pattern: expected a regular expression')
        rules.append(
            Rule(
                rid,
                pattern,
                r['message'],
                [
                    glob_regex(g)
                    for g in _strings(r.get('paths', ['**']), f'{where}.paths')
                ],
                str(r.get('source', '')),
            )
        )

    generated = []
    raw_generated = data.get('generated', [])
    if not isinstance(raw_generated, list):
        raise KitchenError('generated: expected an array of tables, [[generated]]')
    for i, g in enumerate(raw_generated):
        where = f'generated[{i}]'
        if not isinstance(g, dict):
            raise KitchenError(f'{where}: expected a table')
        _check_keys(g, where, {'sources', 'outputs', 'command'})
        lists: dict[str, list[str]] = {}
        for key in ('sources', 'outputs'):
            listed = _strings(g[key], f'{where}.{key}') if key in g else []
            if not listed:
                raise KitchenError(f'{where}.{key}: list at least one glob')
            lists[key] = listed
        command = g.get('command', '')
        if not isinstance(command, str):
            raise KitchenError(f'{where}.command: expected a string')
        generated.append(
            Generated(
                tuple(lists['sources']),
                tuple(lists['outputs']),
                command,
                tuple(glob_regex(x) for x in lists['sources']),
                tuple(glob_regex(x) for x in lists['outputs']),
            )
        )

    review = data.get('review', {})
    # The kitchen runs no reviewer: review is the master's step, done with
    # whatever the repo's owner chose. An owner who names an engine makes it
    # required: land-check refuses a unit whose review note cites no run of
    # it. The per-class tables tuned a reviewer the kitchen ran; they still
    # parse, ignored.
    legacy_review = {'routine', 'escalated', 'landing'}
    _check_keys(
        review,
        'review',
        {'self', 'standards', 'max_batch_diff', 'engine', *legacy_review},
    )
    engine = review.get('engine', '')
    if not isinstance(engine, str) or (
        engine and not re.fullmatch(r'[A-Za-z0-9_.-]+', engine)
    ):
        raise KitchenError('review.engine: expected a tool name such as "joo"')
    rev = {
        'engine': engine,
        'self': _strings(review.get('self', []), 'review.self'),
        'standards': _strings(review.get('standards', []), 'review.standards'),
        'max_batch_diff': _int(
            review.get('max_batch_diff', 800), 'review.max_batch_diff', 1
        ),
        'legacy': sorted(legacy_review & set(review)),
    }

    verify = data.get('verify', {})
    _check_keys(verify, 'verify', {'routine_kind', 'escalated_kind'})
    # Who verifies moved to the host roster; the keys still parse so older repos validate.
    ver = {k: _choice(v, f'verify.{k}', VERIFY_KINDS) for k, v in verify.items()}

    landing = data.get('landing', {})
    _check_keys(landing, 'landing', {'mode', 'plan'})
    if not isinstance(landing.get('plan', ''), str):
        raise KitchenError(
            'landing.plan: expected a string, such as "bun run release:gate -- --from {base} --to {head} --list"'
        )
    coverage = data.get('coverage', {})
    _check_keys(coverage, 'coverage', {'ignore'})
    resources = data.get('resources', {})
    _check_keys(resources, 'resources', {'max_parallel_heavy', 'min_free_gib'})
    scratch = data.get('scratch', {})
    _check_keys(scratch, 'scratch', {'setup'})
    run = data.get('run', {})
    _check_keys(run, 'run', {'wrap'})
    playbooks = data.get('playbooks', {})
    _check_keys(playbooks, 'playbooks', {'target_tokens'})
    if not isinstance(run.get('wrap', ''), str):
        raise KitchenError(
            'run.wrap: expected a string, such as "nix develop --command"'
        )
    return Kitchen(
        profiles=profiles,
        escalate=esc,
        rules=rules,
        review=rev,
        verify=ver,
        landing=_choice(landing.get('mode', 'commit'), 'landing.mode', LANDING_MODES),
        coverage_ignore=[
            glob_regex(g)
            for g in _strings(coverage.get('ignore', []), 'coverage.ignore')
        ],
        max_parallel_heavy=_int(
            resources.get('max_parallel_heavy', 1), 'resources.max_parallel_heavy', 1
        ),
        wrap=run.get('wrap', ''),
        scratch_setup=_strings(scratch.get('setup', []), 'scratch.setup'),
        generated=generated,
        playbook_target_tokens=_int(
            playbooks.get('target_tokens', 1500), 'playbooks.target_tokens', 1
        ),
        landing_plan=landing.get('plan', ''),
        min_free_gib=_gib(resources.get('min_free_gib', 0), 'resources.min_free_gib'),
        after_landing=_after_landing(data['after_landing'])
        if 'after_landing' in data
        else None,
    )


# Fixed diff output whatever the user's git config says (mnemonicPrefix,
# noprefix, color, an external diff driver).
DIFF_OPTS = (
    '--no-renames',
    '--no-color',
    '--no-ext-diff',
    '--src-prefix=a/',
    '--dst-prefix=b/',
)


def git(root: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ['git', '-C', str(root), *args], capture_output=True, text=True, check=False
    )
    if check and result.returncode != 0:
        raise KitchenError(f'git {" ".join(args)}: {result.stderr.strip()}')
    return result.stdout


def repo_root(start: str | None) -> Path:
    try:
        out = subprocess.run(
            ['git', '-C', start or '.', 'rev-parse', '--show-toplevel'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        raise KitchenError(f'not a git repository: {start or os.getcwd()}') from None
    return Path(out.strip())


# Where a repo's kitchen lives. The repo's own .agents/kitchen.toml wins: at a
# revision, so a unit is verified against the rules it was built under, or
# the working copy. A repo whose team has not agreed to commit one keeps it on
# the host instead: a [[kitchen]] entry in the host roster whose match glob
# covers the checkout, else kitchens/<origin>.toml beside the roster, keyed by
# the origin remote so every clone, worktree and verifier scratch finds the
# same file. A host kitchen has no history, so kitchen.sh hands each unit a
# snapshot of it through an absolute --config.
@dataclass
class Source:
    kind: str  # repo, file, roster or user
    label: str
    text: str


def roster_path() -> Path:
    return Path(
        os.environ.get('PSTACK_KITCHEN_ROSTER')
        or Path.home() / '.config/pstack/kitchen.toml'
    )


# The roster of a run under Amp threads whose host has no roster file.
AMP_ROSTER = Path(__file__).resolve().parents[1] / 'references/amp-roster.toml'


def under_amp(env: Mapping[str, str]) -> bool:
    """Whether the roles of a kitchen started here are Amp threads. pstack_core.mux.choose states the same rule; kitchen.py imports nothing from
    pstack_core, and a test runs both on the same environments."""
    want = env.get('PSTACK_MUX', '')
    if want or env.get('HERDR_ENV') == '1' or env.get('REX_BLOCK'):
        return want == 'amp'
    state = env.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state')
    return bool(
        env.get('AMP_THREAD_ID') or env.get('AMP_CURRENT_THREAD_ID')
    ) and os.path.isfile(os.path.join(state, 'pstack/amp/registry.json'))


def roster_source() -> Path:
    """The file the roles are read from: the host's roster, or the Amp default when the host has none and the roles are Amp threads."""
    path = roster_path()
    return AMP_ROSTER if not path.exists() and under_amp(os.environ) else path


# The checkout that holds .git, or a bare repository's git dir: one per repo
# however many worktrees it has.
def repo_main(root: Path) -> Path:
    common = git(
        root, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False
    ).strip()
    if not common:
        return root
    return Path(common).parent if Path(common).name == '.git' else Path(common)


# host/owner/repo from any spelling of a remote URL: https, ssh://, scp-like
# git@host:owner/repo, with or without .git.
def origin_key(url: str) -> str | None:
    url = url.strip()
    m = re.match(
        r'^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d+)?/(.+)$', url, re.I
    ) or re.match(r'^(?:[^@/]+@)?([^/:]+):(?!/)(.+)$', url)
    if not m:
        return None
    path = re.sub(r'(?:\.git)?/*$', '', m.group(2)).strip('/')
    return f'{m.group(1).lower()}/{path}' if path else None


def host_key(root: Path) -> str:
    k = origin_key(git(root, 'remote', 'get-url', 'origin', check=False))
    if k:
        return re.sub(r'[^A-Za-z0-9._-]', '_', k.replace('/', '__'))
    main = repo_main(root)
    return f'{main.name}-{hashlib.sha256(str(main).encode()).hexdigest()[:8]}'


# A path glob with ~ expanded and its literal directories resolved, since git
# reports resolved paths (on macOS /var is /private/var).
def real_glob(pattern: str) -> str:
    pattern = os.path.expanduser(pattern).rstrip('/')
    cut = min(
        [i for i in (pattern.find(c) for c in '*?') if i >= 0], default=len(pattern)
    )
    head = pattern[:cut].rsplit('/', 1)[0] if cut < len(pattern) else pattern
    return os.path.realpath(head) + pattern[len(head) :] if head else pattern


# The host file this repo would use, and how it was chosen: a roster
# [[kitchen]] entry whose match covers the checkout or its main checkout,
# else kitchens/<key>.toml. It need not exist yet.
def host_kitchen(root: Path) -> tuple[str, Path]:
    path = roster_path()
    try:
        entries = (
            tomllib.loads(path.read_text()).get('kitchen', []) if path.exists() else []
        )
    except tomllib.TOMLDecodeError as e:
        raise KitchenError(f'{path}: {e}') from None
    if not isinstance(entries, list):
        raise KitchenError(f'{path}: kitchen must be an array of tables ([[kitchen]])')
    here = [str(root), str(repo_main(root))]
    for i, e in enumerate(entries):
        where = f'{path}: kitchen[{i}]'
        if (
            not isinstance(e, dict)
            or not isinstance(e.get('match'), str)
            or not isinstance(e.get('file'), str)
        ):
            raise KitchenError(f'{where} needs match and file strings')
        rx = glob_regex(real_glob(e['match']))
        if any(rx.match(h) or rx.match(h + '/') for h in here):
            f = Path(os.path.expanduser(e['file']))
            return 'roster', f if f.is_absolute() else path.parent / 'kitchens' / f
    return 'user', path.parent / 'kitchens' / f'{host_key(root)}.toml'


def locate(root: Path, at: str | None, config: str | None) -> Source:
    if config and Path(config).is_absolute():
        try:
            return Source('file', config, Path(config).read_text())
        except OSError:
            raise KitchenError(f'no kitchen at {config}') from None
    rel = config or CONFIG
    if at:
        r = subprocess.run(
            ['git', '-C', str(root), 'show', f'{at}:{rel}'],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode == 0:
            return Source('repo', f'{rel} at {at}', r.stdout)
    elif (root / rel).is_file():
        return Source('repo', rel, (root / rel).read_text())
    tried = [f'{at}:{rel}' if at else str(root / rel)]
    if not config:
        kind, path = host_kitchen(root)
        if path.is_file():
            return Source(kind, str(path), path.read_text())
        tried.append(str(path))
    raise KitchenError(
        f'no kitchen at {" or ".join(tried)}; run the pstack-kitchen-setup skill'
    )


def load(root: Path, at: str | None, config: str | None) -> tuple[Kitchen, Source]:
    src = locate(root, at, config)
    try:
        return parse(tomllib.loads(src.text)), src
    except tomllib.TOMLDecodeError as e:
        raise KitchenError(f'{src.label}: {e}') from None


# One state directory per repository, keyed by its git common dir, so a
# worktree (a verifier's scratch, a jj workspace) shares the main checkout's
# ledger and logs instead of leaving a directory of its own. The key is the
# checkout holding .git, or for a bare repository (name.git with worktrees
# beside it) the git dir itself: keying a bare one on its parent put every
# bare repository in that directory into one ledger and one timings file.
# State kept under an older key (per checkout, or a bare repo's parent) is
# copied over once.
def state_key(p: Path) -> Path:
    base = (
        Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
        / 'pstack/kitchen/repos'
    )
    return base / f'{p.name}-{hashlib.sha256(str(p).encode()).hexdigest()[:8]}'


def state_main(root: Path) -> tuple[Path, list[Path]]:
    """The checkout or bare repository a worktree's state is keyed by, and
    the older keys its ledger may still sit under."""
    common = git(
        root, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False
    ).strip()
    if not common:
        return root, []
    if Path(common).name == '.git':
        return Path(common).parent, []
    return Path(common), [state_key(Path(common).parent)]


def owns(state: Path, root: Path) -> bool:
    """A run's worktree keeps its state in this directory. A removed worktree
    is matched by its path: a repository's worktrees sit inside it."""
    if root.is_dir():
        return state_key(state_main(root)[0]).name == state.name
    return any(state_key(p).name == state.name for p in [root, *root.parents])


def state_dir(root: Path) -> Path:
    main, older = state_main(root)
    d = state_key(main)
    d.mkdir(parents=True, exist_ok=True)
    for old in [state_key(root), *older]:
        for name in ('ledger.tsv', TIMINGS):
            if old != d and (old / name).exists() and not (d / name).exists():
                shutil.copy2(old / name, d / name)
    return d


def tracked(root: Path, at: str | None) -> list[str]:
    if at:
        return git(root, 'ls-tree', '-r', '--name-only', at).splitlines()
    return git(
        root, 'ls-files', '--cached', '--others', '--exclude-standard'
    ).splitlines()


# Changed files with added and removed line counts: a commit range, the
# working tree against HEAD (untracked files count as added), or a brief's
# Scope globs expanded against the tracked files.
@dataclass
class Change:
    """What a change touches: the files with their added and removed lines, and for a brief's Scope the globs it kept and the paths outside the repo."""

    files: list[tuple[str, int, int]]
    scope_globs: list[str] = field(default_factory=list)
    outside: list[str] = field(default_factory=list)


def changes(
    root: Path,
    at: str | None,
    paths: list[str] | None = None,
    working_tree: bool = False,
    base: str | None = None,
    head: str | None = None,
    bookkeeping: tuple[str, ...] = (),
) -> Change:
    if paths:
        files = tracked(root, at)
        out, seen, outside, scope_globs = [], set(), [], []
        # The run's store may sit inside the checkout (on an orb it is under
        # .amp/in/orb-backup): a path under it, absolute or repo-relative,
        # is bookkeeping too.
        stores = [os.path.realpath(d).rstrip('/') + '/' for d in bookkeeping]
        for pattern in paths:
            whole = os.path.realpath(root / pattern)
            if any((whole + '/').startswith(d) for d in stores):
                outside.append(pattern)
                continue
            # An absolute path is repo-relative when it is inside the repo;
            # outside it (the run's own store, a report) it is bookkeeping that
            # no gate covers and no rule escalates.
            if pattern.startswith('/'):
                try:
                    pattern = str(Path(pattern).relative_to(root))
                except ValueError:
                    outside.append(pattern)
                    continue
            scope_globs.append(pattern)
            rx = glob_regex(pattern)
            # A glob for files that do not exist yet stands for one file it
            # would match, so a new directory still maps to its profile.
            hits = [f for f in files if rx.match(f)] or [
                re.sub(r'\*\*/?|[*?]', 'x', pattern)
            ]
            for f in hits:
                if f not in seen:
                    seen.add(f)
                    out.append((f, 0, 0))
        return Change(out, scope_globs, outside)
    if working_tree:
        numstat = git(root, 'diff', *DIFF_OPTS, '--numstat', 'HEAD')
        extra = git(root, 'ls-files', '--others', '--exclude-standard').splitlines()
    else:
        if not base:
            raise KitchenError(
                'give --base REV [--head REV], --working-tree, or --paths GLOB...'
            )
        # From the merge-base: a range whose base was rewritten (a squash, a
        # rebase) still covers every change since the histories forked, not
        # only the difference between two trees.
        numstat = git(
            root, 'diff', *DIFF_OPTS, '--numstat', f'{base}...{head or "HEAD"}'
        )
        extra = []
    out = []
    for line in numstat.splitlines():
        added, removed, path = line.split('\t', 2)
        out.append(
            (
                path,
                int(added) if added != '-' else 0,
                int(removed) if removed != '-' else 0,
            )
        )
    for path in extra:
        try:
            n = len((root / path).read_text(errors='replace').splitlines())
        except OSError:
            n = 0
        out.append((path, n, 0))
    return Change(out)


def generated_warnings(
    kitchen: Kitchen,
    root: Path,
    at: str | None,
    scope_globs: list[str],
    changed: list[tuple[str, int, int]],
) -> list[str]:
    """For each [[generated]] entry whose outputs exist: a Scope that covers one of its sources and none
    of its outputs is probably missing them, and the sidekick would block on the regenerated files."""
    if not kitchen.generated or not scope_globs:
        return []
    files = tracked(root, at)
    known = set(files)
    scope_res = [glob_regex(g) for g in scope_globs]
    in_scope = [path for path, _, _ in changed if path in known]
    out = []
    for g in kitchen.generated:
        outputs = [f for f in files if matches(f, list(g.output_res))]
        source = next((f for f in in_scope if matches(f, list(g.source_res))), None)
        if not outputs or source is None or matches_any(outputs, scope_res):
            continue
        text = f'Scope covers {source} but none of its generated outputs ({", ".join(g.outputs)}); add them to may write, or say why not'
        out.append(text + (f' (regenerate: {g.command})' if g.command else ''))
    return out


def matches_any(paths: list[str], patterns: list[re.Pattern]) -> bool:
    return any(matches(p, patterns) for p in paths)


def classify(
    kitchen: Kitchen,
    changed: list[tuple[str, int, int]],
    outside: list[str] | None = None,
    escalate: list[str] | None = None,
) -> dict:
    files, touched, unmapped, reasons = [], set(), [], list(escalate or [])
    for path, added, removed in changed:
        hit = [p.name for p in kitchen.profiles.values() if matches(path, p.path_res)]
        files.append(
            {'path': path, 'profiles': hit, 'added': added, 'removed': removed}
        )
        touched.update(hit)
        if not hit and not matches(path, kitchen.coverage_ignore):
            unmapped.append(path)
        if matches(path, kitchen.escalate['paths']):
            reasons.append(f'escalate path: {path}')
        if matches(path, kitchen.escalate['manifests']):
            reasons.append(f'dependency manifest: {path}')
    diff_lines = sum(a + r for _, a, r in changed)
    esc = kitchen.escalate
    if esc['max_profiles'] is not None and len(touched) > esc['max_profiles']:
        reasons.append(
            f'{len(touched)} profiles touched: {", ".join(sorted(touched))} (max {esc["max_profiles"]})'
        )
    if diff_lines > esc['max_diff_lines']:
        reasons.append(f'{diff_lines} diff lines (max {esc["max_diff_lines"]})')
    if unmapped and esc['unmapped']:
        reasons.append(
            f'{len(unmapped)} files no profile covers: {", ".join(unmapped[:5])}'
        )
    risk = 'escalated' if reasons else 'routine'
    profiles = [kitchen.profiles[n] for n in sorted(touched)]
    # A review engine sizes its lanes by the diff, so a small change to the
    # policy rules or the docs they cite may get no security lane.
    sources = {}
    for rule in kitchen.rules:
        sources.setdefault(rule.source.split('#')[0], rule.id)
    security = [
        f'{path} (its [[policy.forbid]] rules)'
        if path == CONFIG
        else f'{path} (the source of policy rule {sources[path]})'
        for path, _, _ in changed
        if path == CONFIG or (path and path in sources)
    ]
    if risk == 'escalated':
        verify = {'mode': 'unit', 'kind': 'escalated'}
        sample = 1.0
    else:
        mode = max(
            (p.verify for p in profiles), key=VERIFY_MODES.index, default='gates'
        )
        verify = {'mode': mode, 'kind': 'routine'}
        sample = max((p.sample for p in profiles), default=0.0)
    return {
        'risk': risk,
        'escalate': reasons,
        'profiles': sorted(touched),
        'unmapped': unmapped,
        'diff_lines': diff_lines,
        'verify': verify,
        'sample': sample,
        'features': sorted({f for p in profiles for f in p.features}),
        'behavioral': [p.name for p in profiles if p.commands['behavioral']],
        'landing': [p.name for p in profiles if p.commands['landing']],
        'gates': list(
            dict.fromkeys(
                c
                for p in profiles
                for stage in ('fast', 'behavioral')
                for c in p.commands[stage]
            )
        ),
        'max_batch_diff': kitchen.review['max_batch_diff'],
        'files': files,
        'outside': outside or [],
        'bookkeeping': not changed and bool(outside),
        'min_orb_size': min_orb_size(profiles),
        'scratch_setup': kitchen.scratch_setup,
        'min_free_gib': kitchen.min_free_gib,
        'landing_plan': kitchen.landing_plan,
        'after_landing': kitchen.after_landing,
        'security': security,
        'generated_inputs': [
            path
            for path, _, _ in changed
            if any(matches(path, p.generated_input_res) for p in profiles)
        ],
    }


QUEUE_STALE_S = 60


def min_orb_size(profiles: list[Profile]) -> dict | None:
    """The largest orb size the profiles ask for, and the profiles that ask for it (sorted); None when none asks."""
    asked = [p for p in profiles if p.min_orb_size]
    if not asked:
        return None
    size = max((p.min_orb_size for p in asked), key=ORB_SIZES.index)
    return {
        'size': size,
        'profiles': sorted(p.name for p in asked if p.min_orb_size == size),
    }


def acquire_slot(lock_dir: Path, prefix: str, slots: int, on_wait=None):
    """Holds one of `slots` machine-wide locks named <prefix>-<i>.lock; returns
    the open file and the seconds spent waiting for it. Waiters queue in
    arrival order: each keeps a ticket in <prefix>-queue/, named for when it
    arrived and touched while it waits, and only the `slots` oldest tickets
    try the locks, so a gate that came later never takes a slot first. A
    ticket untouched for QUEUE_STALE_S belongs to a waiter that died and is
    dropped. on_wait(position, waiting) is called when the position changes."""
    start = time.monotonic()
    queue = lock_dir / f'{prefix}-queue'
    queue.mkdir(parents=True, exist_ok=True)
    ticket = queue / f'{time.time_ns():020d}-{os.getpid()}'
    ticket.touch()
    last = None
    try:
        while True:
            ticket.touch()
            now = time.time()
            live = []
            for t in sorted(queue.iterdir()):
                try:
                    if t != ticket and now - t.stat().st_mtime > QUEUE_STALE_S:
                        t.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                live.append(t)
            pos = live.index(ticket) if ticket in live else 0
            if pos < slots:
                for i in range(slots):
                    f = open(lock_dir / f'{prefix}-{i}.lock', 'w')  # noqa: SIM115 - held open as the slot until the gate ends
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return f, round(time.monotonic() - start, 1)
                    except BlockingIOError:
                        f.close()
            if on_wait and pos != last:
                on_wait(pos + 1, len(live))
                last = pos
            time.sleep(float(os.environ.get('PSTACK_KITCHEN_SLOT_POLL_S', '2')))
    finally:
        ticket.unlink(missing_ok=True)


# Heavy profiles share max_parallel_heavy slots across every kitchen on the
# machine, so a verifier's build never races the sidekick's.
def heavy_slot(root: Path, kitchen: Kitchen):
    """The held heavy slot and the seconds spent waiting for it."""
    slots = kitchen.max_parallel_heavy
    plural = 's' if slots > 1 else ''

    def queued(pos, n):
        print(
            f'kitchen: queued {pos} of {n} for {slots} heavy slot{plural}',
            file=sys.stderr,
            flush=True,
        )

    slot, waited = acquire_slot(state_dir(root).parent, 'heavy', slots, queued)
    if waited >= 2:
        print(
            f'kitchen: waited {waited:.0f}s for one of {slots} heavy slot{plural}',
            file=sys.stderr,
        )
    return slot, waited


# Every gate takes one of the machine's gate slots, shared by all kitchens on
# it, so two runs queue their test suites instead of running them at once and
# slowing both past the per-step budget. The size is the host's: [machine]
# gate_slots in the roster, else PSTACK_KITCHEN_GATE_SLOTS, else one slot per
# eight cores.
def machine_gate_slots() -> int:
    env = os.environ.get('PSTACK_KITCHEN_GATE_SLOTS')
    if env:
        return max(1, int(env))
    path = roster_path()
    try:
        slots = tomllib.loads(path.read_text()).get('machine', {}).get('gate_slots')
    except (OSError, tomllib.TOMLDecodeError):
        slots = None
    return max(1, int(slots)) if slots else max(1, (os.cpu_count() or 8) // 8)


WRAPPED = 'KITCHEN_WRAPPED'


def wrap_of(kitchen: Kitchen, p: Profile) -> str:
    return kitchen.wrap if p.wrap is None else p.wrap


# A wrapped profile (a toolchain that exists only inside `nix develop` and the
# like) enters its wrap once per gate: this script re-runs itself inside it
# and writes its result to a file, since a wrap's shell hook may print to
# stdout. The outer run keeps the heavy slot.
def child_args(inv: 'Invocation') -> list[str]:
    """The global options a child kitchen.py (re-run inside a wrap) is given to read the same kitchen: the resolved --repo, and --config and --at
    when set. kitchen_core/worker.py, the process boundary of the detached gate and brief-verify children, shares the --repo and --config part."""
    return [
        '--repo',
        str(repo_root(inv.root)),
        *(['--config', inv.config] if inv.config else []),
        *(['--at', inv.at] if inv.at else []),
    ]


def run_wrapped(
    inv: 'Invocation',
    root: Path,
    wrap: str,
    profile: str,
    stage: str,
    log_dir: Path,
    keep_going: bool,
    only: int | None,
    env: dict[str, str],
) -> dict:
    result = log_dir / f'{profile}-{stage}-result.json'
    result.unlink(missing_ok=True)
    inner = [
        sys.executable,
        str(Path(__file__).resolve()),
        *child_args(inv),
        'gate',
        profile,
        stage,
        '--log-dir',
        str(log_dir),
        '--result',
        str(result),
    ]
    inner += ['--keep-going'] if keep_going else []
    inner += ['--only', str(only)] if only is not None else []
    log = log_dir / f'{profile}-{stage}-wrap.log'
    start = time.monotonic()
    with open(log, 'w') as out:
        code = subprocess.run(
            ['bash', '-c', f'{wrap} {shlex.join(inner)}'],
            cwd=root,
            stdout=out,
            stderr=subprocess.STDOUT,
            env={**env, WRAPPED: '1'},
            check=False,
        ).returncode
    if result.exists():
        return json.loads(result.read_text())
    tail = log.read_text(errors='replace').splitlines()[-20:]
    return {
        'profile': profile,
        'stage': stage,
        'passed': False,
        'commands': [
            {
                'command': f'{wrap} (wrap)',
                'exit': code or 1,
                'seconds': round(time.monotonic() - start, 1),
                'log': str(log),
                'tail': tail,
            }
        ],
    }


# Every command sees PSTACK_KITCHEN_ROLE (sidekick or verifier), so a repo's
# scripts can give each role its own ports, emulators, and data: a verifier
# and the sidekick run at the same time on one machine.
ROLE = 'PSTACK_KITCHEN_ROLE'
ROLES = ('sidekick', 'verifier')
# The commit a step or unit is checked against, so an affected-only command
# covers every commit of a multi-commit step (turbo --filter=...[$BASE]).
BASE = 'PSTACK_KITCHEN_STEP_BASE'


def gate_tmp_base() -> Path:
    """Where gate TMPDIRs go: short, so sockets nested under them fit."""
    env = os.environ.get('PSTACK_KITCHEN_GATE_TMP')
    if env:
        return Path(env)
    # macOS's own $TMPDIR (/var/folders/...) is already ~50 bytes deep.
    return Path('/tmp') if os.access('/tmp', os.W_OK) else Path(tempfile.gettempdir())


def sweep_gate_tmp(base: Path) -> None:
    """Remove TMPDIRs of gates that died without cleaning up (kill -9)."""
    for d in base.glob('kg-*-*'):
        try:
            pid = int(d.name.split('-')[1])
            if d.stat().st_uid != os.getuid():
                continue
            os.kill(pid, 0)
        except ProcessLookupError:
            shutil.rmtree(d, ignore_errors=True)
        except (ValueError, OSError):
            continue


def child_env(root: Path, role: str, base: str | None) -> dict[str, str]:
    """The environment the commands of a gate or a brief's Verify block run in: this process's, with the role and, for a --base, the commit it names."""
    env = {**os.environ, ROLE: role}
    if base:
        sha = git(
            root, 'rev-parse', '--verify', '--quiet', f'{base}^{{commit}}', check=False
        ).strip()
        if not sha:
            raise KitchenError(f'--base {base} is not a commit')
        env[BASE] = sha
    return env


def run_gate(
    inv: 'Invocation',
    root: Path,
    kitchen: Kitchen,
    profile: str,
    stage: str,
    log_dir: Path | None,
    keep_going: bool = False,
    only: int | None = None,
    result: Path | None = None,
    role: str | None = None,
    base: str | None = None,
) -> dict:
    role = role or os.environ.get(ROLE) or 'sidekick'
    env = child_env(root, role, base)
    if role not in ROLES:
        raise KitchenError(f'role must be sidekick or verifier, not {role}')
    if profile not in kitchen.profiles:
        raise KitchenError(
            f'no profile {profile}; profiles: {", ".join(kitchen.profiles)}'
        )
    p = kitchen.profiles[profile]
    commands = list(enumerate(p.commands[stage]))
    if only is not None:
        if not 0 <= only < len(commands):
            raise KitchenError(
                f'--only {only}: {profile}.{stage} has {len(commands)} commands, numbered from 0'
            )
        commands = [commands[only]]
    log_dir = log_dir or state_dir(root) / 'logs' / time.strftime('%Y%m%dT%H%M%S')
    log_dir.mkdir(parents=True, exist_ok=True)
    inside = os.environ.get(WRAPPED) == '1'
    wrap = wrap_of(kitchen, p)
    # Each gate gets its own TMPDIR, removed when it ends. Tools and `nix
    # develop` (which makes a nix-shell.* directory there and never removes it
    # after --command) otherwise left hundreds of directories in /tmp: 6 GB in
    # two days of one kitchen. The path stays short: tools nest unix sockets
    # under it (mbx: nix-shell.*/mbx-session-*/cache-agent.sock), and a socket
    # path has 104-108 bytes.
    tmp = None
    if commands and not inside:
        tmp_base = gate_tmp_base()
        sweep_gate_tmp(tmp_base)
        tmp = tempfile.mkdtemp(prefix=f'kg-{os.getpid()}-', dir=tmp_base)
        env['TMPDIR'] = tmp
    try:
        out = _run_gate(
            inv,
            root,
            kitchen,
            p,
            profile,
            stage,
            commands,
            log_dir,
            keep_going,
            only,
            result,
            role,
            inside,
            wrap,
            env,
        )
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if commands and not inside and only is None:
        record_timing(root, profile, stage, role, out)
    return out


def run_setup(inv: 'Invocation', role: str = 'verifier') -> dict:
    """Prepare a bare worktree the repo's way: [scratch].setup, in order, inside the wrap entered
    once, from the repo root, as `role`. Fail-fast. No gate slot or retry; only a verifier's run
    is a timing sample, since it is the one the verifier's deadline budgets for."""
    root, kitchen, _ = open_kitchen(inv)
    log_dir = state_dir(root) / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / f'setup-{time.strftime("%Y%m%dT%H%M%S")}-{os.getpid()}.log'
    if not kitchen.scratch_setup:
        return {
            'passed': True,
            'commands': kitchen.scratch_setup,
            'exit': 0,
            'seconds': 0.0,
            'log': None,
            'tail': [],
        }
    script = 'set -e\n' + ''.join(
        f'echo {shlex.quote("+ " + c)}\n{c}\n' for c in kitchen.scratch_setup
    )
    inner = f'bash -c {shlex.quote(script)}'
    start = time.monotonic()
    with open(log, 'w') as out:
        code = subprocess.run(
            ['bash', '-c', f'{kitchen.wrap} {inner}' if kitchen.wrap else inner],
            cwd=root,
            stdout=out,
            stderr=subprocess.STDOUT,
            env={**os.environ, ROLE: role},
            check=False,
        ).returncode
    seconds = round(time.monotonic() - start, 1)
    if role == 'verifier':
        record_setup_timing(root, code == 0, seconds)
    return {
        'passed': code == 0,
        'commands': kitchen.scratch_setup,
        'exit': code,
        'seconds': seconds,
        'log': str(log),
        'tail': [] if code == 0 else log.read_text(errors='replace').splitlines()[-20:],
    }


def setup_text(r: dict) -> str:
    """What `setup` says of a run_setup result."""
    if r['passed']:
        return (
            f'setup: ok ({len(r["commands"])} commands'
            + (f', log {r["log"]}' if r['log'] else '')
            + ')'
        )
    return f'setup: FAIL exit {r["exit"]} (log {r["log"]})\n' + '\n'.join(
        f'  | {t}' for t in r['tail']
    )


TIMINGS = 'timings.tsv'


def append_timing(root: Path, row: list[str]) -> None:
    """Under the file's lock: state_sync replaces the file, and a row written while it merges would go with the old one."""
    path = state_dir(root) / TIMINGS
    with ledger_lock(path), open(path, 'a') as f:
        f.write('\t'.join(row) + '\n')


def record_timing(root: Path, profile: str, stage: str, role: str, g: dict) -> None:
    """One row per whole gate run, so verify can size its timeout: epoch, profile, stage, role, pass or
    fail, command seconds, gate-slot wait, heavy-slot wait, wall seconds. Readers index by position and
    accept the seven-column rows older builds wrote."""
    secs = round(sum(c['seconds'] for c in g['commands']), 1)
    row = [
        str(int(time.time())),
        profile,
        stage,
        role,
        'pass' if g['passed'] else 'fail',
        str(secs),
        str(round(g.get('waited', 0.0), 1)),
        str(round(g.get('heavy_waited', 0.0), 1)),
        str(round(g.get('wall', secs), 1)),
    ]
    try:
        append_timing(root, row)
    except OSError:
        pass


def deadline_text(r: dict) -> str:
    gate = (
        f'3 x {r["gate_seconds"] / 60:.0f}m gates'
        if r['gate_seconds']
        else '3 x 0m gates (none measured)'
    )
    setup = ''
    if r['setup_measured']:
        setup = f' + {r["setup_seconds"] / 60:.0f}m setup'
    elif r['setup_measured'] is False:
        setup = ' + setup unmeasured'
    load = (
        f', x{r["factor"]:g} for load {r["load1"]:g} on {r["cores"]} cores'
        if r['factor'] > 1
        else f', load {r["load1"]:g} on {r["cores"]} cores'
    )
    floor = ''
    if r['minutes'] == r['floor']:
        more = r['profiles'] - 1
        floor = (
            f' (floor {r["floor"]}m: 45m + 15m x {more} more profile{"s" if more > 1 else ""})'
            if more > 0
            else f' (floor {r["floor"]}m)'
        )
    return f'deadline {r["minutes"]}m{floor}: {gate}{setup}{load}'


def record_setup_timing(root: Path, passed: bool, seconds: float) -> None:
    """A setup run is its own row kind (profile "-", stage setup), so no gate sample ever includes it."""
    row = [
        str(int(time.time())),
        '-',
        'setup',
        'verifier',
        'pass' if passed else 'fail',
        str(seconds),
    ]
    try:
        append_timing(root, row)
    except OSError:
        pass


def setup_timing(root: Path) -> float | None:
    """The latest passing, nonempty setup run in seconds, or None when none was recorded."""
    path = state_dir(root) / TIMINGS
    last = None
    if path.exists():
        for line in path.read_text().splitlines():
            f = line.split('\t')
            if len(f) >= 6 and f[1] == '-' and f[2] == 'setup' and f[4] == 'pass':
                last = float(f[5])
    return last


def last_setup_run(root: Path) -> tuple[int, bool] | None:
    """The latest setup run, whatever its outcome: (when it ended, whether it passed), or None when none was recorded."""
    path = state_dir(root) / TIMINGS
    last = None
    if path.exists():
        for line in path.read_text().splitlines():
            f = line.split('\t')
            if len(f) >= 6 and f[1] == '-' and f[2] == 'setup':
                last = (int(f[0]), f[4] == 'pass')
    return last


def host_load() -> tuple[float, int]:
    """One-minute load and cores; PSTACK_KITCHEN_LOAD="<load1> <cores>" overrides both (tests)."""
    raw = os.environ.get('PSTACK_KITCHEN_LOAD')
    if raw:
        parts = raw.split()
        try:
            if len(parts) != 2 or float(parts[0]) < 0 or int(parts[1]) < 1:
                raise ValueError
            return float(parts[0]), int(parts[1])
        except ValueError:
            raise KitchenError(
                'PSTACK_KITCHEN_LOAD: expected "<load1> <cores>", such as "22 16"'
            ) from None
    try:
        return os.getloadavg()[0], os.cpu_count() or 1
    except OSError:
        return 0.0, os.cpu_count() or 1


def free_gib(path: Path) -> float:
    """Free disk in GiB at the nearest existing ancestor of `path`, to one decimal; PSTACK_KITCHEN_FREE_GIB overrides it (tests)."""
    raw = os.environ.get('PSTACK_KITCHEN_FREE_GIB')
    if raw:
        try:
            value = float(raw)
            if not math.isfinite(value) or value < 0:
                raise ValueError
            return round(value, 1)
        except ValueError:
            raise KitchenError(
                'PSTACK_KITCHEN_FREE_GIB: expected a number of GiB, such as "31.2"'
            ) from None
    near = path.absolute()
    while not near.exists() and near != near.parent:
        near = near.parent
    return round(shutil.disk_usage(near).free / 2**30, 1)


def verify_deadline(root: Path, profiles: list[str], with_setup: bool) -> dict:
    """The default verifier deadline in minutes and the parts it came from:
    max(45 + 15 x (profiles - 1), ceil((3 x gate seconds + setup seconds) x min(3, max(1, load1 / cores)) / 60)),
    with the profile count never under one."""
    gates = gate_timing(root, profiles, 'behavioral')
    setup = (setup_timing(root) or 0.0) if with_setup else 0.0
    load1, cores = host_load()
    factor = min(3.0, max(1.0, load1 / cores))
    raw = (3 * gates['seconds'] + setup) * factor / 60
    floor = 45 + 15 * max(0, len(profiles) - 1)
    minutes = max(floor, math.ceil(raw))
    return {
        'minutes': minutes,
        'floor': floor,
        'profiles': len(profiles),
        'gate_seconds': gates['seconds'],
        'setup_seconds': setup,
        'setup_measured': setup_timing(root) is not None if with_setup else None,
        'load1': round(load1, 1),
        'cores': cores,
        'factor': round(factor, 2),
        'unmeasured': gates['unmeasured'],
    }


def passing_runs(
    root: Path,
    profiles: list[str],
    stage: str,
    since: float = 0,
    before: float = math.inf,
) -> dict[str, list[float]]:
    """Each profile's passing runs of a stage, oldest first, in seconds; with since and before, those that ended from since on and before before."""
    runs: dict[str, list[float]] = {p: [] for p in profiles}
    path = state_dir(root) / TIMINGS
    if path.exists():
        for line in path.read_text().splitlines():
            f = line.split('\t')
            if (
                len(f) >= 6
                and f[1] in runs
                and f[2] == stage
                and f[4] == 'pass'
                and since <= float(f[0]) < before
            ):
                runs[f[1]].append(float(f[5]))
    return runs


def gate_timing(root: Path, profiles: list[str], stage: str, last: int = 10) -> dict:
    """The slowest of each profile's last passing runs of a stage, and their sum:
    a verifier runs the profiles one after another."""
    runs = passing_runs(root, profiles, stage)
    slowest = {p: max(r[-last:]) for p, r in runs.items() if r}
    return {
        'stage': stage,
        'profiles': slowest,
        'seconds': round(sum(slowest.values()), 1),
        'unmeasured': [p for p in profiles if p not in slowest],
    }


def gate_median(
    root: Path, profiles: list[str], stage: str, last: int = 10, floor: int = 3
) -> dict:
    """The median of each profile's last `last` passing runs of a stage, with how many runs it is over. A profile with fewer than `floor` passing
    runs is unmeasured: two runs say little about what a gate usually takes. gate_timing's maximum, not this, sets the verifier deadline."""
    runs = passing_runs(root, profiles, stage)
    measured = {
        p: {'seconds': statistics.median(r[-last:]), 'runs': len(r[-last:])}
        for p, r in runs.items()
        if len(r) >= floor
    }
    return {
        'stage': stage,
        'profiles': measured,
        'unmeasured': [p for p in profiles if p not in measured],
    }


# A gate is much slower when its median grew by half and by at least this many seconds, so a two-second lint that takes four is no news.
SLOWER_FACTOR = 1.5
SLOWER_SECONDS = 30


def slow_gates(inv: 'Invocation', since: float) -> list[dict]:
    """The gates whose passing runs from `since` on (a kitchen run's start) have a median over their budget_s, or much slower than the median of the
    last ten passing runs before it. The second needs three runs on each side; a budget is judged on any run."""
    root, kitchen, _ = open_kitchen(inv)
    found = []
    for p in kitchen.profiles.values():
        for stage in STAGES:
            now = passing_runs(root, [p.name], stage, since=since)[p.name]
            if not now:
                continue
            past = passing_runs(root, [p.name], stage, before=since)[p.name][-10:]
            median, budget = statistics.median(now), p.budget_s.get(stage)
            earlier = statistics.median(past) if min(len(now), len(past)) >= 3 else None
            over = budget is not None and median > budget
            slower = (
                earlier is not None
                and median >= SLOWER_FACTOR * earlier
                and median - earlier >= SLOWER_SECONDS
            )
            if over or slower:
                found.append(
                    {
                        'gate': f'{p.name} {stage}',
                        'seconds': median,
                        'runs': len(now),
                        'budget_s': budget if over else None,
                        'earlier': earlier if slower else None,
                        'earlier_runs': len(past),
                    }
                )
    return found


def _run_gate(
    inv: 'Invocation',
    root: Path,
    kitchen: Kitchen,
    p: Profile,
    profile: str,
    stage: str,
    commands: list,
    log_dir: Path,
    keep_going: bool,
    only: int | None,
    result: Path | None,
    role: str,
    inside: bool,
    wrap: str,
    env: dict[str, str],
) -> dict:
    # A heavy gate takes the heavy slot first and the machine gate slot second,
    # so one waiting for a build to finish holds nothing the other kitchens'
    # gates need; every heavy gate takes them in that order, so none deadlock.
    held = contextlib.ExitStack()
    with held:
        waited, heavy_waited = 0.0, 0.0
        if commands and not inside:
            if stage in p.heavy:
                slot, heavy_waited = heavy_slot(root, kitchen)
                held.enter_context(slot)
            slots = machine_gate_slots()

            def queued(pos, n):
                print(
                    f'kitchen: queued {pos} of {n} for {slots} machine gate slot{"s" if slots > 1 else ""}',
                    file=sys.stderr,
                    flush=True,
                )

            pool, waited = acquire_slot(state_dir(root).parent, 'gate', slots, queued)
            held.enter_context(pool)
            if waited >= 2:
                print(
                    f'kitchen: waited {waited:.0f}s for one of {slots} machine gate slots',
                    file=sys.stderr,
                )
        start = time.monotonic()
        if wrap and commands and not inside:
            out = run_wrapped(
                inv, root, wrap, profile, stage, log_dir, keep_going, only, env
            )
        else:
            out = _run_commands(
                profile,
                stage,
                commands,
                log_dir,
                keep_going,
                result,
                role,
                root,
                waited,
                env,
                p.retry_under_load,
                p.allow_no_tests,
            )
        out['waited'] = waited
        if commands and not inside:
            out.update(
                heavy_waited=heavy_waited, wall=round(time.monotonic() - start, 1)
            )
        return out


def _run_commands(
    profile: str,
    stage: str,
    commands: list,
    log_dir: Path,
    keep_going: bool,
    result: Path | None,
    role: str,
    root: Path,
    waited: float,
    env: dict[str, str],
    retry: bool,
    allow_no_tests: list[str],
) -> dict:
    results = []
    for i, cmd in commands:
        log = log_dir / f'{profile}-{stage}-{i}.log'
        start = time.monotonic()
        code = run_command(root, cmd, log, env)
        r = {
            'command': cmd,
            'exit': code,
            'seconds': round(time.monotonic() - start, 1),
            'log': str(log),
        }
        load = overloaded() if code != 0 else None
        if load is not None and retry:
            # A suite that times out on a loaded machine is not a broken
            # change: it gets one rerun, recorded as flaky when it passes.
            first = log.with_name(f'{log.stem}.first.log')
            log.rename(first)
            code = run_command(root, cmd, log, env)
            r.update(
                exit=code,
                seconds=round(time.monotonic() - start, 1),
                retried={
                    'load': load,
                    'first_exit': r['exit'],
                    'first_log': str(first),
                },
                flaky=code == 0,
            )
        elif load is not None:
            # A profile that refuses the rerun keeps the failure; the rerun
            # only says whether it depends on timing.
            again = log.with_name(f'{log.stem}.rerun.log')
            r['rerun'] = {
                'load': load,
                'exit': run_command(root, cmd, again, env),
                'log': str(again),
            }
        r.update(no_tests_result(cmd, code, log, allow_no_tests))
        if not command_passed(r):
            r['tail'] = log.read_text(errors='replace').splitlines()[-20:]
        results.append(r)
        if not command_passed(r) and not keep_going:
            break
    out = {
        'profile': profile,
        'stage': stage,
        'role': role,
        'passed': all(command_passed(r) for r in results),
        'commands': results,
        'waited': waited,
    }
    if result:
        result.write_text(json.dumps(out))
    return out


def run_command(root: Path, cmd: str, log: Path, env: dict[str, str]) -> int:
    with open(log, 'w') as out:
        return subprocess.run(
            ['bash', '-c', cmd],
            cwd=root,
            stdout=out,
            stderr=subprocess.STDOUT,
            env=env,
            check=False,
        ).returncode


ANSI = re.compile(r'\x1b\[[0-9;]*m')
# The line each runner sums a run up in, after the `pkg:task: ` prefix a task runner (turbo, pnpm -r) may put before it.
TEST_SUMMARY = re.compile(
    r"""^(?:[\w@./#:-]+(?:[ ][\w:-]+)?:[ ])?\s*(?:
        No[ ](?:affected[ ])?test[ ]files[ ]found                  # vitest --passWithNoTests, vitest related
      | Tests\s+(?:no[ ]tests|\d+[ ](?:passed|failed|skipped|todo|expected[ ]fail))\b  # vitest
      | The[ ]following[ ]filters[ ]did[ ]not[ ]match[ ]any[ ]test[ ]files  # bun test --pass-with-no-tests
      | (?:\d+[ ]pass|[1-9]\d*[ ]fail)\b                          # bun test
      | Summary[ ]\[[^]]*\]\s+\d+(?:/\d+)?[ ]tests?[ ]run:        # cargo nextest
      | test[ ]result:[ ]                                          # cargo test
      | (?:=+[ ])?(?:no[ ]tests[ ]ran|[1-9]\d*[ ](?:passed|failed|skipped|deselected|xfailed|xpassed))
        (?:,[ ]\d+[ ][a-z ]+)*[ ]in[ ][\d.]+s\b                    # pytest
    )""",
    re.X,
)
TESTS_RAN = re.compile(
    r'\b[1-9]\d* (?:pass|fail|passed|failed|xfailed|xpassed|errors?|expected fail|measured)\b'
)


def ran_no_tests(log: Path) -> bool:
    """Whether the test runners' own summaries in a command's output say that no test ran: at least one summary, and none that counts a test. A
    skipped or filtered-out test did not run. Output with no summary this knows (a linter, another runner) says nothing, so it is False."""
    summaries = [
        line
        for line in ANSI.sub('', log.read_text(errors='replace')).splitlines()
        if TEST_SUMMARY.match(line)
    ]
    return bool(summaries) and not any(TESTS_RAN.search(line) for line in summaries)


def no_tests_result(cmd: str, code: int, log: Path, allowed: list[str]) -> dict:
    """The `no_tests` entry of a command that exited 0 and ran no test: `allowed` when the kitchen file lists it, else `refused`."""
    if code != 0 or not ran_no_tests(log):
        return {}
    return {'no_tests': 'allowed' if cmd in allowed else 'refused'}


def command_passed(r: dict) -> bool:
    return r['exit'] == 0 and r.get('no_tests') != 'refused'


def no_tests_lines(where: str, commands: list[dict]) -> list[str]:
    """One line per command that ran no test. kitchen_core/step.py reads the allowed ones back from a step's log, and gate_failures the refused."""
    lines = []
    for r in commands:
        if verdict := r.get('no_tests'):
            allowed = verdict == 'allowed'
            lines.append(
                f'no tests ran{" (allowed)" if allowed else ""}: {where}: {" ".join(r["command"].split())}'
            )
            if not allowed:
                lines.append(
                    "  it exited 0 but its runner counted no test, so it proves nothing: fix what it selects, or list a gate that may run none in its profile's allow_no_tests"
                )
    return lines


def _complete(text: str) -> bool:
    """bash reads `text` as whole commands: no open quote, loop, or heredoc
    (bash -n passes an unterminated heredoc with only a warning)."""
    if text.rstrip().endswith('\\'):
        return False
    r = subprocess.run(
        ['bash', '-n', '-c', text], capture_output=True, text=True, check=False
    )
    return r.returncode == 0 and not r.stderr.strip()


USAGE_LINE = re.compile(r'^\s*usage:', re.I)


def output_summary(log: Path) -> dict:
    """What a passing Verify command printed, in brief: its line count and last line, so a reader sees a test run's summary, or that none ran. A
    command whose output opens with a usage line printed its help, which exits 0 too, and gets a warning."""
    lines = [l for l in log.read_text(errors='replace').splitlines() if l.strip()]
    found = {'lines': len(lines), 'last': lines[-1].strip()[:200] if lines else ''}
    if lines and USAGE_LINE.match(lines[0]):
        found['warn'] = (
            'its output opens with a usage line: it may have printed help instead of running'
        )
    return found


VERIFY_FENCES = ('bash', 'sh', 'shell')
# What a Verify section may show beside its commands. Any other kind is refused: a ```zsh check left out in silence would pass unproved.
EXAMPLE_FENCES = (
    'text', 'txt', 'output', 'log', 'json', 'yaml', 'toml', 'xml', 'html', 'csv', 'diff', 'markdown', 'md',
)  # fmt: skip


def brief_verify_commands(brief: Path) -> list[str]:
    """The commands of every shell block (```bash, ```sh, ```shell or a bare
    fence) in the brief's ## Verify section, in order, as finish reruns them. A
    text, data or diff block beside one is an example, such as expected output,
    and is not run; a section with a block of any other kind, or with no shell
    block, is refused. A command ends where bash reads a complete
    one, so a continued line, a heredoc, or a loop is one command; blank and
    comment lines are skipped. A block of `none` has none, as has no Verify
    section; a section with text and no fenced block is refused."""
    lines = brief.read_text().splitlines()
    headings = playbooks_module().section_headings(lines)
    try:
        start = next(i for i in headings if lines[i].strip() == '## Verify') + 1
    except StopIteration:
        return []
    end = next((i for i in headings if i >= start), len(lines))
    section = lines[start:end]
    fences = playbooks_module()
    opened = [fences.FENCE.match(x) for x in section]
    if not any(opened):
        if '\n'.join(section).strip().strip('"`').lower() in ('', 'none'):
            return []
        raise KitchenError(f'{brief}: the Verify section has text outside a ``` block')
    blocks, other, i = [], '', 0
    while i < len(section):
        if fence := opened[i]:
            close = next(
                (
                    j
                    for j in range(i + 1, len(section))
                    if fences.fence_close(section[j], fence.group(1))
                ),
                len(section),
            )
            info = section[i][fence.end() :].split()
            if close == len(section):
                raise KitchenError(
                    f'{brief}: a code block of the Verify section never closes, so the blocks after it cannot be told apart'
                )
            if not info or info[0].lower() in VERIFY_FENCES:
                blocks.append(section[i + 1 : close])
            elif info[0].lower() not in EXAMPLE_FENCES:
                raise KitchenError(
                    f'{brief}: the Verify section has a ```{info[0]} block; finish runs ```bash blocks'
                )
            elif any(
                m
                and m.group(1)[0] == fence.group(1)[0]
                and len(m.group(1)) >= len(fence.group(1))
                for m in opened[i + 1 : close]
            ):
                raise KitchenError(
                    f'{brief}: the ```{info[0]} block of the Verify section does not close before the next block'
                )
            else:
                other = other or info[0]
            i = close
        elif fences.FENCE.match(section[i].lstrip()):
            raise KitchenError(
                f'{brief}: the Verify section has an indented code block; start its fence at the beginning of the line'
            )
        i += 1
    if not blocks:
        raise KitchenError(
            f'{brief}: the Verify section has only a ```{other} block; finish runs ```bash blocks'
        )
    commands = []
    for block in blocks:
        if (
            '\n'.join(x for x in block if not x.lstrip().startswith('#'))
            .strip()
            .strip('"`')
            .lower()
            == 'none'
        ):
            continue
        chunk = []
        for line in block:
            chunk.append(line)
            if all(not x.strip() or x.lstrip().startswith('#') for x in chunk):
                chunk = []
                continue
            if _complete('\n'.join(chunk)):
                commands.append('\n'.join(chunk).strip())
                chunk = []
        if chunk:
            commands.append('\n'.join(chunk).strip())
    return commands


def run_brief_verify(
    inv: 'Invocation',
    root: Path,
    kitchen: Kitchen,
    brief: Path,
    log_dir: Path | None,
    result: Path | None = None,
    role: str | None = None,
    base: str | None = None,
) -> dict:
    """Every command of the brief's Verify block, exactly as written, each in its
    own bash from the repo root, inside [run].wrap entered once, holding one
    machine gate slot. Every command runs even after one fails."""
    role = role or os.environ.get(ROLE) or 'sidekick'
    env = child_env(root, role, base)
    commands = brief_verify_commands(brief)
    log_dir = log_dir or state_dir(root) / 'logs' / time.strftime('%Y%m%dT%H%M%S')
    log_dir.mkdir(parents=True, exist_ok=True)
    inside = os.environ.get(WRAPPED) == '1'
    out = {
        'brief': str(brief),
        'role': role,
        'passed': True,
        'commands': [],
        'waited': 0.0,
    }
    if not commands:
        return out
    pool, tmp = None, None
    if not inside:
        slots = machine_gate_slots()
        pool, out['waited'] = acquire_slot(
            state_dir(root).parent,
            'gate',
            slots,
            lambda pos, n: print(
                f'kitchen: queued {pos} of {n} for {slots} machine gate slot{"s" if slots > 1 else ""}',
                file=sys.stderr,
                flush=True,
            ),
        )
        tmp = tempfile.mkdtemp(prefix=f'kg-{os.getpid()}-', dir=gate_tmp_base())
        env['TMPDIR'] = tmp
    try:
        if kitchen.wrap and not inside:
            wrapped = log_dir / 'verify-result.json'
            wrapped.unlink(missing_ok=True)
            inner = [
                sys.executable,
                str(Path(__file__).resolve()),
                *child_args(inv),
                'brief-verify',
                str(brief),
                '--log-dir',
                str(log_dir),
                '--result',
                str(wrapped),
                '--role',
                role,
            ]
            log = log_dir / 'verify-wrap.log'
            start = time.monotonic()
            with open(log, 'w') as f:
                code = subprocess.run(
                    ['bash', '-c', f'{kitchen.wrap} {shlex.join(inner)}'],
                    cwd=root,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    env={**env, WRAPPED: '1'},
                    check=False,
                ).returncode
            if wrapped.exists():
                out['commands'] = json.loads(wrapped.read_text())['commands']
            else:
                out['commands'] = [
                    {
                        'command': f'{kitchen.wrap} (wrap)',
                        'exit': code or 1,
                        'log': str(log),
                        'seconds': round(time.monotonic() - start, 1),
                        'tail': log.read_text(errors='replace').splitlines()[-20:],
                    }
                ]
        else:
            allowed = [c for p in kitchen.profiles.values() for c in p.allow_no_tests]
            for i, cmd in enumerate(commands):
                log = log_dir / f'verify-{i}.log'
                start = time.monotonic()
                code = run_command(root, cmd, log, env)
                r = {
                    'command': cmd,
                    'exit': code,
                    'seconds': round(time.monotonic() - start, 1),
                    'log': str(log),
                }
                r.update(no_tests_result(cmd, code, log, allowed))
                if not command_passed(r):
                    r['tail'] = log.read_text(errors='replace').splitlines()[-20:]
                else:
                    r.update(output_summary(log))
                out['commands'].append(r)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        if pool:
            pool.close()
    out['passed'] = all(command_passed(r) for r in out['commands'])
    if result:
        result.write_text(json.dumps(out))
    return out


def overloaded() -> float | None:
    """The one-minute load when it is over PSTACK_KITCHEN_RETRY_LOAD per core
    (default 1.0; `off` never retries), else None."""
    limit = os.environ.get('PSTACK_KITCHEN_RETRY_LOAD', '1.0')
    if limit == 'off':
        return None
    try:
        load = os.getloadavg()[0]
    except OSError:
        return None
    return round(load, 1) if load > float(limit) * (os.cpu_count() or 1) else None


ALLOW = re.compile(r'kitchen-allow:\s*([a-z0-9-]+(?:\s*,\s*[a-z0-9-]+)*)')
TEST_TOUCH_WAIVER = re.compile(
    r'(?m)^[ \t]*kitchen-allow:[ \t]*test-touch[ \t]+(\S.*?)[ \t]*$'
)


def test_touch_waiver(root: Path, base: str, head: str) -> tuple[str, str] | None:
    """(commit, reason) of the newest commit in base..head whose message carries `kitchen-allow: test-touch <reason>`: a change whose source
    needs no test (a type-only edit, a rename) says why in its own history, where the review sees it. A trailer with no reason waives nothing."""
    log = git(root, 'log', '--format=%H%x00%B%x01', f'{base}..{head}')
    for entry in log.split('\x01'):
        sha, _, body = entry.strip('\n').partition('\x00')
        m = TEST_TOUCH_WAIVER.search(body)
        if sha and m:
            return sha, m.group(1)
    return None


# Added lines that break a forbid rule, unless the line carries
# `kitchen-allow: <id>` with the reason beside it; and profiles that require
# tests whose source changed with no test change.
def check_policy(
    root: Path, kitchen: Kitchen, args
) -> tuple[list[dict], tuple[str, str] | None]:
    """The findings, and the (commit, reason) of a test-touch waiver that let a source change with no test through, or None."""
    if args.working_tree:
        diff = git(root, 'diff', *DIFF_OPTS, '-U0', 'HEAD')
    else:
        if not args.base:
            raise KitchenError('give --base REV [--head REV] or --working-tree')
        diff = git(
            root, 'diff', *DIFF_OPTS, '-U0', f'{args.base}...{args.head or "HEAD"}'
        )
    findings, path, line_no = [], None, 0
    for line in diff.splitlines():
        if line.startswith('+++ '):
            path = line[6:] if line.startswith('+++ b/') else None
        elif line.startswith('@@'):
            m = re.search(r'\+(\d+)', line)
            line_no = int(m.group(1)) if m else 0
        elif line.startswith('+') and path:
            text = line[1:]
            allowed = {
                a.strip() for m in ALLOW.finditer(text) for a in m.group(1).split(',')
            }
            for rule in kitchen.rules:
                if (
                    rule.id not in allowed
                    and matches(path, rule.paths)
                    and rule.pattern.search(text)
                ):
                    findings.append(
                        {
                            'rule': rule.id,
                            'path': path,
                            'line': line_no,
                            'text': text.strip()[:200],
                            'message': rule.message,
                            'source': rule.source,
                        }
                    )
            line_no += 1
    if args.working_tree:
        changed = changes(root, None, working_tree=True).files
    else:
        changed = changes(root, None, base=args.base, head=args.head).files
    paths = [c[0] for c in changed]
    waiver = (
        None
        if args.working_tree
        else test_touch_waiver(root, args.base, args.head or 'HEAD')
    )
    waived = None
    for p in kitchen.profiles.values():
        if not p.require_tests or any(matches(f, p.test_res) for f in paths):
            continue
        source = [f for f in paths if matches(f, p.path_res)]
        if source and waiver:
            waived = waiver
        elif source:
            findings.append(
                {
                    'rule': 'test-touch',
                    'profile': p.name,
                    'path': source[0],
                    'line': 0,
                    'text': '',
                    'message': f'profile {p.name} requires tests: {len(source)} source files changed '
                    f'and no file matching {", ".join(p.tests)}',
                    'source': CONFIG,
                }
            )
    return findings, waived


def first_word(cmd: str) -> str | None:
    for word in shlex.split(cmd, comments=True):
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', word):
            return word
    return None


def shell_builtins() -> set[str]:
    out = subprocess.run(
        ['bash', '-c', 'compgen -b; compgen -k'],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return set(out.split())


def doctor(
    inv: 'Invocation', root: Path, kitchen: Kitchen, source: Source, run: bool
) -> list[dict]:
    checks = []
    builtins = shell_builtins()

    def add(name: str, status: str, detail: str = '', items: list | None = None):
        checks.append(
            {'check': name, 'status': status, 'detail': detail, 'items': items or []}
        )

    # A repo kitchen that is not committed is a half state: this checkout reads
    # it, but verify reads the kitchen at each unit's commit and the verifier's
    # scratch is built from one, so neither sees it.
    _, host = host_kitchen(root)
    if (
        source.kind == 'repo'
        and (root / CONFIG).is_file()
        and subprocess.run(
            ['git', '-C', str(root), 'ls-files', '--error-unmatch', CONFIG],
            capture_output=True,
            check=False,
        ).returncode
    ):
        ignored = (
            subprocess.run(
                ['git', '-C', str(root), 'check-ignore', '-q', CONFIG], check=False
            ).returncode
            == 0
        )
        add(
            'kitchen',
            'fail',
            f'{CONFIG} is {"ignored or excluded" if ignored else "untracked"}: verify and the verifier '
            f'never see it; commit it, or move it to the host path {host} (kitchen.py where --host)',
        )
    elif source.kind == 'repo' and host.is_file():
        add(
            'kitchen',
            'warn',
            f'{source.label}; the host kitchen {host} is shadowed by it and unused',
        )
    else:
        add('kitchen', 'ok', f'{source.kind} {source.label}')
    add(
        'lessons',
        *lessons_doctor(lessons_path(root, source), state_dir(root) / 'ledger.tsv'),
    )

    files = tracked(root, None)
    uncovered = [
        f
        for f in files
        if not any(matches(f, p.path_res) for p in kitchen.profiles.values())
        and not matches(f, kitchen.coverage_ignore)
    ]
    add(
        'coverage',
        'fail' if uncovered else 'ok',
        f'{len(uncovered)} of {len(files)} files match no profile; add them to a profile or coverage.ignore'
        if uncovered
        else f'{len(files)} files covered',
        uncovered[:20],
    )
    empty = [
        p.name
        for p in kitchen.profiles.values()
        if not any(matches(f, p.path_res) for f in files)
    ]
    add(
        'profiles',
        'warn' if empty else 'ok',
        'profiles that match no file'
        if empty
        else f'{len(kitchen.profiles)} profiles match files',
        empty,
    )
    add(
        'head reflog',
        'ok' if head_reflog(root)[0] else 'warn',
        'HEAD keeps a reflog'
        if head_reflog(root)[0]
        else 'HEAD keeps no reflog here, so a step or finish run whose checkout moves and returns to where it started is not detected (only its end HEAD is compared)',
    )
    pb = playbooks_module()
    overlays, roots = kitchen_overlays(inv)
    if overlays:
        problems = overlay_problems_of(pb, overlays, roots)
        dead = [
            f'{o.stem}: applies {g} matches no tracked file'
            for o in overlays
            if not o.error and pb.string_list(o.data.get('applies', []))
            for g in o.data.get('applies', [])
            if not any(glob_regex(g).match(f) for f in files)
        ]
        add(
            'playbooks',
            'fail' if problems else 'warn' if dead else 'ok',
            f'{len(overlays)} overlays: {len(problems)} problems, {len(dead)} unmatched globs',
            problems + dead,
        )
    formal_problems = formal_module().problems(
        root, files, lambda glob, path: bool(glob_regex(glob).match(path))
    )
    add(
        'formal manifests',
        'fail' if formal_problems else 'ok',
        f'{len(formal_problems)} problems' if formal_problems else 'none or clean',
        formal_problems,
    )
    # The manifest names no profile, so the kitchen has to list what it covers: every covered, replayed or spec file in a profile's paths, every
    # spec and the manifest itself in [escalate].paths.
    declared = {skill: c for skill, c in formal_module().coverage(root).items() if c}
    unlisted = []
    for c in declared.values():
        manifest = c['manifest']
        specs = [glob_regex(g) for g in c['spec']]
        globs = specs + [glob_regex(g) for g in c['covers']]
        for f in files:
            if matches(f, globs) or f in c['files']:
                if not any(matches(f, p.path_res) for p in kitchen.profiles.values()):
                    unlisted.append(f"{manifest}: {f}: in no profile's paths")
            if matches(f, specs) and not matches(f, kitchen.escalate['paths']):
                unlisted.append(f'{manifest}: {f}: not in [escalate].paths')
        if not matches(manifest, kitchen.escalate['paths']):
            unlisted.append(f'{manifest}: {manifest}: not in [escalate].paths')
    unlisted.sort()
    add(
        'formal coverage',
        'fail' if unlisted else 'ok',
        f'{len(unlisted)} files the kitchen does not list'
        if unlisted
        else f'{len(declared)} manifests checked'
        if declared
        else 'no formal manifests',
        unlisted,
    )
    # Each command's program must exist where it runs: on PATH or in the repo,
    # or, for a wrapped profile, inside its wrap, asked once per wrap.
    missing, inside = [], {}
    for p in kitchen.profiles.values():
        wrap = wrap_of(kitchen, p)
        for stage in STAGES:
            for cmd in p.commands[stage]:
                try:
                    word = first_word(cmd)
                except ValueError as e:
                    missing.append(f'{p.name}.{stage}: unparsable: {e}')
                    continue
                if not word or word in builtins or (root / word).exists():
                    continue
                if wrap:
                    inside.setdefault(wrap, {}).setdefault(word, []).append(
                        f'{p.name}.{stage}'
                    )
                elif not shutil.which(word):
                    missing.append(f'{p.name}.{stage}: {word}')
    for wrap, words in inside.items():
        try:
            entry = first_word(wrap)
        except ValueError:
            entry = None
        if not entry or not (shutil.which(entry) or (root / entry).exists()):
            missing.append(f'wrap: {wrap}')
            continue
        probe = 'for w in "$@"; do command -v "$w" >/dev/null 2>&1 || echo "KITCHEN-MISSING:$w"; done'
        out = subprocess.run(
            [
                'bash',
                '-c',
                f'{wrap} bash -c {shlex.quote(probe)} probe {shlex.join(words)}',
            ],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        absent = re.findall(r'^KITCHEN-MISSING:(.+)$', out.stdout, re.MULTILINE)
        if out.returncode != 0 and not absent:
            missing.append(
                f'wrap: {wrap} exited {out.returncode}: {(out.stderr or out.stdout).strip()[-200:]}'
            )
        missing += [f'{where}: {w} (inside wrap)' for w in absent for where in words[w]]
    add(
        'commands',
        'fail' if missing else 'ok',
        'commands whose program is not where it runs'
        if missing
        else 'every command resolves',
        missing,
    )
    no_fast = [p.name for p in kitchen.profiles.values() if not p.commands['fast']]
    add(
        'fast gates',
        'warn' if no_fast else 'ok',
        'profiles with no fast gate: their steps run no check'
        if no_fast
        else 'every profile has a fast gate',
        no_fast,
    )
    lost = [
        f'{p.name}: {f}'
        for p in kitchen.profiles.values()
        for f in p.features
        if not (root / f).exists()
    ]
    after = (kitchen.after_landing or {}).get('features', [])
    lost += [f'after_landing: {f}' for f in after if not (root / f).exists()]
    listed = sum(len(p.features) for p in kitchen.profiles.values()) + len(after)
    add(
        'features',
        'fail' if lost else 'ok',
        'feature files that do not exist'
        if lost
        else f'{listed} feature files listed, all present',
        lost,
    )
    skills = sorted(
        str(s.parent.relative_to(root))
        for s in root.glob('.agents/skills/verify-*/SKILL.md')
    )
    behavioral = any(p.commands['behavioral'] for p in kitchen.profiles.values())
    if skills:
        add('verification skill', 'ok', ', '.join(skills))
    else:
        add(
            'verification skill',
            'warn' if behavioral else 'ok',
            'no .agents/skills/verify-*; run create-verification-skill'
            if behavioral
            else 'none, and no profile has behavioral commands',
        )
    manifests = [
        m
        for m, locks in (
            (
                'package.json',
                (
                    'bun.lock',
                    'bun.lockb',
                    'pnpm-lock.yaml',
                    'package-lock.json',
                    'yarn.lock',
                ),
            ),
            ('pyproject.toml', ('uv.lock', 'poetry.lock')),
        )
        if (root / m).exists() and any((root / x).exists() for x in locks)
    ]
    setup_run = last_setup_run(root)
    if kitchen.scratch_setup and setup_run and not setup_run[1]:
        when = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(setup_run[0]))
        add(
            'scratch setup',
            'warn',
            f'the latest setup run failed at {when}: {"; ".join(kitchen.scratch_setup)}',
        )
    elif kitchen.scratch_setup:
        add('scratch setup', 'ok', '; '.join(kitchen.scratch_setup))
    elif manifests:
        add(
            'scratch setup',
            'warn',
            f'none, but the repo root has {", ".join(manifests)} with a lockfile: a bare verifier '
            'worktree may need [scratch].setup (the install command, without the wrap)',
        )
    else:
        add('scratch setup', 'ok', 'none')
    _, vr = roster_data()
    routine = vr['verifier']['routine']
    add('verifier routine', 'ok', describe_verifier(routine))
    add(
        'verifier fallback',
        'ok',
        describe_verifier({**routine['fallback'], 'source': routine['source']})
        if routine['fallback']
        else 'none',
    )
    escalated = vr['verifier']['escalated']
    differs = ''
    if (escalated['kind'], escalated['args']) != (
        DEFAULT_ESCALATED_VERIFIER['kind'],
        DEFAULT_ESCALATED_VERIFIER['args'],
    ):
        default = ' '.join(
            [DEFAULT_ESCALATED_VERIFIER['kind'], *DEFAULT_ESCALATED_VERIFIER['args']]
        )
        differs = f' (differs from the default {default})'
    add(
        'verifier escalated',
        'ok',
        describe_verifier(escalated) + differs + '; also used by verify --landing',
    )
    scratch = scratch_root()
    trust = {k: scratch_trust(k, scratch) for k in roster_kinds(vr)}
    untrusted = [k for k, ok in trust.items() if ok is False]
    if untrusted:
        add(
            'scratch trust',
            'warn',
            f'{", ".join(untrusted)} does not trust the scratch root {scratch}, so a verifier or consult there stops at the trust '
            f'dialog; trust it once: mkdir -p {shlex.quote(str(scratch))}, open each agent there and accept',
        )
    elif any(ok for ok in trust.values()):
        add(
            'scratch trust',
            'ok',
            f'{scratch} is trusted by {", ".join(k for k, ok in trust.items() if ok)}',
        )
    if kitchen.review['engine']:
        engine = kitchen.review['engine']
        found = shutil.which(f'{engine}-dev') or shutil.which(engine)
        add(
            'review engine',
            'ok' if found else 'warn',
            f"{engine} ({found}); land-check requires each accepted unit's review note to cite a run"
            if found
            else f'{engine} is required by [review].engine, but neither {engine}-dev nor {engine} is on PATH',
        )
    if kitchen.review['legacy']:
        add(
            'review',
            'warn',
            f'review.{", review.".join(kitchen.review["legacy"])} tuned a reviewer the kitchen no longer '
            'runs; remove them from kitchen.toml',
        )
    if run:
        dirty = git(root, 'status', '--porcelain').strip()
        if dirty:
            add(
                'baseline',
                'warn',
                'tree is dirty; the baseline ran on uncommitted changes',
            )
        baseline, red = {}, []
        for p in kitchen.profiles.values():
            if not p.commands['fast']:
                continue
            print(
                f'doctor: {p.name} fast gate ({len(p.commands["fast"])} commands)...',
                file=sys.stderr,
                flush=True,
            )
            g = run_gate(inv, root, kitchen, p.name, 'fast', None, keep_going=True)
            print(
                f'doctor: {p.name} {"pass" if g["passed"] else "FAIL"} in '
                f'{round(sum(c["seconds"] for c in g["commands"]), 1)}s',
                file=sys.stderr,
                flush=True,
            )
            baseline[p.name] = {
                'passed': g['passed'],
                'seconds': round(sum(c['seconds'] for c in g['commands']), 1),
            }
            if not g['passed']:
                red.append(
                    f'{p.name}: '
                    + '; '.join(
                        f'{c["command"]} {"exit " + str(c["exit"]) if c["exit"] else "ran no tests"} ({c["log"]})'
                        for c in g['commands']
                        if not command_passed(c)
                    )
                )
        head = git(root, 'rev-parse', 'HEAD', check=False).strip()
        path = state_dir(root) / 'baseline.json'
        path.write_text(
            json.dumps({'head': head, 'profiles': baseline}, indent=2) + '\n'
        )
        add(
            'fast gates on HEAD',
            'fail' if red else 'ok',
            'red before any change: fix or record why'
            if red
            else f'all green; timings in {path}',
            red,
        )
    return checks


# How the kitchen would have classified each of the last commits, and which
# policy findings each one adds: a draft kitchen tested against changes the
# repo already accepted. Merge commits are skipped.
def history(root: Path, kitchen: Kitchen, last: int) -> list[dict]:
    revs = git(root, 'rev-list', '--no-merges', f'--max-count={last}', 'HEAD').split()
    rows = []
    for rev in revs:
        parent = git(
            root, 'rev-parse', '--verify', '--quiet', f'{rev}~1', check=False
        ).strip()
        if not parent:
            continue
        ns = argparse.Namespace(
            paths=None, working_tree=False, at=None, base=parent, head=rev
        )
        r = classify(kitchen, changes(root, None, base=parent, head=rev).files)
        findings, _ = check_policy(root, kitchen, ns)
        rows.append(
            {
                'rev': rev[:9],
                'subject': git(root, 'log', '-1', '--format=%s', rev).strip(),
                'risk': r['risk'],
                'profiles': r['profiles'],
                'escalate': r['escalate'],
                'diff_lines': r['diff_lines'],
                'findings': [
                    f['rule'] + (f'({f["profile"]})' if 'profile' in f else '')
                    for f in findings
                ],
            }
        )
    return rows


# Which agents fill the roles is the host's choice, not the repo's, so it
# lives beside the other host preferences, outside every repo.
def _fallbacks(t: dict, where: str) -> list[dict]:
    """The agents a role steps down to, in order: [[role.fallback]] tables, or the one [role.fallback] table when it names a kind. Each is
    {kind, args}. where names the role in an error."""
    fb = t.get('fallback')
    items = fb if isinstance(fb, list) else [] if fb is None else [fb]
    if not all(isinstance(i, dict) for i in items):
        raise KitchenError(f'[{where}.fallback] must be a table or an array of tables')
    if isinstance(fb, list) and not all(i.get('kind') for i in items):
        raise KitchenError(f'[[{where}.fallback]] entries each need a kind')
    return [
        {'kind': i['kind'], 'args': [str(a) for a in i.get('args', [])]}
        for i in items
        if i.get('kind')
    ]


def _first_fallback(t: dict, fallbacks: list[dict]) -> dict:
    """A role's `fallback` as the readers of a roster take it: the first of its chain, else the {kind, args} the table gave ('' kind when
    it names none)."""
    if fallbacks:
        return fallbacks[0]
    fb = t.get('fallback')
    fb = fb[0] if isinstance(fb, list) and fb else fb
    fb = fb if isinstance(fb, dict) else {}
    return {'kind': fb.get('kind', ''), 'args': [str(a) for a in fb.get('args', [])]}


def _entry(t: dict, source: str, where: str) -> dict:
    fallbacks = _fallbacks(t, where)
    return {
        'kind': t.get('kind', ''),
        'args': [str(a) for a in t.get('args', [])],
        'fallback': _first_fallback(t, fallbacks) if t.get('fallback') else None,
        'fallbacks': fallbacks,
        'source': source,
    }


def model_label(kind: str, args: list[str]) -> str:
    """A role's agent as the metrics name it: its kind, and the model its arguments choose (the last of --model, -m or --mode) when they choose one, and
    the last `model:<id>` item of the last comma-separated --features value. pstack_core.agents.model_label states the same rule; kitchen.py imports
    nothing from pstack_core, and a test runs both on the same arguments."""
    model, features = '', ''
    for flag, value in zip(args, args[1:], strict=False):
        if flag in ('--model', '-m', '--mode'):
            model = value
        elif flag == '--features':
            features = value
    hosted = [
        i.removeprefix('model:') for i in features.split(',') if i.startswith('model:')
    ]
    return ' '.join(part for part in (kind, model, *hosted[-1:]) if part)


def pick_alternate(entries: list[dict], runs_dir: Path, run: str) -> int:
    """The index of the [[sidekick.alternate]] entry the run `run` starts: the one the fewest other stores under runs_dir recorded in
    pair.json .sidekick_choice.label, and among ties the one at crc32(run) modulo the tie count, in roster order."""
    used: dict[str, int] = {}
    for store in runs_dir.glob('*'):
        if store.name == run:
            continue
        try:
            doc = json.loads((store / 'pair.json').read_text())
        except (OSError, ValueError):
            continue
        choice = doc.get('sidekick_choice') if isinstance(doc, dict) else None
        label = choice.get('label') if isinstance(choice, dict) else None
        if isinstance(label, str):
            used[label] = used.get(label, 0) + 1
    labels = [model_label(e['kind'], e['args']) for e in entries]
    fewest = min(used.get(label, 0) for label in labels)
    ties = [i for i, label in enumerate(labels) if used.get(label, 0) == fewest]
    return ties[zlib.crc32(run.encode()) % len(ties)]


def roster_data() -> tuple[Path, dict]:
    path = roster_source()
    try:
        data = tomllib.loads(path.read_text()) if path.exists() else {}
    except tomllib.TOMLDecodeError as e:
        raise KitchenError(f'{path}: {e}') from None
    out: dict[str, dict] = {}
    for role in ('sidekick', 'consultant', 'master'):
        if role == 'master' and 'master' not in data:
            continue
        t = data.get(role, {})
        fallbacks = _fallbacks(t, role)
        out[role] = {
            'kind': t.get('kind', ''),
            'args': [str(a) for a in t.get('args', [])],
            'fallback': _first_fallback(t, fallbacks),
            'fallbacks': fallbacks,
        }
    # An A/B of sidekick models: init picks one of [[sidekick.alternate]] per run and records it, and spawn starts that one.
    alternate = data.get('sidekick', {}).get('alternate', [])
    if not isinstance(alternate, list) or not all(
        isinstance(a, dict) and a.get('kind') for a in alternate
    ):
        raise KitchenError(f'{path}: [[sidekick.alternate]] entries each need a kind')
    if alternate and out['sidekick']['kind']:
        raise KitchenError(
            f'{path}: [sidekick] sets a kind and [[sidekick.alternate]] entries; keep one'
        )
    out['sidekick']['alternate'] = [
        {'kind': a['kind'], 'args': [str(x) for x in a.get('args', [])]}
        for a in alternate
    ]
    # A routine verifier without an entry is the run's current sidekick, which only
    # the store knows, so the entry is a marker that cmd_verify resolves.
    v = data.get('verifier', {})
    esc = v.get('escalated')
    out['verifier'] = {
        'routine': _entry(v, 'roster', 'verifier')
        if v.get('kind')
        else {
            'kind': 'sidekick',
            'args': [],
            'fallback': None,
            'fallbacks': [],
            'source': 'sidekick',
        },
        'escalated': _entry(esc, 'roster', 'verifier.escalated')
        if esc and esc.get('kind')
        else dict(
            DEFAULT_ESCALATED_VERIFIER,
            args=list(DEFAULT_ESCALATED_VERIFIER['args']),
            fallbacks=[],
        ),
    }
    return path, out


def scratch_root() -> Path:
    """Where verifier and consult scratch worktrees live; pstack_core.commands.scratch.scratch_root says the same."""
    moved = os.environ.get('PSTACK_SCRATCH_ROOT')
    return Path(
        os.path.abspath(moved)
        if moved
        else Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
        / 'pstack/scratch'
    )


def _under(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots)


def scratch_trust(kind: str, root: Path) -> bool | None:
    """Whether claude or codex trusts the scratch root, itself or through a folder above it (both inherit trust); None when the agent
    has no config on this host or the kind keeps no trust list."""
    spellings = list(dict.fromkeys([str(root), os.path.realpath(root)]))
    try:
        if kind == 'claude':
            config = os.environ.get('CLAUDE_CONFIG_DIR')
            path = (
                Path(config) / '.claude.json'
                if config
                else Path.home() / '.claude.json'
            )
            if not path.is_file():
                return None
            projects = json.loads(path.read_text()).get('projects') or {}
            trusted = [
                p
                for p, v in projects.items()
                if isinstance(v, dict) and v.get('hasTrustDialogAccepted')
            ]
        elif kind == 'codex':
            path = (
                Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
                / 'config.toml'
            )
            if not path.is_file():
                return None
            projects = tomllib.loads(path.read_text()).get('projects') or {}
            trusted = [
                p
                for p, v in projects.items()
                if isinstance(v, dict) and v.get('trust_level') == 'trusted'
            ]
        else:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return any(_under(s, trusted) for s in spellings)


def roster_kinds(vr: dict) -> list[str]:
    """Every agent kind the roster may start on a scratch or in the repo, fallbacks included."""
    roles = [
        vr['sidekick'],
        *vr['sidekick'].get('alternate', []),
        vr['consultant'],
        vr['verifier']['routine'],
        vr['verifier']['escalated'],
        vr.get('master') or {},
    ]
    entries = [
        *roles,
        *(f for r in roles for f in r.get('fallbacks') or [r.get('fallback') or {}]),
    ]
    return list(dict.fromkeys(e.get('kind', '') for e in entries if e.get('kind')))


# The escalated verifier (and verify --landing's) when the roster names none: claude on the strongest model.
class DefaultVerifier(TypedDict):
    kind: str
    args: list[str]
    fallback: None
    fallbacks: list[dict]
    source: str


DEFAULT_ESCALATED_VERIFIER: DefaultVerifier = {
    'kind': 'claude',
    'args': ['--model', 'opus'],
    'fallback': None,
    'fallbacks': [],
    'source': 'default',
}


def roster_text(path: Path, out: dict) -> str:
    return (
        f'{path}: '
        + ', '.join(
            f'{r} {v["kind"] or ("alternate " + "/".join(a["kind"] for a in v["alternate"]) if v.get("alternate") else "unset")}'
            for r, v in out.items()
            if 'kind' in v
        )
        + f', verifier {out["verifier"]["routine"]["kind"]}/{out["verifier"]["escalated"]["kind"]}'
    )


def describe_verifier(e: dict | None) -> str:
    """One resolved verifier entry as doctor prints it: the kind, its model arguments, and where it came from."""
    if not e:
        return 'none'
    if e['kind'] == 'sidekick':
        return "the run's current sidekick (source sidekick: its kind and arguments are read from the run)"
    if e['kind'] == 'master':
        return f"the master's own kind (source {e['source']})"
    args = ' '.join(shlex.quote(a) for a in e['args']) or '(model unspecified)'
    return f'{e["kind"]} {args} (source {e["source"]})'


def _header(path: Path, key: str) -> str:
    try:
        for line in path.read_text().splitlines():
            if line.startswith(f'{key}:'):
                return line[len(key) + 1 :].strip()
    except OSError:
        pass
    return ''


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def pstack_state() -> Path:
    return (
        Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
        / 'pstack'
    )


def build_revs() -> dict[str, str]:
    """skills path -> flake rev, from the switch's builds.tsv (the last row of a path wins)."""
    revs = {}
    try:
        for line in (pstack_state() / 'builds.tsv').read_text().splitlines():
            cols = line.split('\t')
            if len(cols) >= 3:
                revs[cols[2]] = cols[1]
    except OSError:
        pass
    return revs


def repo_label(git_root: str) -> str:
    """The repo's name, not its worktree's: origin's repository name (an orb checks every repo out as `repo`), else the checkout's own name,
    where a bare repo's common dir is its own name."""
    if not git_root:
        return ''
    url = subprocess.run(
        ['git', '-C', git_root, 'remote', 'get-url', 'origin'],
        capture_output=True,
        text=True,
        check=False,
    )
    name = (
        re.split(r'[/:]', url.stdout.strip().rstrip('/'))[-1]
        if url.returncode == 0
        else ''
    )
    if name.removesuffix('.git'):
        return name.removesuffix('.git')
    r = subprocess.run(
        [
            'git',
            '-C',
            git_root,
            'rev-parse',
            '--path-format=absolute',
            '--git-common-dir',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    common = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    if common is None:
        return Path(git_root).name
    return (
        common.parent.name
        if common.name == '.git'
        else common.name.removesuffix('.git')
    )


def last_working_event(events: list[list[str]]) -> int | None:
    """The newest event time, ignoring the `close` rows written when the panes are freed, often hours after the work."""
    stamps = [
        e[1] for e in events if len(e) > 3 and e[3] != 'close' and e[1].isdigit()
    ] or [e[1] for e in events if len(e) > 1 and e[1].isdigit()]
    return int(stamps[-1]) if stamps else None


def _event_rows(store: Path) -> list[list[str]]:
    """The store's event rows. event() writes no header; a store from an older build may start with one, and that line is skipped. A git-backed
    store (a `.git` in it) keeps one file per writer generation under events/: the rows are the union of those and events.tsv, ordered by epoch,
    writer and line, as pstack_core.gitstore.event_rows orders them (a test runs both on the same store)."""
    if not (store / '.git').exists():
        try:
            lines = (store / 'events.tsv').read_text().splitlines()
        except OSError:
            return []
        if lines and lines[0].startswith('ts\t'):
            lines = lines[1:]
        return [line.split('\t') for line in lines]
    found: list[tuple[int, str, int, str]] = []
    sources = [('', store / 'events.tsv')] + [
        (p.name, p) for p in sorted((store / 'events').glob('*.tsv'))
    ]
    for writer, path in sources:
        try:
            lines = path.read_text(errors='replace').splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines):
            if writer == '' and n == 0 and line.startswith('ts\t'):
                continue
            cols = line.split('\t')
            epoch = int(cols[1]) if len(cols) > 1 and cols[1].isdigit() else 0
            found.append((epoch, writer, n, line))
    return [line.split('\t') for *_, line in sorted(found)]


# The outcomes a packet keeps when its verification closed with no verdict (verify_state.set_outcome).
CLOSED_WITHOUT_VERDICT = ('cancelled', 'stalled', 'missing', 'provider', 'start-failed')


def verdict_files(store: Path) -> list[Path]:
    """The run's verdict files by name, packets left out, and so is a void verdict: one its verifier wrote after the verification closed without it."""
    return [
        v
        for v in sorted((store / 'verdicts').glob('*-v[0-9]*.md'))
        if not v.stem.endswith('-packet')
        and _header(v.with_name(f'{v.stem}-packet.md'), 'verifier-outcome')
        not in CLOSED_WITHOUT_VERDICT
    ]


def run_failovers(pair: dict, events: list[list[str]]) -> dict[str, int]:
    """Failovers per role, roles with none left out: the sidekick's from its pair.json record, and every other role's from its `failover` events, whose
    detail opens with the role (`verifier:<from>:<to>`)."""
    sidekick = pair.get('sidekick')
    kept = sidekick.get('failovers') if isinstance(sidekick, dict) else None
    found = {'sidekick': len(kept) if isinstance(kept, list) else 0}
    for role in ('consultant', 'verifier', 'master'):
        found[role] = sum(
            e[3] == 'failover' and e[5].startswith(f'{role}:') for e in events
        )
    return {role: n for role, n in found.items() if n}


def packet_units(verdict: Path) -> set[str]:
    """The units a landing verdict proved: those its packet lists (`### Unit NNN`), which are the done units its range held when it started."""
    try:
        text = verdict.with_name(f'{verdict.stem}-packet.md').read_text()
    except OSError:
        return set()
    return set(re.findall(r'^### Unit (\d{3}) ', text, re.M))


def run_counters(store: Path) -> dict:
    """One run's counters, read-only. Every file is optional: an older or partial store gives zeros. A unit is verified by a clean verdict of its
    own or by a clean landing verdict whose range held it."""
    pair = _json(store / 'pair.json')
    events = [e + [''] * (6 - len(e)) for e in _event_rows(store)]
    done = sum(
        _header(store / 'reports' / b.name, 'status') == 'done'
        for b in (store / 'briefs').glob('[0-9][0-9][0-9]-*.md')
    )
    verified: set[str] = set()
    rejected: set[str] = set()
    gates_only: set[str] = set()
    landed: set[str] = set()
    landing = None
    for v in verdict_files(store):
        status = _header(v, 'status')
        ok = status.startswith('clean')
        if v.name.startswith('landing-'):
            landing = status.split(' ')[0] or None
            if ok:
                landed |= packet_units(v)
            continue
        if v.name.startswith('landed-'):
            continue
        units = {u[:3] for u in _header(v, 'units').split()}
        if ok:
            verified |= units
            if 'gates only' in status:
                gates_only |= units
        elif status.startswith('reject'):
            rejected |= units
    covered = verified | landed
    wakes = sum(e[2] == 'master' and e[3] == 'wake' for e in events)
    catches: dict[str, int] = {}
    for e in events:
        if e[3] == 'catch':
            catches[e[5]] = catches.get(e[5], 0) + 1
    attempts = [
        {
            'agent': _header(v, 'verifier-agent') or 'unknown',
            'class': _header(v, 'verifier-class') or 'unknown',
            'outcome': _header(v, 'verifier-outcome') or 'unknown',
        }
        for v in sorted((store / 'verdicts').glob('*-packet.md'))
    ]
    paths = [
        b.get('path')
        for b in pair.get('skill_builds') or []
        if isinstance(b, dict) and b.get('path')
    ]
    revs = build_revs()
    if len(set(paths)) > 1:
        build = 'mixed'
    elif paths:
        build = revs.get(paths[0], 'unknown')
    else:
        build = 'unknown'
    failovers = run_failovers(pair, events)
    return {
        'run': store.name,
        'repo': repo_label(pair.get('git_root') or ''),
        'build': build,
        'started': int(events[0][1]) if events and events[0][1].isdigit() else None,
        'last': last_working_event(events),
        'done_units': done,
        'verified_units': len(covered),
        'gates_only_units': len(gates_only),
        'clean_first_try': len(verified - rejected),
        'landing_only_units': len(landed - verified),
        'landing': landing,
        'wakes': wakes,
        'wakes_per_verified': round(wakes / len(covered), 1) if covered else None,
        'failovers': sum(failovers.values()),
        'failovers_by_role': failovers,
        'escalations': sum(e[3] == 'escalate' for e in events),
        'verify_missing': sum(e[5] == 'verify:missing' for e in events),
        'verify_provider': sum(e[5] == 'verify:provider' for e in events),
        'gate_flaky': sum(e[3] == 'gate-flaky' for e in events),
        'catches': catches,
        'steers': len(list((store / 'steers').glob('*-s[0-9]*.md'))),
        'verifier_attempts': attempts,
        'by_sidekick': sidekick_breakdown(store, pair, events),
    }


def sidekick_breakdown(store: Path, pair: dict, events: list[list[str]]) -> list[dict]:
    """The run split by the sidekick model each unit was dispatched to (pair.json .sidekick_models, written at dispatch): units, master
    wakes while its unit was the newest dispatch, failed step gates, steers and review-fix briefs, verifier rejections, the verified units
    that passed on their first verdict, blocking review notes, and the minutes from a unit's first dispatch to the master's first review
    accept after it. A store from before the record gives no rows."""
    models = pair.get('sidekick_models')
    if not isinstance(models, dict) or not models:
        return []
    first = {}
    for key in sorted(models):
        first.setdefault(key[:3], models[key])

    def model_of(unit: str) -> str | None:
        name = unit.removesuffix('.md')
        return models.get(name) or first.get(name[:3])

    rows: dict[str, dict] = {}

    def row(model: str) -> dict:
        return rows.setdefault(
            model,
            {
                'sidekick': model,
                'units': set(),
                'wakes': 0,
                'failed_gates': 0,
                'steers_and_fixes': 0,
                'rejections': 0,
                'rejected': set(),
                'verified': set(),
                'findings': 0,
                'accept_minutes': [],
            },
        )

    for key, model in models.items():
        row(model)['units'].add(key[:3])
    current, dispatched, accepted = '', {}, set()
    for e in events:
        actor, name, unit, detail = e[2], e[3], e[4], e[5]
        if name == 'send-brief':
            current = unit
            if e[1].isdigit():
                dispatched.setdefault(unit[:3], int(e[1]))
            continue
        model = model_of(unit) or ''
        if actor == 'master' and name == 'wake' and current:
            model = model_of(current) or ''
            if model:
                row(model)['wakes'] += 1
        elif name == 'gate-fail' and model:
            row(model)['failed_gates'] += 1
        elif name == 'note' and detail.endswith(':blocking') and model:
            row(model)['findings'] += 1
        elif name == 'log' and detail.startswith('review:') and current:
            verdict = re.search(r'\b(accept|reject)', detail.lower())
            number, model = current[:3], model_of(current)
            if (
                verdict
                and verdict.group(1) == 'accept'
                and model
                and number in dispatched
                and number not in accepted
                and e[1].isdigit()
            ):
                accepted.add(number)
                row(model)['accept_minutes'].append(
                    round((int(e[1]) - dispatched[number]) / 60, 1)
                )
    for path in [
        *(store / 'steers').glob('*-s[0-9]*.md'),
        *(
            b
            for b in (store / 'briefs').glob('[0-9][0-9][0-9]-*.md')
            if _header(b, 'playbook') == 'review-fix'
        ),
    ]:
        model = model_of(path.name)
        if model:
            row(model)['steers_and_fixes'] += 1
    for v in verdict_files(store):
        if v.name.startswith('landing-'):
            continue
        status = _header(v, 'status').split(' ')[0]
        for unit in _header(v, 'units').split():
            model = model_of(unit)
            if not model:
                continue
            if status == 'reject':
                row(model)['rejections'] += 1
                row(model)['rejected'].add(unit[:3])
            elif status == 'clean':
                row(model)['verified'].add(unit[:3])
    out = []
    for r in sorted(rows.values(), key=lambda r: r['sidekick']):
        verified, minutes = r.pop('verified'), r['accept_minutes']
        r['units'] = len(r['units'])
        r['first_pass'] = f'{len(verified - r.pop("rejected"))}/{len(verified)}'
        r['median_accept_minutes'] = statistics.median(minutes) if minutes else None
        out.append(r)
    return out


def open_feedback() -> dict[str, int]:
    """store path -> open feedback reports filed from it."""
    out: dict[str, int] = {}
    for f in (pstack_state() / 'feedback/inbox').glob('*.md'):
        if (f.parent.parent / 'done' / f.name).exists():
            continue
        m = re.search(r'store: (\S+)', _header(f, 'run'))
        if m:
            out[m.group(1)] = out.get(m.group(1), 0) + 1
    return out


# The repo's ledger: one row per class of trouble a run met (a failed gate, a
# rejected verdict, a steer, a flaky gate, a catch). area and finding say
# where and what, and match names the trouble within its class (the gate check
# or policy rule that failed, the steer's kind), so a later run can tell one
# repeated problem from several that share a kind. Rows from before those
# columns have five, or eight.
LEDGER_HEAD = (
    'ts',
    'run',
    'kind',
    'class',
    'detail',
    'unit',
    'area',
    'finding',
    'match',
)
# The kinds retro writes from a run's store; it replaces only these, so a
# catch, a dismissal and rows of kinds it no longer writes survive a rerun.
RETRO_KINDS = ('gate-fail', 'reject', 'steer', 'gate-flaky', 'lesson')
TEST_DIR = re.compile(r'(^|/)(tests?|specs?|__tests__|testdata)(/|$)')
DOC_DIR = re.compile(r'(^|/)(docs?|adrs?|documentation)(/|$)')


def _cell(text: str, limit: int = 200) -> str:
    text = ' '.join(text.replace('\t', ' ').split())
    return text if len(text) <= limit else text[: limit - 1] + '…'


def unit_brief(store: Path, unit: str) -> Path | None:
    """A unit (`001`, or a brief's name) to its brief, the first attempt's when several."""
    seq = unit[:3]
    briefs = sorted(
        (store / 'briefs').glob(f'{seq}-*.md'), key=lambda p: (len(p.name), p.name)
    )
    return briefs[0] if briefs else None


def brief_scope(brief: Path) -> list[str]:
    """A brief's `may write:` entries, as the kitchen reads them."""
    out, on = [], False
    try:
        lines = brief.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        if line.startswith('may write:'):
            on = True
        elif line.startswith('must not write:') or line.startswith('## '):
            on = False
        elif on and line.startswith('- '):
            # Reads an entry as pstack_core's scope_entries does: a backquoted entry is kept whole,
            # else a " — " (or – or --) annotation and a trailing (...) note go.
            e = line[2:]
            if e.startswith('`'):
                e = e[1:].split('`', 1)[0]
            else:
                e = re.sub(r' +\(.*\)$', '', re.sub(r' +(—|–|--) .*$', '', e))
            if e:
                out.append(e)
    return out


AREA_DEPTH = 2


def scope_area(globs: list[str]) -> list[str]:
    """The repo directories a scope writes, at most AREA_DEPTH deep, tests
    and docs left out unless the unit writes nothing else (a code unit's ADR
    is not where its trouble was): `src/api/**` and `src/api/x.py` are both
    `src/api`; a file at the root is `.`. Paths outside the repo (the run's
    own reports) are no area."""

    def dir_of(g: str) -> str:
        cut = min([i for i in (g.find(c) for c in '*?[{') if i >= 0], default=len(g))
        head = g[:cut]
        # What follows the last slash is a file name, or part of one.
        parts = (
            [p for p in head.rsplit('/', 1)[0].split('/') if p] if '/' in head else []
        )
        return '/'.join(parts[:AREA_DEPTH]) or '.'

    globs = [g for g in globs if not g.startswith(('/', '~', '../'))]
    code = [g for g in globs if not TEST_DIR.search(g) and not DOC_DIR.search(g)]
    docs = [g for g in globs if not TEST_DIR.search(g)]
    return sorted({dir_of(g) for g in (code or docs or globs)})


def unit_area(store: Path, units: list[str]) -> str:
    globs: list[str] = []
    for u in units:
        b = unit_brief(store, u)
        if b:
            globs += brief_scope(b)
    return ','.join(scope_area(globs)) if globs else ''


def _section(path: Path, title: str) -> str:
    """The first line of a markdown section's text, list markers dropped."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ''
    on = False
    headings = set(playbooks_module().section_headings(lines))
    for i, line in enumerate(lines):
        if i in headings:
            on = line[3:].strip().lower() == title
            continue
        text = re.sub(r'^\s*(?:\d+[.)]|[-*])\s+', '', line).strip()
        if on and text:
            return text
    return ''


GATE_FAIL = re.compile(r'^(\S+) (fast|behavioral|landing): FAIL')
GATE_EXIT = re.compile(r'^\s+exit [1-9]\d* \S+s (.+?)  log: ')
GATE_NO_TESTS = re.compile(r'^no tests ran: (\S+) (fast|behavioral|landing): (.+)$')
GATE_OUT = re.compile(r'^\s+\| ?(.*)$')
POLICY_LINE = re.compile(r'^\S+?(?::\d+)?: \[([a-z0-9-]+)\] ')
# A failing command's checks, from the task runner's own words: turbo's
# `Failed: pkg#task`, a package script's `error: script "x" exited`.
CHECK_NAMES = (
    re.compile(r'Failed:\s+\S+#(\S+)'),
    re.compile(r'error: script "([^"]+)" exited'),
)
RUNNER_NOISE = re.compile(
    r'script "[^"]+" exited|ERROR\s+run failed|"turbo" exited|build failed, waiting|'
    r'^\s*Failed:|For more information about this error'
)


def gate_failures(store: Path, unit: str, sha: str) -> list[tuple[str, str, str]]:
    """What a failed step's gates said, one (class, match, finding) per failing
    check: class the profile (or `policy`), match the stage and check (or the
    policy rule), finding the first error line the check printed, else its
    command."""
    for out in sorted((store / 'steps/jobs').glob(f'{unit}-{sha}*/out')):
        try:
            lines = out.read_text().splitlines()
        except OSError:
            continue
        found: list[tuple[str, str, str]] = []
        policy: list[tuple[str, str, str]] = []
        profile = stage = ''
        cmds: list[tuple[str, str, str, list[str]]] = []
        for ln in lines:
            if m := GATE_FAIL.match(ln):
                profile, stage = m.groups()
            elif (m := GATE_EXIT.match(ln)) and profile:
                cmds.append((profile, stage, m.group(1), []))
            elif (m := GATE_OUT.match(ln)) and cmds:
                cmds[-1][3].append(m.group(1))
            elif m := GATE_NO_TESTS.match(ln):
                profile, stage, cmd = m.groups()
                found.append((profile, f'{stage} no tests', f'ran no tests: {cmd}'))
            elif m := POLICY_LINE.match(ln):
                policy.append(('policy', m.group(1), ln.strip()))
        for profile, stage, cmd, out_lines in cmds:
            checks = list(
                dict.fromkeys(
                    n for rx in CHECK_NAMES for ln in out_lines for n in rx.findall(ln)
                )
            )
            errors = [
                ln
                for ln in out_lines
                if re.search(r'\berror\b|\bFAIL\b|failed', ln, re.I)
                and not RUNNER_NOISE.search(ln)
            ]
            for check in checks or [cmd]:
                mine = [ln for ln in errors if f':{check}:' in ln] or errors
                # A brief quotes the match, so it carries none of its own.
                found.append(
                    (
                        profile,
                        f'{stage} {_cell(check, 60)}'.replace('"', "'"),
                        mine[0].strip() if mine else cmd,
                    )
                )
        return list(dict.fromkeys(found + policy))
    return []


def retro_rows(store: Path, run: str, ts: str) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    try:
        gates = [
            ln.split('\t') for ln in (store / 'gates.tsv').read_text().splitlines()
        ]
    except OSError:
        gates = []
    for g in gates:
        if len(g) >= 5 and g[3] == 'fail':
            area = unit_area(store, [g[1]])
            # Without the step's output, the profiles that ran stand for the check.
            for cls, match, finding in gate_failures(store, g[1], g[2]) or [
                (g[4], '', '')
            ]:
                rows.append(
                    (
                        ts,
                        run,
                        'gate-fail',
                        cls,
                        f'{g[1]} {g[2]}',
                        g[1][:3],
                        area,
                        finding,
                        match,
                    )
                )
    for v in verdict_files(store):
        if _header(v, 'status').split(' ')[0] != 'reject':
            continue
        units = _header(v, 'units').split()
        rows.append(
            (
                ts,
                run,
                'reject',
                'verify',
                v.stem,
                ' '.join(units),
                unit_area(store, units),
                _section(v, 'findings'),
                '',
            )
        )
    for s in sorted((store / 'steers').glob('*-s[0-9]*.md')):
        kind, direction = _header(s, 'kind'), _section(s, 'direction')
        rows.append(
            (
                ts,
                run,
                'steer',
                'brief',
                s.stem,
                s.name[:3],
                unit_area(store, [s.name[:3]]),
                f'{kind}: {direction}' if kind else direction,
                kind,
            )
        )
    for e in _event_rows(store):
        if len(e) >= 6 and e[3] == 'gate-flaky':
            unit = e[4] if re.match(r'\d{3}', e[4]) else ''
            rows.append(
                (
                    ts,
                    run,
                    'gate-flaky',
                    e[5],
                    e[4],
                    unit[:3],
                    unit_area(store, [unit]) if unit else '',
                    '',
                    '',
                )
            )
    return [tuple(_cell(c) for c in r) for r in rows]


def ledger_rows(ledger: Path) -> list[dict[str, str]]:
    try:
        lines = ledger.read_text().splitlines()
    except OSError:
        return []
    return [
        dict(zip(LEDGER_HEAD, ln.split('\t') + [''] * len(LEDGER_HEAD), strict=False))
        for ln in lines[1:]
        if ln
    ]


def write_ledger(ledger: Path, rows: list[dict[str, str]]) -> None:
    if not ledger.exists() or not ledger.stat().st_size:
        # A ledger started anew has dropped nothing the state branch holds, so the last sync is no base for it.
        ledger.with_name('ledger.tsv.synced').unlink(missing_ok=True)
    tmp = ledger.with_name(ledger.name + '.tmp')
    tmp.write_text(
        '\t'.join(LEDGER_HEAD)
        + '\n'
        + ''.join('\t'.join(r[k] for k in LEDGER_HEAD) + '\n' for r in rows)
    )
    tmp.replace(ledger)


def ledger_lock(ledger: Path):
    """One writer at a time: runs in several worktrees share the ledger."""
    f = open(ledger.with_name(ledger.name + '.lock'), 'w')
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def ledger_retro(store: Path, ledger: Path, run: str, ts: str) -> int:
    """This run's rows replace any it wrote before (catches and other kinds stay), so retro can run again."""
    with ledger_lock(ledger):
        return _ledger_retro(store, ledger, run, ts)


def _ledger_retro(store: Path, ledger: Path, run: str, ts: str) -> int:
    # A rerun must not make old trouble look newer than a dismissal.
    when = {
        (r['kind'], r['class'], r['detail']): r['ts']
        for r in ledger_rows(ledger)
        if r['run'] == run and r['kind'] in RETRO_KINDS
    }
    rows = [
        r
        for r in ledger_rows(ledger)
        if r['run'] != run or r['kind'] not in RETRO_KINDS
    ]
    new = [
        (when.get((r[2], r[3], r[4]), ts), *r[1:]) for r in retro_rows(store, run, ts)
    ]
    catches = [
        tuple(r[k] for k in LEDGER_HEAD)
        for r in rows
        if r['run'] == run and r['kind'] == 'catch'
    ]
    new += [
        (when.get((r[2], r[3], r[4]), ts), *r[1:])
        for r in lesson_rows(store, run, ts, new + catches)
    ]
    write_ledger(ledger, rows + [dict(zip(LEDGER_HEAD, r, strict=True)) for r in new])
    return len(new)


def ledger_catch(
    store: Path,
    ledger: Path,
    run: str,
    ts: str,
    layer: str,
    text: str,
    unit: str | None,
) -> None:
    if unit and not unit_brief(store, unit):
        raise KitchenError(f'no brief for unit {unit} in {store}/briefs')
    with ledger_lock(ledger):
        rows = ledger_rows(ledger)
        rows.append(
            dict(
                zip(
                    LEDGER_HEAD,
                    (
                        ts,
                        run,
                        'catch',
                        layer,
                        _cell(text, 10_000),
                        unit or '',
                        unit_area(store, [unit]) if unit else '',
                        _cell(text),
                        '',
                    ),
                    strict=True,
                )
            )
        )
        write_ledger(ledger, rows)


def ledger_backfill(ledger: Path, runs: Path) -> dict[str, int]:
    """Give rows written before area and match their unit, area, finding and
    match, from each run's store while it is still on disk. A run's old rows
    are replaced by what retro reads from its store now, at their own time;
    rows of other kinds (catches, findings of a past reviewer) stay as they are."""
    out = {'runs': 0, 'rows': 0, 'missing': 0, 'foreign': 0}
    with ledger_lock(ledger):
        rows = ledger_rows(ledger)
        old = [
            r
            for r in rows
            if r['kind'] in RETRO_KINDS
            and r['kind'] != 'lesson'
            and not r['area']
            and not r['match']
        ]
        for run in sorted({r['run'] for r in old}):
            store = runs / run
            mine = [
                r
                for r in rows
                if r['run'] == run
                and r['kind'] in RETRO_KINDS
                and r['kind'] != 'lesson'
            ]
            if not (store / 'pair.json').is_file():
                out['missing'] += 1
                continue
            # Ledgers copied from a shared older key hold other repos' runs.
            if not owns(
                ledger.parent,
                Path(json.loads((store / 'pair.json').read_text()).get('git_root', '')),
            ):
                out['foreign'] += 1
                continue
            if any(r['area'] or r['match'] for r in mine):
                continue  # retro has written this run since
            when = {(r['kind'], r['detail']): r['ts'] for r in mine}
            first = min(r['ts'] for r in mine)
            new = [
                dict(zip(LEDGER_HEAD, r, strict=True))
                for r in retro_rows(store, run, '')
            ]
            for r in new:
                r['ts'] = when.get((r['kind'], r['detail']), first)
            gone = {id(m) for m in mine}
            at = next(i for i, r in enumerate(rows) if id(r) in gone)
            rows = [r for r in rows if id(r) not in gone]
            rows[at:at] = new
            out['runs'] += 1
            out['rows'] += len(new)
        write_ledger(ledger, rows)
    return out


# Lessons: a rule learned from trouble the ledger saw in one area across runs
# (or once, from a catch), staged before it becomes a check. The file holds
# the rule and its evidence and changes only when a lesson is added or moves
# status; how often a lesson held or was hit is counted in the host ledger
# (kind `lesson`, class `held` or `hit`, detail the id), so a run never dirties
# the repo. A repo kitchen keeps its lessons beside it in the repo; a host
# kitchen keeps them beside the host file.
LESSONS = '.agents/LESSONS.md'
LESSON_STATUS = ('proposed', 'active', 'promoted', 'retired')
LESSON_KINDS = ('gate-fail', 'gate-flaky', 'reject', 'steer', 'catch')
GATE_KINDS = ('gate-fail', 'gate-flaky')
# A steer is trouble when it turned the sidekick: a scope grant, news or a
# skipped step is the master's or the owner's, and no rule for the sidekick.
STEER_TROUBLE = ('redirect', 'narrow')
KIND_LAYER = {
    'gate-fail': 'gate',
    'gate-flaky': 'gate',
    'reject': 'verify',
    'steer': 'brief',
}
LESSON_FIELDS = (
    'status',
    'kind',
    'class',
    'match',
    'layer',
    'area',
    'since',
    'active',
    'note',
)
CANDIDATES_SHOWN = 5  # retro prints the strongest; lessons --all prints every one
# Runs a kind of trouble must recur in before it is a candidate. A failed gate
# costs the sidekick a step it fixes alone; a reject or a steer costs the
# master a wake; a catch is a miss that got past every layer.
CANDIDATE_RUNS = {'gate-fail': 3, 'catch': 1}
PROMOTE_AFTER = (
    3  # clean units in the area, with no hit, before a lesson can be promoted
)
# A lesson is judged by its hit rate once this many units scored it; before
# that, two hits are enough.
REWRITE_SAMPLE = 8
REWRITE_RATE = 0.25
LESSONS_HEAD = """# Kitchen lessons

Rules learned from trouble that repeated in one area across kitchen runs.
`kitchen.py lessons` proposes them from the run ledger, the master writes each
rule, and the human approves every promotion into a check or a standard.
How often each held or recurred is counted on the host, not here.
"""


@dataclass
class Lesson:
    id: str
    rule: str
    fields: dict[str, str]
    evidence: list[str]
    notes: list[str] = field(
        default_factory=list
    )  # lines a human added, kept as written


def lessons_path(root: Path, source: Source) -> Path:
    # An absolute --config is a unit's snapshot of the host kitchen (kitchen.sh
    # passes one at every step), so its lessons are the host file's, not the copy's.
    if source.kind == 'repo':
        return root / LESSONS
    return host_kitchen(root)[1].with_suffix('.lessons.md')


def read_lessons(path: Path) -> list[Lesson]:
    try:
        text = path.read_text()
    except OSError:
        return []
    out: list[Lesson] = []
    for m in re.finditer(r'^## (L\d{3,}): (.*)\n((?:(?!## ).*\n?)*)', text, re.M):
        fields, evidence, notes, on = {}, [], [], False
        for line in m.group(3).splitlines():
            if on and line.startswith('- '):
                evidence.append(line[2:].strip())
                continue
            if on and not evidence and not line.strip():
                continue
            on = False
            k = re.match(r'^([a-z-]+):\s*(.*)$', line)
            if k and k.group(1) == 'evidence':
                on = True
            elif k and k.group(1) in LESSON_FIELDS:
                fields[k.group(1)] = k.group(2).strip()
            else:
                notes.append(line)
        while notes and not notes[-1].strip():
            notes.pop()
        while notes and not notes[0].strip():
            notes.pop(0)
        out.append(Lesson(m.group(1), m.group(2).strip(), fields, evidence, notes))
    return out


def lessons_preamble(path: Path) -> str:
    """The file's text before its first lesson, as the human left it."""
    try:
        text = path.read_text()
    except OSError:
        return LESSONS_HEAD
    m = re.search(r'^## L\d{3,}: ', text, re.M)
    return (text[: m.start()] if m else text).rstrip('\n') + '\n'


def lesson_text(x: Lesson) -> str:
    """One lesson as the formatters keep it: blank lines around the field lines, the evidence list and the notes."""
    blocks = [f'## {x.id}: {x.rule}'.rstrip()]
    fields = [f'{k}: {x.fields[k]}'.rstrip() for k in LESSON_FIELDS if k in x.fields]
    if fields:
        blocks.append('\n'.join(fields))
    if x.evidence:
        blocks += ['evidence:', '\n'.join(f'- {e}'.rstrip() for e in x.evidence)]
    else:
        blocks.append('evidence:')
    if x.notes:
        blocks.append('\n'.join(n.rstrip() for n in x.notes))
    return '\n\n'.join(blocks) + '\n'


def write_lessons(path: Path, lessons: list[Lesson]) -> None:
    head = lessons_preamble(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(head + ''.join('\n' + lesson_text(x) for x in lessons))
    tmp.replace(path)


def covers(d: str, e: str) -> bool:
    """Directory d holds directory e (`.` holds only files at the root)."""
    return e == d or (d != '.' and e.startswith(d + '/'))


def overlaps(a: str, b: str) -> bool:
    return any(
        covers(x, y) or covers(y, x)
        for x in a.split(',')
        if x
        for y in b.split(',')
        if y
    )


def lesson_key(lid: str, active: str) -> str:
    """The ledger's name for one version of a lesson: its id and when it was
    last made active, which a brief carries from dispatch."""
    return f'{lid}@{active}' if active else lid


def lesson_scores(rows: list[dict[str, str]], x: Lesson) -> list[dict[str, str]]:
    """Held and hit rows for units briefed with this version of the lesson:
    a rewritten rule starts its count again."""
    active = x.fields.get('active', '')
    key = lesson_key(x.id, active)
    # Rows from before versions carry the bare id: they count from activation.
    return [
        r
        for r in rows
        if r['kind'] == 'lesson'
        and (r['detail'] == key or (r['detail'] == x.id and r['ts'] >= active))
    ]


def promotable(x: Lesson, n: dict[str, int]) -> bool:
    return (
        x.fields.get('status') == 'active'
        and n['held'] >= PROMOTE_AFTER
        and n['hits'] == 0
    )


def rule_key(rule: str) -> str:
    return ' '.join(rule.split()).casefold()


def needs_rewrite(n: dict[str, int]) -> bool:
    units = n['held'] + n['hits']
    if units < REWRITE_SAMPLE:
        return n['hits'] >= 2
    return n['hits'] / units >= REWRITE_RATE


def lesson_counts(rows: list[dict[str, str]], x: Lesson) -> dict[str, int]:
    mine = lesson_scores(rows, x)
    return {
        'held': sum(r['class'] == 'held' for r in mine),
        'hits': sum(r['class'] == 'hit' for r in mine),
    }


def row_match(r: dict[str, str]) -> str:
    """What a row's trouble was within its class. Steer rows from before the
    match column carry their kind at the head of the finding."""
    if r['match'] or r['kind'] != 'steer':
        return r['match']
    head = r['finding'].split(':', 1)[0]
    return head if ':' in r['finding'] and re.fullmatch(r'[a-z-]+', head) else ''


def is_trouble(r: dict[str, str]) -> bool:
    """A row a lesson could be learned from: it has an area, and a failed
    gate names its check (one without its step's output does not)."""
    if not r['area'] or r['kind'] not in LESSON_KINDS:
        return False
    if r['kind'] == 'steer':
        return row_match(r) in STEER_TROUBLE
    return r['kind'] != 'gate-fail' or bool(r['match'])


def same_trouble(kind: str, cls: str, match: str, r: dict[str, str]) -> bool:
    """A row is a lesson's trouble when kind and class agree and, where the
    lesson names a match, so does the row."""
    return (
        r['kind'] == kind and r['class'] == cls and (not match or row_match(r) == match)
    )


GLOB_WORD = re.compile(r'[^\s,`()]*\*[^\s,`()]*')


def code_globs(text: str) -> str:
    """Each glob outside a code span put in backticks, so a Markdown formatter does not read its `*` as emphasis."""
    parts = text.split('`')
    return '`'.join(
        GLOB_WORD.sub(lambda m: f'`{m[0]}`', part) if n % 2 == 0 else part
        for n, part in enumerate(parts)
    )


def evidence_line(r: dict[str, str]) -> str:
    return code_globs(
        f'{r["ts"][:10]} {r["run"]} {r["unit"] or "-"}: {r["finding"] or r["detail"]}'
    )


@dataclass
class Candidate:
    kind: str
    cls: str
    match: str
    area: str
    runs: list[str]
    rows: list[dict[str, str]]


def lesson_candidates(rows: list[dict[str, str]], lessons: list[Lesson]) -> list[dict]:
    """(kind, class, match, area) seen in two runs or more, or once by a catch,
    in rows no open lesson already covers and no dismissal has seen. The most
    specific area that keeps every run wins; the most runs come first."""
    open_ = [x for x in lessons if x.fields.get('status') != 'retired']
    dismissed = [r for r in rows if r['kind'] == 'dismiss']

    def known(r: dict[str, str]) -> bool:
        return any(
            same_trouble(
                x.fields.get('kind', ''),
                x.fields.get('class', ''),
                x.fields.get('match', ''),
                r,
            )
            and all(
                covers(x.fields.get('area', ''), e) for e in r['area'].split(',') if e
            )
            for x in open_
        )

    trouble = [r for r in rows if is_trouble(r) and not known(r)]
    groups: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for r in trouble:
        groups.setdefault((r['kind'], r['class'], row_match(r)), []).append(r)
    out = []
    for (kind, cls, match), rs in sorted(groups.items()):
        found: list[Candidate] = []
        for d in sorted({d for r in rs for d in r['area'].split(',') if d}):
            m = [r for r in rs if any(covers(d, e) for e in r['area'].split(','))]
            runs = sorted({r['run'] for r in m})
            # A dismissal holds until trouble newer than it comes back.
            if any(
                x['class'] == kind
                and x['detail'] == cls
                and x['match'] == match
                and covers(x['area'], d)
                and x['ts'] >= max(r['ts'] for r in m)
                for x in dismissed
            ):
                continue
            if len(runs) >= CANDIDATE_RUNS.get(kind, 2):
                found.append(Candidate(kind, cls, match, d, runs, m))
        for c in found:
            if any(
                o is not c and covers(c.area, o.area) and o.runs == c.runs
                for o in found
            ):
                continue
            out.append(
                {
                    'kind': c.kind,
                    'class': c.cls,
                    'match': c.match,
                    'area': c.area,
                    'runs': c.runs,
                    'evidence': list(dict.fromkeys(evidence_line(r) for r in c.rows))[
                        :5
                    ],
                }
            )
    return sorted(out, key=lambda c: -len(c['runs']))


def lessons_report(path: Path, ledger: Path) -> dict:
    rows, lessons = ledger_rows(ledger), read_lessons(path)
    listed = []
    for x in lessons:
        n = lesson_counts(rows, x)
        listed.append(
            {
                'id': x.id,
                'rule': x.rule,
                **x.fields,
                **n,
                'promotable': promotable(x, n),
            }
        )
    return {
        'path': str(path),
        'lessons': listed,
        'candidates': lesson_candidates(rows, lessons),
    }


def candidate_args(c: dict) -> str:
    """The candidate as `lessons add` and `lessons dismiss` take it."""
    return ' '.join(shlex.quote(a) for a in (c['kind'], c['class'], c['area'])) + (
        f' --match {shlex.quote(c["match"])}' if c['match'] else ''
    )


def lessons_text(r: dict, every: bool = False) -> str:
    lines = [f'lessons: {r["path"]}']
    for x in r['lessons']:
        what = f'{x.get("kind", "")} {x.get("class", "")}' + (
            f' "{x["match"]}"' if x.get('match') else ''
        )
        lines.append(
            f'  {x["id"]} {x.get("status", "?"):8} held {x["held"]} hits {x["hits"]}  [{what} '
            f'in {x.get("area", "")}] {x["rule"]}'
            + ('  (promotable)' if x['promotable'] else '')
        )
    if not r['lessons']:
        lines.append('  none')
    shown = r['candidates'] if every else r['candidates'][:CANDIDATES_SHOWN]
    lines.append(
        'candidates: write the rule and stage it (kitchen.py lessons add <args> "<rule>"), or, when the '
        'evidence shares no cause, dismiss it (kitchen.py lessons dismiss <args> --note "<why>"):'
    )
    for c in shown:
        lines.append(
            f'  {len(c["runs"])} runs ({", ".join(c["runs"])}): {candidate_args(c)}'
        )
        lines += [f'    {e}' for e in c['evidence']]
    if not r['candidates']:
        lines.append('  none')
    elif len(shown) < len(r['candidates']):
        lines.append(
            f'  {len(r["candidates"]) - len(shown)} more with fewer runs: kitchen.py lessons --all'
        )
    return '\n'.join(lines)


def norm_area(area: str) -> str:
    area = re.sub(r'^\./', '', area.strip()).rstrip('/') or '.'
    if ',' in area or area.startswith(('/', '..')):
        raise KitchenError(
            'an area is one repo directory, like src/lib (or . for the root)'
        )
    return area


def lessons_add(
    path: Path,
    ledger: Path,
    kind: str,
    cls: str,
    area: str,
    rule: str,
    layer: str | None,
    today: str,
    match: str = '',
) -> Lesson:
    rule = ' '.join(rule.split())
    if not rule or len(rule) > 200:
        raise KitchenError('a rule is one sentence of at most 200 characters')
    area = norm_area(area)
    if '"' in match:
        raise KitchenError('a match has no double quotes; copy it from the candidate')
    with ledger_lock(ledger):
        rows = ledger_rows(ledger)
        evidence = [
            r
            for r in rows
            if same_trouble(kind, cls, match, r)
            and r['area']
            and any(covers(area, e) for e in r['area'].split(','))
        ]
        if not evidence:
            raise KitchenError(
                f'no ledger row for {kind} {cls}{" " + match if match else ""} in {area}: '
                'a lesson needs evidence'
            )
        lessons = read_lessons(path)
        for x in lessons:
            if x.fields.get('status') != 'retired' and rule_key(x.rule) == rule_key(
                rule
            ):
                raise KitchenError(
                    f"the rule is already {x.id}'s; set that one active or rewrite it"
                )
        # Ids come from the host ledger too: runs in other worktrees stage
        # lessons in their own copy of the file, and the ledger counts by id.
        n = (
            max(
                [int(x.id[1:]) for x in lessons]
                + [
                    int(r['detail'][1:])
                    for r in rows
                    if r['kind'] == 'lesson-added'
                    and re.fullmatch(r'L\d+', r['detail'])
                ],
                default=0,
            )
            + 1
        )
        fields = {
            'status': 'proposed',
            'kind': kind,
            'class': cls,
            'match': match,
            'layer': layer
            or (
                'policy'
                if kind == 'gate-fail' and cls == 'policy'
                else KIND_LAYER.get(kind, cls)
            ),
            'area': area,
            'since': today,
        }
        x = Lesson(
            f'L{n:03d}',
            rule,
            {k: v for k, v in fields.items() if v},
            list(dict.fromkeys(evidence_line(r) for r in evidence))[:5],
        )
        write_lessons(path, lessons + [x])
        rows.append(
            dict(
                zip(
                    LEDGER_HEAD,
                    (
                        time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        '-',
                        'lesson-added',
                        kind,
                        x.id,
                        '',
                        area,
                        _cell(rule),
                        match,
                    ),
                    strict=True,
                )
            )
        )
        write_ledger(ledger, rows)
    return x


def lessons_commit_hint(root: Path, path: Path) -> str:
    """A repo's lessons file is the run's change: say how to commit it alone,
    since the sidekick commits in the same worktree."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return ''
    git = f'git -C {shlex.quote(str(root))}'
    return f'\nnext: commit it on its own: {git} add -- {rel} && {git} commit -m "<message>" -- {rel}'


def lessons_dismiss(
    ledger: Path, kind: str, cls: str, area: str, match: str, note: str, now: str
) -> None:
    """A candidate whose evidence shares no cause stays hidden until trouble
    newer than the dismissal comes back."""
    if not note.strip():
        raise KitchenError('dismiss needs --note: why the evidence shares no cause')
    area = norm_area(area)
    with ledger_lock(ledger):
        rows = ledger_rows(ledger)
        if not any(
            same_trouble(kind, cls, match, r)
            and r['area']
            and any(covers(area, e) for e in r['area'].split(','))
            for r in rows
        ):
            raise KitchenError(
                f'no ledger row for {kind} {cls}{" " + match if match else ""} in {area}'
            )
        rows.append(
            dict(
                zip(
                    LEDGER_HEAD,
                    (now, '-', 'dismiss', kind, cls, '', area, _cell(note), match),
                    strict=True,
                )
            )
        )
        write_ledger(ledger, rows)


def lessons_set(
    path: Path,
    lid: str,
    status: str,
    rule: str | None,
    note: str | None,
    now: str,
    ledger: Path | None = None,
) -> Lesson:
    if ledger:
        with ledger_lock(ledger):
            return lessons_set(path, lid, status, rule, note, now)
    lessons = read_lessons(path)
    x = next((x for x in lessons if x.id == lid), None)
    if not x:
        raise KitchenError(f'no lesson {lid} in {path}')
    if status in ('promoted', 'retired') and not note:
        raise KitchenError(
            f'{status} needs --note: what enforces it now (commit and check), or why it is retired'
        )
    rule = ' '.join(rule.split()) if rule else None
    # A new version starts when a lesson becomes active or its rule changes;
    # set active again with the same rule keeps its count.
    if status == 'active' and (
        x.fields.get('status') != 'active' or (rule and rule != x.rule)
    ):
        x.fields['active'] = now
    x.fields['status'] = status
    if rule:
        x.rule = rule
    if note:
        x.fields['note'] = ' '.join(note.split())
    write_lessons(path, lessons)
    return x


# Promotion turns a lesson that held into a check, and the human decides each
# one. The proposal names the cheapest layer that would have caught every
# piece of evidence and why; the master fills in the example, the proof and
# the false-positive scan before asking.
PROMOTE_TO = {
    'gate': (
        'a lint rule, or a fast-gate command in profile `{cls}` ([profiles.{cls}] in kitchen.toml), '
        'through the correct skill',
        'gates run at every step, so the sidekick meets the error, with its fix, before any verifier',
    ),
    'policy': (
        'a [[policy.forbid]] rule in kitchen.toml whose message names the fix',
        'policy checks every added line at every step and costs no test time',
    ),
    'verify': (
        'kitchen.toml: a behavioral command for the profile that covers `{area}`, `require_tests`, or '
        '`{area}/**` in escalate.paths',
        'a verifier caught it, so the gates miss it; encoded, every unit in the area proves it',
    ),
    'brief': (
        'a standing-orders or plan-template line, or a lint when the steer is mechanical',
        'the master kept steering the same decision; the brief should carry it',
    ),
    'code': (
        'a lint, test or type through the correct skill; else a CODE_STANDARD.md section listed in '
        'review.standards',
        'review caught it by reading; a check catches it without a reader, and a standard is the fallback '
        'when no check can',
    ),
}
PROMOTE_TO['escalation'] = PROMOTE_TO['verify']


def promotion_draft(path: Path, ledger: Path, lid: str) -> str:
    x = next((x for x in read_lessons(path) if x.id == lid), None)
    if not x:
        raise KitchenError(f'no lesson {lid} in {path}')
    rows = ledger_rows(ledger)
    n = lesson_counts(rows, x)
    f = x.fields
    ready = promotable(x, n)
    why_not = (
        []
        if ready
        else (
            [f'status is {f.get("status")}, not active'] * (f.get('status') != 'active')
            + [f'held {n["held"]} of {PROMOTE_AFTER}'] * (n['held'] < PROMOTE_AFTER)
            + [f'{n["hits"]} hits'] * (n['hits'] > 0)
        )
    )
    layer = f.get('layer', '')
    target, why = PROMOTE_TO.get(layer, PROMOTE_TO['code'])
    if f.get('kind') == 'gate-flaky':
        target, why = (
            f'related tests per step and the full suite in behavioral for profile `{f.get("class")}`',
            'the suite fails under load at the fast stage; moving it keeps every step deterministic',
        )
    target = target.format(cls=f.get('class', ''), area=f.get('area', ''))
    source = [
        r
        for r in rows
        if same_trouble(f.get('kind', ''), f.get('class', ''), f.get('match', ''), r)
        and r['area']
        and any(covers(f.get('area', '.'), e) for e in r['area'].split(','))
    ]
    scored = lesson_scores(rows, x)
    refs = list(dict.fromkeys(f'{r["run"]} {r["detail"]}' for r in source))
    return '\n'.join(
        [
            f'# Promote {lid}: {x.rule}',
            '',
            f'lesson: {path}',
            f'kind: {f.get("kind")} {f.get("class")}'
            + (f' "{f["match"]}"' if f.get('match') else '')
            + f', layer {layer}, area {f.get("area")}',
            f'counters: held {n["held"]}, hits {n["hits"]} (promote after {PROMOTE_AFTER} held and no hit)',
            f'promotable: {"yes" if ready else "no (" + "; ".join(why_not) + ")"}',
            '',
            '## Evidence',
            '',
            *[f'- {e}' for e in x.evidence],
            *(
                ['']
                + [
                    f'ledger refs (run, then the unit, verdict or steer to open): {", ".join(refs)}'
                ]
                if refs
                else []
            ),
            *(
                ['']
                + [
                    'held or hit in: '
                    + ', '.join(f'{r["run"]} {r["unit"]} {r["class"]}' for r in scored)
                ]
                if scored
                else []
            ),
            '',
            '## Proposed check',
            '',
            f'target: {target}',
            f'why this layer: {why}',
            '<the exact rule, command or section to add, and where>',
            '',
            '## Example',
            '',
            '<the offending hunk from an evidence commit (before) and its fix (after)>',
            '',
            '## Proof',
            '',
            '<the new check failing on the evidence commit and passing on HEAD, output verbatim; the gate time it adds>',
            '',
            '## False positives',
            '',
            '<the check over recent history (git log, or kitchen.py history --last 30 for a kitchen.toml rule): each hit '
            'and whether it is real>',
            '',
            '## Decision',
            '',
            f'<the human: approve | edit the rule | keep active | retire. On approve, land the check, then '
            f'kitchen.py lessons set {lid} promoted --note "<commit> <check>">',
            '',
        ]
    )


def lessons_doctor(path: Path, ledger: Path) -> tuple[str, str, list[str]]:
    lessons = read_lessons(path)
    if not lessons:
        return 'ok', f'no lessons yet ({path})', []
    rows = ledger_rows(ledger)
    items = []
    for x in lessons:
        f, n = x.fields, lesson_counts(rows, x)
        missing = [
            k for k in ('status', 'kind', 'class', 'layer', 'area') if not f.get(k)
        ]
        if missing or f.get('status') not in LESSON_STATUS:
            items.append(
                f'{x.id}: unreadable ({", ".join(missing) or "status " + f.get("status", "")}); fix it by hand'
            )
        elif f.get('status') == 'active' and f['kind'] in GATE_KINDS and n['hits']:
            items.append(
                f'{x.id}: a gate lesson hit {"once" if n["hits"] == 1 else str(n["hits"]) + " times"}; encode an autofix the step runs '
                'before its gate (a formatter or fixer in the profile) in place of more rule text'
            )
        elif f.get('status') == 'active' and needs_rewrite(n):
            units = n['held'] + n['hits']
            items.append(
                f'{x.id}: hit {n["hits"]} of {units} units ({n["hits"] * 100 // units}%) while active; '
                'rewrite the rule or retire it'
            )
        elif promotable(x, n):
            items.append(
                f'{x.id}: promotable (held {n["held"]}); kitchen.py lessons promote {x.id}'
            )
    seen: dict[str, str] = {}
    for x in lessons:
        if x.fields.get('status') == 'retired':
            continue
        first = seen.setdefault(rule_key(x.rule), x.id)
        if first != x.id:
            items.append(f'{x.id}: same rule as {first}; retire one')
    by = {s: sum(x.fields.get('status') == s for x in lessons) for s in LESSON_STATUS}
    detail = ', '.join(f'{v} {k}' for k, v in by.items() if v) + f' ({path})'
    return ('warn' if items else 'ok'), detail, items


# At dispatch a brief carries the active lessons whose area meets its scope,
# as a Lessons section the kitchen owns; the verifier packet reads them back
# from it, so a unit is held to the lessons of the moment it was briefed.
# Lessons for the layers that verify are extra acceptance; the rest are
# coding pitfalls, which the verifier checks only after its own pass.
VERIFY_LAYERS = ('verify', 'escalation')
BRIEF_LESSONS = 5
LESSON_LINE = re.compile(
    r'^- (L\d{3,}) \((\S+) (\S+)(?: "([^"]*)")?, layer (\S+), in ([^,)]*)(?:, active (\S+))?\): (.*)$'
)


def brief_lessons(brief: Path) -> list[dict[str, str]]:
    try:
        lines = brief.read_text().splitlines()
    except OSError:
        return []
    headings = set(playbooks_module().section_headings(lines))
    out, on = [], False
    for i, line in enumerate(lines):
        if i in headings:
            on = line[3:].strip() == 'Lessons'
            continue
        m = LESSON_LINE.match(line) if on else None
        if m:
            out.append(
                dict(
                    zip(
                        (
                            'id',
                            'kind',
                            'class',
                            'match',
                            'layer',
                            'area',
                            'active',
                            'rule',
                        ),
                        m.groups(),
                        strict=True,
                    )
                )
            )
            out[-1]['active'] = out[-1]['active'] or ''
            out[-1]['match'] = out[-1]['match'] or ''
    return out


def stamp_lessons(brief: Path, path: Path) -> list[Lesson]:
    """Replace the brief's Lessons section with the active lessons for its scope."""
    globs = brief_scope(brief)
    dirs = ','.join(sorted({d for g in globs for d in scope_area([g])}))
    picked = [
        x
        for x in read_lessons(path)
        if x.fields.get('status') == 'active'
        and overlaps(x.fields.get('area', ''), dirs)
    ][:BRIEF_LESSONS]
    before = brief.read_text()
    text = playbooks_module().drop_brief_section(before, 'Lessons').rstrip('\n') + '\n'
    if picked:
        text += (
            '\n## Lessons\n\nTrouble this area met in earlier runs (kitchen.py lessons). Follow each; the\n'
            'verifier checks them and reports each one held or hit.\n\n'
            + ''.join(
                f'- {x.id} ({x.fields.get("kind")} {x.fields.get("class")}'
                + (f' "{x.fields["match"]}"' if x.fields.get('match') else '')
                + f', layer {x.fields.get("layer")}, in {x.fields.get("area")}'
                + (f', active {x.fields["active"]}' if x.fields.get('active') else '')
                + f'): {x.rule}\n'
                for x in picked
            )
        )
    if text != before and (picked or '## Lessons' in before):
        brief.write_text(text)
    return picked


def lesson_packet(briefs: list[Path]) -> str:
    seen: dict[str, dict[str, str]] = {}
    for b in briefs:
        # Gates score a gate lesson on every step; a verifier cannot see them.
        for x in brief_lessons(b):
            if x['kind'] not in GATE_KINDS:
                seen.setdefault(x['id'], x)
    if not seen:
        return ''
    check = [x for x in seen.values() if x['layer'] in VERIFY_LAYERS]
    after = [x for x in seen.values() if x['layer'] not in VERIFY_LAYERS]
    text = '## Lessons\n\n'
    if check:
        text += (
            'Prove these as Acceptance lines too: each is trouble a verifier met here\nbefore.\n\n'
            + ''.join(f'- {x["id"]}: {x["rule"]}\n' for x in check)
            + '\n'
        )
    if after:
        text += (
            'Only after your own pass, check the diff against these; a breach is a\nfinding when it breaks '
            'Acceptance, and a hit either way.\n\n'
            + ''.join(f'- {x["id"]}: {x["rule"]}\n' for x in after)
            + '\n'
        )
    return text + (
        "In the verdict's Lessons section write one line per lesson: `L001: held`, or\n"
        '`L001: hit <what recurred>`.\n'
    )


def verdict_lessons(verdict: Path) -> dict[str, str]:
    """Lesson id to `held` or `hit <what>`, from a verdict's Lessons section."""
    out: dict[str, str] = {}
    on = False
    try:
        lines = verdict.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        if line.startswith('## '):
            on = line[3:].strip() == 'Lessons'
            continue
        m = re.match(r'^\W*(L\d{3,})\W*:?\s*(held|hit)\b\W*(.*)$', line) if on else None
        if m:
            out[m.group(1)] = m.group(2) + (
                f' {m.group(3).strip()}' if m.group(3).strip() else ''
            )
    return out


def lesson_rows(
    store: Path, run: str, ts: str, trouble: list[tuple[str, ...]]
) -> list[tuple[str, ...]]:
    """Each lesson a unit was briefed with. A gate lesson is the gates' to
    score: hit when its check failed again in that unit, held when the unit
    passed. Any other is hit when a verdict says so, or its trouble came back
    in that unit and no verdict spoke for it; held when a verdict says so, or
    a verifier passed the unit. An unverified unit scores nothing."""

    def order(v: Path) -> tuple[str, int]:
        m = re.match(r'^(.*)-v(\d+)$', v.stem)
        return (m.group(1), int(m.group(2))) if m else (v.stem, 0)

    # Oldest first (v10 after v2), so a later held never hides an earlier hit.
    verdicts = [
        (
            v,
            _header(v, 'status').split(' ')[0],
            _header(v, 'units').split(),
            _header(v, 'verifier') == 'gates',
        )
        for v in sorted(verdict_files(store), key=order)
    ]
    by_unit: dict[str, list[dict[str, str]]] = {}
    for b in sorted((store / 'briefs').glob('[0-9][0-9][0-9]-*.md')):
        for x in brief_lessons(b):
            if x['id'] not in {y['id'] for y in by_unit.setdefault(b.name[:3], [])}:
                by_unit[b.name[:3]].append(x)
    rows = []
    seen = [dict(zip(LEDGER_HEAD, t, strict=True)) for t in trouble]
    for unit, lessons in sorted(by_unit.items()):
        mine = [v for v in verdicts if unit in v[2]]
        # A gates-only verdict proves only what gates check: no one read the
        # unit for the other lessons.
        clean_by_verifier = any(s == 'clean' and not gates for _, s, _, gates in mine)
        clean_by_gates = any(s == 'clean' for _, s, _, _ in mine)
        said: dict[str, str] = {}
        for v, _, _, _ in mine:
            for lid, w in verdict_lessons(v).items():
                # A hit stands: the trouble came back in this unit, even if a
                # later verdict found it fixed.
                if not said.get(lid, '').startswith('hit'):
                    said[lid] = w
        for x in lessons:
            key = lesson_key(x['id'], x['active'])
            back = [
                t
                for t in seen
                if same_trouble(x['kind'], x['class'], x['match'], t)
                and unit in t['unit'].split()
            ]
            if x['kind'] in GATE_KINDS:
                if back:
                    rows.append(
                        (
                            ts,
                            run,
                            'lesson',
                            'hit',
                            key,
                            unit,
                            x['area'],
                            back[0]['finding'] or back[0]['detail'],
                            '',
                        )
                    )
                elif clean_by_gates:
                    rows.append(
                        (ts, run, 'lesson', 'held', key, unit, x['area'], '', '')
                    )
                continue
            word = said.get(x['id'], '')
            # The verifier's word on a lesson beats a reject or catch of the
            # same kind, which may be about something else.
            if word.startswith('hit'):
                rows.append(
                    (ts, run, 'lesson', 'hit', key, unit, x['area'], word[4:], '')
                )
            elif back and not word:
                rows.append(
                    (
                        ts,
                        run,
                        'lesson',
                        'hit',
                        key,
                        unit,
                        x['area'],
                        back[0]['finding'] or back[0]['detail'],
                        '',
                    )
                )
            elif word == 'held' or clean_by_verifier:
                rows.append((ts, run, 'lesson', 'held', key, unit, x['area'], '', ''))
    return [tuple(_cell(c) for c in r) for r in rows]


def fleet(runs_dir: Path, since: str | None) -> dict:
    """Every kitchen run on the host and each skills build, read-only (it never runs retro): the runs, the builds and the verifier attempts."""
    rows = []
    fb = open_feedback()
    for store in sorted(p for p in runs_dir.glob('*') if p.is_dir()):
        c = run_counters(store)
        c['open_feedback'] = fb.get(str(store), 0)
        if since and (
            c['started'] is None
            or time.strftime('%Y-%m-%d', time.gmtime(c['started'])) < since
        ):
            continue
        rows.append(c)
    rows.sort(key=lambda r: (r['started'] is None, r['started'] or 0, r['run']))
    builds: dict[str, dict] = {}
    for r in rows:
        b = builds.setdefault(
            r['build'],
            {
                'build': r['build'],
                'runs': 0,
                'wakes_per_verified': [],
                'failovers': 0,
                'provider_stops': 0,
            },
        )
        b['runs'] += 1
        b['failovers'] += r['failovers']
        b['provider_stops'] += r['verify_provider']
        if r['wakes_per_verified'] is not None:
            b['wakes_per_verified'].append(r['wakes_per_verified'])
    brows = []
    for b in builds.values():
        w = b.pop('wakes_per_verified')
        b['mean_wakes_per_verified'] = round(sum(w) / len(w), 1) if w else None
        b['eligible_runs'] = len(w)
        b['failovers_per_run'] = round(b['failovers'] / b['runs'], 1)
        b['provider_stops_per_run'] = round(b['provider_stops'] / b['runs'], 1)
        brows.append(b)

    OUTCOMES = (
        'clean',
        'reject',
        'inconclusive',
        'invalid',
        'provider',
        'stalled',
        'missing',
        'start-failed',
    )
    vrows: dict[tuple[str, str], dict] = {}
    for r in rows:
        for a in r['verifier_attempts']:
            v = vrows.setdefault(
                (a['agent'], a['class']),
                {
                    'agent': a['agent'],
                    'class': a['class'],
                    'started': 0,
                    **{o: 0 for o in OUTCOMES},
                    'running': 0,
                    'unknown': 0,
                },
            )
            v['started'] += 1
            key = (
                a['outcome']
                if a['outcome'] in OUTCOMES
                else 'running'
                if a['outcome'] in ('prepared', 'running')
                else 'unknown'
            )
            v[key] += 1
    vlist = sorted(
        vrows.values(), key=lambda v: (v['agent'] == 'unknown', v['agent'], v['class'])
    )
    return {
        'runs': rows,
        'builds': brows,
        'verifiers': vlist,
        'sidekicks': sidekick_totals(rows),
    }


def sidekick_totals(rows: list[dict]) -> list[dict]:
    """The runs' sidekick breakdowns summed by model: runs, the counts, first-pass verdicts and the median over every unit's dispatch to accept."""
    out: dict[str, dict] = {}
    for r in rows:
        for s in r.get('by_sidekick') or []:
            t = out.setdefault(
                s['sidekick'],
                {
                    'sidekick': s['sidekick'],
                    'runs': 0,
                    **dict.fromkeys(SIDEKICK_COUNTS, 0),
                    'first_pass': [0, 0],
                    'accept_minutes': [],
                },
            )
            t['runs'] += 1
            for k in SIDEKICK_COUNTS:
                t[k] += s[k]
            passed, verified = (int(n) for n in s['first_pass'].split('/'))
            t['first_pass'][0] += passed
            t['first_pass'][1] += verified
            t['accept_minutes'] += s['accept_minutes']
    for t in out.values():
        minutes = t.pop('accept_minutes')
        t['first_pass'] = '/'.join(map(str, t['first_pass']))
        t['median_accept_minutes'] = statistics.median(minutes) if minutes else None
    return sorted(out.values(), key=lambda t: t['sidekick'])


SIDEKICK_COUNTS = (
    'units',
    'wakes',
    'failed_gates',
    'steers_and_fixes',
    'rejections',
    'findings',
)


def sidekick_table(rows: list[dict], lead: str = '') -> list[str]:
    """The by-sidekick-model rows as fleet and retro print them; lead names the first column (runs for fleet)."""
    if not rows:
        return []

    def num(x):
        return '-' if x is None else str(x)

    head = f'{"sidekick model":40} ' + (f'{lead:>4} ' if lead else '')
    lines = [
        head
        + f'{"units":>5} {"wakes":>5} {"gates":>5} {"st+fx":>5} {"rej":>3} {"1st-pass":>8} {"finds":>5} {"med→acc":>7}'
    ]
    for s in rows:
        lines.append(
            f'{s["sidekick"][:40]:40} '
            + (f'{s[lead]:>4} ' if lead else '')
            + f'{s["units"]:>5} {s["wakes"]:>5} {s["failed_gates"]:>5} {s["steers_and_fixes"]:>5} {s["rejections"]:>3} '
            f'{s["first_pass"]:>8} {s["findings"]:>5} {num(s["median_accept_minutes"]):>7}'
        )
    return lines


def fleet_text(report: dict) -> str:
    rows, brows, vlist = report['runs'], report['builds'], report['verifiers']

    def when(t):
        return time.strftime('%Y-%m-%d %H:%M', time.gmtime(t)) if t else '-'

    def num(x):
        return '-' if x is None else str(x)

    lines = [
        f'{"run":24} {"repo":14} {"build":9} {"started":16} {"last":16} {"done":>4} {"ver":>3} {"gates":>5} {"land":6} '
        + f'{"wakes":>5} {"w/ver":>5} {"fo":>2} {"miss":>4} {"prov":>4} {"flaky":>5} {"steer":>5} {"fb":>2}  catches'
    ]
    for r in rows:
        lines.append(
            f'{r["run"][:24]:24} {r["repo"][:14]:14} {r["build"][:9]:9} {when(r["started"]):16} {when(r["last"]):16} '
            f'{r["done_units"]:>4} {r["verified_units"]:>3} {r["gates_only_units"]:>5} {num(r["landing"]):6} {r["wakes"]:>5} '
            f'{num(r["wakes_per_verified"]):>5} {r["failovers"]:>2} {r["verify_missing"]:>4} {r["verify_provider"]:>4} '
            f'{r["gate_flaky"]:>5} {r["steers"]:>5} {r["open_feedback"]:>2}  '
            f'{",".join(f"{k}:{v}" for k, v in sorted(r["catches"].items())) or "-"}'
        )
    lines.append('')
    lines.append(
        f'{"build":9} {"runs":>4} {"eligible":>8} {"mean w/ver":>10} {"fo/run":>6} {"prov/run":>8}'
    )
    for b in brows:
        lines.append(
            f'{b["build"][:9]:9} {b["runs"]:>4} {b["eligible_runs"]:>8} {num(b["mean_wakes_per_verified"]):>10} '
            f'{b["failovers_per_run"]:>6} {b["provider_stops_per_run"]:>8}'
        )
    lines.append('')
    lines.append(
        'verifier attempts by configured agent and class (reported outcomes on different workloads, not model accuracy;'
    )
    lines.append(
        'the agent is what the CLI was asked for; attempts from before the packet fields count as unknown)'
    )
    lines.append(
        f'{"agent":38} {"class":9} {"start":>5} {"clean":>5} {"rej":>3} {"incon":>5} {"inval":>5} {"prov":>4} {"stall":>5} {"miss":>4} {"sfail":>5} {"run":>3} {"unk":>3}'
    )
    for v in vlist:
        lines.append(
            f'{v["agent"][:38]:38} {v["class"]:9} {v["started"]:>5} {v["clean"]:>5} {v["reject"]:>3} {v["inconclusive"]:>5} '
            f'{v["invalid"]:>5} {v["provider"]:>4} {v["stalled"]:>5} {v["missing"]:>4} {v["start-failed"]:>5} {v["running"]:>3} {v["unknown"]:>3}'
        )
    sidekicks = sidekick_table(report.get('sidekicks') or [], 'runs')
    if sidekicks:
        lines += [
            '',
            'units by the sidekick model they were dispatched to (gates: failed step gates; st+fx: steers and review-fix briefs;',
            '1st-pass: verified units clean on their first verdict; finds: blocking review notes; med→acc: median minutes from dispatch to review accept)',
            *sidekicks,
        ]
    return '\n'.join(lines)


@dataclass(frozen=True)
class Invocation:
    """The facts every query reads the kitchen by, as the command line gave them: --repo, --config and --at."""

    root: str | None = None
    config: str | None = None
    at: str | None = None


def open_kitchen(inv: Invocation) -> tuple[Path, Kitchen, Source]:
    """The repo's root, its kitchen and where the kitchen was read from."""
    root = repo_root(inv.root)
    kitchen, source = load(root, inv.at, inv.config)
    return root, kitchen, source


def kitchen_warnings(kitchen: Kitchen) -> list[str]:
    """What `validate` and `doctor` say about a kitchen file that still carries keys the kitchen ignores."""
    warnings = []
    if kitchen.verify:
        warnings.append(
            f"kitchen: warning: [verify] {', '.join(sorted(kitchen.verify))} moved to the host roster's "
            '[verifier]; remove it from kitchen.toml'
        )
    if kitchen.review['legacy']:
        warnings.append(
            f'kitchen: warning: review.{", review.".join(kitchen.review["legacy"])} are ignored: the kitchen tunes no '
            'reviewer; remove them from kitchen.toml'
        )
    return warnings


@dataclass(frozen=True)
class ValidateResult:
    """A kitchen that parsed: where it came from, what it names, and the warnings its file earns."""

    source: Source
    profiles: list[str]
    review_self: list[str]
    review_engine: str
    landing: str
    setup: list[str]
    warnings: list[str]

    def as_dict(self) -> dict:
        return {
            'ok': True,
            'source': self.source.kind,
            'path': self.source.label,
            'profiles': self.profiles,
            'self': self.review_self,
            'review_engine': self.review_engine or None,
            'landing': self.landing,
            'setup': self.setup,
        }

    def text(self) -> str:
        return (
            f'ok: {len(self.profiles)} profiles ({", ".join(self.profiles)})\nsource: {self.source.kind} {self.source.label}'
            + (
                f"\nreview engine: {self.review_engine} (required: each accepted unit's review note cites a run)"
                if self.review_engine
                else ''
            )
        )


def validate(inv: Invocation) -> ValidateResult:
    _, kitchen, source = open_kitchen(inv)
    if problems := overlay_problem_lines(inv):
        raise KitchenError('\nkitchen: '.join(problems))
    return ValidateResult(
        source,
        list(kitchen.profiles),
        kitchen.review['self'],
        kitchen.review['engine'],
        kitchen.landing,
        kitchen.scratch_setup,
        kitchen_warnings(kitchen),
    )


def snapshot(inv: Invocation, dest: Path) -> str:
    """A host kitchen has no history, so units are checked against a copy of it named by its content: the copy's path, or '' for a repo kitchen."""
    _, _, source = open_kitchen(inv)
    if source.kind not in ('user', 'roster'):
        return ''
    dest.mkdir(parents=True, exist_ok=True)
    snap = dest / f'{hashlib.sha256(source.text.encode()).hexdigest()[:12]}.toml'
    if not snap.exists():
        with tempfile.NamedTemporaryFile('w', dir=dest, delete=False) as f:
            f.write(source.text)
        os.replace(f.name, snap)
    return str(snap.resolve())


def reflog_lines(root: Path) -> list[str]:
    """HEAD's reflog as git reports it for this checkout, newest first, one `%H %gd %gs` line per entry (commit, selector and message), or [] when there is
    none or git cannot read it. Read through git, never from logs/HEAD, so a linked worktree and a reftable repo answer too."""
    return git(
        root, 'reflog', '--date=iso', '--format=%H %gd %gs', check=False
    ).splitlines()


def head_reflog(root: Path) -> tuple[int, str]:
    """The number of HEAD's reflog entries and the newest one's whole line, or (0, '') when there is none."""
    lines = reflog_lines(root)
    return len(lines), lines[0] if lines else ''


def record_checkout_start(inv: Invocation, dest: Path) -> None:
    """What a gate or Verify run started on, written to dest whole before its first check: HEAD, then HEAD's reflog entry count and newest line."""
    root = repo_root(inv.root)
    count, newest = head_reflog(root)
    head = git(root, 'rev-parse', 'HEAD', check=False).strip()
    tmp = dest.with_name(f'{dest.name}.tmp')
    tmp.write_text(f'{head}\n{count}\n{newest}\n')
    os.replace(tmp, dest)


def record_checkout(inv: Invocation, dest: Path) -> None:
    """What a step's gates or a brief's Verify commands ended on: HEAD, then the
    tracked files changed since, written to dest whole; beside it `checkout-reflog`
    holds HEAD's reflog entry count and newest line, then, when entries were added
    since `checkout-start`, found by walking back from the newest entry to the
    start's newest line (so entries that expired at the old end do not hide a move), a `commits:` line with the commit
    each one recorded (newest first), which is how `checkout_moved` tells a HEAD that
    left from one that was only rewritten in place. The step or finish that started
    the run discards a result whose checkout moved under it."""
    root = repo_root(inv.root)
    text = git(root, 'rev-parse', 'HEAD', check=False) + git(
        root, 'status', '--porcelain', '--untracked-files=no', check=False
    )
    lines = reflog_lines(root)
    count, newest = len(lines), lines[0] if lines else ''
    started = dest.with_name('checkout-start')
    try:
        _, was_s, was_newest = started.read_text().split('\n')[:3]
        was = int(was_s)
    except (OSError, ValueError):
        was, was_newest = count, newest
    commits = ''
    if newest != was_newest:
        if was_newest in lines:
            added = lines[: lines.index(was_newest)]
        else:
            added = lines if was == 0 else []
        if added:
            commits = f'commits: {" ".join(x.split()[0] for x in added)}\n'
    for name, body in (
        (dest.name, text),
        ('checkout-reflog', f'{count}\n{newest}\n{commits}'),
    ):
        tmp = dest.with_name(f'{name}.tmp')
        tmp.write_text(body)
        os.replace(tmp, dest.with_name(name))


def manifests(inv: Invocation, paths: list[str]) -> list[str]:
    """The paths that match [escalate].manifests."""
    _, kitchen, _ = open_kitchen(inv)
    return [x for x in paths if x and matches(x, kitchen.escalate['manifests'])]


def formal_scope(
    root: Path, files: list[str], changed: list[str], rev: str | None
) -> dict[str, list]:
    """What a Scope or the working tree does to the formal properties on disk, where there is no revision pair to fingerprint: for each property a
    changed path matches under `covers` or `spec`, its first such path (`touched`, `changed: ['scope']`), and `problems` for each manifest that
    does not validate, whose properties are not read. `manifests` holds each changed path that is itself a formal manifest. With `rev`, the
    manifests are those of that commit, read from their blobs and checked by `formal.problems_of`, and a manifest is broken when a problem names it."""
    formal = formal_module()
    edited = [c for c in changed if formal.MANIFEST_PATH.match(c)]

    def match(glob: str, path: str) -> bool:
        return bool(glob_regex(glob).match(path))

    if rev:
        sha = _commit_of(root, rev)
        listed = git(
            root, 'ls-tree', '-r', '--name-only', '-z', sha, '--', '.agents/skills'
        )
        manifests = [
            m for m in listed.split('\0') if m and formal.MANIFEST_PATH.match(m)
        ]
        if not manifests:
            return {'touched': [], 'problems': [], 'manifests': edited}
        read = _formal_read(root, sha)
        plan = list(read.props.values())
        found = [*formal.problems_of(read.texts, files, match), *read.problems]
        broken = [
            m
            for m in manifests
            if any(p.startswith((f'{m}:', f'manifest {m} ')) for p in found)
        ]
    else:
        manifests = [m.relative_to(root).as_posix() for m in formal.manifests(root)]
        if not manifests:
            return {'touched': [], 'problems': [], 'manifests': edited}
        plan = formal.plan(root)
        found = formal.problems(root, files, match)
        broken = [m for m in manifests if any(p.startswith(f'{m}:') for p in found)]
    touched = []
    for prop in plan:
        if prop['manifest'] in broken:
            continue
        regexes = [glob_regex(g) for g in [*prop['covers'], *prop['spec']]]
        hit = next((c for c in changed if any(r.match(c) for r in regexes)), None)
        if hit:
            touched.append(
                {'id': prop['id'], 'removed': False, 'changed': ['scope'], 'path': hit}
            )
    return {
        'touched': touched,
        'problems': [f'manifest {m} does not validate' for m in broken],
        'manifests': edited,
    }


def formal_scope_globs(globs: list[str], named: list[str]) -> list[str]:
    """The raw Scope globs that could write a formal manifest that no changed path already names. A heuristic over the glob's text, with land-check
    as the backstop: a manifest a unit creates is, in range mode, a touched property that needs a result before landing. A glob escalates when it
    matches a probe path that is a manifest path: the stock `.agents/skills/formal-x/formal.toml`, `.agents/skills/<segment>/formal.toml` for each
    `/`-separated segment that starts with `formal-`, and the glob's own directory with `formal.toml`, whatever the glob's last segment is. A glob
    with no literal text once `*`, `?`, `/` and bracket classes are removed (`**`, `*`, `**/*`, `*/**`) says nothing about formal skills and is
    skipped; a leading wildcard (`**/formal.toml`, `**/*.toml`) escalates like any other."""
    formal = formal_module()
    out = []
    for glob in globs:
        if not re.sub(r'\[[^\]]*\]|[*?/]', '', glob):
            continue
        rx = glob_regex(glob)
        stem = re.sub(r'\[[^\]]*\]|[*?]+', 'x', glob)
        probes = ['.agents/skills/formal-x/formal.toml']
        probes += [
            f'.agents/skills/{seg}/formal.toml'
            for seg in stem.split('/')
            if seg.startswith('formal-')
        ]
        if '/' in stem:
            probes.append(stem.rsplit('/', 1)[0] + '/formal.toml')
        hit = any(rx.match(c) and formal.MANIFEST_PATH.match(c) for c in probes)
        if hit and not any(rx.match(m) for m in named):
            out.append(glob)
    return out


def classify_change(
    inv: Invocation,
    base: str | None = None,
    head: str | None = None,
    working_tree: bool = False,
    paths: list[str] | None = None,
    escalate: tuple[str, ...] = (),
    bookkeeping: tuple[str, ...] = (),
) -> dict:
    """The kitchen's class for a change, from a range, the working tree or a brief's Scope globs: profiles, risk, verify settings, the review
    engine, warnings. A Scope path under a `bookkeeping` directory (the run's store) is outside the change, wherever that directory lives."""
    root, kitchen, _ = open_kitchen(inv)
    change = changes(root, inv.at, paths, working_tree, base, head, bookkeeping)
    formal = {'touched': [], 'new_markers': []}
    reasons = list(escalate)
    if paths or working_tree:
        scope = formal_scope(
            root,
            tracked(root, inv.at),
            [path for path, _, _ in change.files],
            inv.at,
        )
        formal['touched'] = scope['touched']
        reasons += [
            f'formal: {t["id"]} scope covers {t["path"]}' for t in scope['touched']
        ]
        reasons += [f'formal: {p}' for p in scope['problems']]
        reasons += [f'formal: manifest {m} in scope' for m in scope['manifests']]
        if paths:
            reasons += [
                f'formal: scope {g} may write a formal manifest'
                for g in formal_scope_globs(change.scope_globs, scope['manifests'])
            ]
    else:
        head_rev = head or 'HEAD'
        assert base is not None  # changes() refused a range with no base
        forked = git(root, 'merge-base', base, head_rev, check=False).strip()
        if not forked:
            raise KitchenError(f'no merge base between {base} and {head_rev}')
        ranged = formal_range(root, forked, head_rev)
        formal['touched'], formal['new_markers'] = (
            ranged['touched'],
            ranged['new_markers'],
        )
        reasons += ranged['reasons']
    r = classify(kitchen, change.files, change.outside, list(dict.fromkeys(reasons)))
    r['formal'] = formal
    r['review_engine'] = kitchen.review['engine']
    if kitchen.generated:
        r['warnings'] = generated_warnings(
            kitchen, root, inv.at, change.scope_globs, change.files
        )
    return r


def classify_text(r: dict) -> str:
    text = [
        f'risk: {r["risk"]}',
        f'profiles: {", ".join(r["profiles"]) or "none"}',
        f'diff_lines: {r["diff_lines"]}',
        f'verify: {r["verify"]["mode"]} by {r["verify"]["kind"]} verifier',
        f'sample: {r["sample"]}',
    ]
    text += [f'escalate: {x}' for x in r['escalate']]
    text += [f'unmapped: {x}' for x in r['unmapped']]
    text += [f'outside the repo: {x}' for x in r['outside']]
    text += [f'warn: {x}' for x in r.get('warnings', [])]
    return '\n'.join(text)


def timing(inv: Invocation, profiles: list[str], stage: str = 'behavioral') -> dict:
    return gate_timing(repo_root(inv.root), profiles, stage)


def median_timing(
    inv: Invocation, profiles: list[str], stage: str = 'behavioral'
) -> dict:
    return gate_median(repo_root(inv.root), profiles, stage)


def timing_text(r: dict, stage: str) -> str:
    return (
        f'{stage}: {r["seconds"]}s'
        + ''.join(f'\n  {p} {s}s' for p, s in r['profiles'].items())
        + (f'\n  unmeasured: {", ".join(r["unmeasured"])}' if r['unmeasured'] else '')
    )


def deadline(inv: Invocation, profiles: list[str], with_setup: bool = False) -> dict:
    return verify_deadline(repo_root(inv.root), profiles, with_setup)


def disk_reading(path: Path, floor: float) -> dict:
    """The free disk at `path` against `floor` GiB (0 when none)."""
    return {'path': str(path), 'free_gib': free_gib(path), 'floor': floor}


def disk(inv: Invocation, path: Path | None = None) -> dict:
    """The free disk at `path` (default: the repo's root) against the kitchen's [resources].min_free_gib floor."""
    root, kitchen, _ = open_kitchen(inv)
    return disk_reading(path or root, kitchen.min_free_gib)


def disk_floor_text(floor: float) -> str:
    return f'{floor:g} GiB'


def disk_under(r: dict) -> bool:
    return r['floor'] > 0 and r['free_gib'] < r['floor']


def disk_text(r: dict) -> str:
    head = f'disk: {r["free_gib"]:.1f} GiB free at {r["path"]}'
    if disk_under(r):
        return f'{head}, under the {disk_floor_text(r["floor"])} floor ([resources].min_free_gib)'
    if r['floor'] > 0:
        return f'{head} (floor {disk_floor_text(r["floor"])})'
    return f'{head} (no floor set)'


DISK_UNDER_ADVICE = (
    'write an inconclusive verdict that names the disk now: gates run under the '
    'floor fail for want of space, not for the code'
)


def statedir(inv: Invocation) -> str:
    """The repo's kitchen state directory."""
    return str(state_dir(repo_root(inv.root)))


STATE_FILES = ('ledger.tsv', TIMINGS)
STATE_TRIES = 3
STATE_OFF = 'PSTACK_KITCHEN_STATE_BRANCH names no branch'
STATE_NO_ORIGIN = 'no origin remote'


def state_branch() -> str:
    """The origin branch the repo's ledger and timings live on between machines: $PSTACK_KITCHEN_STATE_BRANCH; '' when that is unset or
    `none`, since the branch publishes the runs to everyone who can read the repo."""
    name = os.environ.get('PSTACK_KITCHEN_STATE_BRANCH', '').strip()
    return '' if name in ('', 'none') else name


def merge_ledger(base: str, remote: str, local: str) -> str:
    """The ledger rows of both copies, less the rows either side dropped since `base`, the branch's copy at this machine's last sync. The base tells a
    row a rerun of retro replaced from one this machine has not seen yet, whichever machine wrote it. Rows are counted, since a run may hold two alike;
    with no base every row of both is kept. The branch's order comes first, so machines that agree hold the same text."""
    if not remote.strip():
        return local
    if not local.strip():
        return remote

    def rows(text: str) -> list[str]:
        width = len(LEDGER_HEAD)
        return [
            '\t'.join((ln.split('\t') + [''] * width)[:width])
            for ln in text.splitlines()[1:]
            if ln
        ]

    was, theirs, mine = (Counter(rows(t)) for t in (base, remote, local))
    left = {}
    for row in theirs | mine:
        b, r, m = was[row], theirs[row], mine[row]
        if r >= b and m >= b:
            left[row] = max(r, m)
        elif r <= b and m <= b:
            left[row] = min(r, m)
        else:
            left[row] = r + m - b
    out = ['\t'.join(LEDGER_HEAD)]
    for row in rows(remote) + rows(local):
        if left[row] > 0:
            left[row] -= 1
            out.append(row)
    return ''.join(f'{ln}\n' for ln in out)


def merge_timings(remote: str, local: str) -> str:
    """The union of the rows of both copies, oldest first."""
    if not remote.strip():
        return local
    if not local.strip():
        return remote
    seen: set[str] = set()
    rows = []
    for ln in remote.splitlines() + local.splitlines():
        if ln and ln not in seen:
            seen.add(ln)
            rows.append(ln)
    rows.sort(key=lambda ln: int(f) if (f := ln.split('\t')[0]).isdigit() else 0)
    return ''.join(f'{ln}\n' for ln in rows)


def ledger_base(root: Path, synced: Path, tip: str) -> str:
    """The ledger at the commit in `synced`, '' when there is none or the branch at `tip` does not descend from it."""
    at = synced.read_text().strip() if synced.exists() else ''
    held = ['git', '-C', str(root), 'merge-base', '--is-ancestor', at, tip]
    if (
        not (at and tip)
        or subprocess.run(held, capture_output=True, check=False).returncode
    ):
        return ''
    return git(root, 'show', f'{at}:ledger.tsv', check=False)


def state_sync(
    inv: Invocation, push: bool = True, files: tuple[str, ...] = STATE_FILES
) -> dict:
    """Merges the repo's ledger and timings with the copies on origin's state branch, and with push publishes the merge, so the next run on
    another machine (an orb) starts from every run before it. Without an origin, or with no branch named, the files stay on this
    machine. A push that loses a race fetches and merges again. Only the named files are read, written and replaced on the branch; every
    other entry of the tip's tree is carried through, so a role that names only the timings leaves the ledger untouched."""
    root = repo_root(inv.root)
    branch = state_branch()
    d = state_dir(root)
    if not branch:
        return {'synced': False, 'why': STATE_OFF}
    if subprocess.run(
        ['git', '-C', str(root), 'remote', 'get-url', 'origin'],
        capture_output=True,
        check=False,
    ).returncode:
        return {'synced': False, 'why': STATE_NO_ORIGIN}
    ref = f'refs/pstack/state/{branch}'
    # The branch commit this machine last synced. It is a base only for a branch that still holds it: one made anew has dropped nothing.
    synced = d / 'ledger.tsv.synced'
    refused, why = None, ''
    for _ in range(STATE_TRIES):
        listed = subprocess.run(
            ['git', '-C', str(root), 'ls-remote', 'origin', f'refs/heads/{branch}'],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if listed.returncode:
            return {
                'synced': False,
                'why': f'origin unreachable: {listed.stderr.strip()}',
            }
        tip = listed.stdout.split('\t')[0] if listed.stdout.strip() else ''
        if tip == refused:
            # The branch did not move, so no other machine won: the push itself is refused, and would be again.
            return {'synced': False, 'why': f'push to {branch} refused: {why}'}
        if tip:
            git(root, 'fetch', '--quiet', 'origin', f'+refs/heads/{branch}:{ref}')
        merged, changed = {}, False
        for name in files:
            remote = git(root, 'show', f'{ref}:{name}', check=False) if tip else ''
            path = d / name
            with ledger_lock(path):
                local = path.read_text() if path.exists() else ''
                if name == 'ledger.tsv':
                    merged[name] = merge_ledger(
                        ledger_base(root, synced, tip), remote, local
                    )
                else:
                    merged[name] = merge_timings(remote, local)
                if merged[name] != local:
                    replace_text(path, merged[name])
                if name == 'ledger.tsv' and tip:
                    replace_text(synced, f'{tip}\n')
            changed = changed or merged[name] != remote
        rows = {
            n: max(len(t.splitlines()) - (n == 'ledger.tsv'), 0)
            for n, t in merged.items()
        }
        if not push or not changed:
            return {'synced': True, 'branch': branch, 'pushed': '', 'rows': rows}
        entries = (
            [
                f'{ln}\n'
                for ln in git(root, 'ls-tree', ref).splitlines()
                if ln.split('\t', 1)[-1] not in files
            ]
            if tip
            else []
        )
        for name, text in merged.items():
            if text:
                blob = subprocess.run(
                    ['git', '-C', str(root), 'hash-object', '-w', '--stdin'],
                    input=text,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                entries.append(f'100644 blob {blob}\t{name}\n')
        tree = subprocess.run(
            ['git', '-C', str(root), 'mktree'],
            input=''.join(entries),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        commit = git(
            root,
            '-c',
            'user.name=pstack-kitchen',
            '-c',
            'user.email=pstack-kitchen@localhost',
            'commit-tree',
            tree,
            *(('-p', tip) if tip else ()),
            '-m',
            f'kitchen state: {root.name} at {time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}',
        ).strip()
        pushed = subprocess.run(
            [
                'git',
                '-C',
                str(root),
                'push',
                '--quiet',
                '--no-verify',
                'origin',
                f'{commit}:refs/heads/{branch}',
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if pushed.returncode == 0:
            if 'ledger.tsv' in merged:
                with ledger_lock(d / 'ledger.tsv'):
                    replace_text(synced, f'{commit}\n')
            return {'synced': True, 'branch': branch, 'pushed': commit, 'rows': rows}
        refused, why = tip, pushed.stderr.strip()
    return {
        'synced': False,
        'why': f'push to {branch} lost {STATE_TRIES} races: {why}',
    }


def replace_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text)
    tmp.replace(path)


def state_sync_text(r: dict) -> str:
    if not r['synced']:
        return f'state: not synced ({r["why"]}); the ledger and timings stay on this machine'
    counts = ', '.join(f'{n} {rows} rows' for n, rows in r['rows'].items())
    tail = f'; pushed {r["pushed"][:9]}' if r['pushed'] else ''
    return f'state: origin {r["branch"]} merged ({counts}){tail}'


MAINTAINERS = (
    ('verify-*', 'maintain-verification-skill'),
    ('formal-*', 'maintain-formal-verification-skill'),
)


def under(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree.rstrip('/') + '/')


def cited_paths(root: Path, skill: str) -> list[str]:
    """The repo paths outside the skill that its documents name: the code a formal verification says it covers. A path is read as a document's
    own link is written, from the document's directory, and from the repo's root when nothing is there."""
    found = set()
    for doc in sorted((root / skill).rglob('*.md')):
        if not doc.is_file():
            continue
        for token in re.findall(r'[\w./-]+', doc.read_text(errors='replace')):
            token = token.rstrip(',:')
            if token.endswith('.') and not token.endswith('..'):
                token = token[:-1]
            if token.startswith('/') or not ('/' in token or '.' in token.strip('.')):
                continue
            # the document's own link first: a sibling file is not the root file of the same name
            for base in (doc.parent, root):
                path = Path(os.path.normpath(base / token))
                if not path.is_relative_to(root) or path == root or not path.exists():
                    continue
                cited = str(path.relative_to(root))
                if not under(cited, skill) and not under(skill, cited):
                    found.add(cited)
                break
    return sorted(found)


def maintenance(inv: Invocation, changed: list[str]) -> list[tuple[str, str]]:
    """(the repo's verification skill, the skill that keeps it in step with the code) for each `.agents/skills/verify-*` and `formal-*` whose
    covered code is among the changed paths. A verify-* skill covers the paths of the profiles whose `features` lie in it; a formal-* skill covers
    the paths its `formal.toml` covers (`covers`, `spec`, `covered` and `replay` files) or, with no manifest that loads, the repo paths its documents
    name. A skill that names neither covers any change outside its own directory."""
    root, kitchen, _ = open_kitchen(inv)
    due = []
    for pattern, maintainer in MAINTAINERS:
        for s in sorted(root.glob(f'.agents/skills/{pattern}/SKILL.md')):
            skill = str(s.parent.relative_to(root))
            outside = [f for f in changed if not under(f, skill)]
            if pattern == 'verify-*':
                profiles = [
                    p
                    for p in kitchen.profiles.values()
                    if any(under(f, skill) for f in p.features)
                ]
                touched = (
                    any(matches(f, p.path_res) for f in outside for p in profiles)
                    if profiles
                    else bool(outside)
                )
            elif covered := formal_module().coverage(root).get(skill):
                globs = [glob_regex(g) for g in covered['covers'] + covered['spec']]
                touched = any(
                    matches(f, globs) or f in covered['files'] for f in outside
                )
            else:
                cited = cited_paths(root, skill)
                touched = (
                    any(under(f, c) for f in outside for c in cited)
                    if cited
                    else bool(outside)
                )
            if touched:
                due.append((skill, maintainer))
    return due


def lessons_overview(inv: Invocation) -> dict:
    """The repo's lessons with their counters, and candidates from the ledger."""
    root, _, source = open_kitchen(inv)
    return lessons_report(lessons_path(root, source), state_dir(root) / 'ledger.tsv')


def lessons_stamp(inv: Invocation, brief: Path) -> list[Lesson]:
    """Writes the active lessons for the brief's scope into its Lessons section and returns them."""
    root, _, source = open_kitchen(inv)
    return stamp_lessons(brief, lessons_path(root, source))


def brief_verify_list(inv: Invocation, brief: Path) -> list[str]:
    """The commands a brief's Verify block parses into, in the repo's kitchen."""
    open_kitchen(inv)
    return brief_verify_commands(brief)


def in_run_wrap(inv: Invocation, command: str) -> str:
    """The command as run_brief_verify runs it, for a shell outside [run].wrap: in a bash of its own inside the wrap, or as it is with no wrap."""
    wrap = open_kitchen(inv)[1].wrap
    return f'{wrap} bash -c {shlex.quote(command)}' if wrap else command


def after_landing(inv: Invocation) -> dict | None:
    """The kitchen's [after_landing] table, None when it has none."""
    return open_kitchen(inv)[1].after_landing


def playbook_target_tokens(inv: Invocation) -> int:
    """The token target `[playbooks].target_tokens` sets for the sections dispatch delivers."""
    return open_kitchen(inv)[1].playbook_target_tokens


@functools.cache
def playbooks_module():
    """playbooks.py, loaded by path: it sits beside this file and is not a package."""
    spec = importlib.util.spec_from_file_location(
        'playbooks', Path(__file__).with_name('playbooks.py')
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def formal_module():
    """formal.py, loaded by path: it sits beside this file and is not a package."""
    spec = importlib.util.spec_from_file_location(
        'formal', Path(__file__).with_name('formal.py')
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tree_entries(root: Path, rev: str) -> dict[str, tuple[str, str]]:
    """Path to (mode, oid) for every entry of a commit's tree."""
    out = {}
    for entry in git(root, 'ls-tree', '-r', '-z', rev).split('\0'):
        meta, _, path = entry.partition('\t')
        if path:
            mode, _, oid = meta.split()
            out[path] = (mode, oid)
    return out


def _timed(root: Path, cmd: str, log, env: dict[str, str]) -> tuple[int, float, bytes]:
    """Run one manifest command through `run_command`, append its output to the open binary `log` under a `$ <cmd>` line, and return the exit code, the seconds and that output."""
    with tempfile.TemporaryDirectory() as tmp:
        part = Path(tmp) / 'out'
        start = time.monotonic()
        code = run_command(root, cmd, part, env)
        seconds = time.monotonic() - start
        output = part.read_bytes()
        log.write(f'$ {cmd}\n'.encode() + output)
    return code, seconds, output


def _tool_version(root: Path, cmd: str | None, env: dict[str, str]) -> tuple[str, bool]:
    """The stripped stdout of the version command; a nonzero exit gives no version and counts as failed. stderr goes to /dev/null."""
    if not cmd:
        return '', False
    with tempfile.TemporaryDirectory() as tmp:
        part = Path(tmp) / 'out'
        code = run_command(root, f'{{\n{cmd}\n}} 2>/dev/null', part, env)
        text = part.read_text(errors='replace')
    return (text.strip(), False) if code == 0 else ('', True)


def _blob_text(root: Path, oid: str) -> str | None:
    """The UTF-8 text of a blob, or None when its bytes are not UTF-8."""
    result = subprocess.run(
        ['git', '-C', str(root), 'cat-file', 'blob', oid],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise KitchenError(
            f'git cat-file blob {oid}: {result.stderr.decode(errors="replace").strip()}'
        )
    try:
        return result.stdout.decode()
    except UnicodeDecodeError:
        return None


def _tracked_changes(root: Path) -> bool:
    return bool(git(root, 'status', '--porcelain', '--untracked-files=no').strip())


def formal_run(
    inv: Invocation,
    ids: list[str],
    env: dict[str, str],
    reason: str,
    report_lines: dict[str, list[str]],
) -> list[dict]:
    """Run each formal property (all, or the `ids`) at HEAD and write its result file, `formal-contract.md` "Result file v1". The result
    describes a commit, so the tree must be clean; the manifest is read from the working tree (clean, so it equals the commit's) and the file lists come from the commit's tree. Returns the result objects,
    each with its `path`. The lines a report adds to the printed output go into `report_lines`, by property id."""
    root = repo_root(inv.root)
    formal = formal_module()
    if _tracked_changes(root):
        raise KitchenError(
            'formal run: uncommitted changes; a result describes a commit'
        )
    head = git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip()
    entries = tree_entries(root, head)
    oids = {path: oid for path, (_, oid) in entries.items()}
    found = formal.problems(
        root,
        tracked(root, head),
        lambda glob, path: bool(glob_regex(glob).match(path)),
    )
    if found:
        raise KitchenError('\n'.join(f'formal: {p}' for p in found))
    plan = formal.plan(root)
    for manifest in sorted({p['manifest'] for p in plan}):
        if manifest not in oids:
            raise KitchenError(f'formal run: {manifest} is not in commit {head[:12]}')
    unknown = [i for i in ids if i not in {p['id'] for p in plan}]
    if unknown:
        raise KitchenError(f'formal run: no property {", ".join(unknown)}')
    results = []
    for prop in plan:
        if ids and prop['id'] not in ids:
            continue
        result, lines = _run_property(root, formal, prop, head, entries, env, reason)
        results.append(result)
        report_lines[prop['id']] = lines
    return results


def formal_fingerprint(
    root: Path,
    rev: str,
    prop: dict,
    entries: dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """What a result file says a property covered: the expanded covers and spec file lists (sorted bytewise), their hashes and the manifest's blob oid,
    from the tree of `rev` (`entries`, when the caller has read it). `formal run` writes it into the result and land-check compares against it, so the hashes are built here only."""
    formal = formal_module()
    entries = tree_entries(root, rev) if entries is None else entries
    oids = {path: oid for path, (_, oid) in entries.items()}
    files = sorted(oids, key=lambda f: f.encode())

    def expand(key: str) -> list[str]:
        regexes = [glob_regex(g) for g in prop[key]]
        return [f for f in files if any(r.match(f) for r in regexes)]

    covers, spec = expand('covers'), expand('spec')
    return {
        'manifest_hash': oids[prop['manifest']],
        'covers_paths': covers,
        'spec_paths': spec,
        'covers_hash': formal.paths_hash([(f, oids[f]) for f in covers]),
        'spec_hash': formal.paths_hash([(f, oids[f]) for f in spec]),
    }


class Trees(NamedTuple):
    """The tree entries (`tree_entries`) of the two ends of a range."""

    base: dict[str, tuple[str, str]]
    head: dict[str, tuple[str, str]]


@dataclass(frozen=True)
class FormalRev:
    """The formal properties a commit holds, by id, the problems reading its manifests gave, and the text of each manifest that is a file."""

    props: dict[str, dict]
    problems: list[str]
    texts: dict[str, str]


def _commit_of(root: Path, rev: str) -> str:
    sha = git(
        root, 'rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}', check=False
    )
    if not sha.strip():
        raise KitchenError(f'formal: {rev} is not a commit')
    return sha.strip()


@functools.cache
def _formal_read(root: Path, sha: str) -> FormalRev:
    formal = formal_module()
    props: dict[str, dict] = {}
    problems: list[str] = []
    texts: dict[str, str] = {}
    listed = git(root, 'ls-tree', '-r', '-z', sha, '--', '.agents/skills')
    for entry in listed.split('\0'):
        meta, _, path = entry.partition('\t')
        if not path or not formal.MANIFEST_PATH.match(path):
            continue
        mode, _, oid = meta.split()
        text = None if mode in ('160000', '120000') else _blob_text(root, oid)
        if text is not None:
            texts[path] = text
        try:
            data = tomllib.loads(text) if text is not None else None
        except tomllib.TOMLDecodeError:
            data = None
        if data is None:
            problems.append(f'manifest {path} does not parse at {sha[:12]}')
            continue
        found, bad, again = formal.at_properties(data, path)
        problems += [
            f'manifest {path} property {"list" if n < 0 else n} is malformed at {sha[:12]}'
            for n in bad
        ]
        problems += [
            f'property {pid} is defined twice in {path} at {sha[:12]}'
            for pid in dict.fromkeys(again)
        ]
        for pid, prop in found.items():
            if pid in props:
                problems.append(
                    f'property {pid} is in {props[pid]["manifest"]} and {path} at {sha[:12]}'
                )
            else:
                props[pid] = prop
    return FormalRev(props, problems, texts)


def formal_at(root: Path, rev: str) -> tuple[dict[str, dict], list[str]]:
    """The formal properties of `rev` by id, read from the manifests' git blobs, and a problem line for each manifest that does not parse or
    property that is not a table with an id. Never an exception for a manifest's content."""
    read = _formal_read(root, _commit_of(root, rev))
    return read.props, read.problems


def _trees(root: Path, base: str, head: str) -> Trees:
    return Trees(
        tree_entries(root, _commit_of(root, base)),
        tree_entries(root, _commit_of(root, head)),
    )


def formal_touched(
    root: Path, base: str, head: str, trees: Trees | None = None
) -> list[dict]:
    """For each property at `base` or `head` whose covered files, spec files or manifest differ between them: `{id, removed, changed}`, `changed`
    naming which of `covers`, `spec` and `manifest` differ (all three for a property new at head, none for one gone at head). `trees` is the
    two commits' tree entries when the caller has read them."""
    before, _ = formal_at(root, base)
    after, _ = formal_at(root, head)
    if not before and not after:
        return []
    trees = trees or _trees(root, base, head)
    old, new = trees.base, trees.head
    keys = (
        ('covers', 'covers_hash'),
        ('spec', 'spec_hash'),
        ('manifest', 'manifest_hash'),
    )
    found = []
    for pid in sorted({*before, *after}):
        if pid not in after:
            found.append({'id': pid, 'removed': True, 'changed': []})
            continue
        now = formal_fingerprint(root, head, after[pid], new)
        if pid not in before:
            changed = [name for name, _ in keys]
        else:
            was = formal_fingerprint(root, base, before[pid], old)
            changed = [name for name, key in keys if was[key] != now[key]]
        if changed:
            found.append({'id': pid, 'removed': False, 'changed': changed})
    return found


def _texts_at(root: Path, entries: dict[str, tuple[str, str]], paths) -> dict[str, str]:
    """The UTF-8 text of each of `paths` that is a regular file of the tree."""
    out = {}
    for path in paths:
        mode, oid = entries.get(path, ('', ''))
        if mode and mode not in ('160000', '120000'):
            text = _blob_text(root, oid)
            if text is not None:
                out[path] = text
    return out


def formal_new_markers(
    root: Path, base: str, head: str, prop_id: str, trees: Trees | None = None
) -> list[dict]:
    """The trusted-marker hits in a property's covers and spec files at `head` that the `base` tree does not already hold: the markers are the union
    of the base and head property's `trusted_markers` (dropping an entry cannot hide a hit) and a hit is new by kind, path and line text, counted.
    The base tree is read for the same paths whether or not the property existed there."""
    before, _ = formal_at(root, base)
    after, _ = formal_at(root, head)
    old_prop, new_prop = before.get(prop_id), after.get(prop_id)
    if not old_prop and not new_prop:
        return []
    markers = list(
        dict.fromkeys(
            [
                *(old_prop or {}).get('trusted_markers', []),
                *(new_prop or {}).get('trusted_markers', []),
            ]
        )
    )
    if not markers:
        return []
    trees = trees or _trees(root, base, head)
    old, new = trees.base, trees.head
    paths = set()
    for prop, rev, entries in ((new_prop, head, new), (old_prop, base, old)):
        if prop:
            found = formal_fingerprint(root, rev, prop, entries)
            paths.update(found['covers_paths'], found['spec_paths'])
    return formal_module().new_marker_hits(
        _texts_at(root, new, paths), _texts_at(root, old, paths), markers
    )


def formal_range(root: Path, base: str, head: str) -> dict:
    """What a commit range does to the formal properties, from the merge-base `base`: `touched`, `new_markers` (each with its property `id` and
    `block`, true when the property blocks at `base` or at `head`, so lowering `block` or removing the property takes effect at the next landing), the manifest `problems` of either end and the `reasons` classify escalates with, one line each."""
    before, bad_base = formal_at(root, base)
    after, bad_head = formal_at(root, head)
    trees = _trees(root, base, head) if before or after else None
    touched = formal_touched(root, base, head, trees)
    reasons = []
    for t in touched:
        if t['removed']:
            reasons.append(f'formal: {t["id"]} removed')
        for name in t['changed']:
            label = {'covers': 'covered code', 'spec': 'spec', 'manifest': 'manifest'}[
                name
            ]
            reasons.append(f'formal: {t["id"]} {label} changed')
    new_markers = []
    for pid in sorted({*before, *after}):
        blocks = before.get(pid, {}).get('block') or after.get(pid, {}).get('block')
        for hit in formal_new_markers(root, base, head, pid, trees):
            new_markers.append({'id': pid, **hit, 'block': bool(blocks)})
            reasons.append(
                f'formal: {pid} new trusted marker {hit["kind"]} at {hit["path"]}:{hit["line"]}'
                + (' (block = true: land-check refuses)' if blocks else '')
            )
    problems = list(dict.fromkeys([*bad_base, *bad_head]))
    reasons += [f'formal: {p}' for p in problems]
    return {
        'touched': touched,
        'new_markers': new_markers,
        'problems': problems,
        'reasons': list(dict.fromkeys(reasons)),
    }


def _number(value) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _seconds(value: float) -> str:
    return f'{value:.3f}'.rstrip('0').rstrip('.')


def _result_path(root: Path, prop_id: str, sha: str) -> Path:
    return state_dir(root) / 'formal' / prop_id / f'{sha}.json'


def _result_at(root: Path, prop_id: str, sha: str) -> dict | str:
    """The result file `formal run` wrote for a property at a commit: its dict, `'missing'` when there is no file, or `'unreadable'` when the file
    is not a JSON object with the keys land-check reads."""
    path = _result_path(root, prop_id, sha)
    if not path.exists():
        return 'missing'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return 'unreadable'
    texts = ('commit', 'covers_hash', 'spec_hash', 'manifest_hash', 'result')
    if not isinstance(data, dict) or not all(
        isinstance(data.get(k), str) for k in texts
    ):
        return 'unreadable'
    if not _number(data.get('runtime_s')):
        return 'unreadable'
    return data


def formal_landing(inv: Invocation, base: str, head: str) -> dict:
    """What landing a stack from `base` to `head` asks of its formal properties, `formal-contract.md` "Escalation (A5)": `lines` and `warnings` for the properties the stack touched that are still at head and whose result file for `head` is a `pass` that matches the head's fingerprint;
    `problems` for the rest, for a `block = true` property (at either end) with a new trusted-marker hit and for a manifest of `head` that does not read.
    Nothing is run: a result is read, never trusted, and its hashes are recomputed from the head's tree."""
    root = repo_root(inv.root)
    found: dict[str, list[str]] = {
        'lines': [],
        'warnings': [],
        'problems': [],
    }
    sha = _commit_of(root, head)
    after, bad_head = formal_at(root, sha)
    if not base:
        if after or bad_head:
            found['problems'].append(
                'formal: no landing base; run verify --landing --parent REF'
            )
        return found
    forked = git(root, 'merge-base', base, sha, check=False).strip()
    if not forked:
        found['problems'].append(
            f'formal: no merge-base for {base} and {head}; judged from {base}'
        )
        forked = base
    ranged = formal_range(root, forked, sha)
    entries = tree_entries(root, sha) if after else {}
    short = sha[:12]
    for t in ranged['touched']:
        if t['removed']:
            continue
        pid = t['id']
        result = _result_at(root, pid, sha)
        if isinstance(result, str):
            found['problems'].append(
                f'formal: {pid} has no result at {short}; run kitchen.py formal run --id {pid}'
                if result == 'missing'
                else f'formal: {pid} result at {short} is unreadable ({_result_path(root, pid, sha)}); run kitchen.py formal run --id {pid}'
            )
            continue
        print_ = formal_fingerprint(root, sha, after[pid], entries)
        stale = [
            name
            for name, ok in (
                ('commit', result['commit'] == sha),
                ('covers', result['covers_hash'] == print_['covers_hash']),
                ('spec', result['spec_hash'] == print_['spec_hash']),
                ('manifest', result['manifest_hash'] == print_['manifest_hash']),
            )
            if not ok
        ]
        if stale:
            found['problems'].append(
                f'formal: {pid} result at {short} does not match the head ({", ".join(stale)})'
            )
        if result['result'] != 'pass':
            found['problems'].append(
                f'formal: {pid} result is {result["result"]} at {short}'
            )
        if stale or result['result'] != 'pass':
            continue
        runtime, budget = result['runtime_s'], result.get('budget_s')
        line = f'formal: {pid} pass {_seconds(runtime)}s'
        if _number(budget):
            line += f' of {_seconds(budget)}s'
            if runtime > budget:
                reason = result.get('over_budget_reason')
                if isinstance(reason, str) and reason:
                    line += f' (over target: {reason})'
                else:
                    found['warnings'].append(
                        f'formal: {pid} over target with no reason'
                    )
        found['lines'].append(line)
    for m in ranged['new_markers']:
        if m['block']:
            found['problems'].append(
                f'formal: {m["id"]} new trusted marker {m["kind"]} at {m["path"]}:{m["line"]} (block = true)'
            )
    found['problems'] += [f'formal: {p}' for p in bad_head]
    return found


def _take_report(root: Path, formal, prop: dict, report: Path, copy: Path):
    """Read the tool's report and copy its trace, right after `command` returns. None when there is no report; else a `Report`, whose `problems` are what was wrong with it."""
    if not report.exists():
        return None
    try:
        data = json.loads(report.read_bytes().decode())
    except (OSError, ValueError):
        data = formal.NOT_JSON
    found = formal.read_report(data, prop)
    if found.problems or found.counterexample is None:
        return found
    path = root / found.counterexample
    inside = path.resolve().is_relative_to(root.resolve())
    if path.is_symlink() or not path.is_file() or not inside:
        bad = f'report: counterexample {found.counterexample} is not a regular file in the repo'
        return formal.Report(None, None, [bad])
    try:
        shutil.copyfile(path, copy)
    except OSError as e:
        copy.unlink(missing_ok=True)
        bad = f'report: counterexample {found.counterexample} could not be copied: {e.strerror or e}'
        return formal.Report(None, None, [bad])
    return found._replace(counterexample=str(copy))


def _report_readings(
    formal, prop: dict, models: list[dict]
) -> tuple[list[str], list[str]]:
    """The readings of a report's models plus the manifest models it omits, and the lines to print."""
    manifest = {m['name']: m for m in prop.get('model', [])}
    floors = prop.get('floors', {})
    readings, lines = [], []
    for entry in models:
        reading, why = formal.model_reading(entry, manifest[entry['name']], floors)
        readings.append(reading)
        if reading != 'pass':
            lines.append(
                f'formal: {prop["id"]} model {entry["name"]} {reading}: {why or "reported " + entry["outcome"]}'
            )
    reported = {e['name'] for e in models}
    for name, model in manifest.items():
        if name in reported:
            continue
        omitted = formal.omitted_reading(model)
        if omitted is None:
            lines.append(f'warn: formal: {prop["id"]} report omits bug model {name}')
        else:
            readings.append(omitted)
            lines.append(f'formal: {prop["id"]} model {name} {omitted}: not reported')
    return readings, lines


def _run_property(
    root: Path,
    formal,
    prop: dict,
    head: str,
    entries: dict[str, tuple[str, str]],
    env,
    reason: str,
) -> tuple[dict, list[str]]:
    oids = {path: oid for path, (_, oid) in entries.items()}
    fingerprint = formal_fingerprint(root, head, prop, entries)
    covers, spec = fingerprint['covers_paths'], fingerprint['spec_paths']
    texts = {}
    for path in sorted({*covers, *spec}):
        if entries[path][0] not in ('160000', '120000'):
            text = _blob_text(root, oids[path])
            if text is not None:
                texts[path] = text
    base = {k: v for k, v in env.items() if k != formal.REPORT_ENV}
    version, version_failed = _tool_version(root, prop.get('tool_version_cmd'), base)
    out_dir = state_dir(root) / 'formal' / prop['id']
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f'{head}.log'
    # The newest attempt is the only one that counts: a run that ends in a refusal or dies leaves no result.
    (out_dir / f'{head}.json').unlink(missing_ok=True)
    for stale in out_dir.glob(f'{head}.*.log'):
        stale.unlink()
    report_path = out_dir / f'{head}.report.json'
    copy_path = out_dir / f'{head}.counterexample'
    report_path.unlink(missing_ok=True)
    copy_path.unlink(missing_ok=True)
    with open(log_path, 'wb') as log:
        code, seconds, _ = _timed(
            root, prop['command'], log, {**base, formal.REPORT_ENV: str(report_path)}
        )
        report = _take_report(root, formal, prop, report_path, copy_path)
        controls = []
        for control in prop.get('negative_control', []):
            control_code, _, output = _timed(root, control['command'], log, base)
            # The control's own output, apart from the property's log, is what `expect_output` searches.
            (out_dir / f'{head}.{control["id"]}.log').write_bytes(output)
            controls.append(
                {
                    'id': control['id'],
                    'outcome': formal.control_outcome(
                        control_code,
                        output.decode(errors='replace'),
                        control.get('expect_exit'),
                        control.get('expect_output'),
                    ),
                    'exit': control_code,
                }
            )
    if _tracked_changes(root):
        raise KitchenError(
            f'formal run: {prop["id"]} left uncommitted changes to tracked files; no result written',
            1,
        )
    moved = git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip()
    if moved != head:
        raise KitchenError(
            f'formal run: {prop["id"]} moved HEAD to {moved[:12]}; no result written',
            1,
        )
    runtime = round(seconds, 3)
    budget = prop.get('budget_s')
    result_name = formal.outcome(code, version_failed, [c['outcome'] for c in controls])
    extra: dict = {}
    report_problems = report.problems if report is not None else []
    lines = [f'formal: {prop["id"]} {p}' for p in report_problems]
    if report_problems:
        result_name = 'error'
        extra['report_problems'] = report_problems
    elif report is not None:
        if report.counterexample is not None:
            extra['counterexample'] = report.counterexample
        if report.models is not None:
            readings, lines = _report_readings(formal, prop, report.models)
            result_name = formal.combine([result_name, *readings])
            extra['models'] = report.models
    result = {
        'schema': formal.SCHEMA,
        'property_id': prop['id'],
        'tool': prop['tool'],
        'tool_version': version,
        'command': prop['command'],
        'commit': head,
        'manifest_path': prop['manifest'],
        **fingerprint,
        'result': result_name,
        'negative_controls': controls,
        'bounds': prop.get('bounds', {}),
        'assumptions': formal.markers(texts, prop.get('trusted_markers', [])),
        'runtime_s': runtime,
        'budget_s': budget,
        'over_budget_reason': reason if budget is not None and runtime > budget else '',
        **extra,
    }
    path = out_dir / f'{head}.json'
    tmp = out_dir / f'{head}.json.tmp'
    tmp.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    os.replace(tmp, path)
    return {**result, 'path': str(path)}, lines


def formal_results(inv: Invocation, head: str | None) -> list[str]:
    """The result files `formal run` wrote for a commit, sorted."""
    root = repo_root(inv.root)
    rev = head or 'HEAD'
    sha = git(
        root, 'rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}', check=False
    ).strip()
    if not sha:
        raise KitchenError(f'formal results: {rev} is not a commit')
    return sorted(str(p) for p in (state_dir(root) / 'formal').glob(f'*/{sha}.json'))


def overlay_dir(root: Path, source: Source) -> Path:
    """Where the kitchen's playbook overlays live: `.agents/playbooks` in the
    repo for a repo kitchen, else `<kitchen-file-stem>.playbooks/` beside the
    host kitchen file, so each host kitchen has overlays of its own."""
    if source.kind == 'repo':
        return root / '.agents/playbooks'
    file = host_kitchen(root)[1]
    return file.parent / f'{file.stem}.playbooks'


def overlay_roots(root: Path, directory: Path, source: Source) -> dict[str, Path]:
    roots = {'repo': root, **playbooks_module().default_roots()}
    if source.kind != 'repo':
        roots['host'] = directory
    return roots


def playbook_workflows(pb) -> list[str]:
    """The workflow names the shipped map defines; PlaybookError when it cannot be read."""
    try:
        return sorted(pb.load_map(pb.MAP_PATH)['playbook'])
    except (OSError, ValueError, KeyError) as e:
        raise pb.PlaybookError(f'playbook map unusable: {e}') from None


def kitchen_overlays(inv: 'Invocation') -> tuple[list, dict[str, Path]]:
    """The kitchen's overlays and the roots their sources resolve against."""
    pb = playbooks_module()
    root, _, source = open_kitchen(inv)
    directory = overlay_dir(root, source)
    return pb.load_overlays(directory), overlay_roots(root, directory, source)


def overlay_problems_of(pb, overlays: list, roots: dict[str, Path]) -> list[str]:
    """Every problem in `overlays`; the map is read only when there are any."""
    if not overlays:
        return []
    try:
        workflows = playbook_workflows(pb)
    except pb.PlaybookError as e:
        return [str(e)]
    return [p for o in overlays for p in pb.overlay_problems(o, roots, workflows)]


def compose(
    inv: 'Invocation',
    workflow: str,
    paths: list[str],
    with_ids: tuple[str, ...] = (),
    without: tuple[tuple[str, str], ...] = (),
) -> dict:
    """The playbook for a brief: its pstack workflow plus the repo overlays its
    Scope selects or it names, with each role's text and where each part came
    from. Raises KitchenError for an unmapped workflow, an unknown or
    incompatible overlay, a `without:` with no reason or conflicting parts."""
    pb = playbooks_module()
    root, _, _ = open_kitchen(inv)
    overlays, roots = kitchen_overlays(inv)
    files = [path for path, _, _ in changes(root, inv.at, paths).files]
    try:
        return pb.compose(
            pb.load_map(pb.MAP_PATH),
            overlays,
            roots,
            workflow,
            files,
            lambda glob, path: bool(glob_regex(glob).match(path)),
            tuple(with_ids),
            tuple(without),
        )
    except (pb.PlaybookError, OSError, ValueError, KeyError) as e:
        raise KitchenError(str(e)) from None


def overlay_problem_lines(inv: 'Invocation') -> list[str]:
    overlays, roots = kitchen_overlays(inv)
    return overlay_problems_of(playbooks_module(), overlays, roots)


def playbooks_overlays(args, pb, roots: dict[str, Path]):
    """The overlays and source roots of the repo's kitchen, found as `validate`,
    `doctor` and `compose` find them: `overlay_dir` decides, and a repo kitchen
    never reads host overlays."""
    root, _, source = open_kitchen(Invocation(args.repo, args.config, None))
    directory = overlay_dir(root, source)
    return pb.load_overlays(directory), {
        **overlay_roots(root, directory, source),
        **roots,
    }


def overlay_index_text(index: list[dict]) -> str:
    if not index:
        return 'no playbook overlays'
    lines = []
    for o in index:
        if 'error' in o:
            lines.append(f'{o["id"]}: unreadable: {o["error"]}')
            continue
        lines.append(f'{o["id"]} ({o["kind"]}): {o["title"]}')
        lines.append(f'  applies: {", ".join(o["applies"]) or "none"}')
        lines.append(f'  combines: {", ".join(o["combines"]) or "any"}')
        for p in o['parts']:
            src = p['source']
            lines.append(
                f'  part {p["id"]} [{", ".join(p["owners"])}] '
                f'{src.get("root")}:{src.get("path")} {p["select"]} {p["digest"]}'
            )
    return '\n'.join(lines)


@functools.cache
def context_module():
    """context.py, loaded by path: it sits beside this file and is not a package."""
    spec = importlib.util.spec_from_file_location(
        'context', Path(__file__).with_name('context.py')
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def context_preview_text(
    writes: list[dict], unresolved: list[dict], unused: list[dict]
) -> str:
    """Each planned write's diff, in `writes` order (a file the migration leaves alone is named), then one line for
    each reference to a moved section that nothing covers and one for each keep that covers no reference."""
    diffs = ''.join(w['diff'] or f'unchanged: {w["path"]}\n' for w in writes)
    lines = ''.join(
        f'index-local: {u["path"]}:{u["line"]}: {" ".join(u["raw"].split())} '
        '(the tool cannot rewrite a move source)\n'
        if u.get('index-local')
        else f'unresolved: {u["path"]}:{u["line"]}: {" ".join(u["raw"].split())}\n'
        for u in unresolved
    )
    keeps = ''.join(f'unused keep: {k["path"]} {k["ref"]}\n' for k in unused)
    return (diffs + lines + keeps).rstrip('\n')


def inventory_text(data: dict) -> str:
    """The inventory's text: each document with its sections and inbound references, then the coverage block."""
    docs = data['documents']
    out = [f'inventory at {data["commit"][:12]}: {len(docs)} documents']
    for d in docs:
        out.append(f'{d["path"]}: {d["bytes"]} bytes, ~{d["tokens"]} tokens')
        if d['error']:
            out.append(f'  unreadable: {d["error"]}')
        if d['sections']:
            shown = ', '.join(f'{s["heading"]} ~{s["tokens"]}' for s in d['sections'])
            out.append(f'  sections (level {d["level"]}): {shown}')
        for i in d['inbound']:
            shown = ', '.join(f'L{r["line"]} {r["target"]}' for r in i['refs'])
            out.append(f'  inbound from {i["from"]}: {shown}')
        if d['candidate']:
            out.append(
                '  candidate: yes (advisory: three or more top-level sections, over 2000 tokens, '
                'section references from two or more files)'
            )
    cov = data['coverage']
    out += [
        'coverage:',
        f'  syntaxes: {"; ".join(cov["syntaxes"])}',
        f'  files: tracked {" ".join(cov["file_types"])} at HEAD ({cov["scanned"]} scanned)',
        f'  broken (pre-existing): {cov["broken"]["count"]}',
    ]
    for r in cov['broken']['refs']:
        out.append(f'    {r["path"]}:{r["line"]}: {" ".join(r["raw"].split())}')
    out.append('  not seen:')
    out += [f'    {x}' for x in cov['limits']]
    return '\n'.join(out)


def context_inventory(args) -> int:
    """`context inventory`: the repo's documents, their inbound references and the scanner's coverage, or with
    `--draft PATH` a migration skeleton for that file. Writes nothing."""
    cx = context_module()
    repo = repo_root(args.repo)
    try:
        if args.draft:
            text = cx.draft(repo, args.draft)
            emit({'draft': text}, args.json, text.rstrip('\n'))
        else:
            data = cx.inventory_data(cx.inventory(repo))
            emit(data, args.json, inventory_text(data))
    except cx.ContextError as e:
        raise KitchenError(str(e), 2) from e
    return 0


def context_failure(code: int, message: str, **extra) -> dict:
    """What a `context` command prints on stdout under `--json` when it fails, in place of its stderr line."""
    return {'ok': False, 'exit': code, 'error': message, **extra}


def cx_in_block(proof, b, f) -> bool:
    """Whether a finding falls inside a block's range: on its destination, or on its source, at a line the block
    carries from the base or next to one. A finding on a line no block text stands behind belongs to the nearest
    origin before it, else the one after; a finding on a whole file belongs to every block of that file."""
    cx = context_module()
    if f.path not in (b.source, b.dest):
        return False
    if f.line == 0:
        found = re.match(re.escape(f.path) + r':(\d+) ', f.message)
        if f.path == b.source and found:
            return b.start <= int(found.group(1)) <= b.end
        return True
    origins = proof.origins.get(f.path, [])
    here = min(f.line - 1, len(origins) - 1)
    for k in [*range(here, -1, -1), *range(here + 1, len(origins))]:
        o = origins[k]
        if isinstance(o, cx.Original | cx.Copied) or (
            isinstance(o, cx.Generated) and o.source
        ):
            return o.source == b.source and b.start <= o.line <= b.end
    return f.path == b.dest


def context_check_text(base: str, proof) -> str:
    """`context check`'s text: a line per block, each finding, each consumer, the references broken at base and the
    tree each part was proven against."""
    out = []
    for b in proof.blocks:
        first = next((f for f in proof.findings if cx_in_block(proof, b, f)), None)
        verdict = 'ok' if first is None else f'{first.kind}: {first.message}'
        out.append(
            f'{b.source}:{b.start}-{b.end} -> {b.dest} ({b.lines} lines): {verdict}'
        )
    for f in proof.findings:
        out.append(
            f'{f.path}:{f.line}: {f.kind}: {f.message}'
            if f.line
            else f'{f.path}: {f.kind}: {f.message}'
        )
    unjudged = set()
    for c in proof.consumers:
        if c.ok and not proof.walked:
            if c.path not in unjudged:
                unjudged.add(c.path)
                out.append(f'consumer {c.path}: not judged (line accounting failed)')
            continue
        out.append(
            f'consumer {c.path} {c.what}: {c.target + ": " if c.target else ""}'
            + (
                'ok' + (f'; {c.detail}' if c.detail else '')
                if c.ok
                else f'failed: {c.detail}'
            )
        )
    out += [f'pre-existing: {f.path}:{f.line}: {f.message}' for f in proof.pre_existing]
    out += [
        'proven against: the planned files, the kitchen.toml and the overlays as they are on disk;'
        f' every other file as at base {base}',
        'ok' if proof.ok else f'failed: {len(proof.findings)} findings',
    ]
    return '\n'.join(out)


def cx_base(repo: Path, migration) -> str:
    return context_module().resolve_base(repo, migration)[:12]


def context_check(args) -> int:
    """`context check`: prove the working tree against the migration's base. First says where each planned file
    stands; a tree with a file still at its pre-image is half applied or not applied, so it stops there, before
    line accounting. A file at neither image is what the line accounting is for, so it goes on and names the line.
    Exit 1 on any failure. Writes nothing."""
    cx = context_module()
    repo = repo_root(args.repo)
    try:
        migration = cx.load(args.migration)
        where = cx.states(repo, migration)
        n = {s: sum(1 for _, x in where if x == s) for s in cx.STATES}
        summary = (
            f'{n["pre"]} of {len(where)} planned files at pre-image, '
            f'{n["post"]} at post-image, {n["foreign"]} foreign'
        )
        note = '' if n['pre'] else ' (proven below)'
        listed = '\n'.join(
            f'{s}: {p}{note if s == "foreign" else ""}' for p, s in where if s != 'post'
        )
        fix = f'\nfix: {cx.FOREIGN_FIX}' if n['foreign'] else ''
        states = [{'path': p, 'state': s} for p, s in where]
        if n['pre']:
            listed += fix
            emit({'ok': False, 'states': states}, args.json, f'{summary}\n{listed}')
            return 1
        proof = cx.check(repo, args.migration)
        base = cx_base(repo, migration)
    except cx.ContextError as e:
        raise KitchenError(str(e), 2) from e
    text = context_check_text(base, proof)
    if n['foreign']:
        text = f'{summary}\n{listed}{"" if proof.ok else fix}\n{text}'
    emit({**cx.proof_data(proof), 'states': states}, args.json, text)
    return 0 if proof.ok else 1


def context_apply(args) -> int:
    """`context apply`: write the planned files that are still at their pre-image, only after the plan proves in
    memory; `KITCHEN_CONTEXT_STOP_AFTER=N` ends the run after N writes. Exit 1 on a refusal or a stop."""
    cx = context_module()
    repo = repo_root(args.repo)
    stop = os.environ.get('KITCHEN_CONTEXT_STOP_AFTER')
    if stop is not None and not (stop.isdecimal() and int(stop) > 0):
        raise KitchenError(
            f'KITCHEN_CONTEXT_STOP_AFTER={stop!r} must be a positive whole number', 2
        )
    try:
        done = cx.apply(repo, args.migration, int(stop) if stop is not None else None)
    except cx.ApplyRefused as e:
        if args.json:
            emit(context_failure(1, str(e), written=list(e.written)), True, '')
            return 1
        for path in e.written:
            print(f'wrote: {path}')
        raise KitchenError(str(e), 1) from e
    except cx.ContextError as e:
        raise KitchenError(str(e), 2) from e
    lines = [f'wrote: {p}' for p in done.written]
    if done.index_local:
        lines.append(f'index-local: {len(done.index_local)}')
    if not done.written:
        lines.append('no change')
    emit(
        {
            'written': list(done.written),
            'index_local': len(done.index_local),
            'changed': bool(done.written),
        },
        args.json,
        '\n'.join(lines),
    )
    return 0


def context_command(args) -> int:
    """`context preview`: the diff of every file a migration would write, and the references to a moved section
    that nothing covers; exit 1 when there are any. Writes nothing."""
    if args.context_cmd == 'inventory':
        return context_inventory(args)
    if args.context_cmd == 'check':
        return context_check(args)
    if args.context_cmd == 'apply':
        return context_apply(args)
    cx = context_module()
    repo = repo_root(args.repo)
    try:
        migration = cx.load(args.migration)
        planned = cx.plan(repo, migration)
        open_refs = cx.plan_unresolved(repo, migration)
        idle = cx.plan_unused_keeps(repo, migration)
    except cx.ContextError as e:
        raise KitchenError(str(e), 2) from e
    writes = [
        {
            'path': w.path,
            'before_sha256': hashlib.sha256(w.before).hexdigest()
            if w.before is not None
            else None,
            'after_sha256': hashlib.sha256(w.after).hexdigest(),
            'diff': cx.unified_diff(w),
        }
        for w in planned
    ]
    unresolved = [
        {
            'path': r.path,
            'line': r.line,
            'raw': r.raw,
            'target': cx.target_of(r),
            **({'index-local': True} if cx.index_local(r) else {}),
        }
        for r in open_refs
    ]
    unused = [{'path': k.path, 'ref': k.ref} for k in idle]
    emit(
        {'writes': writes, 'unresolved': unresolved, 'unused_keeps': unused},
        args.json,
        context_preview_text(writes, unresolved, unused),
    )
    return 1 if unused or any(not u.get('index-local') for u in unresolved) else 0


def playbooks_command(args) -> int:
    pb = playbooks_module()
    path = args.map or pb.MAP_PATH
    roots = pb.default_roots()
    if args.skills:
        roots['skills'] = args.skills
    if args.playbooks_cmd == 'index':
        overlays, _ = playbooks_overlays(args, pb, roots)
        index = pb.overlay_index(overlays)
        emit({'overlays': index}, args.json, overlay_index_text(index))
        return 0
    unusable, data, changed = None, {}, []
    try:
        data = pb.load_map(path)
        if args.playbooks_cmd == 'review':
            changed = pb.review(data, args.name, roots)
    except (OSError, ValueError, pb.PlaybookError) as e:
        unusable = e
    if unusable:
        raise KitchenError(f'playbooks map or name not usable: {unusable}', 2)
    if args.playbooks_cmd == 'validate':
        problems = pb.validate_map(data, roots)
        if problems:
            print('\n'.join(f'kitchen: {p}' for p in problems), file=sys.stderr)
            return 1
        overlays, found = playbooks_overlays(args, pb, roots)
        problems = overlay_problems_of(pb, overlays, found)
        if problems:
            print('\n'.join(f'kitchen: {p}' for p in problems), file=sys.stderr)
            return 1
        parts = sum(len(e.get('part', [])) for e in data['playbook'].values())
        more = f', {len(overlays)} overlays' if overlays else ''
        emit(
            {
                'playbooks': len(data['playbook']),
                'parts': parts,
                'overlays': len(overlays),
            },
            args.json,
            f'playbooks: {len(data["playbook"])} playbooks, {parts} parts{more}, ok',
        )
        return 0
    commit = pb.last_map_commit(path)
    emit(
        {'playbook': args.name, 'map_commit': commit, 'changed': changed},
        args.json,
        playbooks_review_text(args.name, commit, changed),
    )
    return 0


def playbooks_review_text(name: str, commit: str | None, changed: list[dict]) -> str:
    if not changed:
        return f'{name}: every part still matches its reviewed digest'
    lines = [
        f'{name}: {len(changed)} changed part(s); the map was last changed in '
        f'{commit or "no commit"}; `git show {commit or "<commit>"}:<source>` '
        'shows the reviewed text'
    ]
    for c in changed:
        lines += ['', f'{c["id"]} ({c["select"]})', f'  expected {c["expected"]}']
        if 'error' in c:
            lines.append(f'  unresolved: {c["error"]}')
        else:
            lines += [f'  current  {c["current"]}', '  current text:']
            lines += [f'    {line}' for line in c['text'].split('\n')]
    return '\n'.join(lines)


def emit(obj, as_json: bool, text: str) -> None:
    print(json.dumps(obj, indent=2) if as_json else text)


def build_parser() -> argparse.ArgumentParser:
    """kitchen.py's command line: the adapter every subcommand is reached through from a terminal."""
    ap = argparse.ArgumentParser(
        prog='kitchen.py', description=__doc__.split('\n\n')[0]
    )
    ap.add_argument('--repo', help='repository (default: the current directory)')
    ap.add_argument(
        '--config',
        help=f'kitchen file: relative to the repo, or absolute (default {CONFIG}, '
        'else the host kitchen for this repo)',
    )
    ap.add_argument(
        '--at', help='read the kitchen (and, for --paths, the files) at this revision'
    )
    ap.add_argument('--json', action='store_true', help='machine-readable output')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('validate', help='parse and check kitchen.toml')
    w = sub.add_parser(
        'where',
        help='which kitchen file this repo uses, and the host path for one kept off the repo',
    )
    w.add_argument(
        '--host',
        action='store_true',
        help='print only the host path (it need not exist yet)',
    )
    sn = sub.add_parser(
        'snapshot',
        help='copy a host kitchen into DIR, named by its content, and print the copy '
        '(nothing for a repo kitchen, which git versions)',
    )
    sn.add_argument('dir', type=Path)
    co = sub.add_parser(
        'checkout',
        help='write HEAD and the tracked files changed since to FILE, as a gate or '
        'Verify run ends',
    )
    co.add_argument('file', type=Path)
    cs = sub.add_parser(
        'checkout-start',
        help='write HEAD and the HEAD reflog entry count and newest line to FILE, as a '
        'gate or Verify run starts',
    )
    cs.add_argument('file', type=Path)
    su = sub.add_parser(
        'setup', help='run [scratch].setup in the repo root, inside the wrap'
    )
    su.add_argument('--role', choices=('verifier', 'sidekick'), default='verifier')
    mf = sub.add_parser(
        'manifests',
        help='the paths on stdin (one per line) that match [escalate].manifests',
    )
    mf.add_argument(
        '-z',
        action='store_true',
        help='the paths are NUL-separated (git diff -z), so none is quoted',
    )
    c = sub.add_parser(
        'classify', help='profiles, risk class, and verify settings for a change'
    )
    p = sub.add_parser('policy', help='forbid rules on added lines, and test-touch')
    for s in (c, p):
        s.add_argument('--base')
        s.add_argument('--head')
        s.add_argument('--working-tree', action='store_true')
    c.add_argument(
        '--paths',
        nargs='+',
        metavar='GLOB',
        help="a brief's Scope, expanded against tracked files",
    )
    c.add_argument(
        '--escalate',
        action='append',
        default=[],
        metavar='REASON',
        help='an escalation the paths do not show, such as an escalated plan',
    )
    g = sub.add_parser('gate', help="run one profile's commands for a stage")
    g.add_argument('profile')
    g.add_argument('stage', choices=STAGES)
    g.add_argument('--log-dir', type=Path)
    g.add_argument(
        '--keep-going', action='store_true', help='run every command after a failure'
    )
    g.add_argument(
        '--only', type=int, metavar='N', help='run only command N, counted from 0'
    )
    g.add_argument('--result', type=Path, help=argparse.SUPPRESS)
    g.add_argument(
        '--base',
        metavar='REV',
        help=f'exported as {BASE}: the commit the change is checked against',
    )
    g.add_argument(
        '--role',
        choices=('sidekick', 'verifier'),
        help='exported as PSTACK_KITCHEN_ROLE (default: that variable, else sidekick)',
    )
    bv = sub.add_parser(
        'brief-verify',
        help="run a brief's Verify commands as written, each from the repo root; "
        'exit 2 when any fails',
    )
    bv.add_argument('brief', type=Path)
    bv.add_argument(
        '--list',
        action='store_true',
        help='print the commands the block parses into, and run none',
    )
    bv.add_argument('--log-dir', type=Path)
    bv.add_argument('--result', type=Path, help=argparse.SUPPRESS)
    bv.add_argument(
        '--base', metavar='REV', help=f'exported as {BASE}: where the unit started'
    )
    bv.add_argument(
        '--role',
        choices=('sidekick', 'verifier'),
        help='exported as PSTACK_KITCHEN_ROLE (default: that variable, else sidekick)',
    )
    h = sub.add_parser(
        'history', help='classify and policy-check each of the last commits'
    )
    h.add_argument('--last', type=int, default=20)
    d = sub.add_parser('doctor', help='check the kitchen against the repo')
    d.add_argument(
        '--run',
        action='store_true',
        help='also run every fast gate on HEAD and record a baseline',
    )
    sub.add_parser(
        'roster', help='the host roster: which agents fill the roles (no repo needed)'
    )
    f = sub.add_parser(
        'fleet',
        help='every run on the host and each skills build (no repo needed, read-only)',
    )
    f.add_argument(
        '--since',
        metavar='YYYY-MM-DD',
        help='only runs that started on or after this date',
    )
    f.add_argument(
        '--runs', type=Path, help='runs directory (default: the host kitchen runs)'
    )
    c = sub.add_parser(
        'counters', help="one run store's counters as JSON (no repo needed, read-only)"
    )
    c.add_argument('store', type=Path)
    lr = sub.add_parser(
        'ledger-retro',
        help="write a run's rows to the repo ledger, replacing its earlier ones (no repo needed)",
    )
    lr.add_argument('store', type=Path)
    lr.add_argument('ledger', type=Path)
    lr.add_argument('--run', required=True)
    lr.add_argument('--ts', required=True)
    lc = sub.add_parser(
        'ledger-catch', help='add a catch to the repo ledger (no repo needed)'
    )
    lc.add_argument('store', type=Path)
    lc.add_argument('ledger', type=Path)
    lc.add_argument('layer')
    lc.add_argument('text')
    lc.add_argument('--run', required=True)
    lc.add_argument('--ts', required=True)
    lc.add_argument('--unit', help='the unit whose scope is the area (e.g. 003)')
    lb = sub.add_parser(
        'ledger-backfill',
        help='give old ledger rows their unit, area, finding and match from the '
        'run stores still on disk (no repo needed)',
    )
    lb.add_argument('ledger', type=Path)
    lb.add_argument(
        '--runs', type=Path, help='runs directory (default: the host kitchen runs)'
    )
    ls = sub.add_parser(
        'lessons',
        help="the repo's lessons with their counters, and candidates from the ledger",
    )
    ls.add_argument(
        '--all',
        action='store_true',
        help=f'every candidate, not the {CANDIDATES_SHOWN} with the most runs',
    )
    lsub = ls.add_subparsers(dest='lessons_cmd')
    la = lsub.add_parser(
        'add',
        help='stage a proposed lesson for a candidate, with the rule the master wrote',
    )
    la.add_argument('kind', choices=LESSON_KINDS)
    la.add_argument('cls', metavar='class')
    la.add_argument('area')
    la.add_argument('rule')
    la.add_argument(
        '--match',
        default='',
        help="the candidate's match: the gate check, policy rule or steer kind",
    )
    la.add_argument(
        '--layer', help='the layer that should catch it (default: from the kind)'
    )
    ld = lsub.add_parser(
        'dismiss',
        help='hide a candidate whose evidence shares no cause, until newer trouble comes back',
    )
    ld.add_argument('kind', choices=LESSON_KINDS)
    ld.add_argument('cls', metavar='class')
    ld.add_argument('area')
    ld.add_argument('--match', default='')
    ld.add_argument('--note', required=True, help='why the evidence shares no cause')
    lst = lsub.add_parser(
        'stamp',
        help="write the active lessons for a brief's scope into its Lessons section",
    )
    lst.add_argument('brief', type=Path)
    lpr = lsub.add_parser(
        'promote',
        help="draft a lesson's promotion proposal for the human (writes nothing in the repo)",
    )
    lpr.add_argument('id')
    lpr.add_argument('--out', type=Path, help='write the draft here instead of stdout')
    lt = lsub.add_parser(
        'set', help="move a lesson's status: proposed, active, promoted, retired"
    )
    lt.add_argument('id')
    lt.add_argument('status', choices=LESSON_STATUS)
    lt.add_argument('--rule', help='rewrite the rule')
    lt.add_argument(
        '--note', help='promoted: the commit and check that enforce it; retired: why'
    )
    lp = sub.add_parser(
        'lesson-packet',
        help="the verifier packet's Lessons section for these briefs (no repo needed)",
    )
    lp.add_argument('briefs', type=Path, nargs='+')
    dk = sub.add_parser(
        'disk',
        help='free disk against [resources].min_free_gib; exit 1 when under the floor',
    )
    dk.add_argument('path', type=Path, nargs='?')
    sub.add_parser('statedir', help="this repo's kitchen state directory")
    ss = sub.add_parser(
        'state-sync',
        help="merge the repo's ledger and timings with origin's state branch, and push the merge",
    )
    ss.add_argument('--no-push', action='store_true')
    pbs = sub.add_parser(
        'playbooks', help='the map of pstack playbook parts to kitchen roles'
    )
    pbs.add_argument('--map', type=Path, help='the map file (default: the shipped map)')
    pbs.add_argument(
        '--skills', type=Path, help='the skills directory its sources resolve against'
    )
    pbsub = pbs.add_subparsers(dest='playbooks_cmd', required=True)
    pbsub.add_parser('validate', help='check the map against the playbooks it maps')
    pbsub.add_parser(
        'index', help="the repo's playbook overlays, derived from their files"
    )
    pbr = pbsub.add_parser(
        'review', help='the parts of one playbook that changed since they were reviewed'
    )
    pbr.add_argument('name')
    fm = sub.add_parser(
        'formal', help='list and validate formal verification manifests'
    )
    fm.add_argument('formal_cmd', choices=['list', 'validate', 'run', 'results'])
    fm.add_argument(
        '--id',
        action='append',
        default=[],
        dest='ids',
        help='run: only this property (repeatable)',
    )
    fm.add_argument('--head', help='results: the commit (default HEAD)')
    fm.add_argument(
        '--over-budget-reason',
        default='',
        help='run: why a run over its budget is kept',
    )
    cx = sub.add_parser(
        'context', help="move sections of a repo's Markdown into new modules"
    )
    cxsub = cx.add_subparsers(dest='context_cmd', required=True)
    cxp = cxsub.add_parser(
        'preview', help='the diff of every file a migration would write; writes nothing'
    )
    cxp.add_argument('migration', type=Path, help='the migration file (TOML)')
    cxp.add_argument(
        '--repo',
        default=argparse.SUPPRESS,
        help='repository (default: the current directory)',
    )
    cxp.add_argument(
        '--json',
        action='store_true',
        default=argparse.SUPPRESS,
        help='machine-readable output',
    )
    cxc = cxsub.add_parser(
        'check',
        help="prove the working tree against the migration's base; writes nothing",
    )
    cxc.add_argument('migration', type=Path, help='the migration file (TOML)')
    cxc.add_argument(
        '--repo',
        default=argparse.SUPPRESS,
        help='repository (default: the current directory)',
    )
    cxc.add_argument(
        '--json',
        action='store_true',
        default=argparse.SUPPRESS,
        help='machine-readable output',
    )
    cxa = cxsub.add_parser(
        'apply',
        help='write the planned files after the plan proves in memory; completes a partial apply',
    )
    cxa.add_argument('migration', type=Path, help='the migration file (TOML)')
    cxa.add_argument(
        '--repo',
        default=argparse.SUPPRESS,
        help='repository (default: the current directory)',
    )
    cxa.add_argument(
        '--json',
        action='store_true',
        default=argparse.SUPPRESS,
        help='machine-readable output',
    )
    cxi = cxsub.add_parser(
        'inventory',
        help="the repo's Markdown documents, their inbound references and the scanner's coverage; writes nothing",
    )
    cxi.add_argument(
        '--draft',
        metavar='PATH',
        help='print a migration skeleton for this Markdown file instead',
    )
    cxi.add_argument(
        '--repo',
        default=argparse.SUPPRESS,
        help='repository (default: the current directory)',
    )
    cxi.add_argument(
        '--json',
        action='store_true',
        default=argparse.SUPPRESS,
        help='machine-readable output',
    )
    t = sub.add_parser(
        'timing',
        help="the slowest recent passing run of each profile's stage, and their sum",
    )
    t.add_argument('profiles', nargs='*')
    t.add_argument('--stage', choices=STAGES, default='behavioral')
    t.add_argument(
        '--deadline',
        action='store_true',
        help='the default verifier deadline and its parts',
    )
    t.add_argument(
        '--with-setup',
        action='store_true',
        help='with --deadline: count the last recorded setup run',
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    inv = Invocation(args.repo, args.config, args.at)

    if args.cmd == 'roster':
        try:
            path, out = roster_data()
        except KitchenError as e:
            print(f'kitchen: {e}', file=sys.stderr)
            return e.code
        emit(out, args.json, roster_text(path, out))
        return 0
    if args.cmd == 'fleet':
        report = fleet(args.runs or pstack_state() / 'kitchen/runs', args.since)
        emit(report, args.json, fleet_text(report))
        return 0
    if args.cmd == 'counters':
        print(json.dumps(run_counters(args.store)))
        return 0
    if args.cmd == 'ledger-retro':
        ledger_retro(args.store, args.ledger, args.run, args.ts)
        return 0
    if args.cmd == 'lesson-packet':
        sys.stdout.write(lesson_packet(args.briefs))
        return 0
    if args.cmd == 'playbooks':
        try:
            return playbooks_command(args)
        except KitchenError as e:
            print(f'kitchen: {e}', file=sys.stderr)
            return e.code
    if args.cmd == 'context':
        try:
            return context_command(args)
        except KitchenError as e:
            if args.json:
                emit(context_failure(e.code, str(e)), True, '')
            else:
                print(f'kitchen: {e}', file=sys.stderr)
            return e.code
    if args.cmd == 'ledger-backfill':
        n = ledger_backfill(args.ledger, args.runs or pstack_state() / 'kitchen/runs')
        print(
            f'backfilled {n["rows"]} rows from {n["runs"]} runs; {n["missing"]} runs have no store left, '
            f'{n["foreign"]} belong to another repository'
        )
        return 0
    if args.cmd == 'ledger-catch':
        try:
            ledger_catch(
                args.store,
                args.ledger,
                args.run,
                args.ts,
                args.layer,
                args.text,
                args.unit,
            )
        except KitchenError as e:
            print(f'kitchen: {e}', file=sys.stderr)
            return e.code
        return 0
    try:
        if args.cmd == 'statedir':
            print(statedir(inv))
            return 0
        if args.cmd == 'state-sync':
            print(state_sync_text(state_sync(inv, push=not args.no_push)))
            return 0
        root = repo_root(args.repo)
        if args.cmd == 'disk':
            r = disk(inv, args.path)
            under = disk_under(r)
            emit(
                {**r, 'under': under},
                args.json,
                disk_text(r) + (f'\n{DISK_UNDER_ADVICE}' if under else ''),
            )
            return 1 if under else 0
        if args.cmd == 'timing' and args.deadline:
            r = deadline(inv, args.profiles, args.with_setup)
            emit(r, args.json, deadline_text(r))
            return 0
        if args.cmd == 'timing':
            r = timing(inv, args.profiles, args.stage)
            emit(r, args.json, timing_text(r, args.stage))
            return 0
        if args.cmd == 'where':
            kind, path = host_kitchen(root)
            if args.host:
                print(path)
                return 0
            try:
                src = locate(root, args.at, args.config)
                used = {'source': src.kind, 'path': src.label}
            except KitchenError:
                used = {'source': None, 'path': None}
            emit(
                {
                    **used,
                    'host': {
                        'source': kind,
                        'path': str(path),
                        'exists': path.is_file(),
                    },
                },
                args.json,
                (
                    f'{used["source"]}: {used["path"]}'
                    if used['source']
                    else 'no kitchen'
                )
                + f'\nhost ({kind}): {path}'
                + ('' if path.is_file() else ' (absent)'),
            )
            return 0
        if args.cmd == 'validate':
            r = validate(inv)
            for warning in r.warnings:
                print(warning, file=sys.stderr)
            emit(r.as_dict(), args.json, r.text())
            return 0
        if args.cmd == 'formal':
            if inv.at:
                raise KitchenError(
                    'formal: --at is not supported; formal manifests are read from the working tree',
                    1,
                )
            if args.head and args.formal_cmd != 'results':
                raise KitchenError('formal: --head is only for results', 1)
            for flag, given in (
                ('--id', args.ids),
                ('--over-budget-reason', args.over_budget_reason),
            ):
                if given and args.formal_cmd != 'run':
                    raise KitchenError(f'formal: {flag} is only for run', 1)
            if args.formal_cmd == 'run':
                added: dict[str, list[str]] = {}
                results = formal_run(
                    inv,
                    args.ids,
                    child_env(root, os.environ.get(ROLE) or 'sidekick', None),
                    args.over_budget_reason,
                    added,
                )
                lines = []
                for r in results:
                    budget = r['budget_s']
                    lines.append(
                        f'formal: {r["property_id"]} {r["result"]} {r["runtime_s"]}s '
                        f'(budget {"none" if budget is None else f"{budget}s"}) {r["path"]}'
                    )
                    lines += added[r['property_id']]
                    if (
                        budget is not None
                        and r['runtime_s'] > budget
                        and not r['over_budget_reason']
                    ):
                        lines.append(
                            f'formal: {r["property_id"]} over target with no --over-budget-reason'
                        )
                emit(results, args.json, '\n'.join(lines))
                return 0 if all(r['result'] == 'pass' for r in results) else 2
            if args.formal_cmd == 'results':
                paths = formal_results(inv, args.head)
                if args.json:
                    emit(paths, True, '')
                elif paths:
                    print('\n'.join(paths))
                return 0
            formal = formal_module()
            found = formal.problems(
                root,
                tracked(root, None),
                lambda glob, path: bool(glob_regex(glob).match(path)),
            )
            broken = '\n'.join(f'formal: {p}' for p in found)
            if args.formal_cmd == 'list':
                if found:
                    emit({'ok': False, 'problems': found}, args.json, broken)
                    return 1
                rows = formal.properties(root)
                emit(
                    rows,
                    args.json,
                    '\n'.join(
                        f'{r["id"]}  {r["tool"]}  {r["kind"]}  {r["tier"]}  {r["manifest"]}'
                        for r in rows
                    ),
                )
                return 0
            n_manifests = len(formal.manifests(root))
            if not n_manifests:
                text = 'ok: no formal manifests'
            elif not found:
                text = f'ok: {len(formal.properties(root))} properties in {n_manifests} manifests'
            else:
                text = broken
            emit({'ok': not found, 'problems': found}, args.json, text)
            return 1 if found else 0
        if args.cmd == 'checkout':
            record_checkout(inv, args.file)
            return 0
        if args.cmd == 'checkout-start':
            record_checkout_start(inv, args.file)
            return 0
        if args.cmd == 'snapshot':
            snap = snapshot(inv, args.dir)
            if snap:
                print(snap)
            return 0
        if args.cmd == 'manifests':
            text = sys.stdin.buffer.read().decode('utf-8', 'surrogateescape')
            hits = manifests(inv, text.split('\0') if args.z else text.splitlines())
            emit({'manifests': hits}, args.json, '\n'.join(hits))
            return 0
        if args.cmd == 'classify':
            r = classify_change(
                inv, args.base, args.head, args.working_tree, args.paths, args.escalate
            )
            emit(r, args.json, classify_text(r))
            return 0
        if args.cmd == 'brief-verify' and args.list:
            cmds = brief_verify_list(inv, args.brief)
            emit(
                {'commands': cmds},
                args.json,
                '\n'.join(f'{i}: {c}' for i, c in enumerate(cmds)) or 'none',
            )
            return 0
        if args.cmd == 'lessons':
            _, _, source = open_kitchen(inv)
            path, ledger = lessons_path(root, source), state_dir(root) / 'ledger.tsv'
            today = time.strftime('%Y-%m-%d', time.gmtime())
            if args.lessons_cmd == 'add':
                x = lessons_add(
                    path,
                    ledger,
                    args.kind,
                    args.cls,
                    args.area,
                    args.rule,
                    args.layer,
                    today,
                    args.match,
                )
                emit(
                    {'id': x.id, 'path': str(path)},
                    args.json,
                    f'{x.id} proposed in {path}: {x.rule}'
                    + lessons_commit_hint(root, path),
                )
            elif args.lessons_cmd == 'dismiss':
                lessons_dismiss(
                    ledger,
                    args.kind,
                    args.cls,
                    args.area,
                    args.match,
                    args.note,
                    time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                )
                emit(
                    {'dismissed': True},
                    args.json,
                    'dismissed until newer trouble of this kind comes back',
                )
            elif args.lessons_cmd == 'promote':
                draft = promotion_draft(path, ledger, args.id)
                if args.out:
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(draft)
                    print(args.out)
                else:
                    sys.stdout.write(draft)
            elif args.lessons_cmd == 'stamp':
                picked = lessons_stamp(inv, args.brief)
                if picked or args.json:
                    emit(
                        {'lessons': [x.id for x in picked]},
                        args.json,
                        f'lessons: {" ".join(x.id for x in picked)}',
                    )
            elif args.lessons_cmd == 'set':
                x = lessons_set(
                    path,
                    args.id,
                    args.status,
                    args.rule,
                    args.note,
                    time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                    ledger,
                )
                emit(
                    {'id': x.id, 'status': args.status, 'path': str(path)},
                    args.json,
                    f'{x.id} {args.status}: {x.rule}' + lessons_commit_hint(root, path),
                )
            else:
                r = lessons_overview(inv)
                emit(r, args.json, lessons_text(r, args.all))
            return 0
        kitchen, source = load(root, args.at, args.config)
        if args.cmd == 'doctor':
            for warning in kitchen_warnings(kitchen):
                print(warning, file=sys.stderr)
        if args.cmd == 'setup':
            r = run_setup(inv, args.role)
            emit(r, args.json, setup_text(r))
            return 0 if r['passed'] else 2
        if args.cmd == 'gate':
            r = run_gate(
                inv,
                root,
                kitchen,
                args.profile,
                args.stage,
                args.log_dir,
                args.keep_going,
                args.only,
                args.result,
                args.role,
                args.base,
            )
            lines = [
                f'{args.profile} {args.stage}: {"pass" if r["passed"] else "FAIL"}'
                + ('' if r['commands'] else ' (no commands)')
            ]
            for x in r['commands']:
                lines.append(
                    f'  exit {x["exit"]} {x["seconds"]}s {x["command"]}  log: {x["log"]}'
                )
                if x.get('retried'):
                    t = x['retried']
                    lines.append(
                        f'  retried at load {t["load"]} after exit {t["first_exit"]} (log: {t["first_log"]}): '
                        + ('passed' if x['flaky'] else 'failed again')
                    )
                if x.get('rerun'):
                    t = x['rerun']
                    lines.append(
                        f'  reran at load {t["load"]} (log: {t["log"]}): '
                        + (
                            'passed, so the failure depends on timing: look for a race or a tight timeout'
                            if t['exit'] == 0
                            else f'failed again (exit {t["exit"]})'
                        )
                    )
                lines += [f'    | {t}' for t in x.get('tail', [])]
            lines += [
                f'flaky under load: {args.profile} {args.stage}'
                for x in r['commands']
                if x.get('flaky')
            ][:1]
            lines += no_tests_lines(f'{args.profile} {args.stage}', r['commands'])
            emit(r, args.json, '\n'.join(lines))
            return 0 if r['passed'] else 2
        if args.cmd == 'brief-verify':
            r = run_brief_verify(
                inv,
                root,
                kitchen,
                args.brief,
                args.log_dir,
                args.result,
                args.role,
                args.base,
            )
            lines = [
                f'verify: {"pass" if r["passed"] else "FAIL"} '
                + (
                    f'({len(r["commands"])} commands from the brief)'
                    if r['commands']
                    else '(the brief names none)'
                )
            ]
            for x in r['commands']:
                lines.append(
                    f'  exit {x["exit"]} {x["seconds"]}s {x["command"]}  log: {x["log"]}'
                )
                lines += [f'    | {t}' for t in x.get('tail', [])]
                if 'lines' in x:
                    lines.append(
                        f'    output: {x["lines"]} lines'
                        + (f'; last: {x["last"]}' if x['last'] else '')
                    )
                if x.get('warn'):
                    lines.append(f'    warn: {x["warn"]}')
            lines += no_tests_lines('brief Verify', r['commands'])
            emit(r, args.json, '\n'.join(lines))
            return 0 if r['passed'] else 2
        if args.cmd == 'policy':
            f, waived = check_policy(root, kitchen, args)
            emit(
                {
                    'findings': f,
                    **(
                        {
                            'waived': {
                                'test-touch': {'commit': waived[0], 'reason': waived[1]}
                            }
                        }
                        if waived
                        else {}
                    ),
                },
                args.json,
                '\n'.join(
                    [
                        f'{x["path"]}'
                        + (f':{x["line"]}' if x['line'] else '')
                        + f': [{x["rule"]}] {x["message"]}'
                        + (f'  ({x["source"]})' if x['source'] else '')
                        + (f'\n    {x["text"]}' if x['text'] else '')
                        for x in f
                    ]
                    + (
                        [f'policy: test-touch waived by {waived[0][:9]}: {waived[1]}']
                        if waived
                        else []
                    )
                    or ['policy: clean']
                ),
            )
            return 2 if f else 0
        if args.cmd == 'history':
            rows = history(root, kitchen, args.last)
            lines = [
                f'{r["rev"]} {r["risk"]:9} {",".join(r["profiles"]) or "-":24} {r["diff_lines"]:>6}  {r["subject"][:60]}'
                + ''.join(f'\n{"":20}escalate: {x}' for x in r['escalate'])
                + (
                    f'\n{"":20}policy: {", ".join(r["findings"])}'
                    if r['findings']
                    else ''
                )
                for r in rows
            ]
            n = sum(r['risk'] == 'escalated' for r in rows)
            lines.append(
                f'{n} of {len(rows)} escalated; {sum(bool(r["findings"]) for r in rows)} with policy findings'
            )
            emit({'commits': rows}, args.json, '\n'.join(lines))
            return 0
        if args.cmd == 'doctor':
            checks = doctor(inv, root, kitchen, source, args.run)
            lines = []
            for x in checks:
                lines.append(f'{x["status"]:4} {x["check"]}: {x["detail"]}')
                lines += [f'       {i}' for i in x['items']]
            emit({'checks': checks}, args.json, '\n'.join(lines))
            return 3 if any(x['status'] == 'fail' for x in checks) else 0
    except KitchenError as e:
        print(f'kitchen: {e}', file=sys.stderr)
        return e.code
    return 1


if __name__ == '__main__':
    sys.exit(main())
