"""scripts/spock-mutant.py reports its own failures as 64, and the Spock model cites real functions."""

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
            ('a vacuous proof', ['SPEC', 'one', 'ONE'], 10, True, 10),
            ('a failed proof', ['SPEC', 'one', 'ONE'], 12, True, 12),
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
        code, output, log = run_mutant(['SPEC', 'one', 'ONE'], spock_exit=12)
        self.assertEqual(code, 12)
        self.assertIn('fake spock output', output)
        first, _, spec = log.partition('\n')
        self.assertRegex(first, r'^prove --no-cache --model one .*spec\.spock$')
        self.assertIn('const BUG = true; // flip: ONE', spec)
        self.assertIn('const OTHER = false; // flip: TWO', spec)
        self.assertIn('const BUG = false; // flip: ONE', spec.split('model two')[1])


class ModelCitationTests(unittest.TestCase):
    def test_every_models_comment_names_a_function_the_file_defines(self):
        cites = re.findall(r'^\s*// models (\S+):(\S+)$', MODEL.read_text(), flags=re.M)
        self.assertGreater(len(cites), 10)
        for path, function in cites:
            with self.subTest(f'{path}:{function}'):
                source = (ROOT / path).read_text()
                owner, _, name = function.rpartition('.')
                if owner:
                    self.assertRegex(source, rf'(?m)^class {re.escape(owner)}\b')
                self.assertRegex(source, rf'(?m)^\s*def {re.escape(name)}\(')


if __name__ == '__main__':
    unittest.main()
