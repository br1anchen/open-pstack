"""scripts/spock-mutant.py reports its own failures as 64, and the Spock model cites real functions."""

import ast
import importlib.util
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'spock-mutant.py'
MODEL = ROOT / 'models' / 'kitchen' / 'lifecycle.spock'

SPEC = """\
model one {
    const BUG = false; // flip: ONE
    const OTHER = false; // flip: TWO
}

model two {
    const BUG = false; // flip: ONE
    const NOISE = false; // flip: DOUBLE
    const MORE = false; // flip: DOUBLE
}

model three {
    const KEPT = true; // flip: TRUE
}

model four {
    const A = false; const B = false; // flip: BOTH
}
"""

# A fake spock records its arguments and the flipped spec, then exits as FAKE_SPOCK_EXIT says.
FAKE_SPOCK = """\
#!/bin/sh
printf '%s\\n' "$*" > "$FAKE_SPOCK_LOG"
for last; do :; done
cat "$last" >> "$FAKE_SPOCK_LOG"
echo "fake spock output"
exit "${FAKE_SPOCK_EXIT:-0}"
"""


def run_mutant(args, spock_exit=None, with_spock=True, kill_spock=False):
    """The exit status, the output and the fake spock's log of one run of the script."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        if with_spock:
            spock = bin_dir / 'spock'
            body = FAKE_SPOCK
            if kill_spock:
                body = '#!/bin/sh\nkill -9 $$\n'
            spock.write_text(body)
            spock.chmod(spock.stat().st_mode | stat.S_IXUSR)
        spec = tmp / 'spec.spock'
        spec.write_text(SPEC)
        log = tmp / 'log'
        # The fake spock's own tool, linked from wherever the host keeps it, is all its PATH holds.
        cat = shutil.which('cat')
        assert cat is not None
        (bin_dir / 'cat').symlink_to(cat)
        env = {
            'PATH': str(bin_dir),
            'FAKE_SPOCK_LOG': str(log),
            'FAKE_SPOCK_EXIT': str(spock_exit if spock_exit is not None else 0),
        }
        done = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                *[a.replace('SPEC', str(spec)) for a in args],
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )  # bounded: timeout
        return (
            done.returncode,
            done.stdout + done.stderr,
            (log.read_text() if log.exists() else ''),
        )


class OwnFailureTests(unittest.TestCase):
    def test_own_failures_exit_64_and_spock_results_pass_through(self):
        cases = [
            ('no arguments', [], None, True, 64),
            ('two arguments', ['SPEC', 'one'], None, True, 64),
            ('four arguments', ['SPEC', 'one', 'ONE', 'x'], None, True, 64),
            (
                'a timeout with no value',
                ['SPEC', 'one', 'ONE', '--timeout'],
                None,
                True,
                64,
            ),
            (
                'a timeout of words',
                ['SPEC', 'one', 'ONE', '--timeout', 'x'],
                None,
                True,
                64,
            ),
            (
                'a timeout of zero',
                ['SPEC', 'one', 'ONE', '--timeout', '0'],
                None,
                True,
                64,
            ),
            (
                'a negative timeout',
                ['SPEC', 'one', 'ONE', '--timeout', '-5'],
                None,
                True,
                64,
            ),
            (
                'a timeout of 1.5',
                ['SPEC', 'one', 'ONE', '--timeout', '1.5'],
                None,
                True,
                64,
            ),
            (
                'a timeout before the model',
                ['SPEC', '--timeout', '9', 'one', 'ONE'],
                None,
                True,
                64,
            ),
            (
                'a timeout and a stray word',
                ['SPEC', 'one', 'ONE', '--timeout', '9', 'x'],
                None,
                True,
                64,
            ),
            (
                'a spec that is not there',
                ['/no/such/spec', 'one', 'ONE'],
                None,
                True,
                64,
            ),
            (
                'a model that is not in the spec',
                ['SPEC', 'nope', 'ONE'],
                None,
                True,
                64,
            ),
            (
                'a flip marked in another model only',
                ['SPEC', 'one', 'DOUBLE'],
                None,
                True,
                64,
            ),
            (
                'a flip marked twice in the model',
                ['SPEC', 'two', 'DOUBLE'],
                None,
                True,
                64,
            ),
            ('a flip that is not marked', ['SPEC', 'one', 'MISSING'], None, True, 64),
            ('a marked line with no false', ['SPEC', 'three', 'TRUE'], None, True, 64),
            ('a marked line with two falses', ['SPEC', 'four', 'BOTH'], None, True, 64),
            ('spock not on PATH', ['SPEC', 'one', 'ONE'], None, False, 64),
            ('spock killed by a signal', ['SPEC', 'one', 'ONE'], 'kill', True, 64),
            ('a proof', ['SPEC', 'one', 'ONE'], 0, True, 0),
            ('an unexpected answer', ['SPEC', 'one', 'ONE'], 1, True, 1),
            ('a timeout', ['SPEC', 'one', 'ONE'], 15, True, 15),
            ('a spec error', ['SPEC', 'one', 'ONE'], 150, True, 150),
        ]
        for name, args, spock_exit, with_spock, want in cases:
            with self.subTest(name):
                code, _output, _log = run_mutant(
                    args,
                    spock_exit=None if spock_exit == 'kill' else spock_exit,
                    with_spock=with_spock,
                    kill_spock=spock_exit == 'kill',
                )
                self.assertEqual(code, want)

    def test_one_flip_reaches_spock_and_its_output_comes_back(self):
        code, output, log = run_mutant(['SPEC', 'one', 'ONE'], spock_exit=1)
        self.assertEqual(code, 1)
        self.assertIn('fake spock output', output)
        first, _, spec = log.partition('\n')
        self.assertRegex(first, r'^prove --no-cache --model one .*spec\.spock$')
        self.assertIn('const BUG = true; // flip: ONE', spec)
        self.assertIn('const OTHER = false; // flip: TWO', spec)
        self.assertIn('const BUG = false; // flip: ONE', spec.split('model two')[1])


class BlockCommentTests(unittest.TestCase):
    def load(self):
        spec = importlib.util.spec_from_file_location('spock_mutant', SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_marker_inside_a_block_comment_does_not_count(self):
        mutant = self.load()
        both = (
            'model m {\n'
            '    /*\n    const X = false; // flip: ONE\n    */\n'
            '    const Y = false; // flip: ONE\n'
            '}\n'
        )
        flipped = mutant.flip(both, 'm', 'ONE')
        self.assertIn('const Y = true; // flip: ONE', flipped)
        self.assertIn('const X = false; // flip: ONE', flipped)
        only = 'model m {\n    /*\n    const X = false; // flip: ONE\n    */\n}\n'
        with self.assertRaisesRegex(mutant.MutantError, 'marked 0 times'):
            mutant.flip(only, 'm', 'ONE')


class TimeoutTests(unittest.TestCase):
    def test_timeout_reaches_spock_prove(self):
        code, _output, log = run_mutant(
            ['SPEC', 'one', 'ONE', '--timeout', '120'], spock_exit=1
        )
        self.assertEqual(code, 1)
        self.assertRegex(
            log.partition('\n')[0],
            r'^prove --no-cache --timeout 120 --model one .*spec\.spock$',
        )

    def test_no_timeout_leaves_spocks_default(self):
        _code, _output, log = run_mutant(['SPEC', 'one', 'ONE'], spock_exit=1)
        self.assertNotIn('--timeout', log.partition('\n')[0])


class ModelCitationTests(unittest.TestCase):
    def test_every_models_comment_names_a_function_the_file_defines(self):
        cites = re.findall(r'^\s*// models (\S+):(\S+)$', MODEL.read_text(), flags=re.M)
        self.assertGreater(len(cites), 10)
        for path, function in cites:
            with self.subTest(f'{path}:{function}'):
                tree = ast.parse((ROOT / path).read_text())
                owner, _, name = function.rpartition('.')
                scope = tree.body
                if owner:
                    classes = [
                        n
                        for n in tree.body
                        if isinstance(n, ast.ClassDef) and n.name == owner
                    ]
                    self.assertTrue(classes, f'no class {owner} in {path}')
                    scope = classes[0].body
                self.assertTrue(
                    any(
                        isinstance(n, ast.FunctionDef) and n.name == name for n in scope
                    ),
                    f'{function} is not defined directly in {path}',
                )


if __name__ == '__main__':
    unittest.main()
