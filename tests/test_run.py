"""run.py fails a test that outlives its timeout and kills what the test started."""

import ctypes
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run  # noqa: E402

# The timeouts are generous: starting python on a loaded gate counts toward them.
HANG = """\
import os
import subprocess
import unittest

PIDFILE = {pidfile!r}
FIFO = {fifo!r}


class Hang(unittest.TestCase):
    def test_hangs(self):
        child = subprocess.Popen(['cat', FIFO], stdout=None)
        with open(PIDFILE, 'w') as f:
            f.write(str(child.pid))
        open(FIFO).read()

    def test_passes(self):
        pass
"""


def gone(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] == 'Z'
    except (FileNotFoundError, ProcessLookupError):
        return True


def pidfd_open(pid):
    # os.pidfd_open is missing from some Python builds on kernels that have it.
    if hasattr(os, 'pidfd_open'):
        return os.pidfd_open(pid)
    SYS_pidfd_open = 434  # the same number on every Linux architecture
    fd = ctypes.CDLL(None, use_errno=True).syscall(SYS_pidfd_open, pid, 0)
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


def kill_quietly(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class RunOneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.pidfile = self.tmp / 'child.pid'
        fifo = self.tmp / 'never-written'
        os.mkfifo(fifo)
        (self.tmp / 'test_hang.py').write_text(
            HANG.format(pidfile=str(self.pidfile), fifo=str(fifo))
        )

    def test_a_test_past_its_timeout_fails_and_its_processes_are_killed(self):
        test_id, code, _secs, out = run.run_one(
            'test_hang.Hang.test_hangs', 10, cwd=self.tmp
        )
        self.assertEqual(code, 'timeout')
        self.assertTrue(out.startswith('TIMEOUT after 10s'), out)
        self.assertTrue(
            self.pidfile.exists(),
            'the hanging test never started within the 10 s timeout',
        )
        pid = int(self.pidfile.read_text())
        self.addCleanup(kill_quietly, pid)
        # The kernel ends the killed child asynchronously, so wait for its exit
        # on a pidfd; 30 s is generous for a loaded gate and costs nothing when
        # the child is already gone.
        try:
            fd = pidfd_open(pid)
        except ProcessLookupError:
            fd = None
        if fd is not None:
            self.addCleanup(os.close, fd)
            select.select([fd], [], [], 30)
        self.assertTrue(gone(pid))

    def test_a_test_inside_its_timeout_passes(self):
        _id, code, _secs, _out = run.run_one(
            'test_hang.Hang.test_passes', 120, cwd=self.tmp
        )
        self.assertEqual(code, 0)


class SelectionTests(unittest.TestCase):
    def test_a_keyword_matches_a_test_id_whatever_its_case(self):
        ids = [
            'test_k.EvidenceKeepTests.test_copies',
            'test_k.RotateTests.test_keeps_evidence',
            'test_k.RotateTests.test_other',
            'test_broken._FailedTest.test_broken',
        ]
        self.assertEqual(
            run.selected(ids, 'evidence'),
            [ids[0], ids[1], ids[3]],
        )

    def test_a_keyword_no_test_id_holds_fails_the_run(self):
        r = subprocess.run(
            [
                sys.executable,
                str(Path(run.__file__)),
                'test_run',
                '-k',
                'no-such-test-anywhere',
            ],
            cwd=Path(run.__file__).parent,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no test id contains 'no-such-test-anywhere'", r.stderr)


if __name__ == '__main__':
    unittest.main()
