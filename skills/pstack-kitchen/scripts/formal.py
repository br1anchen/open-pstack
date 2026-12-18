"""Validate and list the formal-verification manifests (`formal.toml` v1).

The contract is skills/pstack-kitchen/references/formal-contract.md. This
module is stdlib-only and standalone: kitchen.py loads it by path and hands
`problems` its glob matcher, so there is one glob dialect.
"""

import hashlib
import re
import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import NamedTuple, TypedDict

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
    'floors',
    'covered',
    'model',
    'replay',
}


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
    def __init__(self, rel: str, tracked: list[str], match: Callable[[str, str], bool]):
        self.rel = rel
        self.tracked = tracked
        self.match = match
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

    def int_table(self, where: str, table: dict, key: str) -> dict[str, int]:
        if key not in table:
            return {}
        v = table[key]
        if not isinstance(v, dict):
            self.add(f'{where}.{key}', 'expected a table')
            return {}
        out = {}
        for k, n in v.items():
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                self.add(f'{where}.{key}.{k}', 'expected an integer >= 0')
            else:
                out[k] = n
        return out

    def below_floor(
        self, where: str, bounds: dict[str, int], floors: dict[str, int]
    ) -> None:
        for k, n in bounds.items():
            if k in floors and n < floors[k]:
                self.add(f'{where}.{k}', f'{n} is below floor {floors[k]}')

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
        if not any(self.match(glob, p) for p in self.tracked):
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


def _breaks(c: _Check, where: str, table: dict, invariants: list[str]) -> None:
    expect = table.get('expect')
    c.string(where, table, 'breaks', required=False)
    if 'breaks' not in table:
        if expect == 'bug':
            c.add(f'{where}.breaks', 'required when expect is bug')
    elif expect == 'ok':
        c.add(f'{where}.breaks', 'only for expect = "bug"')
    elif (
        bool(invariants)
        and _is_str(table['breaks'])
        and table['breaks'] not in invariants
    ):
        c.add(f'{where}.breaks', f'{table["breaks"]} is not one of invariants')


def _expectations(c: _Check, where: str, table: dict) -> None:
    """`expect_exit` (an int or a non-empty list of ints, 1 to 255) and `expect_output` (a regular expression) of a negative control."""
    if 'expect_exit' in table:
        v = table['expect_exit']
        codes = v if isinstance(v, list) else [v]
        if not codes or not all(
            isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 255
            for n in codes
        ):
            c.add(
                f'{where}.expect_exit',
                'expected an integer 1 to 255 or a non-empty list of them',
            )
        elif refused := sorted(set(codes) & {124, 126, 127}):
            c.add(
                f'{where}.expect_exit',
                f'{", ".join(map(str, refused))} {"means" if len(refused) == 1 else "mean"} the control timed out or did not run, so {"it never counts" if len(refused) == 1 else "they never count"} as a rejection',
            )
    if 'expect_output' in table:
        v = table['expect_output']
        if not isinstance(v, str) or not v:
            c.add(f'{where}.expect_output', 'expected a non-empty string')
        else:
            try:
                re.compile(v)
            except re.error as e:
                c.add(f'{where}.expect_output', f'not a regular expression: {e}')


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
        c.unknown(w, t, ('id', 'command', 'expect_exit', 'expect_output'))
        c.kebab_id(w, t, controls)
        c.string(w, t, 'command')
        _expectations(c, w, t)
    bounds = c.int_table(where, p, 'bounds')
    floors = c.int_table(where, p, 'floors')
    c.below_floor(f'{where}.bounds', bounds, floors)
    for w, t in c.tables(where, p, 'covered'):
        c.unknown(w, t, ('file', 'functions'))
        c.string(w, t, 'file')
        if _is_str(t.get('file')):
            c.tracked_match(f'{w}.file', t['file'])
        c.strings(w, t, 'functions', required=True)
    names: set[str] = set()
    for w, t in c.tables(where, p, 'model'):
        c.unknown(w, t, ('name', 'expect', 'invariants', 'breaks', 'bounds', 'floors'))
        if not _is_str(t.get('name')):
            c.add(f'{w}.name', 'expected a non-empty string')
        elif t['name'] in names:
            c.add(f'{w}.name', f'duplicate name {t["name"]}')
        else:
            names.add(t['name'])
        c.choice(w, t, 'expect', ('ok', 'bug'))
        invariants = c.strings(w, t, 'invariants', required=True)
        _breaks(c, w, t, invariants)
        model_bounds = c.int_table(w, t, 'bounds')
        model_floors = c.int_table(w, t, 'floors')
        c.below_floor(f'{w}.bounds', model_bounds, {**floors, **model_floors})
    for w, t in c.tables(where, p, 'replay'):
        c.unknown(w, t, ('file', 'test', 'command', 'test_path', 'binary'))
        for key in ('file', 'test', 'command'):
            c.string(w, t, key)
        for key in ('test_path', 'binary'):
            c.string(w, t, key, required=False)
        if _is_str(t.get('file')):
            c.tracked_match(f'{w}.file', t['file'])


def _parse(rel: str, text: str) -> tuple[str, dict | None, str]:
    try:
        return rel, tomllib.loads(text), ''
    except tomllib.TOMLDecodeError as e:
        return rel, None, str(e)


def _problems(
    loaded: list[tuple[str, dict | None, str]],
    tracked: list[str],
    match: Callable[[str, str], bool],
) -> list[str]:
    out: list[str] = []
    ids: set[str] = set()
    for rel, data, error in loaded:
        if data is None:
            out.append(f'{rel}: parse error: {error}')
            continue
        c = _Check(rel, tracked, match)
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


def problems(
    root: Path, tracked: list[str], match: Callable[[str, str], bool]
) -> list[str]:
    return _problems([_load(root, path) for path in manifests(root)], tracked, match)


def problems_of(
    texts: dict[str, str], tracked: list[str], match: Callable[[str, str], bool]
) -> list[str]:
    """`problems` for manifests given as text, by repo-relative path, such as those of a commit."""
    return _problems([_parse(rel, texts[rel]) for rel in sorted(texts)], tracked, match)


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


def _strings(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [s for s in value if isinstance(s, str)]


class Coverage(TypedDict):
    manifest: str
    covers: list[str]
    spec: list[str]
    files: list[str]


def coverage(root: Path) -> dict[str, Coverage | None]:
    """What each manifest says it covers, by skill directory: `covers` and `spec` globs and the `covered` and `replay` files. A manifest that does
    not load, or whose `property` is not a list of tables, maps to None; a wrongly typed value is skipped, since `problems` reports it."""
    out: dict[str, Coverage | None] = {}
    for path in manifests(root):
        rel, data, _ = _load(root, path)
        skill = path.parent.relative_to(root).as_posix()
        props = data.get('property') if data else None
        if (
            not isinstance(props, list)
            or not props
            or not all(isinstance(p, dict) for p in props)
        ):
            out[skill] = None
            continue
        covers: set[str] = set()
        spec: set[str] = set()
        files: set[str] = set()
        for p in props:
            covers.update(_strings(p.get('covers')))
            spec.update(_strings(p.get('spec')))
            for key in ('covered', 'replay'):
                rows = p.get(key)
                for row in rows if isinstance(rows, list) else []:
                    if isinstance(row, dict) and isinstance(row.get('file'), str):
                        files.add(row['file'])
        out[skill] = {
            'manifest': rel,
            'covers': sorted(covers),
            'spec': sorted(spec),
            'files': sorted(files),
        }
    return out


SCHEMA = 'open-pstack.formal-result/1'
MARKER_KINDS = ('assume', 'sorry', 'axiom', 'admit', 'external_body')
LEADING_IDENTIFIER = re.compile(r'[A-Za-z_]\w*')


def _normal_controls(p: dict) -> dict:
    """The property's negative controls with `expect_exit` always a list when present."""
    if 'negative_control' not in p:
        return {}
    return {
        'negative_control': [
            {**c, 'expect_exit': [c['expect_exit']]}
            if isinstance(c.get('expect_exit'), int)
            else c
            for c in p['negative_control']
        ]
    }


def plan(root: Path) -> list[dict]:
    """Every property of every manifest that loads, as its table plus `manifest`, the repo-relative manifest path, in manifest then file order.
    Callers run `problems` first."""
    rows = []
    for path in manifests(root):
        rel, data, _ = _load(root, path)
        props = data.get('property') if data else None
        for p in props if isinstance(props, list) else []:
            if isinstance(p, dict):
                rows.append({**p, 'manifest': rel, **_normal_controls(p)})
    return rows


def paths_hash(pairs: list[tuple[str, str]]) -> str:
    """sha256 over the lines `<path>\\0<oid>\\n` of the pairs sorted bytewise by path."""
    h = hashlib.sha256()
    for path, oid in sorted(pairs, key=lambda pair: pair[0].encode()):
        h.update(f'{path}\0{oid}\n'.encode())
    return h.hexdigest()


def outcome(command_exit: int, version_failed: bool, controls: list[str]) -> str:
    if version_failed or command_exit in (126, 127):
        return 'error'
    if command_exit == 124:
        return 'timeout'
    if command_exit != 0:
        return 'fail'
    return 'vacuous' if 'missed' in controls else 'pass'


REPORT_ENV = 'PSTACK_FORMAL_REPORT'
NOT_JSON = object()
OUTCOMES = ('pass', 'fail', 'vacuous', 'error', 'timeout')
SEVERITY = ('error', 'timeout', 'fail', 'vacuous', 'pass')


class Report(NamedTuple):
    """What a tool's report says. `models` is None when the report has no `models` key or any problem."""

    models: list[dict] | None
    counterexample: str | None
    problems: list[str]


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _entry(n: int, e, by_name: dict[str, dict], seen: set[str], bad: list[str]):
    """The kept form of `models[n]`, or None with its problems appended to `bad`."""
    at = f'report: models[{n}]'
    if not isinstance(e, dict):
        bad.append(f'{at} is not an object')
        return None
    before = len(bad)
    name = e.get('name')
    if not _is_str(name):
        bad.append(f'{at}.name is not a non-empty string')
    elif name not in by_name:
        bad.append(f'{at}.name {name} is not a model of this property')
    elif name in seen:
        bad.append(f'{at}.name {name} is a duplicate')
    else:
        seen.add(name)
    outcome = e.get('outcome')
    if outcome not in OUTCOMES:
        bad.append(f'{at}.outcome is not one of {", ".join(OUTCOMES)}')
    if 'detail' in e and not isinstance(e['detail'], str):
        bad.append(f'{at}.detail is not a string')
    expect = e.get('expect')
    if expect not in ('ok', 'bug'):
        bad.append(f'{at}.expect is not ok or bug')
    elif _is_str(name) and name in by_name and expect != by_name[name].get('expect'):
        bad.append(
            f'{at}.expect is {expect} but the manifest says {by_name[name].get("expect")}'
        )
    if 'violated' in e:
        if not isinstance(e['violated'], str):
            bad.append(f'{at}.violated needs a string')
        if outcome != 'fail':
            bad.append(f'{at}.violated needs outcome fail')
    bounds = e.get('bounds')
    if not isinstance(bounds, dict) or not all(_is_count(v) for v in bounds.values()):
        bad.append(f'{at}.bounds is not an object of non-negative integers')
    if len(bad) > before:
        return None
    kept = {
        'name': name,
        'outcome': outcome,
        'detail': e.get('detail', ''),
        'expect': expect,
        'bounds': bounds,
    }
    if 'violated' in e:
        kept['violated'] = e['violated']
    return kept


def read_report(data, prop: dict) -> Report:
    """Check a parsed report (or NOT_JSON) against the property's manifest models."""
    if data is NOT_JSON:
        return Report(None, None, ['report: not valid JSON'])
    if not isinstance(data, dict):
        return Report(None, None, ['report: not a JSON object'])
    bad: list[str] = []
    models = None
    if 'models' in data:
        if not isinstance(data['models'], list):
            bad.append('report: models is not a list')
        else:
            by_name = {
                m['name']: m for m in prop.get('model', []) if _is_str(m.get('name'))
            }
            seen: set[str] = set()
            kept = [
                _entry(n, e, by_name, seen, bad) for n, e in enumerate(data['models'])
            ]
            models = [k for k in kept if k is not None]
    trace = data.get('counterexample')
    if 'counterexample' in data and (
        not _is_str(trace)
        or PurePosixPath(trace).is_absolute()
        or '..' in PurePosixPath(trace).parts
    ):
        bad.append('report: counterexample is not a non-empty relative path without ..')
        trace = None
    if bad:
        return Report(None, None, bad)
    return Report(models, trace, [])


def model_reading(
    entry: dict, manifest_model: dict, prop_floors: dict[str, int]
) -> tuple[str, str]:
    """`(reading, why)` of one reported model: what it counts as in `result`."""
    outcome = entry['outcome']
    if manifest_model.get('expect') == 'bug':
        if outcome == 'fail' and entry.get('violated') == manifest_model.get('breaks'):
            return 'pass', ''
        if outcome in ('error', 'timeout'):
            return outcome, ''
        return (
            'vacuous',
            f'bug model not caught (outcome {outcome}, violated {entry.get("violated", "none")}, breaks {manifest_model.get("breaks")})',
        )
    if outcome != 'pass':
        return outcome, ''
    floors = {**prop_floors, **manifest_model.get('floors', {})}
    for name, floor in sorted(floors.items()):
        if name not in entry['bounds']:
            return 'vacuous', f'bound {name} not reported (floor {floor})'
        if entry['bounds'][name] < floor:
            return (
                'vacuous',
                f'bound {name} = {entry["bounds"][name]} below floor {floor}',
            )
    return 'pass', ''


def omitted_reading(manifest_model: dict) -> str | None:
    """What a manifest model a present `models` list omits reads as: `vacuous` for an ok model, None (a warning only) for a bug model."""
    return 'vacuous' if manifest_model.get('expect') == 'ok' else None


def combine(results: list[str]) -> str:
    """The most severe of `results` by error, timeout, fail, vacuous, pass."""
    return min(results, key=SEVERITY.index, default='pass')


NOT_A_REJECTION = frozenset({0, 124, 126, 127})
# A shell reports 128 plus the signal for a process a signal killed: the signals that
# terminate by default (1 to 15, the same numbers on Linux and macOS though the names
# differ at 7, 10 and 12), plus XCPU (24) and XFSZ (25), which `ulimit -t` and
# `ulimit -f` kill with. 150 (spock's syntax error) is signal 22, TTOU, which stops a
# process and never kills it, so it stays out.
KILLED_UNDER_SHELL = frozenset(range(129, 144)) | {152, 153}


def control_outcome(
    exit: int,
    output: str,
    expect_exit: list[int] | None,
    expect_output: str | None,
) -> str:
    """`caught` when the control was rejected for the reason it names. An exit of 0, 124 (timeout), 126, 127 (not run) or a negative one (killed by a signal) is `missed` whatever the expectations say. With `expect_exit` set the exit must be in it; without it, an exit in `KILLED_UNDER_SHELL` (a tool killed by a signal under `bash -c`) is `missed`. With `expect_output` set the regular expression must be found in the output. An expectation narrows what counts as `caught`, except that an exit named in `expect_exit` counts even when it is in `KILLED_UNDER_SHELL`."""
    if exit < 0 or exit in NOT_A_REJECTION:
        return 'missed'
    if expect_exit is not None:
        if exit not in expect_exit:
            return 'missed'
    elif exit in KILLED_UNDER_SHELL:
        return 'missed'
    if expect_output is not None and not re.search(expect_output, output):
        return 'missed'
    return 'caught'


def marker_kind(marker: str) -> str:
    m = LEADING_IDENTIFIER.match(marker)
    return m.group(0) if m and m.group(0) in MARKER_KINDS else 'trusted'


def _lines(text: str) -> list[str]:
    return re.split(r'\r\n|\r|\n', text)


def markers(text_by_path: dict[str, str], trusted_markers: list[str]) -> list[dict]:
    """One row for each line of a file and kind of marker the line contains, sorted by path, line and kind."""
    rows = set()
    for path, text in text_by_path.items():
        for number, line in enumerate(_lines(text), 1):
            for marker in trusted_markers:
                if marker and marker in line:
                    rows.add((path, number, marker_kind(marker)))
    return [{'kind': k, 'path': p, 'line': n} for p, n, k in sorted(rows)]


MANIFEST_PATH = re.compile(r'^\.agents/skills/formal-[^/]+/formal\.toml$')


def at_properties(
    data: object, manifest: str
) -> tuple[dict[str, dict], list[int], list[str]]:
    """The properties of one parsed manifest of any revision, by id, each with `manifest` and the fields the reads use (`covers`, `spec`,
    `trusted_markers` as lists of strings, `block` as a bool) and any wrongly typed value dropped, since the validator never saw an old
    revision. An id defined twice keeps its first definition. The second value holds the index of each entry that is not a table with a string id, or
    whose `property` is not a list (-1); the third holds each id defined again after its first, once per later definition."""
    props = data.get('property') if isinstance(data, dict) else None
    if not isinstance(props, list):
        return {}, [-1], []
    found, bad, again = {}, [], []
    for n, p in enumerate(props):
        if not isinstance(p, dict) or not _is_str(p.get('id')):
            bad.append(n)
            continue
        if p['id'] in found:
            again.append(p['id'])
            continue
        found[p['id']] = {
            **p,
            'manifest': manifest,
            'covers': _strings(p.get('covers')),
            'spec': _strings(p.get('spec')),
            'trusted_markers': _strings(p.get('trusted_markers')),
            'block': p.get('block') is True,
        }
    return found, bad, again


def new_marker_hits(
    head_texts: dict[str, str], base_texts: dict[str, str], trusted_markers: list[str]
) -> list[dict]:
    """The marker rows of `head_texts` (`markers`) that have no equal in `base_texts`, where equal means the same kind, path and line text,
    counted: three identical lines at head against two at base is one new hit, and a line that only moved is none."""

    def keyed(texts: dict[str, str]) -> list[tuple[dict, tuple[str, str, str]]]:
        return [
            (
                row,
                (
                    row['kind'],
                    row['path'],
                    _lines(texts[row['path']])[row['line'] - 1],
                ),
            )
            for row in markers(texts, trusted_markers)
        ]

    seen = Counter(key for _, key in keyed(base_texts))
    new = []
    for row, key in keyed(head_texts):
        if seen[key] > 0:
            seen[key] -= 1
        else:
            new.append(row)
    return new
