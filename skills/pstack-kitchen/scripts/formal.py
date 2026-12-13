"""Validate and list the formal-verification manifests (`formal.toml` v1).

The contract is skills/pstack-kitchen/references/formal-contract.md. This
module is stdlib-only and standalone: kitchen.py loads it by path.
"""

import re
import tomllib
from pathlib import Path

KEBAB = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
HEX = re.compile(r'^[0-9a-fA-F]{7,64}$')
KINDS = ('model-check', 'bounded', 'proof', 'conformance')
TIERS = ('fast', 'behavioral', 'landing', 'scheduled')
SYNC_KEYS = ('subject', 'change_id', 'sha')
PROPERTY_KEYS = {
    'id',
    'statement',
    'tool',
    'tool_version_cmd',
    'kind',
    'covers',
    'spec',
    'command',
    'assumptions',
    'trusted_markers',
    'block',
    'tier',
    'budget_s',
    'sync',
    'subsumes_tests',
    'retained_tests',
    'negative_control',
    'bounds',
    'covered',
    'model',
    'replay',
}


def glob_regex(pattern: str) -> re.Pattern:
    # Copied from kitchen.py glob_regex so this module stays standalone.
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


def manifests(root: Path) -> list[Path]:
    return sorted(root.glob('.agents/skills/formal-*/formal.toml'))


def _load(root: Path, path: Path) -> tuple[str, dict | None, str]:
    rel = path.relative_to(root).as_posix()
    try:
        return rel, tomllib.loads(path.read_text()), ''
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
        return rel, None, str(e)


def _is_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class _Check:
    def __init__(self, rel: str, tracked: list[str]):
        self.rel = rel
        self.tracked = tracked
        self.out: list[str] = []

    def add(self, where: str, what: str):
        self.out.append(f'{self.rel}: {where}: {what}')

    def unknown(self, where: str, table: dict, allowed) -> None:
        for k in table:
            if k not in allowed:
                self.add(f'{where}.{k}' if where else k, f'unknown key {k}')

    def string(self, where: str, table: dict, key: str, required: bool = True):
        if key not in table:
            if required:
                self.add(f'{where}.{key}', 'required')
        elif not _is_str(table[key]):
            self.add(f'{where}.{key}', 'expected a non-empty string')

    def strings(self, where: str, table: dict, key: str, required: bool = False):
        if key not in table:
            if required:
                self.add(f'{where}.{key}', 'required')
            return []
        v = table[key]
        if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
            self.add(f'{where}.{key}', 'expected a list of strings')
            return []
        if required and not v:
            self.add(f'{where}.{key}', 'expected a non-empty list')
        return v

    def choice(self, where: str, table: dict, key: str, allowed: tuple):
        if key not in table:
            self.add(f'{where}.{key}', 'required')
        elif table[key] not in allowed:
            self.add(f'{where}.{key}', f'expected one of {", ".join(allowed)}')

    def tables(self, where: str, table: dict, key: str) -> list[tuple[str, dict]]:
        if key not in table:
            return []
        name = f'{where}.{key}' if where else key
        v = table[key]
        if not isinstance(v, list) or not all(isinstance(t, dict) for t in v):
            self.add(name, 'expected an array of tables')
            return []
        return [(f'{name}[{i}]', t) for i, t in enumerate(v)]

    def tracked_match(self, where: str, glob: str) -> None:
        rx = glob_regex(glob)
        if not any(rx.match(p) for p in self.tracked):
            self.add(where, f'matches no tracked file: {glob}')

    def globs(self, where: str, table: dict, key: str) -> None:
        for i, g in enumerate(self.strings(where, table, key, required=True)):
            self.tracked_match(f'{where}.{key}[{i}]', g)

    def kebab_id(self, where: str, table: dict, seen: set[str]) -> None:
        v = table.get('id')
        if 'id' not in table:
            self.add(f'{where}.id', 'required')
        elif not isinstance(v, str) or not KEBAB.match(v):
            self.add(f'{where}.id', 'expected a kebab-case string')
        elif v in seen:
            self.add(f'{where}.id', f'duplicate id {v}')
        else:
            seen.add(v)


def _sync(c: _Check, where: str, table: dict) -> None:
    if 'sync' not in table:
        c.add(f'{where}.sync', 'required')
        return
    sync = table['sync']
    if not isinstance(sync, dict):
        c.add(f'{where}.sync', 'expected a table')
        return
    present = [k for k in SYNC_KEYS if k in sync]
    c.unknown(f'{where}.sync', sync, SYNC_KEYS)
    if len(present) != 1:
        c.add(f'{where}.sync', 'expected exactly one of subject, change_id, sha')
    elif not _is_str(sync[present[0]]):
        c.add(f'{where}.sync.{present[0]}', 'expected a non-empty string')
    elif present[0] == 'sha' and not HEX.match(sync['sha']):
        c.add(f'{where}.sync.sha', 'expected 7-64 hex characters')


def _property(c: _Check, where: str, p: dict, ids: set[str]) -> None:
    c.unknown(where, p, PROPERTY_KEYS)
    c.kebab_id(where, p, ids)
    for key in ('statement', 'tool', 'command'):
        c.string(where, p, key)
    c.string(where, p, 'tool_version_cmd', required=False)
    c.choice(where, p, 'kind', KINDS)
    c.choice(where, p, 'tier', TIERS)
    c.globs(where, p, 'covers')
    c.globs(where, p, 'spec')
    for key in ('assumptions', 'trusted_markers', 'subsumes_tests', 'retained_tests'):
        c.strings(where, p, key)
    if 'block' in p and not isinstance(p['block'], bool):
        c.add(f'{where}.block', 'expected a bool')
    if 'budget_s' in p and not (_is_number(p['budget_s']) and p['budget_s'] > 0):
        c.add(f'{where}.budget_s', 'expected a positive number')
    _sync(c, where, p)

    controls: set[str] = set()
    for w, t in c.tables(where, p, 'negative_control'):
        c.unknown(w, t, ('id', 'command'))
        c.kebab_id(w, t, controls)
        c.string(w, t, 'command')
    if 'bounds' in p:
        b = p['bounds']
        if not isinstance(b, dict):
            c.add(f'{where}.bounds', 'expected a table')
        else:
            for k, v in b.items():
                if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                    c.add(f'{where}.bounds.{k}', 'expected an integer >= 0')
    for w, t in c.tables(where, p, 'covered'):
        c.unknown(w, t, ('file', 'functions'))
        c.string(w, t, 'file')
        if _is_str(t.get('file')):
            c.tracked_match(f'{w}.file', t['file'])
        c.strings(w, t, 'functions', required=True)
    names: set[str] = set()
    for w, t in c.tables(where, p, 'model'):
        c.unknown(w, t, ('name', 'expect', 'invariants'))
        if not _is_str(t.get('name')):
            c.add(f'{w}.name', 'expected a non-empty string')
        elif t['name'] in names:
            c.add(f'{w}.name', f'duplicate name {t["name"]}')
        else:
            names.add(t['name'])
        c.choice(w, t, 'expect', ('ok', 'bug'))
        c.strings(w, t, 'invariants', required=True)
    for w, t in c.tables(where, p, 'replay'):
        c.unknown(w, t, ('file', 'test', 'command'))
        for key in ('file', 'test', 'command'):
            c.string(w, t, key)
        if _is_str(t.get('file')):
            c.tracked_match(f'{w}.file', t['file'])


def problems(root: Path, tracked: list[str]) -> list[str]:
    out: list[str] = []
    ids: set[str] = set()
    for path in manifests(root):
        rel, data, error = _load(root, path)
        if data is None:
            out.append(f'{rel}: parse error: {error}')
            continue
        c = _Check(rel, tracked)
        c.unknown('', data, ('version', 'property'))
        version = data.get('version')
        if type(version) is not int or version != 1:
            c.add('version', 'expected 1')
        props = c.tables('', data, 'property')
        if 'property' not in data or (not props and data['property'] == []):
            c.add('property', 'expected a non-empty array of tables')
        for where, p in props:
            _property(c, where, p, ids)
        out += c.out
    return out


def properties(root: Path) -> list[dict]:
    rows = []
    for path in manifests(root):
        rel, data, _ = _load(root, path)
        if not data or not isinstance(data.get('property'), list):
            continue
        for p in data['property']:
            if isinstance(p, dict):
                rows.append(
                    {
                        'id': p.get('id'),
                        'manifest': rel,
                        'tool': p.get('tool'),
                        'kind': p.get('kind'),
                        'tier': p.get('tier'),
                        'budget_s': p.get('budget_s'),
                    }
                )
    return rows
