"""Golden transcripts for the pstack-pair family's pair.sh.

tests/pstack-pair/scenario.sh drives each variant through every command
against a fake herdr and prints a normalized transcript: output, exit codes,
herdr calls, and the final store. The transcript must match the golden file.
After an intended change, regenerate with PSTACK_PAIR_UPDATE=1 and review the
golden diff. The permission mode comes from the agent above the test process,
so run this from a plain shell or a default-mode agent session.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

# git and the scripts report resolved paths; on macOS the temp dir is under
# /var, a link to /private/var, so tests work in the resolved one.
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'tests'))
from test_pstack_core import LEAKED_PREFIXES, event_log, watch_jq  # noqa: E402

here = root / 'tests/pstack-pair'
skills = root / 'skills'


def inherited_env():
    """The test runner's environment without what a kitchen or pair run exports to its agents
    (PSTACK_KITCHEN_ROLE and the like), so the result does not depend on which role runs the suite."""
    return {
        k: v
        for k, v in os.environ.items()
        if k != 'PSTACK_PLACEMENT' and not k.startswith(LEAKED_PREFIXES)
    }


class PairScriptTests(unittest.TestCase):
    def check(self, variant):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = inherited_env()
        watch_jq(self, env)
        out = subprocess.run(
            [here / 'scenario.sh', skills, variant],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=600,
        ).stdout
        golden = here / 'golden' / f'{variant}.txt'
        if os.environ.get('PSTACK_PAIR_UPDATE') == '1':
            golden.write_text(out)
        self.assertEqual(out, golden.read_text())

    def test_pair(self):
        self.check('pair')

    def test_guided(self):
        self.check('guided')

    def test_trio(self):
        self.check('trio')


class RexScriptTests(unittest.TestCase):
    """tests/pstack-pair/rex-scenario.sh runs pair and trio on the Rex backend against fake rex; the transcript must match golden/rex-<variant>.txt."""

    def check(self, variant):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = inherited_env()
        watch_jq(self, env)
        out = subprocess.run(
            [here / 'rex-scenario.sh', skills, variant],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=600,
        ).stdout
        golden = here / 'golden' / f'rex-{variant}.txt'
        if os.environ.get('PSTACK_PAIR_UPDATE') == '1':
            golden.write_text(out)
        self.assertEqual(out, golden.read_text())

    def test_pair_on_rex(self):
        self.check('pair')

    def test_trio_on_rex(self):
        self.check('trio')


class DevinSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.fake = self.path / 'fake'
        self.fake.mkdir()
        self.repo = self.path / 'repo'
        self.repo.mkdir()
        self.env = {
            **inherited_env(),
            'FAKE': str(self.fake),
            'HERDR_SOCKET_PATH': str(self.fake / 'herdr.sock'),
            'PAIR_FILE_POLL_MS': '200',
            'PAIR_SETTLE_POLL_S': '0.2',
            'PAIR_STOP_POLL_S': '0.2',
            'PATH': f'{here / "bin"}:{os.environ["PATH"]}',
            'HOME': str(self.path / 'home'),
            'XDG_STATE_HOME': str(self.path / 'state'),
            'HERDR_ENV': '1',
            'HERDR_PANE_ID': 'p0',
            'PAIR_SUBMIT_CHECK_S': '0',
        }
        self.env.pop('CLAUDE_CODE_SESSION_ID', None)
        watch_jq(self, self.env)
        self.script = skills / 'pstack-pair/scripts/pair.sh'
        self.store = self.path / 'state/pstack/pair/demo'
        self.run_command('init', 'demo')
        hook = self.fake / 'hook'
        hook.write_text(f"""#!/usr/bin/env bash
case "$2" in
Load*)
  [ -e "$FAKE/no-ready" ] || printf 'status: done\\n' >'{self.store}/reports/000-ready.md'
  ;;
esac
""")
        hook.chmod(0o755)
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'devin',
            '--',
            '--model',
            'swe-2-high',
            '--permission-mode',
            'smart',
        )

    def run_command(self, *args, code=0):
        result = subprocess.run(
            [self.script, *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def state(self):
        return json.loads((self.store / 'pair.json').read_text())

    def write_brief(self, name):
        brief = self.store / 'briefs' / name
        brief.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        return brief

    def complete_task(self, status='done'):
        brief = self.write_brief('001-first.md')
        self.run_command(
            'dispatch', str(self.store), str(brief), '--timeout', '1', code=4
        )
        report = self.store / 'reports' / brief.name
        report.write_text(f'status: {status}\nhead: abc123\n')
        queued = self.write_brief('002-next.md')
        (self.fake / 'agents/demo-sidekick').write_text('working devin\n')
        self.run_command('queue', str(self.store), str(queued))
        (self.fake / 'agents/demo-sidekick').write_text('idle devin\n')
        self.run_command('finish', str(self.store), str(report))
        return report, queued

    def test_done_requires_fresh_session_and_preserves_queue(self):
        report, queued = self.complete_task()
        self.run_command('next', str(self.store), code=5)
        self.assertEqual((self.store / 'queue').read_text().strip(), str(queued))
        self.assertEqual(
            self.state()['dispatch']['brief'], str(self.store / 'briefs/001-first.md')
        )
        out = self.run_command(
            'dispatch', str(self.store), str(queued), '--timeout', '1', code=4
        )
        self.assertIn(
            'rotated: the devin sidekick starts this brief in a fresh session', out
        )
        state = self.state()
        self.assertEqual(state['sidekick']['generation'], 2)
        self.assertEqual(
            state['sidekick']['start_args'],
            [
                '--respect-workspace-trust',
                'false',
                '--model',
                'swe-2-high',
                '--permission-mode',
                'smart',
            ],
        )
        self.assertFalse(state['sidekick']['rotation_required'])
        self.assertTrue(report.exists())
        self.assertEqual(state['dispatch']['brief'], str(queued))
        self.assertFalse((self.store / 'queue').exists())
        # A delayed finish from the previous generation cannot invalidate READY.
        self.run_command('finish', str(self.store), str(report))
        self.assertFalse(self.state()['sidekick']['rotation_required'])

    def exit_dialog(self, text):
        self.env['PAIR_EXIT_POLL_S'] = '0'
        (self.fake / 'exit-dialog').mkdir(exist_ok=True)
        (self.fake / 'exit-dialog/demo-sidekick').write_text(text)

    def send_keys(self):
        return [
            l
            for l in (self.fake / 'calls.log').read_text().splitlines()
            if l.startswith('agent send-keys demo-sidekick')
        ]

    def rotate_through_dialog(self, text, keys):
        self.complete_task()
        self.exit_dialog(text)
        self.run_command('rotate', str(self.store))
        self.assertEqual([l.rsplit(' ', 1)[1] for l in self.send_keys()], keys)
        self.assertEqual(self.state()['sidekick']['generation'], 2)

    def test_rotate_gets_through_claudes_exit_dialog_by_stopping_the_tasks(self):
        self.rotate_through_dialog(
            'Background work is running\n 1. Exit and stop tasks\n 2. Move to background\n 3. Stay\n',
            ['enter'],
        )

    def test_rotate_gets_through_the_older_move_to_background_and_exit_dialog(self):
        self.rotate_through_dialog('Move to background and exit?\n', ['1', 'enter'])

    def test_rotate_sends_no_keys_to_a_pane_that_shows_no_exit_dialog(self):
        self.complete_task()
        self.env['PAIR_EXIT_POLL_S'] = '0'
        # The agent stays after the exit command and leaves on the second pane read: the status check, then the helper's look at the screen.
        (self.fake / 'exit-stuck').mkdir()
        (self.fake / 'exit-stuck/demo-sidekick').write_text('2\n')
        self.run_command('rotate', str(self.store))
        self.assertEqual(self.send_keys(), [])

    def exit_not_ready(self, text):
        self.env['PAIR_EXIT_POLL_S'] = '0'
        self.env['PAIR_EXIT_DEADLINE_S'] = '0'
        (self.fake / 'exit-not-ready').mkdir()
        (self.fake / 'exit-not-ready/demo-sidekick').write_text(text)

    def test_rotate_takes_a_pane_back_at_its_shell_as_exited(self):
        self.complete_task()
        self.exit_not_ready('')
        out = self.run_command('rotate', str(self.store))
        self.assertNotIn('exit failed', out)
        self.assertEqual(self.state()['sidekick']['generation'], 2)

    def test_rotate_does_not_count_an_agent_not_ready_exit_whose_agent_is_still_listed(
        self,
    ):
        self.complete_task()
        self.exit_not_ready('stays\n')
        out = self.run_command('rotate', str(self.store), code=5)
        self.assertIn('has not exited', out)
        self.assertEqual(self.state()['sidekick']['generation'], 1)

    def fresh_session_state(self, state, settles):
        """The rotated sidekick is `state` once its bootstrap has run; with `settles` (idle or blocked) its next herdr wait ends in that state."""
        settle = self.fake / 'settle'
        settle.write_text(
            f'#!/bin/sh\nprintf "{settles} devin\\n" >"$FAKE/agents/demo-sidekick"\n'
        )
        settle.chmod(0o755)
        hook = self.fake / 'hook'
        hook.write_text(f"""#!/usr/bin/env bash
case "$2" in
Load*)
  printf 'status: done\\n' >'{self.store}/reports/000-ready.md'
  printf '%s devin\\n' {state} >"$FAKE/agents/$1"
  {'mkdir -p "$FAKE/once"; cp "$FAKE/settle" "$FAKE/once/wait"' if settles else ':'}
  ;;
esac
""")

    def dispatch_after_rotation(self, state, settles, code):
        self.env['PAIR_ROTATE_READY_S'] = '1'
        _, queued = self.complete_task()
        self.fresh_session_state(state, settles)
        before = len((self.fake / 'calls.log').read_text().splitlines())
        out = self.run_command(
            'dispatch', str(self.store), str(queued), '--timeout', '1', code=code
        )
        sent = [
            l
            for l in (self.fake / 'calls.log').read_text().splitlines()[before:]
            if l.startswith('agent prompt demo-sidekick') and ' BRIEF ' in l
        ]
        return out, sent

    def test_dispatch_sends_the_brief_once_the_rotated_session_goes_idle(self):
        out, sent = self.dispatch_after_rotation('working', 'idle', 4)
        self.assertIn(
            'rotated: the devin sidekick starts this brief in a fresh session', out
        )
        self.assertEqual(len(sent), 1)

    def test_dispatch_sends_nothing_when_the_rotated_session_stays_working(self):
        out, sent = self.dispatch_after_rotation('working', None, 5)
        self.assertIn(
            'the fresh devin sidekick demo-sidekick is working after the rotation; nothing was sent for this brief',
            out,
        )
        self.assertNotIn('rotated:', out)
        self.assertEqual(sent, [])

    def waits(self):
        return [
            l
            for l in (self.fake / 'calls.log').read_text().splitlines()
            if l.startswith('agent wait demo-sidekick')
        ]

    def test_dispatch_waits_for_idle_done_or_blocked_up_to_the_ready_bound(self):
        self.dispatch_after_rotation('working', 'idle', 4)
        self.assertIn(
            'agent wait demo-sidekick --until idle --until done --until blocked --timeout 1000',
            self.waits(),
        )

    def test_dispatch_sends_nothing_when_the_rotated_session_turns_blocked_during_the_wait(
        self,
    ):
        out, sent = self.dispatch_after_rotation('working', 'blocked', 5)
        self.assertIn(
            'sidekick demo-sidekick is blocked, probably on an approval dialog after the rotation',
            out,
        )
        self.assertEqual(sent, [])

    def test_dispatch_sends_nothing_when_the_rotated_session_is_blocked(self):
        out, sent = self.dispatch_after_rotation('blocked', None, 5)
        self.assertIn(
            'sidekick demo-sidekick is blocked, probably on an approval dialog after the rotation',
            out,
        )
        self.assertEqual(sent, [])

    def test_partial_task_keeps_session_and_queue(self):
        _, queued = self.complete_task(status='partial')
        self.run_command('rotate', str(self.store), code=5)
        self.assertEqual(self.state()['sidekick']['generation'], 1)
        self.assertEqual((self.store / 'queue').read_text().strip(), str(queued))

    def test_old_ready_cannot_satisfy_failed_bootstrap(self):
        self.complete_task()
        (self.fake / 'no-ready').touch()
        self.run_command('rotate', str(self.store), code=4)
        self.assertFalse((self.store / 'reports/000-ready.md').exists())
        self.assertTrue(self.state()['sidekick']['rotation_required'])
        self.assertTrue((self.store / 'sessions/sidekick-2-previous-ready.md').exists())

    def test_maintenance_pause_prevents_rotation_and_queue_pickup(self):
        self.complete_task()
        self.run_command('pause', str(self.store), '--reason', 'database maintenance')
        self.run_command('rotate', str(self.store), code=5)
        self.assertEqual(self.state()['sidekick']['generation'], 1)
        self.assertTrue((self.store / 'queue').exists())

    def test_late_ready_recovers_initial_and_rotated_bootstrap(self):
        for rotated in (False, True):
            with self.subTest(rotated=rotated):
                if rotated:
                    self.complete_task()
                else:
                    (self.fake / 'agents/demo-sidekick').unlink()
                (self.fake / 'no-ready').touch()
                if rotated:
                    self.run_command('rotate', str(self.store), code=4)
                else:
                    self.run_command(
                        'spawn', str(self.store), '--kind', 'devin', code=4
                    )
                generation = self.state()['sidekick']['generation']
                self.run_command('spawn', str(self.store), '--kind', 'devin', code=4)
                brief = self.write_brief(
                    '002-next.md' if rotated else '003-after-ready.md'
                )
                self.run_command('dispatch', str(self.store), str(brief), code=5)
                (self.store / 'reports/000-ready.md').write_text('status: done\n')
                (self.fake / 'no-ready').unlink()
                self.run_command('spawn', str(self.store), '--kind', 'devin')
                state = self.state()
                self.assertFalse(state['sidekick']['bootstrap_pending'])
                self.assertFalse(state['sidekick']['rotation_required'])
                self.assertEqual(state['sidekick']['generation'], generation)
                self.run_command(
                    'dispatch', str(self.store), str(brief), '--timeout', '1', code=4
                )

    def test_default_bypass_is_preserved_on_rotation(self):
        (self.fake / 'agents/demo-sidekick').unlink()
        self.run_command(
            'spawn', str(self.store), '--kind', 'devin', '--', '--model', 'swe-2-high'
        )
        args = [
            '--permission-mode',
            'dangerous',
            '--respect-workspace-trust',
            'false',
            '--model',
            'swe-2-high',
        ]
        self.assertEqual(
            self.state()['sidekick']['permission_mode'], 'bypassPermissions'
        )
        self.assertEqual(self.state()['sidekick']['start_args'], args)
        self.complete_task()
        self.run_command('rotate', str(self.store))
        self.assertEqual(self.state()['sidekick']['start_args'], args)

    def test_explicit_permission_overrides_default_bypass(self):
        for options, expected in [
            (
                ['--permission', 'auto'],
                ['--permission-mode', 'smart', '--respect-workspace-trust', 'false'],
            ),
            (
                ['--', '--permission-mode', 'smart'],
                ['--respect-workspace-trust', 'false', '--permission-mode', 'smart'],
            ),
            (
                ['--permission', 'none', '--', '--model', 'swe-2-high'],
                ['--respect-workspace-trust', 'false', '--model', 'swe-2-high'],
            ),
            (
                ['--', '--respect-workspace-trust', 'true'],
                ['--permission-mode', 'dangerous', '--respect-workspace-trust', 'true'],
            ),
        ]:
            with self.subTest(options=options):
                (self.fake / 'agents/demo-sidekick').unlink()
                self.run_command('spawn', str(self.store), '--kind', 'devin', *options)
                self.assertEqual(self.state()['sidekick']['start_args'], expected)

    def test_trio_defaults_and_consultant_override_are_independent(self):
        self.script = skills / 'pstack-trio/scripts/pair.sh'
        self.store = self.path / 'state/pstack/trio/permissions'
        self.run_command('init', 'permissions')
        (self.fake / 'hook').write_text(f"""#!/usr/bin/env bash
case "$2" in
Load*)
  printf 'status: done\\n' >'{self.store}/reports/000-ready.md'
  printf 'status: answered\\n' >'{self.store}/advice/000-ready.md'
  ;;
esac
""")
        self.run_command(
            'spawn', str(self.store), '--sidekick', 'devin', '--consultant', 'codex'
        )
        state = self.state()
        self.assertEqual(
            state['sidekick']['start_args'],
            ['--permission-mode', 'dangerous', '--respect-workspace-trust', 'false'],
        )
        self.assertEqual(
            state['consultant']['permission_mode'], state['master']['permission_mode']
        )
        (self.fake / 'agents/permissions-sidekick').unlink()
        (self.fake / 'agents/permissions-consultant').unlink()
        self.run_command(
            'spawn',
            str(self.store),
            '--sidekick',
            'devin',
            '--consultant',
            'codex',
            '--permission',
            'auto',
            '--consultant-permission',
            'plan',
        )
        state = self.state()
        self.assertEqual(
            state['sidekick']['start_args'],
            ['--permission-mode', 'smart', '--respect-workspace-trust', 'false'],
        )
        self.assertEqual(
            state['consultant']['start_args'],
            ['-a', 'on-request', '-s', 'read-only', '--disable', 'plugins'],
        )


class FreshSessionTests(unittest.TestCase):
    """Every sidekick kind starts a fresh session for each completed brief, in pair, guided and trio alike."""

    VARIANTS = (
        ('pstack-pair', 'pair'),
        ('pstack-pair-guided', 'pair-guided'),
        ('pstack-trio', 'trio'),
    )

    def world(self, skill, state_dir):
        self.tmp = tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        fake, repo = path / 'fake', path / 'repo'
        fake.mkdir()
        repo.mkdir()
        env = {
            **inherited_env(),
            'FAKE': str(fake),
            'HERDR_SOCKET_PATH': str(fake / 'herdr.sock'),
            'PAIR_FILE_POLL_MS': '200',
            'PAIR_SETTLE_POLL_S': '0.2',
            'PAIR_STOP_POLL_S': '0.2',
            'PATH': f'{here / "bin"}:{os.environ["PATH"]}',
            'HOME': str(path / 'home'),
            'XDG_STATE_HOME': str(path / 'state'),
            'HERDR_ENV': '1',
            'HERDR_PANE_ID': 'p0',
            'PAIR_SUBMIT_CHECK_S': '0',
        }
        env.pop('CLAUDE_CODE_SESSION_ID', None)
        watch_jq(self, env)
        script = skills / skill / 'scripts/pair.sh'
        store = path / 'state/pstack' / state_dir / 'demo'

        def run(*args, code=0):
            r = subprocess.run(
                [script, *args],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
            return r.stdout + r.stderr

        run('init', 'demo')
        hook = fake / 'hook'
        hook.write_text(
            f'#!/usr/bin/env bash\ncase "$2" in\nLoad*) case "$1" in *consultant) f=advice ;; *) f=reports ;; esac\n  printf \'status: done\\n\' >\'{store}\'/$f/000-ready.md ;;\nesac\n'
        )
        hook.chmod(0o755)
        run(
            'spawn',
            str(store),
            *(
                ('--sidekick', 'claude', '--consultant', 'codex')
                if skill == 'pstack-trio'
                else ('--kind', 'claude')
            ),
        )

        def brief(name):
            b = store / 'briefs' / name
            b.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
            return b

        def state():
            return json.loads((store / 'pair.json').read_text())

        first = brief('001-first.md')
        run('dispatch', str(store), str(first), '--timeout', '1', code=4)
        return run, state, brief, store, fake, first

    def pending_bootstrap(self, ready):
        """A pair whose live sidekick still has a pending bootstrap, its first brief answered with a partial report; with `ready` its READY is there."""
        run, state, brief, store, fake, first = self.world('pstack-pair', 'pair')
        (store / 'reports' / first.name).write_text('status: partial\nhead: abc123\n')
        doc = state()
        doc['sidekick']['bootstrap_pending'] = True
        (store / 'pair.json').write_text(json.dumps(doc))
        (fake / 'agents/demo-sidekick').write_text('idle claude\n')
        if not ready:
            (store / 'reports/000-ready.md').unlink()
        return run, state, brief, store

    def test_a_late_ready_clears_a_pending_bootstrap_at_dispatch(self):
        run, state, brief, store = self.pending_bootstrap(ready=True)
        run('dispatch', str(store), str(brief('002-next.md')), '--timeout', '1', code=4)
        self.assertFalse(state()['sidekick']['bootstrap_pending'])
        events = (store / 'events.tsv').read_text()
        self.assertEqual(events.count('\tsidekick\tspawn\t-\tclaude:ready'), 2)

    def test_a_pending_bootstrap_without_ready_still_holds_dispatch(self):
        run, state, brief, store = self.pending_bootstrap(ready=False)
        out = run('dispatch', str(store), str(brief('002-next.md')), code=5)
        self.assertIn('successful bootstrap', out)
        self.assertTrue(state()['sidekick']['bootstrap_pending'])

    def test_a_claude_sidekick_starts_the_next_brief_in_a_fresh_session(self):
        for skill, state_dir in self.VARIANTS:
            with self.subTest(skill):
                run, state, brief, store, fake, first = self.world(skill, state_dir)
                report = store / 'reports' / first.name
                report.write_text('status: done\nhead: abc123\n')
                queued = brief('002-next.md')
                (fake / 'agents/demo-sidekick').write_text('working claude\n')
                run('queue', str(store), str(queued))
                (fake / 'agents/demo-sidekick').write_text('idle claude\n')
                out = run('finish', str(store), str(report))
                self.assertIn('rotation: required before the next task', out)
                self.assertNotIn('Start that brief now', out)
                run('next', str(store), code=5)
                self.assertTrue((store / 'queue').exists())
                self.assertEqual(state()['sidekick']['generation'], 1)
                out = run('dispatch', str(store), str(queued), '--timeout', '1', code=4)
                self.assertIn(
                    'rotated: the claude sidekick starts this brief in a fresh session',
                    out,
                )
                self.assertEqual(state()['sidekick']['generation'], 2)
                self.assertFalse(state()['sidekick']['rotation_required'])
                self.assertFalse((store / 'queue').exists())
                calls = (fake / 'calls.log').read_text()
                ready = calls.index('take the sidekick role (generation 2')
                self.assertLess(ready, calls.index(f'BRIEF {queued}'))
                self.assertLess(calls.index('agent prompt demo-sidekick /exit'), ready)

    def test_rotate_points_no_mcp_json_at_the_current_build(self):
        run, state, brief, store, fake, first = self.world('pstack-pair', 'pair')
        report = store / 'reports' / first.name
        report.write_text('status: done\nhead: abc123\n')
        (fake / 'agents/demo-sidekick').write_text('idle claude\n')
        run('finish', str(store), str(report))
        old = '/nix/store/gone-skills/pstack-pair/references/no-mcp.json'
        doc = state()
        doc['sidekick']['start_args'] = ['--model', 'm', '--mcp-config', old]
        (store / 'pair.json').write_text(json.dumps(doc))
        run('rotate', str(store))
        start = [
            line
            for line in (fake / 'calls.log').read_text().splitlines()
            if line.startswith('agent start demo-sidekick')
        ][-1]
        current = str(skills / 'pstack-pair/scripts/../references/no-mcp.json')
        self.assertNotIn(old, start)
        self.assertIn(f'--model m --mcp-config {current} --session-id ', start)
        self.assertEqual(
            state()['sidekick']['start_args'], ['--model', 'm', '--mcp-config', current]
        )

    def test_a_partial_report_keeps_the_session_for_every_variant(self):
        for skill, state_dir in self.VARIANTS:
            with self.subTest(skill):
                run, state, brief, store, fake, first = self.world(skill, state_dir)
                report = store / 'reports' / first.name
                report.write_text('status: partial\nhead: abc123\n')
                queued = brief('002-next.md')
                (fake / 'agents/demo-sidekick').write_text('working claude\n')
                run('queue', str(store), str(queued))
                (fake / 'agents/demo-sidekick').write_text('idle claude\n')
                out = run('finish', str(store), str(report))
                self.assertNotIn('rotation:', out)
                self.assertTrue((store / 'queue').exists())
                out = run('dispatch', str(store), str(queued), '--timeout', '1', code=4)
                self.assertNotIn('rotated:', out)
                self.assertEqual(state()['sidekick']['generation'], 1)
                self.assertNotIn(
                    'agent prompt demo-sidekick /exit', (fake / 'calls.log').read_text()
                )

    def test_the_trios_plan_round_rotates_a_due_sidekick_before_it_sends(self):
        run, state, brief, store, fake, first = self.world('pstack-trio', 'trio')
        report = store / 'reports' / first.name
        report.write_text('status: done\nhead: abc123\n')
        (fake / 'agents/demo-sidekick').write_text('idle claude\n')
        run('finish', str(store), str(report))
        plan = store / 'plans/002-next.md'
        plan.parent.mkdir(exist_ok=True)
        plan.write_text('# Plan 002: next\n\nrisk: routine\n')
        out = run('discuss', str(store), str(plan), '--timeout', '1', code=4)
        self.assertIn(
            'rotated: the claude sidekick starts this plan in a fresh session', out
        )
        self.assertNotIn('needs a fresh session', out)
        self.assertIn('sent PLAN 002-next.md to sidekick', out)
        self.assertIn('sent PLAN 002-next.md to consultant', out)
        self.assertEqual(state()['sidekick']['generation'], 2)
        calls = (fake / 'calls.log').read_text()
        self.assertLess(
            calls.index('take the sidekick role (generation 2'),
            calls.index(f'PLAN {plan}'),
        )


class RangeFloorTests(unittest.TestCase):
    """range_floor and the digest it feeds: a unit is never measured from before its branch leaves trunk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        self.env = {
            **inherited_env(),
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@t',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@t',
        }
        self.git('init', '-q', '-b', 'work')
        self.c0 = self.commit('a.txt')

    def git(self, *args):
        return subprocess.run(
            ['git', *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()

    def commit(self, name):
        (self.repo / name).write_text(name)
        self.git('add', name)
        self.git('commit', '-q', '-m', name)
        return self.git('rev-parse', 'HEAD')

    def floor(self, base, tip, *flags):
        sys.path.insert(0, str(root / 'skills/pstack-pair/scripts'))
        try:
            from pstack_core import review
        finally:
            sys.path.pop(0)
        return review.range_floor(
            str(self.repo), base, tip, allow_head='--allow-head' in flags
        )

    def test_with_no_trunk_ref_the_base_stays(self):
        c1 = self.commit('b.txt')
        self.assertEqual(self.floor(self.c0, c1), (self.c0, ''))

    def test_trunk_is_the_freshest_copy_among_the_remotes_of_origins_repository(self):
        self.git('remote', 'add', 'origin', 'git@github.com:o/r.git')
        self.git('update-ref', 'refs/remotes/origin/main', self.c0)
        trunk = self.commit('t.txt')
        own = self.commit('own.txt')
        self.git('remote', 'add', 'mirror', 'https://github.com/o/r.git')
        self.assertEqual(self.floor(self.c0, own), (self.c0, ''))  # never fetched
        self.git('update-ref', 'refs/remotes/mirror/main', trunk)
        for url, same in (
            ('https://github.com/o/r.git', True),
            ('https://user@GitHub.com/o/r/', True),
            ('ssh://git@github.com:22/o/r', True),
            ('https://github.com/fork/r.git', False),
            ('https://example.com/o/r.git', False),
        ):
            with self.subTest(url):
                self.git('remote', 'set-url', 'mirror', url)
                rev, note = self.floor(self.c0, own)
                self.assertEqual(rev, trunk if same else self.c0)
                self.assertEqual('leaves remotes/mirror/main' in note, same)

    def test_an_origin_behind_an_ssh_alias_or_insteadof_is_still_the_same_repository(
        self,
    ):
        fake = Path(self.tmp.name) / 'bin'
        fake.mkdir()
        (fake / 'ssh').write_text(
            '#!/bin/sh\n[ "$1 $2 $3" = "-G -- github.com-work" ] && echo "hostname github.com" || echo "hostname $3"\n'
        )
        (fake / 'ssh').chmod(0o755)
        self.git('config', 'url.git@github.com:.insteadOf', 'gh:')
        self.git('remote', 'add', 'origin', 'gh:o/r')
        self.git('remote', 'add', 'mirror', 'https://github.com/o/r.git')
        self.git('update-ref', 'refs/remotes/origin/main', self.c0)
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/mirror/main', trunk)
        own = self.commit('own.txt')
        path = f'{fake}{os.pathsep}{os.environ["PATH"]}'
        with unittest.mock.patch.dict(os.environ, {'PATH': path}):
            for url, want in (
                ('gh:o/r', trunk),
                ('git@github.com-work:o/r.git', trunk),
                ('git@elsewhere:o/r.git', self.c0),
            ):
                with self.subTest(url):
                    self.git('remote', 'set-url', 'origin', url)
                    self.assertEqual(self.floor(self.c0, own)[0], want)

    def test_a_second_remote_that_is_behind_or_diverged_does_not_replace_origin(self):
        self.git('remote', 'add', 'origin', 'git@github.com:o/r.git')
        self.git('remote', 'add', 'mirror', 'https://github.com/o/r.git')
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/origin/main', trunk)
        own = self.commit('own.txt')
        self.git('checkout', '-q', '--detach', self.c0)
        diverged = self.commit('d.txt')
        for mirror in (self.c0, trunk, diverged):
            with self.subTest(mirror):
                self.git('update-ref', 'refs/remotes/mirror/main', mirror)
                rev, note = self.floor(self.c0, own)
                self.assertEqual(rev, trunk)
                self.assertIn('leaves remotes/origin/main', note)

    def test_a_detached_head_still_finds_trunk(self):
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/origin/main', trunk)
        own = self.commit('own.txt')
        self.git('checkout', '-q', '--detach')
        self.assertEqual(self.floor(self.c0, own)[0], trunk)

    def test_a_moved_trunk_with_own_commits_moves_the_floor_to_the_fork(self):
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/origin/main', trunk)
        own = self.commit('own.txt')
        rev, note = self.floor(self.c0, own)
        self.assertEqual(rev, trunk)
        self.assertIn('behind where its branch leaves remotes/origin/main', note)

    def test_a_step_zero_rebase_equal_to_trunk_floors_a_digest_but_not_a_verification(
        self,
    ):
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/origin/main', trunk)
        self.assertEqual(self.floor(self.c0, trunk, '--allow-head')[0], trunk)
        self.assertEqual(self.floor(self.c0, trunk), (self.c0, ''))

    def test_a_base_already_past_the_fork_does_not_move(self):
        trunk = self.commit('t.txt')
        self.git('update-ref', 'refs/remotes/origin/main', trunk)
        own = self.commit('own.txt')
        own2 = self.commit('own2.txt')
        self.assertEqual(self.floor(own, own2), (own, ''))


class EventLogTests(unittest.TestCase):
    def log(self, *calls, dedupe='1'):
        return event_log(*calls, dedupe=dedupe)

    def test_two_identical_events_in_one_second_leave_one_row(self):
        wake = 'master wake 001-a.md checkin'
        self.assertEqual(
            self.log((100, wake), (100, wake)), ['100\tmaster\twake\t001-a\tcheckin']
        )

    def test_without_the_kitchen_flag_every_event_is_written(self):
        wake = 'master wake 001-a.md checkin'
        self.assertEqual(len(self.log((100, wake), (100, wake), dedupe='')), 2)

    def test_events_that_differ_in_any_field_or_second_all_stay(self):
        rows = self.log(
            (100, 'master wake 001-a checkin'),
            (100, 'master wake 001-a missing'),
            (101, 'master wake 001-a missing'),
            (101, 'master wake 001-a missing'),
            (101, 'master wake 002-b missing'),
            (101, 'master wake 002-b missing'),
        )
        self.assertEqual(
            [r.split('\t') for r in rows],
            [
                ['100', 'master', 'wake', '001-a', 'checkin'],
                ['100', 'master', 'wake', '001-a', 'missing'],
                ['101', 'master', 'wake', '001-a', 'missing'],
                ['101', 'master', 'wake', '002-b', 'missing'],
            ],
        )


class ReadinessTests(unittest.TestCase):
    """A done report is a reply only when finish would accept it: no open notes, head at the last step."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.fake = self.path / 'fake'
        self.fake.mkdir()
        self.cwd = self.path / 'repo'
        self.cwd.mkdir()
        self.env = {
            **inherited_env(),
            'FAKE': str(self.fake),
            'HERDR_SOCKET_PATH': str(self.fake / 'herdr.sock'),
            'PAIR_FILE_POLL_MS': '200',
            'PAIR_SETTLE_POLL_S': '0.2',
            'PAIR_STOP_POLL_S': '0.2',
            'PATH': f'{here / "bin"}:{os.environ["PATH"]}',
            'HOME': str(self.path / 'home'),
            'XDG_STATE_HOME': str(self.path / 'state'),
            'HERDR_ENV': '1',
            'HERDR_PANE_ID': 'p0',
            'PAIR_SUBMIT_CHECK_S': '0',
            'PAIR_SETTLE_HOLD': '0',
            'PAIR_BUSY_POLL': '0.2',
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@t',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@t',
        }
        self.env.pop('CLAUDE_CODE_SESSION_ID', None)
        watch_jq(self, self.env)
        self.script = skills / 'pstack-pair/scripts/pair.sh'
        self.store = self.path / 'state/pstack/pair/demo'
        self.git('init', '-q')
        self.commit('c0')
        self.run_command('init', 'demo')
        hook = self.fake / 'hook'
        hook.write_text(
            f"#!/usr/bin/env bash\ncase \"$2\" in\nLoad*) printf 'status: done\\n' >'{self.store}/reports/000-ready.md' ;;\nesac\n"
        )
        hook.chmod(0o755)
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'pi',
            '--permission',
            'auto',
            '--',
            '--model',
            'm',
        )
        self.brief = self.store / 'briefs/001-first.md'
        self.brief.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        self.run_command(
            'dispatch', str(self.store), str(self.brief), '--timeout', '1', code=4
        )
        (self.fake / 'agents/demo-sidekick').write_text('working pi\n')
        self.report = self.store / 'reports/001-first.md'

    def git(self, *args):
        return subprocess.run(
            ['git', *args],
            cwd=self.cwd,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()

    def commit(self, message):
        (self.cwd / 'f.txt').write_text(message)
        self.git('add', 'f.txt')
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def run_command(self, *args, code=0):
        r = subprocess.run(
            [self.script, *args],
            cwd=self.cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def step(self, sha, resolves=None):
        extra = ['--resolves', resolves] if resolves else []
        self.run_command('step', str(self.store), sha, 'a step', *extra)

    def note(self, k, status='blocking'):
        f = self.store / f'notes/001-first-n{k}.md'
        f.parent.mkdir(exist_ok=True)
        f.write_text(f'# Note\n\nstatus: {status}\n\n## Blocking\n\n1. fix it\n')

    def write_report(self, head, status='done'):
        self.report.write_text(f'# Report\n\nstatus: {status}\nhead: {head}\n')

    def wait(self, code):
        return self.run_command('wait', str(self.store), '--timeout', '1000', code=code)

    def test_a_done_report_over_an_open_note_is_not_a_reply(self):
        c1 = self.commit('one')
        self.step(c1)
        self.note(1)
        self.write_report(c1)
        out = self.wait(4)
        self.assertIn(
            f'report: {self.report} written but not ready: open blocking notes n1', out
        )
        self.assertNotIn('report_status', out)
        self.assertIn('report:unready', (self.store / 'events.tsv').read_text())

    def test_the_resolving_step_does_not_expose_the_old_report_until_it_is_rewritten(
        self,
    ):
        c1 = self.commit('one')
        self.step(c1)
        self.note(1)
        self.write_report(c1)
        c2 = self.commit('two')
        self.step(c2, 'n1')
        self.note(2, 'clear')
        out = self.wait(4)
        self.assertIn(
            f"written but not ready: the report's head {c1[:9]} predates step 2 {c2[:9]}",
            out,
        )
        self.write_report(c2)
        out = self.wait(0)
        self.assertIn(f'report: {self.report}\nreport_status: done', out)

    def test_a_resent_brief_is_not_answered_by_its_earlier_report(self):
        self.write_report(self.commit('one'), 'blocked')
        os.utime(self.report, (1_000_000, 1_000_000))
        self.assertIn('report_status: blocked', self.wait(0))
        (self.fake / 'agents/demo-sidekick').write_text('idle pi\n')
        self.run_command(
            'dispatch', str(self.store), str(self.brief), '--timeout', '1', code=4
        )
        (self.fake / 'agents/demo-sidekick').write_text('working pi\n')
        out = self.wait(4)
        self.assertNotIn('report_status', out)
        self.assertNotIn(f'report: {self.report}', out)
        self.write_report(self.commit('two'))
        self.assertIn(f'report: {self.report}\nreport_status: done', self.wait(0))

    def test_finish_refuses_a_report_that_is_not_ready(self):
        c1 = self.commit('one')
        self.step(c1)
        self.note(1)
        self.write_report(c1)
        self.assertIn(
            'blocking review notes are still open',
            self.run_command('finish', str(self.store), str(self.report), code=7),
        )
        c2 = self.commit('two')
        self.step(c2, 'n1')
        self.assertIn(
            f'predates step 2 {c2[:9]}',
            self.run_command('finish', str(self.store), str(self.report), code=7),
        )
        self.write_report(c2)
        self.run_command('finish', str(self.store), str(self.report))

    def test_an_earlier_shown_reply_then_a_withheld_report_is_named_not_idle(self):
        c1 = self.commit('one')
        self.step(c1)
        self.write_report(c1)
        self.assertIn('report_status: done', self.wait(0))
        self.note(1)
        (self.fake / 'agents/demo-sidekick').write_text('idle pi\n')
        out = self.wait(4)
        self.assertIn('written but not ready: open blocking notes n1', out)
        self.assertNotIn('send the next message', out)

    def test_a_withheld_report_does_not_hide_reviewable_steps(self):
        c1 = self.commit('one')
        self.step(c1)
        c2 = self.commit('two')
        self.step(c2)
        self.note(1)
        self.write_report(c2)
        out = self.wait(0)
        self.assertIn('steps: 1 to review on 001-first', out)

    def test_a_step_range_of_two_commits_lists_each_under_the_step(self):
        c1 = self.commit('one')
        self.step(c1)
        fixup = self.commit('fixup that rode along')
        c2 = self.commit('two')
        self.step(c2)
        out = self.wait(0)
        self.assertIn(
            f'  2 {c2[:9]} a step\n    {fixup[:9]} fixup that rode along\n    {c2[:9]} two\n',
            out,
        )
        self.assertIn(f'  1 {c1[:9]} a step\n  2 ', out)

    def test_an_earlier_unit_is_judged_by_its_own_notes_while_the_next_one_runs(self):
        c1 = self.commit('one')
        self.step(c1)
        self.note(1)
        self.write_report(c1)
        second = self.store / 'briefs/002-second.md'
        second.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        state = json.loads((self.store / 'pair.json').read_text())
        state['dispatch']['brief'] = str(second)
        state['pending'] = [str(self.brief)]
        (self.store / 'pair.json').write_text(json.dumps(state))
        self.assertNotIn('report_status', self.wait(4))
        (self.store / 'notes/001-first-n1.md').write_text(
            '# Note\n\nstatus: resolved\n'
        )
        self.assertIn(f'report: {self.report}', self.wait(0))

    def quiet_log(self, minutes=20):
        prog = self.store / 'progress/001-first.md'
        prog.parent.mkdir(exist_ok=True)
        prog.write_text('- started\n')
        old = time.time() - minutes * 60
        os.utime(prog, (old, old))

    def age(self, name, seconds):
        t = time.time() - seconds
        os.utime(self.cwd / name, (t, t))

    def test_a_recent_edit_is_editing_not_stale(self):
        self.quiet_log()
        (self.cwd / 'f.txt').write_text('changed')
        out = self.wait(4)
        self.assertRegex(
            out, r'progress: \+1 lines \(last 20m ago\)  editing: last change 0m ago'
        )
        self.assertNotIn('STALE', out)

    def test_old_files_and_no_command_is_stale(self):
        self.quiet_log()
        (self.cwd / 'f.txt').write_text('changed')
        self.age('f.txt', 3600)
        self.assertIn('STALE', self.wait(4))

    def test_a_recent_commit_counts_as_editing(self):
        self.quiet_log()
        self.commit('two')
        self.age('f.txt', 3600)
        self.assertIn('editing: last change', self.wait(4))

    @unittest.skipUnless(
        Path('/proc/self').exists(), 'background work is read from /proc, Linux only'
    )
    def test_a_running_command_wins_over_editing(self):
        self.quiet_log()
        (self.cwd / 'f.txt').write_text('changed')
        pane = json.loads((self.store / 'pair.json').read_text())['sidekick']['pane_id']
        proc = subprocess.Popen(  # bounded: killed by addCleanup
            ['sleep', '30'], cwd=self.cwd, env={**self.env, 'HERDR_PANE_ID': pane}
        )
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        time.sleep(1.1)
        out = self.wait(4)
        self.assertIn('running: sleep for 0m', out)
        self.assertNotIn('editing:', out)

    def test_deleted_renamed_and_oddly_named_files_do_not_break_checkin(self):
        (self.cwd / 'a b.txt').write_text('x')
        self.git('add', 'a b.txt')
        self.env['GIT_COMMITTER_DATE'] = '2020-01-01T00:00:00'
        self.git('commit', '-q', '-m', 'add')
        del self.env['GIT_COMMITTER_DATE']
        self.git('mv', 'a b.txt', 'c d.txt')
        (self.cwd / 'f.txt').unlink()
        self.age('c d.txt', 3600)
        self.quiet_log()
        self.assertIn('STALE', self.wait(4))
        (self.cwd / 'c d.txt').write_text('edit')
        self.assertIn('editing: last change', self.wait(4))

    def commit_file(self, name):
        (self.cwd / name).write_text(name)
        self.git('add', name)
        self.git('commit', '-q', '-m', name)
        return self.git('rev-parse', 'HEAD')

    def test_a_step_zero_rebase_does_not_pull_trunk_into_the_digest(self):
        self.commit_file('trunk1.txt')
        self.commit_file('trunk2.txt')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        out = self.wait(4)
        self.assertIn('touched: 0 files, 0 commits since dispatch', out)
        self.assertNotIn('trunk1.txt', out)
        self.assertIn('note: recorded base', out)
        self.commit_file('own.txt')
        out = self.wait(4)
        self.assertIn('touched: 1 files, 1 commits since dispatch\n  own.txt', out)
        self.assertNotIn('trunk', out)

    def test_without_a_trunk_ref_the_digest_counts_from_the_dispatch_head(self):
        self.commit_file('one.txt')
        self.commit_file('two.txt')
        out = self.wait(4)
        self.assertIn('touched: 2 files, 2 commits since dispatch', out)

    def scoped_brief(self, name, *entries):
        b = self.store / f'briefs/{name}.md'
        b.write_text(
            'playbook: investigation\nplan: none\ntimebox: 30\n\n## Scope\n\nmay write:\n'
            + ''.join(f'- {e}\n' for e in entries)
            + '\nmust not write:\n- x\n'
        )
        return b

    def test_a_scope_line_listing_several_paths_is_refused_at_dispatch_and_queue(self):
        b = self.scoped_brief(
            '002-second', 'src/a.py, src/b.py', 'docs/ — fine, with a comma in its note'
        )
        for cmd in ('dispatch', 'queue'):
            out = self.run_command(cmd, str(self.store), str(b), code=1)
            self.assertIn('Scope takes one path or glob per line', out)
            self.assertIn('- src/a.py, src/b.py', out)
            self.assertNotIn('docs/', out.split('split these', 1)[1])

    def test_an_and_between_two_paths_is_refused_but_prose_and_quoted_names_are_not(
        self,
    ):
        bad = self.scoped_brief(
            '002-second',
            'src/Showcase.tsx and src/Review.test.tsx — new',
            'a.ts and b.ts',
        )
        for cmd in ('dispatch', 'queue'):
            out = self.run_command(cmd, str(self.store), str(bad), code=1)
            self.assertIn('Scope takes one path or glob per line', out)
            self.assertIn('- src/Showcase.tsx and src/Review.test.tsx', out)
            self.assertIn('- a.ts and b.ts', out)
        ok = self.scoped_brief(
            '003-third',
            'README and docs',
            '`docs/this and that.md` — a quoted name with and',
            'README.md and docs',
        )
        out = self.run_command('queue', str(self.store), str(ok))
        self.assertNotIn('Scope takes one path', out)
        self.assertIn('queued ', out)

    def background(self, seconds='30'):
        """A process in the sidekick's pane, started after the dispatch, as a harness Monitor or shell would be."""
        # dispatch.at has whole seconds, and only a process started in a later
        # second counts as started since the dispatch (one in the same second
        # could be the agent a rotation just launched), so the dispatch moves
        # back two seconds rather than the test sleeping into the next one.
        path = self.store / 'pair.json'
        state = json.loads(path.read_text())
        at = datetime.fromisoformat(
            state['dispatch']['at'].replace('Z', '+00:00')
        ) - timedelta(seconds=2)
        state['dispatch']['at'] = at.strftime('%Y-%m-%dT%H:%M:%SZ')
        path.write_text(json.dumps(state))
        proc = subprocess.Popen(  # bounded: killed by addCleanup
            ['sleep', seconds],
            cwd=self.cwd,
            env={**self.env, 'HERDR_PANE_ID': state['sidekick']['pane_id']},
        )
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        return proc

    @unittest.skipUnless(
        Path('/proc/self').exists(), 'background work is read from /proc, Linux only'
    )
    def test_a_settle_is_not_believed_while_background_work_runs(self):
        (self.fake / 'agents/demo-sidekick').write_text('done pi\n')
        self.assertNotIn('check-in:', self.wait(4))
        self.background()
        out = self.wait(4)
        self.assertIn('check-in:', out)
        self.assertIn('running: sleep for 0m', out)
        self.assertIn('progress: none yet', out)

    @unittest.skipUnless(
        Path('/proc/self').exists(), 'background work is read from /proc, Linux only'
    )
    def test_the_digest_names_background_work_even_when_the_log_is_fresh(self):
        self.quiet_log(minutes=0)
        self.background()
        out = self.wait(4)
        self.assertEqual(out.count('running: sleep for 0m'), 1)
        self.assertNotIn('STALE', out)

    @unittest.skipUnless(
        Path('/proc/self').exists(), 'background work is read from /proc, Linux only'
    )
    def test_an_already_shown_reply_does_not_end_the_wait_while_background_work_runs(
        self,
    ):
        c1 = self.commit('one')
        self.step(c1)
        self.write_report(c1)
        self.assertIn('report_status: done', self.wait(0))
        (self.fake / 'agents/demo-sidekick').write_text('idle pi\n')
        out = self.wait(4)
        self.assertIn('send the next message', out)
        self.background()
        out = self.wait(4)
        self.assertNotIn('send the next message', out)
        self.assertIn('running: sleep for 0m', out)

    def test_a_ready_report_and_due_steps_still_win_over_background_work(self):
        c1 = self.commit('one')
        self.step(c1)
        self.background()
        self.assertIn('steps: 1 to review', self.wait(0))
        self.note(1, 'clear')
        self.write_report(c1)
        self.assertIn('report_status: done', self.wait(0))

    def test_quoted_paths_with_commas_or_spaces_stay_in_scope_in_the_digest(self):
        self.scoped_brief(
            '001-first',
            '`docs/a, b.toml` — note, with commas',
            'my dir/file one.txt — a path with spaces',
            'src/ — the tree',
        )
        for f in ('docs/a, b.toml', 'my dir/file one.txt', 'src/x.py', 'other.txt'):
            (self.cwd / f).parent.mkdir(parents=True, exist_ok=True)
            (self.cwd / f).write_text('x')
        out = self.wait(4)
        self.assertIn('outside scope: 1\n  other.txt', out)

    def test_a_double_star_directory_in_a_scope_entry_matches_zero_directories(self):
        self.scoped_brief('001-first', 'd/**/*.py', 'e/**/')
        for f in (
            'd/build.py',
            'd/a/b/deep.py',
            'e/x.txt',
            'f/build.py',
            'd/build.txt',
        ):
            (self.cwd / f).parent.mkdir(parents=True, exist_ok=True)
            (self.cwd / f).write_text('x')
        out = self.wait(4)
        self.assertEqual(
            sorted(
                line.strip()
                for line in out.split('outside scope:', 1)[1].splitlines()[1:]
                if line.startswith('  ')
            ),
            ['d/build.txt', 'f/build.py'],
        )

    def test_the_lessons_file_the_master_commits_is_never_outside_scope(self):
        self.assertEqual(self.outside('.agents/LESSONS.md', 'other.txt'), ['other.txt'])

    def switch_to_a_sibling_branch_after_dispatch(self):
        """Dispatch at the tip of b1, then work on b2, a sibling forked from the same parent whose own commit predates the dispatch."""
        self.git('switch', '-q', '-c', 'b1')
        self.commit_at('one.txt', '2025-12-31T23:00:00Z')
        dispatch_head = self.git('rev-parse', 'HEAD')
        self.git('switch', '-q', '-c', 'b2', 'HEAD~1')
        self.commit_at('two.txt', '2025-12-31T23:30:00Z')
        pair = self.store / 'pair.json'
        doc = json.loads(pair.read_text())
        doc['dispatch'].update({'head': dispatch_head, 'at': '2026-01-01T00:00:00Z'})
        pair.write_text(json.dumps(doc))
        self.git('switch', '-q', 'b1')
        self.git('switch', '-q', 'b2')

    def commit_at(self, name, when):
        (self.cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (self.cwd / name).write_text(name)
        self.git('add', name)
        subprocess.run(
            ['git', 'commit', '-q', '-m', name],
            cwd=self.cwd,
            env={**self.env, 'GIT_COMMITTER_DATE': when},
            check=True,
            capture_output=True,
            timeout=60,
        )

    def test_a_branch_switch_after_dispatch_counts_only_the_commits_made_since(self):
        self.scoped_brief('001-first', 'src/**')
        self.switch_to_a_sibling_branch_after_dispatch()
        self.commit_at('src/x.py', '2026-01-01T00:01:00Z')
        out = self.wait(4)
        self.assertNotIn('outside scope:', out)
        self.assertIn(
            "touched: 1 files, 1 commits since dispatch (HEAD left the dispatch head's history; counting commits made since dispatch)\n  src/x.py",
            out,
        )

    def test_a_file_committed_since_a_branch_switch_is_still_outside_scope(self):
        self.scoped_brief('001-first', 'src/**')
        self.switch_to_a_sibling_branch_after_dispatch()
        self.commit_at('other.txt', '2026-01-01T00:01:00Z')
        out = self.wait(4)
        self.assertIn('outside scope: 1\n  other.txt', out)
        self.assertNotIn('one.txt', out)
        self.assertNotIn('two.txt', out)

    def test_commits_rebased_with_an_equivalent_patch_are_not_counted_after_dispatch(
        self,
    ):
        self.scoped_brief('001-first', 'src/**')
        self.git('switch', '-q', '-c', 'b1')
        base = self.git('rev-parse', 'HEAD')
        self.commit_at('src/a.py', '2025-12-31T23:00:00Z')
        first = self.git('rev-parse', 'HEAD')
        self.commit_at('src/b.py', '2025-12-31T23:10:00Z')
        second = self.git('rev-parse', 'HEAD')
        pair = self.store / 'pair.json'
        doc = json.loads(pair.read_text())
        doc['dispatch'].update({'head': second, 'at': '2026-01-01T00:00:00Z'})
        pair.write_text(json.dumps(doc))
        # reword the ancestor: the descendant is rebased with the same patch, committed after dispatch
        self.git('switch', '-q', '-c', 'b2', base)
        self.git('cherry-pick', first)
        self.git('commit', '-q', '--amend', '-m', 'reworded')
        self.git('cherry-pick', second)
        self.commit_at('other.txt', '2026-01-01T00:01:00Z')
        out = self.wait(4)
        self.assertIn('outside scope: 1\n  other.txt', out)
        self.assertIn('touched: 1 files, 1 commits since dispatch', out)
        self.assertNotIn('src/a.py', out)
        self.assertNotIn('src/b.py', out)

    def steer(self, k, kind, effect, supersedes='none'):
        f = self.store / f'steers/001-first-s{k}.md'
        f.parent.mkdir(exist_ok=True)
        f.write_text(
            f'# Steer 001-s{k}: first\n\nbrief: {self.brief}\nsupersedes: {supersedes}\nkind: {kind}\nscope effect: {effect}\n'
        )
        return f

    def outside(self, *files):
        self.scoped_brief('001-first', 'src/**')
        for f in files:
            (self.cwd / f).parent.mkdir(parents=True, exist_ok=True)
            (self.cwd / f).write_text('x')
        out = self.wait(4)
        return (
            [
                line.strip()
                for line in out.split('outside scope:', 1)[1].splitlines()[1:]
                if line.startswith('  ')
            ]
            if 'outside scope:' in out
            else []
        )

    def test_a_file_a_steers_may_write_effect_allows_is_not_outside_scope(self):
        self.steer(1, 'scope', 'may write: docs/new.md \u2014 regenerated only')
        self.assertEqual(self.outside('docs/new.md', 'other.txt'), ['other.txt'])

    def test_only_the_quoted_paths_before_the_note_count_as_scope(self):
        self.steer(1, 'scope', 'may write "docs/a.md" \u2014 see "docs/b.md"')
        self.assertEqual(self.outside('docs/a.md', 'docs/b.md'), ['docs/b.md'])

    def test_a_note_with_quotes_after_an_unquoted_path_leaves_the_path_in_scope(self):
        self.steer(1, 'scope', 'may write: docs/new.md \u2014 keep "Title"')
        self.assertEqual(self.outside('docs/new.md', 'Title'), ['Title'])

    def test_a_quoted_list_of_paths_in_a_steer_all_count(self):
        self.steer(1, 'scope', 'may write "gen/**" and "`docs/two.md`"')
        self.assertEqual(
            self.outside('gen/a/b.json', 'docs/two.md', 'other.txt'), ['other.txt']
        )

    def test_a_withdrawn_steers_path_is_outside_scope_again(self):
        first = self.steer(1, 'scope', 'may write: docs/new.md')
        self.steer(2, 'withdraw', 'none', supersedes=f'steers/{first.name}')
        self.assertEqual(self.outside('docs/new.md'), ['docs/new.md'])

    def test_none_and_must_not_write_effects_allow_nothing(self):
        self.steer(1, 'info', 'none')
        self.steer(2, 'scope', 'must not write: docs/new.md')
        self.assertEqual(self.outside('docs/new.md'), ['docs/new.md'])

    def note_with_effect(self, k, effect, suffix='.md'):
        f = self.store / f'notes/001-first-n{k}{suffix}'
        f.parent.mkdir(exist_ok=True)
        f.write_text(
            f'# Note 001 n{k}\n\nunit: 001-first\nstatus: clear\nscope effect: {effect}\n\n## Blocking\n\n- none\n'
        )
        return f

    def test_a_published_notes_may_write_effect_is_not_outside_scope(self):
        self.note_with_effect(1, 'may write: docs/new.md')
        self.assertEqual(self.outside('docs/new.md', 'other.txt'), ['other.txt'])

    def test_a_published_notes_quoted_may_write_paths_all_count(self):
        self.note_with_effect(
            1, 'may write "gen/**" and "docs/two.md" \u2014 generated'
        )
        self.assertEqual(
            self.outside('gen/a/b.json', 'docs/two.md', 'other.txt'), ['other.txt']
        )

    def test_a_notes_none_effect_allows_nothing(self):
        self.note_with_effect(1, 'none')
        self.assertEqual(self.outside('docs/new.md'), ['docs/new.md'])

    def test_a_note_draft_effect_counts_only_once_published(self):
        self.note_with_effect(1, 'may write: docs/new.md', suffix='.md.draft')
        self.assertEqual(self.outside('docs/new.md'), ['docs/new.md'])

    def publish_note_draft(self, effect, code):
        draft = self.note_with_effect(1, effect, suffix='.md.draft')
        out = self.run_command('note', str(self.store), str(draft), code=code)
        return draft, out

    def test_note_publishes_a_draft_with_a_may_write_effect(self):
        draft, out = self.publish_note_draft('may write: docs/new.md', 0)
        self.assertIn('published', out)
        self.assertFalse(draft.exists())

    def test_note_publishes_a_draft_with_no_scope_effect_line(self):
        draft = self.store / 'notes/001-first-n1.md.draft'
        draft.parent.mkdir(exist_ok=True)
        draft.write_text('# Note\n\nstatus: clear\n\n## Blocking\n\n- none\n')
        self.run_command('note', str(self.store), str(draft))
        self.assertTrue(draft.with_suffix('').exists())

    def test_note_refuses_a_must_not_write_effect_and_publishes_nothing(self):
        draft, out = self.publish_note_draft('must not write: docs/new.md', 1)
        self.assertIn('scope effect must be none or "may write', out)
        self.assertTrue(draft.exists())
        self.assertFalse(draft.with_suffix('').exists())

    def test_note_refuses_a_malformed_scope_effect(self):
        draft, out = self.publish_note_draft('sometimes write docs', 1)
        self.assertIn('scope effect must be none or "may write', out)
        self.assertTrue(draft.exists())

    def test_a_double_star_glob_matches_a_top_level_file(self):
        (self.cwd / 'flake.nix').write_text('x')
        self.git('add', 'flake.nix')
        self.git('commit', '-q', '-m', 'flake')
        b = self.scoped_brief('002-second', '**/*.nix', '**/*.zig')
        out = self.run_command('queue', str(self.store), str(b))
        self.assertNotIn('"**/*.nix"', out)
        self.assertIn('warning: Scope entry "**/*.zig" matches no file', out)

    def test_an_entry_that_matches_nothing_warns_without_refusing(self):
        (self.cwd / 'services/x').mkdir(parents=True)
        (self.cwd / 'services/x/state.rs').write_text('x')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'tree')
        b = self.scoped_brief(
            '002-second',
            'services/x/state.rs',
            'state/first_window.rs',
            'services/x/new_file.rs',
            'services/x/*.rs',
            'nowhere/*.rs',
        )
        out = self.run_command('queue', str(self.store), str(b))
        self.assertIn(
            'warning: Scope entry "state/first_window.rs" matches no file or directory',
            out,
        )
        self.assertIn(
            'warning: Scope entry "nowhere/*.rs" matches no file or directory', out
        )
        self.assertEqual(out.count('warning:'), 2)

    def test_an_absolute_scope_entry_is_checked_as_it_is(self):
        # A8. The store sits outside the repo; its path in the Scope must not be read as a path under the repo root.
        (self.store / 'followups.md').write_text('x')
        b = self.scoped_brief(
            '002-second',
            f'{self.store}/followups.md',
            f'{self.store}/reports/',
            f'{self.store}/*.md',
            f'{self.store}/new.md',
            f'{self.store}/nodir/new.md',
            f'{self.store}/nodir/*.md',
            '/nonexistent-root/x.md',
        )
        out = self.run_command('queue', str(self.store), str(b))
        warned = [line for line in out.splitlines() if line.startswith('warning:')]
        self.assertEqual(len(warned), 3, out)
        for entry in (
            f'{self.store}/nodir/new.md',
            f'{self.store}/nodir/*.md',
            '/nonexistent-root/x.md',
        ):
            self.assertTrue(
                any(
                    f'Scope entry "{entry}" matches no file or directory' in line
                    for line in warned
                ),
                (entry, out),
            )

    def test_a_future_mtime_does_not_keep_it_active(self):
        self.quiet_log()
        (self.cwd / 'f.txt').write_text('changed')
        self.age('f.txt', -7200)
        self.assertIn('STALE', self.wait(4))

    def test_partial_blocked_and_old_style_reports_are_unaffected(self):
        c1 = self.commit('one')
        self.step(c1)
        self.note(1)
        for status in ('partial', 'blocked', 'failed'):
            self.write_report(c1, status)
            self.assertIn(f'report_status: {status}', self.wait(0))
            state = json.loads((self.store / 'pair.json').read_text())
            state['sent'].pop('seen', None)
            state['pending'] = [str(self.brief)]
            (self.store / 'pair.json').write_text(json.dumps(state))
        (self.store / 'notes/001-first-n1.md').unlink()
        (self.store / 'steps/001-first.tsv').unlink()
        self.write_report('abc123')
        self.assertIn('report_status: done', self.wait(0))


class PiSidekickTests(unittest.TestCase):
    """Pi and Prime sidekicks, preflight, rotation, and provider failover."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.fake = self.path / 'fake'
        self.fake.mkdir()
        repo = self.path / 'repo'
        repo.mkdir()
        self.cwd = repo
        self.env = {
            **inherited_env(),
            'FAKE': str(self.fake),
            'HERDR_SOCKET_PATH': str(self.fake / 'herdr.sock'),
            'PAIR_FILE_POLL_MS': '200',
            'PAIR_SETTLE_POLL_S': '0.2',
            'PAIR_STOP_POLL_S': '0.2',
            'PATH': f'{here / "bin"}:{os.environ["PATH"]}',
            'HOME': str(self.path / 'home'),
            'XDG_STATE_HOME': str(self.path / 'state'),
            'HERDR_ENV': '1',
            'HERDR_PANE_ID': 'p0',
            'PAIR_SUBMIT_CHECK_S': '0',
            'PAIR_SETTLE_HOLD': '0',
            'PAIR_PREFLIGHT_RETRY_S': '0',
        }
        self.env.pop('CLAUDE_CODE_SESSION_ID', None)
        watch_jq(self, self.env)
        self.script = skills / 'pstack-pair/scripts/pair.sh'
        self.store = self.path / 'state/pstack/pair/demo'
        self.run_command('init', 'demo')
        hook = self.fake / 'hook'
        hook.write_text(f"""#!/usr/bin/env bash
case "$2" in
Load*) printf 'status: done\\n' >'{self.store}/reports/000-ready.md' ;;
esac
""")
        hook.chmod(0o755)

    def run_command(self, *args, code=0):
        result = subprocess.run(
            [self.script, *args],
            cwd=self.cwd,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def state(self):
        return json.loads((self.store / 'pair.json').read_text())

    def spawn_pi(self, *fallback, code=0):
        return self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'pi',
            '--permission',
            'auto',
            *fallback,
            '--',
            '--model',
            'devin/swe-2',
            '--thinking',
            'high',
            code=code,
        )

    def dispatch(self):
        brief = self.store / 'briefs/001-first.md'
        brief.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        return brief, self.run_command(
            'dispatch', str(self.store), str(brief), '--timeout', '1', code=4
        )

    def spawn_prime(self, *fallback, code=0):
        return self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'prime-agent',
            '--permission',
            'auto',
            *fallback,
            '--',
            '--model',
            'devin/swe-2',
            '--thinking',
            'high',
            '--daemon-socket',
            '/tmp/owned-prime.sock',
            code=code,
        )

    def prime_calls(self, command):
        return [
            json.loads(line)
            for line in (self.fake / 'prime.log').read_text().splitlines()
            if json.loads(line)[0] == command
        ]

    def complete_prime(self, status='done'):
        brief, _ = self.dispatch()
        report = self.store / 'reports' / brief.name
        report.write_text(f'status: {status}\nhead: abc123\n')
        self.run_command('finish', str(self.store), str(report))
        return report

    def test_prime_launch_uses_native_flags_and_records_exact_session(self):
        self.spawn_prime()
        role = self.state()['sidekick']
        self.assertEqual(role['kind'], 'prime-agent')
        self.assertEqual(
            role['start_args'],
            [
                '--model',
                'devin/swe-2',
                '--thinking',
                'high',
                '--daemon-socket',
                '/tmp/owned-prime.sock',
            ],
        )
        self.assertTrue(Path(role['session']['value']).is_file())
        preflight = json.loads((self.fake / 'prime.log').read_text().splitlines()[0])
        self.assertIn('--no-session', preflight)
        self.assertIn('--no-prompt-templates', preflight)
        self.assertNotEqual(preflight[preflight.index('--cwd') + 1], str(self.cwd))
        self.assertNotIn('--approve', preflight)

    def test_prime_failed_preflight_uses_fallback_or_starts_nothing(self):
        (self.fake / 'prime-fail').write_text('Error: capacity issues\n')
        self.spawn_prime(code=2)
        self.assertFalse((self.fake / 'prime-sessions.json').exists())
        self.spawn_prime('--fallback', 'devin')
        self.assertEqual(self.state()['sidekick']['kind'], 'devin')
        self.assertIn(
            'preflight: prime-agent 0.10.0',
            self.state()['sidekick']['failovers'][0]['reason'],
        )

    def test_prime_preflight_retries_once(self):
        (self.fake / 'prime-fail-once').touch()
        self.spawn_prime('--fallback', 'devin')
        self.assertEqual(self.state()['sidekick']['kind'], 'prime-agent')
        self.assertNotIn('failovers', self.state()['sidekick'])

    def test_prime_trio_roles_have_distinct_owned_sessions(self):
        self.script = skills / 'pstack-trio/scripts/pair.sh'
        self.store = self.path / 'state/pstack/trio/prime'
        self.run_command('init', 'prime')
        (self.fake / 'hook').write_text(f"""#!/usr/bin/env bash
case "$2" in
Load*)
  printf 'status: done\\n' >'{self.store}/reports/000-ready.md'
  printf 'status: answered\\n' >'{self.store}/advice/000-ready.md'
  ;;
esac
""")
        self.run_command(
            'spawn',
            str(self.store),
            '--sidekick',
            'prime-agent',
            '--consultant',
            'prime-agent',
            '--',
            '--model',
            'mock/smoke',
        )
        state = self.state()
        self.assertNotEqual(
            state['sidekick']['session'], state['consultant']['session']
        )
        self.assertEqual(state['sidekick']['kind'], 'prime-agent')
        self.assertEqual(state['consultant']['kind'], 'prime-agent')
        self.assertEqual(len(self.prime_calls('--fake-start')), 2)

    def test_prime_rotation_stops_only_owned_session_and_preserves_queue_and_transcript(
        self,
    ):
        self.spawn_prime()
        before = self.state()['sidekick']
        sessions_file = self.fake / 'prime-sessions.json'
        sessions = json.loads(sessions_file.read_text())
        other = {
            'activeSessionId': 'unrelated',
            'sessionId': 'other',
            'sessionFile': '/tmp/other.jsonl',
            'name': 'human',
        }
        sessions_file.write_text(json.dumps(sessions + [other]))
        self.complete_prime()
        queued = self.store / 'briefs/002-next.md'
        queued.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        (self.fake / 'agents/demo-sidekick').write_text('working prime-agent\n')
        self.run_command('queue', str(self.store), str(queued))
        (self.fake / 'agents/demo-sidekick').write_text('idle prime-agent\n')
        self.run_command('next', str(self.store), code=5)
        self.run_command('rotate', str(self.store))
        after = self.state()['sidekick']
        self.assertEqual(after['generation'], 2)
        self.assertEqual(after['start_args'], before['start_args'])
        self.assertNotEqual(after['session'], before['session'])
        self.assertTrue(Path(before['session']['value']).exists())
        self.assertTrue((self.store / 'queue').exists())
        self.assertEqual(
            self.prime_calls('stop'),
            [['stop', 'live-1', '--json', '--socket', '/tmp/owned-prime.sock']],
        )
        self.assertIn(other, json.loads(sessions_file.read_text()))
        self.run_command(
            'dispatch', str(self.store), str(queued), '--timeout', '1', code=4
        )

    def test_prime_partial_report_keeps_its_session(self):
        self.spawn_prime()
        before = self.state()['sidekick']['session']
        self.complete_prime('partial')
        self.run_command('rotate', str(self.store), code=5)
        self.assertEqual(self.state()['sidekick']['session'], before)
        self.assertEqual(self.prime_calls('stop'), [])

    def test_prime_detached_client_still_has_its_owned_worker_stopped(self):
        self.spawn_prime()
        self.complete_prime()
        (self.fake / 'agents/demo-sidekick').unlink()
        self.run_command('rotate', str(self.store))
        self.assertEqual(self.prime_calls('stop')[0][1], 'live-1')
        self.assertEqual(self.state()['sidekick']['generation'], 2)

    def test_prime_failed_stop_starts_no_replacement(self):
        self.spawn_prime('--fallback', 'devin')
        (self.fake / 'prime-stop-fail').touch()
        (self.fake / 'agents/demo-sidekick').write_text('blocked prime-agent\n')
        self.run_command(
            'failover', str(self.store), '--reason', 'provider failed', code=5
        )
        self.assertEqual(len(self.prime_calls('--fake-start')), 1)
        self.assertEqual(self.state()['sidekick']['kind'], 'prime-agent')
        self.assertNotIn('--kind devin', (self.fake / 'calls.log').read_text())

    def test_prime_ambiguous_session_reference_stops_nothing(self):
        self.spawn_prime('--fallback', 'devin')
        path = self.fake / 'prime-sessions.json'
        sessions = json.loads(path.read_text())
        sessions.append({**sessions[0], 'activeSessionId': 'duplicate'})
        path.write_text(json.dumps(sessions))
        self.run_command(
            'failover', str(self.store), '--reason', 'provider failed', code=5
        )
        self.assertEqual(self.prime_calls('stop'), [])

    def test_prime_live_client_without_a_matching_worker_starts_nothing(self):
        self.spawn_prime('--fallback', 'devin')
        (self.fake / 'prime-sessions.json').write_text('[]')
        self.run_command(
            'failover', str(self.store), '--reason', 'daemon mismatch', code=5
        )
        self.assertEqual(self.prime_calls('stop'), [])
        self.assertNotIn(
            'agent prompt demo-sidekick /quit', (self.fake / 'calls.log').read_text()
        )
        self.assertEqual(self.state()['sidekick']['kind'], 'prime-agent')

    def test_prime_relative_daemon_socket_uses_launch_directory(self):
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'prime-agent',
            '--',
            '--daemon-socket',
            'daemon.sock',
        )
        self.complete_prime()
        self.run_command('rotate', str(self.store))
        self.assertEqual(
            self.prime_calls('stop')[0][-2:],
            ['--socket', str(self.cwd / 'daemon.sock')],
        )

    def test_prime_working_steer_uses_exact_daemon_session_without_escape(self):
        self.spawn_prime()
        self.dispatch()
        steer = self.store / 'steers/001-first-s1.md'
        steer.write_text(
            'scope effect: none\n\n## Direction\n\nCorrect the acceptance criteria.\n'
        )
        (self.fake / 'agents/demo-sidekick').write_text('working prime-agent\n')
        self.run_command('steer', str(self.store), str(steer))
        send = self.prime_calls('send')
        self.assertEqual(send[0][:3], ['send', '--json', 'live-1'])
        self.assertEqual(send[0][-2:], ['--socket', '/tmp/owned-prime.sock'])
        self.assertNotIn(
            'send-keys demo-sidekick esc', (self.fake / 'calls.log').read_text()
        )

    def test_prime_blocked_provider_error_is_read_from_owned_transcript(self):
        self.spawn_prime('--fallback', 'devin')
        self.dispatch()
        path = Path(self.state()['sidekick']['session']['value'])
        with path.open('a') as log:
            log.write(
                json.dumps(
                    {
                        'type': 'message',
                        'message': {
                            'role': 'assistant',
                            'stopReason': 'error',
                            'errorMessage': 'Error: capacity issues',
                        },
                    }
                )
                + '\n'
            )
        (self.fake / 'agents/demo-sidekick').write_text('blocked prime-agent\n')
        out = self.run_command('wait', str(self.store), '--timeout', '1', code=3)
        self.assertIn('capacity issues', out)
        self.assertIn('failover', out)
        self.run_command('failover', str(self.store), '--reason', 'capacity issues')
        self.assertEqual(self.state()['sidekick']['kind'], 'devin')
        self.assertEqual(self.prime_calls('stop')[0][1], 'live-1')

    def test_pi_starts_with_approve_after_a_clean_preflight(self):
        self.spawn_pi()
        state = self.state()
        self.assertEqual(state['sidekick']['kind'], 'pi')
        self.assertEqual(
            state['sidekick']['start_args'],
            ['--approve', '--model', 'devin/swe-2', '--thinking', 'high'],
        )
        self.assertNotIn('failovers', state['sidekick'])
        preflight = (self.fake / 'pi.log').read_text().split('\n')[0]
        self.assertEqual(
            preflight,
            '--no-session --no-approve --no-context-files --no-skills -p '
            '--model devin/swe-2 --thinking high Reply with exactly: OK',
        )

    def test_failed_preflight_starts_the_fallback_with_its_own_args(self):
        (self.fake / 'pi-fail').write_text(
            'Error: capacity issues with this serving model\n'
        )
        out = self.spawn_pi(
            '--fallback',
            'devin',
            '--fallback-arg',
            '--model',
            '--fallback-arg',
            'swe-2-high',
        )
        self.assertIn('failover: pi devin/swe-2 -> devin swe-2-high', out)
        sidekick = self.state()['sidekick']
        self.assertEqual(sidekick['kind'], 'devin')
        self.assertEqual(
            sidekick['start_args'],
            [
                '--permission-mode',
                'dangerous',
                '--respect-workspace-trust',
                'false',
                '--model',
                'swe-2-high',
            ],
        )
        self.assertEqual(sidekick['failovers'][0]['from'], 'pi devin/swe-2')
        self.assertEqual(sidekick['failovers'][0]['to'], 'devin swe-2-high')
        self.assertIn('capacity issues', sidekick['failovers'][0]['reason'])
        self.assertIn('preflight: pi 1.0.2 at ', sidekick['failovers'][0]['reason'])
        self.assertIn(', twice: exit 1 ', sidekick['failovers'][0]['reason'])

    def test_one_failed_preflight_is_retried_before_a_failover(self):
        (self.fake / 'pi-fail-once').touch()
        self.spawn_pi('--fallback', 'devin')
        self.assertEqual(self.state()['sidekick']['kind'], 'pi')
        self.assertNotIn('failovers', self.state()['sidekick'])

    def test_done_report_without_its_head_is_refused_in_the_same_turn(self):
        self.spawn_pi()
        brief, _ = self.dispatch()
        report = self.store / 'reports' / brief.name
        report.write_text('# Report\n\nstatus: done\n')
        out = self.run_command('finish', str(self.store), str(report), code=1)
        self.assertIn("needs the report template's header, with head:", out)
        report.write_text('# Report\n\nstatus: done\nhead: abc123\n')
        self.run_command('finish', str(self.store), str(report))

    def spawn_muse(self, *fallback, code=0):
        return self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'muse',
            '--permission',
            'auto',
            *fallback,
            '--',
            '--model',
            'muse-wonder-full',
            '--reasoning-effort',
            'max',
            code=code,
        )

    def test_muse_starts_trusted_without_approvals_after_a_clean_preflight(self):
        self.spawn_muse()
        sidekick = self.state()['sidekick']
        self.assertEqual(sidekick['kind'], 'muse')
        self.assertEqual(
            sidekick['start_args'],
            [
                '--approval-mode',
                'never',
                '--disable-sandbox',
                '--trust-workspace',
                '--model',
                'muse-wonder-full',
                '--reasoning-effort',
                'max',
            ],
        )
        self.assertEqual(
            (self.fake / 'muse.log').read_text().splitlines()[0],
            'exec --model muse-wonder-full Reply with exactly: OK',
        )

    def test_a_muse_account_out_of_usage_fails_over_at_spawn(self):
        (self.fake / 'muse-fail').write_text(
            'Usage limit reached. Upgrade for increased limits, or wait for usage to reset at 18:00.\n'
        )
        out = self.spawn_muse(
            '--fallback',
            'codex',
            '--fallback-arg',
            '--model',
            '--fallback-arg',
            'gpt-6.1-sol',
        )
        self.assertIn('failover: muse muse-wonder-full -> codex gpt-6.1-sol', out)
        sidekick = self.state()['sidekick']
        self.assertEqual(sidekick['kind'], 'codex')
        self.assertIn('Usage limit reached', sidekick['failovers'][0]['reason'])

    def test_native_muse_safety_flags_win_over_the_translation(self):
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'muse',
            '--permission',
            'auto',
            '--',
            '--yolo',
            '--model',
            'muse-spark-1.3',
        )
        self.assertEqual(
            self.state()['sidekick']['start_args'],
            ['--yolo', '--model', 'muse-spark-1.3'],
        )

    def test_amp_starts_with_its_own_arguments_and_only_a_plan_mode_goes_untranslated(
        self,
    ):
        # Amp asks before no tool, so any mode but plan needs no flag; it has no read-only flag for plan.
        for permission, recorded, warned in (
            ('bypassPermissions', 'bypassPermissions', False),
            ('auto', 'auto', False),
            ('plan', 'untranslated', True),
        ):
            with self.subTest(permission):
                out = self.run_command(
                    'spawn',
                    str(self.store),
                    '--kind',
                    'amp',
                    '--permission',
                    permission,
                    '--',
                    '--model',
                    'anthropic/claude-opus-5-5',
                )
                sidekick = self.state()['sidekick']
                self.assertEqual(
                    (sidekick['kind'], sidekick['start_args']),
                    ('amp', ['--model', 'anthropic/claude-opus-5-5']),
                )
                self.assertEqual(sidekick['permission_mode'], recorded)
                self.assertEqual(
                    'no permission translation for kind amp' in out, warned
                )
                # The agent leaves, so the next spawn starts it again.
                (self.fake / 'agents/demo-sidekick').unlink()
        # Each start first asked Amp for an answer with the role's model; -x comes last, as Amp reads the message right after it.
        self.assertEqual(
            (self.fake / 'amp.log').read_text().splitlines(),
            ['--model anthropic/claude-opus-5-5 -x Reply with exactly: OK'] * 3,
        )

    def test_an_amp_that_cannot_answer_fails_over_at_spawn(self):
        (self.fake / 'amp-fail').write_text('Error: Unknown model provider: nope\n')
        out = self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'amp',
            '--fallback',
            'codex',
            '--',
            '--model',
            'nope/nope',
        )
        self.assertIn('failover: amp nope/nope -> codex', out)
        sidekick = self.state()['sidekick']
        self.assertEqual(sidekick['kind'], 'codex')
        self.assertIn('Unknown model provider', sidekick['failovers'][0]['reason'])

    def test_failed_preflight_without_fallback_starts_nothing(self):
        (self.fake / 'pi-fail').write_text('No API key found for devin.\n')
        self.spawn_pi(code=2)
        self.assertFalse((self.fake / 'agents/demo-sidekick').exists())

    def test_bootstrap_left_typed_by_a_first_run_screen_is_submitted(self):
        (self.fake / 'stall').touch()
        out = self.spawn_pi()
        self.assertIn('prompt looked stalled', out)
        self.assertIn(
            'send-keys demo-sidekick enter', (self.fake / 'calls.log').read_text()
        )
        self.assertFalse(self.state()['sidekick']['bootstrap_pending'])

    def bootstrap_prompts(self):
        return [
            line
            for line in (self.fake / 'calls.log').read_text().splitlines()
            if line.startswith('agent prompt demo-sidekick Load the')
        ]

    def test_a_swallowed_bootstrap_is_sent_once_more_to_an_idle_agent(self):
        (self.fake / 'prompt-drop').write_text('')
        out = self.spawn_pi()
        self.assertIn('prompt looked stalled', out)
        self.assertEqual(len(self.bootstrap_prompts()), 2)
        self.assertNotIn(
            'send-keys demo-sidekick enter', (self.fake / 'calls.log').read_text()
        )
        self.assertFalse(self.state()['sidekick']['bootstrap_pending'])

    def test_a_typed_bootstrap_gets_an_enter_and_no_second_prompt(self):
        (self.fake / 'stall').touch()
        self.spawn_pi()
        self.assertEqual(len(self.bootstrap_prompts()), 1)
        self.assertIn(
            'send-keys demo-sidekick enter', (self.fake / 'calls.log').read_text()
        )

    def test_a_blocked_agent_gets_no_keys_and_no_resend(self):
        (self.fake / 'prompt-drop').write_text('blocked')
        out = self.spawn_pi(code=3)
        self.assertIn(
            'is blocked on a dialog that needs the human; no keys were sent', out
        )
        self.assertEqual(len(self.bootstrap_prompts()), 1)
        self.assertNotIn('send-keys', (self.fake / 'calls.log').read_text())

    def once(self, subcommand, script):
        """Run `script` at the fake herdr's next `agent <subcommand>` call."""
        f = self.fake / 'once' / subcommand
        f.parent.mkdir(exist_ok=True)
        f.write_text(f'#!/usr/bin/env bash\n{script}\n')
        f.chmod(0o755)

    def test_a_ready_file_that_lands_between_the_stall_and_the_recheck_is_not_resent(
        self,
    ):
        (self.fake / 'prompt-drop').write_text('')
        # The agent answers late: the ready file appears after the stall, at the
        # pane read that looks for a typed prompt, before the recheck.
        self.once(
            'read', f'printf "status: done\\n" >{self.store}/reports/000-ready.md'
        )
        out = self.spawn_pi()
        self.assertEqual(len(self.bootstrap_prompts()), 1)
        self.assertIn('ready:', out)

    def test_a_generation_change_before_the_recheck_stops_the_recovery(self):
        (self.fake / 'prompt-drop').write_text('')
        self.env = {**self.env, 'PAIR_BOOTSTRAP_WAIT_MS': '1000'}
        # Another spawn takes the role after the stall, before the recheck.
        self.once(
            'read',
            f'python3 -c \'import json,sys; d=json.load(open(sys.argv[1])); d["sidekick"]["generation"]+=1; json.dump(d,open(sys.argv[2],"w"),indent=2)\''
            f' {self.store}/pair.json {self.store}/pair.json.new'
            f' && mv {self.store}/pair.json.new {self.store}/pair.json',
        )
        self.spawn_pi(code=3)
        self.assertEqual(len(self.bootstrap_prompts()), 1)
        self.assertNotIn('send-keys', (self.fake / 'calls.log').read_text())

    def test_done_brief_gets_a_fresh_pi_session_and_keeps_the_queue(self):
        self.spawn_pi()
        args = self.state()['sidekick']['start_args']
        brief, _ = self.dispatch()
        report = self.store / 'reports' / brief.name
        report.write_text('status: done\nhead: abc123\n')
        queued = self.store / 'briefs/002-next.md'
        queued.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        (self.fake / 'agents/demo-sidekick').write_text('working pi\n')
        self.run_command('queue', str(self.store), str(queued))
        (self.fake / 'agents/demo-sidekick').write_text('idle pi\n')
        out = self.run_command('finish', str(self.store), str(report))
        self.assertIn('rotation: required before the next task', out)
        self.run_command('next', str(self.store), code=5)
        out = self.run_command(
            'dispatch', str(self.store), str(queued), '--timeout', '1', code=4
        )
        self.assertIn(
            'rotated: the pi sidekick starts this brief in a fresh session', out
        )
        self.assertIn(
            'agent prompt demo-sidekick /quit', (self.fake / 'calls.log').read_text()
        )
        sidekick = self.state()['sidekick']
        self.assertEqual(
            (sidekick['kind'], sidekick['generation'], sidekick['start_args']),
            ('pi', 2, args),
        )
        self.assertFalse(sidekick['rotation_required'])
        self.assertFalse((self.store / 'queue').exists())

    def test_pi_refuses_session_resume_args(self):
        out = self.run_command(
            'spawn', str(self.store), '--kind', 'pi', '--', '--continue', code=5
        )
        self.assertIn('pi task sessions start fresh', out)

    def test_tab_placement_gives_the_sidekick_its_own_tab(self):
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'pi',
            '--tab',
            '--',
            '--model',
            'devin/swe-2',
        )
        calls = (self.fake / 'calls.log').read_text()
        self.assertRegex(
            calls,
            r'tab create --workspace p0 --cwd \S+ --label demo-sidekick --no-focus',
        )
        self.assertNotIn('pane split', calls)
        state = self.state()
        self.assertEqual(
            (state['placement'], state['sidekick']['pane_id'][:1]), ('tab', 't')
        )
        self.assertIn(
            f'take the sidekick role (generation 1, pane {state["sidekick"]["pane_id"]})',
            calls,
        )

    def test_placement_defaults_from_the_environment_and_split_overrides(self):
        self.env['PSTACK_PLACEMENT'] = 'tab'
        self.spawn_pi()
        self.assertEqual(self.state()['placement'], 'tab')
        (self.fake / 'agents/demo-sidekick').unlink()
        self.run_command(
            'spawn',
            str(self.store),
            '--kind',
            'pi',
            '--split',
            '--',
            '--model',
            'devin/swe-2',
        )
        self.assertEqual(self.state()['placement'], 'split')

    def test_init_names_a_stale_pane_and_takes_pane(self):
        self.env['HERDR_PANE_ID'] = 'gone7'
        out = self.run_command('init', 'other', code=2)
        self.assertIn('pane gone7 is not a live Herdr pane', out)
        self.assertIn('--pane ID', out)
        self.run_command('init', 'other', '--pane', 'p0')
        master = json.loads(
            (self.path / 'state/pstack/pair/other/pair.json').read_text()
        )['master']
        self.assertEqual(master['pane_id'], 'p0')

    def test_prompts_typed_but_reported_sent_are_submitted(self):
        (self.fake / 'typed-ok').touch()
        self.spawn_pi()
        self.assertFalse(self.state()['sidekick']['bootstrap_pending'])
        (self.fake / 'typed-ok').touch()
        self.dispatch()
        calls = (self.fake / 'calls.log').read_text()
        self.assertEqual(calls.count('send-keys demo-sidekick enter'), 2)

    def test_send_only_returns_once_the_brief_is_delivered(self):
        self.spawn_pi()
        brief = self.store / 'briefs/001-first.md'
        brief.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        out = self.run_command('dispatch', str(self.store), str(brief), '--send-only')
        self.assertIn(f'sent: BRIEF {brief}', out)
        self.assertEqual(self.state()['dispatch']['brief'], str(brief))

    def test_a_term_during_delivery_cannot_cut_it_short(self):
        self.spawn_pi()
        brief = self.store / 'briefs/001-first.md'
        brief.write_text('playbook: investigation\nplan: none\ntimebox: 30\n')
        # the fake herdr's `agent prompt` runs this hook first, from inside the delivery; herdr's parent (ps's ppid of it) is the dispatch
        (self.fake / 'once').mkdir()
        hook = self.fake / 'once/prompt'
        hook.write_text('#!/bin/sh\nkill -TERM "$(ps -o ppid= -p $PPID | tr -d " ")"\n')
        hook.chmod(0o755)
        proc = subprocess.run(
            [str(self.script), 'dispatch', str(self.store), str(brief), '--send-only'],
            cwd=self.cwd,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertTrue(
            (self.fake / 'once/prompt.ran').exists(), 'the TERM was never sent'
        )
        # What matters is that the TERM did not stop the delivery.
        self.assertIn(f'sent: BRIEF {brief}', proc.stdout, proc.stderr)
        self.assertIn(
            f'agent prompt demo-sidekick pstack-pair BRIEF {brief}',
            (self.fake / 'calls.log').read_text(),
        )

    def test_live_pi_skips_the_preflight(self):
        self.spawn_pi()
        (self.fake / 'pi.log').unlink()
        self.spawn_pi()
        self.assertFalse((self.fake / 'pi.log').exists())

    def test_failover_swaps_kind_in_the_same_pane_once(self):
        self.spawn_pi('--fallback', 'devin')
        pane = self.state()['sidekick']['pane_id']
        brief, _ = self.dispatch()
        out = self.run_command(
            'failover', str(self.store), '--reason', 'provider-error'
        )
        self.assertIn(
            'agent prompt demo-sidekick /quit', (self.fake / 'calls.log').read_text()
        )
        sidekick = self.state()['sidekick']
        self.assertEqual(
            (sidekick['kind'], sidekick['pane_id'], sidekick['generation']),
            ('devin', pane, 2),
        )
        self.assertEqual(sidekick['failovers'][-1]['reason'], 'provider-error')
        self.assertIn(f'next: re-dispatch {brief}', out)
        self.assertIn(
            'failovers: 1 (pi devin/swe-2:devin)',
            self.run_command('metrics', str(self.store)),
        )
        self.run_command('failover', str(self.store), code=5)

    def test_failover_needs_a_fallback_and_force_for_a_working_sidekick(self):
        self.spawn_pi()
        self.run_command('failover', str(self.store), code=5)
        (self.fake / 'agents/demo-sidekick').unlink()
        self.spawn_pi('--fallback', 'devin')
        (self.fake / 'agents/demo-sidekick').write_text('working pi\n')
        self.run_command('failover', str(self.store), code=5)
        self.run_command('failover', str(self.store), '--force')
        self.assertIn(
            'send-keys demo-sidekick esc', (self.fake / 'calls.log').read_text()
        )
        self.assertEqual(self.state()['sidekick']['kind'], 'devin')

    def test_missing_report_names_a_provider_error_and_the_failover(self):
        self.spawn_pi('--fallback', 'devin')
        screen = self.fake / 'screen'
        screen.mkdir()
        (screen / 'demo-sidekick').write_text(
            'Error: We are currently experiencing capacity issues with this serving model.\n'
        )
        _, out = self.dispatch()
        self.assertIn('report: missing', out)
        self.assertIn(
            'provider_error: Error: We are currently experiencing capacity issues', out
        )
        self.assertIn(f'pair.sh failover {self.store} --reason provider-error', out)

    def test_missing_report_without_provider_error_says_nothing_extra(self):
        self.spawn_pi('--fallback', 'devin')
        _, out = self.dispatch()
        self.assertIn('report: missing', out)
        self.assertNotIn('provider_error', out)


# The usage text each entry script printed at the commit that ported it (f102e8a), byte for byte.
HELP = {
    'pair': """usage: pair.sh <command> [args]

  init <slug> [--store DIR]                 create or re-register the pair store; prints its path
  spawn <store> --kind KIND [--fallback KIND [--fallback-arg ARG]...] [--tab | --split] [--permission MODE|none] [--direction right|down] [--pane ID] [--timeout MS] [-- agent-args...]
                                            split from the master pane, start and bootstrap the sidekick;
                                            Devin defaults to bypass, other kinds inherit the master's mode;
                                            a pi or Prime sidekick first proves its model answers; on failure the
                                            --fallback kind starts instead; --tab gives the sidekick its own tab
                                            instead of a split (PSTACK_PLACEMENT=tab sets the default)
  rotate <store>                            exit an idle sidekick after a done brief, respawn with recorded
                                            arguments, and bootstrap a fresh session; preserve the queue and history
  failover <store> [--reason TEXT] [--force]
                                            replace a failing sidekick with its recorded fallback in the same pane;
                                            the fallback picks up from the store, and the run stays on it
  permission                                print the master's detected permission mode
  new-plan <store> <slug>                   create plans/NNN-<slug>.md from the template; prints its path
  discuss <store> <plan-path> [--timeout MS]
                                            send PLAN to the sidekick and wait for its agree/object response
  new-brief <store> <slug>                  create briefs/NNN-<slug>.md from the template; prints its path
  dispatch <store> <brief-path> [--timeout MS | --every MIN] [--send-only]
                                            send BRIEF to the sidekick (a due rotation runs first, up to a minute plus
                                            the READY wait, even with --send-only) and wait for it to settle;
                                            implementation playbooks require an agreed plan
  wait <store> [--timeout MS | --every MIN] wait for the report of the unit the sidekick is on; prints its path
                                            (and any queued or now-running brief), or a check-in digest when the
                                            interval passes first
  queue <store> <brief-path> [--replace]    hold the next brief for a working sidekick; it waits for the master's
                                            dispatch, which rotates a due sidekick first. One slot. queue <store> --clear empties it
  step <store> <sha> <summary> [--resolves n1,n2 | 001-n1]
                                            sidekick: record a committed step of the running brief and go on;
                                            the master's wait picks it up for review
  notes <store>                             sidekick, at each step boundary: print blocking review notes still open
  new-note <store> <NNN>                    create the draft note reviewing unit NNN's steps since the last note
  note <store> <note-draft-path>            publish a filled note to the sidekick; its follow-ups go to followups.md
  finish <store> <report-path>              sidekick, after writing any report: notify the master, then print
                                            the REPORT line; a done brief requires rotation
  next <store>                              sidekick: refused for every kind (exit 5); the master dispatches the queued brief to a fresh session
  progress <store> <text>                   sidekick: append one timestamped line to the running brief's progress log
  new-steer <store> <NNN> [--supersedes STEER | --force]
                                            create steers/NNN-<slug>-s<k>.md; prints its path. --supersedes answers
                                            an objection; two fresh steers per brief
  steer <store> <steer-path> [--interrupt] [--force] [--timeout MS | --every MIN]
                                            send STEER: to a working sidekick, return at once (its harness hands it
                                            over between tool calls; --interrupt cancels the running one first);
                                            to one paused on an objection, wait for it to settle
  report <store> [NNN]                      print the latest (or NNN) report path
  notify <store> <report-path>              sidekick -> master: prompt the master if it is idle
  stop <store> [--timeout MS]               send STOP; the sidekick pauses safely and reports
  scratch <store> <id> [--at SHA] [--remove]
                                            a throwaway worktree under <store>/scratch/<id>: at HEAD with the live
                                            diff applied, or exactly at SHA to recheck a unit while the sidekick works
  pause <store> [--reason TEXT]             pause at the next safe point: the sidekick stops at its next step or
                                            progress boundary; dispatch, queue, discuss, consult, answer refuse
  resume <store>                            lift the pause; re-dispatch the paused brief to continue it
  status <store>                            table of briefs, reports, reviews, and live agent states
  log <store> <phase> <decision> <why> <evidence> <result>
                                            append a decisions.tsv row (show-me-your-work format)
  log <store> "[<phase>: ]<text>"           the same with one text: the phase is note unless the text names one
  sync <bundle-path-or-url>                 Amp threads (PSTACK_MUX=amp): merge the store, commits and scratch worktrees a
                                            prompt's bundle carries into this orb; run first on every prompt that names it
  relay-done <store> <id>                   Amp threads: the master has sent the steer relay <id> (status lists the ones it still owes);
                                            the same steer is not relayed again until the thread ends a turn
  threads <store> [--archive]               Amp threads: every thread the store named, with its role, state and in use, archivable or kept
                                            (why); --archive archives the archivable ones and logs each
  metrics <store>                           where the time went, from events.tsv: busy and idle per agent,
                                            master wakes, review latency, verdicts
  scan-secrets <store>                      exit 0 when no file of the store looks like a credential, else 1 with one
                                            `secret: <path>:<line>: <kind>` line per finding; the git store runs the same scan on every publish

exit codes: 0 ok, 1 usage or precondition, 2 multiplexer error, 3 sidekick blocked, 4 no report yet or queue empty, 5 sidekick in the wrong state or queue taken, 6 plan not agreed, 7 steer cap reached
""",
    'guided': """usage: pair.sh <command> [args]

  init <slug> [--store DIR]                 create or re-register the pair store; prints its path
  spawn <store> --kind KIND [--fallback KIND [--fallback-arg ARG]...] [--tab | --split] [--permission MODE|none] [--direction right|down] [--pane ID] [--timeout MS] [-- agent-args...]
                                            split from the master pane, start and bootstrap the sidekick;
                                            Devin defaults to bypass, other kinds inherit the master's mode;
                                            a pi or Prime sidekick first proves its model answers; on failure the
                                            --fallback kind starts instead; --tab gives the sidekick its own tab
                                            instead of a split (PSTACK_PLACEMENT=tab sets the default)
  failover <store> [--reason TEXT] [--force]
                                            replace a failing sidekick with its recorded fallback in the same pane;
                                            the fallback picks up from the store, and the run stays on it
  permission                                print the master's detected permission mode
  new-plan <store> <slug>                   create plans/NNN-<slug>.md from the template; prints its path
  discuss <store> <plan-path> [--timeout MS]
                                            send PLAN to the sidekick and wait for its agree/object response
  new-direction <store> <plan-path>         create plans/NNN-<slug>.direction.md, the human's summary; prints its path
  new-answer <store> <NNN> [--force]        create answers/NNN-<slug>-a<k>.md for the newest ask on unit NNN
  answer <store> <answer-path> [--timeout MS | --every MIN]
                                            send ANSWER to the sidekick and wait for it to settle
  new-brief <store> <slug>                  create briefs/NNN-<slug>.md from the template; prints its path
  dispatch <store> <brief-path> [--timeout MS | --every MIN] [--send-only]
                                            send BRIEF to the sidekick (a due rotation runs first, up to a minute plus
                                            the READY wait, even with --send-only) and wait for it to settle;
                                            implementation playbooks require an agreed plan whose
                                            review approval matches the plan's scale
  wait <store> [--timeout MS | --every MIN] wait for the report of the unit the sidekick is on; prints its path
                                            (and any queued or now-running brief), or a check-in digest when the
                                            interval passes first
  queue <store> <brief-path> [--replace]    hold the next brief for a working sidekick; it waits for the master's
                                            dispatch, which rotates a due sidekick first. One slot. queue <store> --clear empties it
  step <store> <sha> <summary> [--resolves n1,n2 | 001-n1]
                                            sidekick: record a committed step of the running brief and go on;
                                            the master's wait picks it up for review
  notes <store>                             sidekick, at each step boundary: print blocking review notes still open
  new-note <store> <NNN>                    create the draft note reviewing unit NNN's steps since the last note
  note <store> <note-draft-path>            publish a filled note to the sidekick; its follow-ups go to followups.md
  finish <store> <report-path>              sidekick, after writing any report: notify the master, then print
                                            the REPORT line; a done brief requires rotation
  next <store>                              sidekick: refused for every kind (exit 5); the master dispatches the queued brief to a fresh session
  progress <store> <text>                   sidekick: append one timestamped line to the running brief's progress log
  new-steer <store> <NNN> [--supersedes STEER | --force]
                                            create steers/NNN-<slug>-s<k>.md; prints its path. --supersedes answers
                                            an objection; two fresh steers per brief
  steer <store> <steer-path> [--interrupt] [--force] [--timeout MS | --every MIN]
                                            send STEER: to a working sidekick, return at once (its harness hands it
                                            over between tool calls; --interrupt cancels the running one first);
                                            to one paused on an objection, wait for it to settle
  report <store> [NNN]                      print the latest (or NNN) report path
  notify <store> <report-path>              sidekick -> master: prompt the master if it is idle
  stop <store> [--timeout MS]               send STOP; the sidekick pauses safely and reports
  scratch <store> <id> [--at SHA] [--remove]
                                            a throwaway worktree under <store>/scratch/<id>: at HEAD with the live
                                            diff applied, or exactly at SHA to recheck a unit while the sidekick works
  pause <store> [--reason TEXT]             pause at the next safe point: the sidekick stops at its next step or
                                            progress boundary; dispatch, queue, discuss, consult, answer refuse
  resume <store>                            lift the pause; re-dispatch the paused brief to continue it
  status <store>                            table of briefs, reports, reviews, and live agent states
  log <store> <phase> <decision> <why> <evidence> <result>
                                            append a decisions.tsv row (show-me-your-work format)
  log <store> "[<phase>: ]<text>"           the same with one text: the phase is note unless the text names one
  sync <bundle-path-or-url>                 Amp threads (PSTACK_MUX=amp): merge the store, commits and scratch worktrees a
                                            prompt's bundle carries into this orb; run first on every prompt that names it
  relay-done <store> <id>                   Amp threads: the master has sent the steer relay <id> (status lists the ones it still owes);
                                            the same steer is not relayed again until the thread ends a turn
  threads <store> [--archive]               Amp threads: every thread the store named, with its role, state and in use, archivable or kept
                                            (why); --archive archives the archivable ones and logs each
  metrics <store>                           where the time went, from events.tsv: busy and idle per agent,
                                            master wakes, review latency, verdicts
  scan-secrets <store>                      exit 0 when no file of the store looks like a credential, else 1 with one
                                            `secret: <path>:<line>: <kind>` line per finding; the git store runs the same scan on every publish

exit codes: 0 ok, 1 usage or precondition, 2 multiplexer error, 3 sidekick blocked, 4 no report yet or queue empty, 5 sidekick in the wrong state or queue taken, 6 plan not agreed or not approved, 7 ask or steer cap reached
""",
    'trio': """usage: pair.sh <command> [args]

  init <slug> [--store DIR]                 create or re-register the trio store; prints its path
  spawn <store> --sidekick KIND --consultant KIND [--only sidekick|consultant] [--permission MODE|none]
        [--consultant-permission MODE|none] [--fallback KIND [--fallback-arg ARG]...] [--tab | --split] [--timeout MS] [-- agent-args...]
                                            split panes beside the master, start and bootstrap both agents;
                                            Devin defaults to bypass, other kinds inherit the master's mode. Refuses a trio whose
                                            three kinds are all the same. --only respawns one role. A pi or Prime sidekick first proves
                                            its model answers; on failure the --fallback kind starts instead. --tab gives each role
                                            its own tab instead of a split (PSTACK_PLACEMENT=tab sets the default).
  rotate <store>                            exit an idle sidekick after a done brief, respawn with recorded
                                            arguments, and bootstrap a fresh session; preserve the queue and history
  failover <store> [--reason TEXT] [--force]
                                            replace a failing sidekick with its recorded fallback in the same pane;
                                            the fallback picks up from the store, and the run stays on it
  permission                                print the master's detected permission mode
  new-plan <store> <slug>                   create plans/NNN-<slug>.md from the template; prints its path
  discuss <store> <plan-path> [--timeout MS]
                                            send PLAN to the sidekick and the consultant at once and wait for
                                            both responses: the sidekick's report and the consultant's advice
  new-consult <store> <NNN> --kind design|finding|objection|review|glance [--force]
                                            create consults/NNN-<slug>-c<k>.md for unit NNN; three per unit, plus
                                            one glance (a five-minute diff read at a check-in)
  consult <store> <consult-path> [--timeout MS]
                                            send CONSULT to the consultant and wait for its advice; it may run while
                                            the sidekick works, reading committed state or a scratch snapshot
  advice <store> [NNN]                      print the latest (or NNN) advice path
  new-brief <store> <slug>                  create briefs/NNN-<slug>.md from the template; prints its path
  dispatch <store> <brief-path> [--timeout MS | --every MIN] [--send-only]
                                            send BRIEF to the sidekick (a due rotation runs first, up to a minute plus
                                            the READY wait, even with --send-only) and wait for it to settle;
                                            implementation playbooks require an agreed plan
  wait <store> [--timeout MS | --every MIN] wait for the report of the unit the sidekick is on; prints its path
                                            (and any queued or now-running brief), or a check-in digest when the
                                            interval passes first
  queue <store> <brief-path> [--replace]    hold the next brief for a working sidekick; it waits for the master's
                                            dispatch, which rotates a due sidekick first. One slot. queue <store> --clear empties it
  step <store> <sha> <summary> [--resolves n1,n2 | 001-n1]
                                            sidekick: record a committed step of the running brief and go on;
                                            the master's wait picks it up for review
  notes <store>                             sidekick, at each step boundary: print blocking review notes still open
  new-note <store> <NNN>                    create the draft note reviewing unit NNN's steps since the last note
  note <store> <note-draft-path>            publish a filled note to the sidekick; its follow-ups go to followups.md
  finish <store> <report-path>              sidekick, after writing any report: notify the master, then print
                                            the REPORT line; a done brief requires rotation
  next <store>                              sidekick: refused for every kind (exit 5); the master dispatches the queued brief to a fresh session
  progress <store> <text>                   sidekick: append one timestamped line to the running brief's progress log
  new-steer <store> <NNN> [--supersedes STEER | --force]
                                            create steers/NNN-<slug>-s<k>.md; prints its path. --supersedes answers
                                            an objection; two fresh steers per brief
  steer <store> <steer-path> [--interrupt] [--force] [--timeout MS | --every MIN]
                                            send STEER: to a working sidekick, return at once (its harness hands it
                                            over between tool calls; --interrupt cancels the running one first);
                                            to one paused on an objection, wait for it to settle
  report <store> [NNN]                      print the latest (or NNN) report path
  notify <store> <path>                     sidekick or consultant -> master: prompt the master if it is idle
                                            (REPORT for a report path, ADVICE for an advice path)
  stop <store> [--only sidekick|consultant] [--timeout MS]
                                            send STOP; each agent pauses safely and reports
  scratch <store> <id> [--at SHA] [--remove]
                                            a throwaway worktree under <store>/scratch/<id>: at HEAD with the live
                                            diff applied, or exactly at SHA to recheck a unit while the sidekick works
  pause <store> [--reason TEXT]             pause at the next safe point: the sidekick stops at its next step or
                                            progress boundary; dispatch, queue, discuss, consult, answer refuse
  resume <store>                            lift the pause; re-dispatch the paused brief to continue it
  status <store>                            table of units, reports, advice, reviews, agent states, open scratch
  log <store> <phase> <decision> <why> <evidence> <result>
                                            append a decisions.tsv row (show-me-your-work format)
  log <store> "[<phase>: ]<text>"           the same with one text: the phase is note unless the text names one
  sync <bundle-path-or-url>                 Amp threads (PSTACK_MUX=amp): merge the store, commits and scratch worktrees a
                                            prompt's bundle carries into this orb; run first on every prompt that names it
  relay-done <store> <id>                   Amp threads: the master has sent the steer relay <id> (status lists the ones it still owes);
                                            the same steer is not relayed again until the thread ends a turn
  threads <store> [--archive]               Amp threads: every thread the store named, with its role, state and in use, archivable or kept
                                            (why); --archive archives the archivable ones and logs each
  metrics <store>                           where the time went, from events.tsv: busy and idle per agent,
                                            master wakes, review latency, verdicts
  scan-secrets <store>                      exit 0 when no file of the store looks like a credential, else 1 with one
                                            `secret: <path>:<line>: <kind>` line per finding; the git store runs the same scan on every publish

exit codes: 0 ok, 1 usage or precondition, 2 multiplexer error, 3 agent blocked, 4 no report or advice yet or queue empty,
            5 agent in the wrong state or queue taken, 6 plan not agreed or consultant advice missing, 7 steer or consult cap reached,
            8 agent kinds not diverse
""",
    'kitchen': """usage: kitchen.sh <command> [args]

The pair's commands (pstack-pair's pair.sh help) work unchanged: init, rotate, failover, permission,
new-plan, new-brief, wait, queue, notes, new-note, note, finish, next, progress, new-steer, steer,
report, notify, stop, scratch, resume, status, log, metrics, scan-secrets, and the consultant's new-consult,
consult, advice. These differ or are new:

  log <store> <phase> <decision> <why> <evidence> <result>
                                            append one row to decisions.tsv and a log event for the master
  log <store> "[<phase>: ]<text>"           the same with one text: the phase is note unless the text names one

  spawn <store> [--kind KIND] [--fallback KIND [--fallback-arg ARG]...] [--tab | --split] [--permission MODE|none] [-- args...]
                                            start the sidekick; kind, args, and fallback default to the
                                            host roster (~/.config/pstack/kitchen.toml); --tab gives every role
                                            (sidekick, consultant, verifier) its own tab instead of a split
  consultant <store> --reason TEXT [--kind KIND] [-- args...]
                                            start the consultant for an escalated unit (roster kind by default)
  classify <store> <brief-path>             map the brief's may-write Scope to profiles and a risk class and
                                            stamp risk:, profiles:, verify: into its header
  threads <store> [--archive]               Amp threads: every thread the store named, with its role, state and in use,
                                            archivable or kept (why); --archive archives the archivable ones and logs each
  nest <store> [--done <thread>...]         Amp threads: the threads waiting for a parent under the run's anchor, and how to
                                            set it (update_thread); --done marks threads nested;
                                            archived ones are unarchived for it and archived again by --done
  snooze <store> [--done <thread>... | --wake <thread>...]
                                            Amp threads: the idle role threads with nothing open to snooze (update_thread);
                                            --done records threads snoozed, --wake awake
  playbook-part <store> <NNN> <role> <part-id>
                                            print one stored part of the unit's playbook composition and where
                                            it came from (a Pending read in the brief's Playbook section)
  discuss <store> <plan-path>               a routine plan goes to the sidekick; risk: escalated to both
  dispatch <store> <brief-path> [...] [--max MIN] [--send-only]
                                            classify, then the pair's dispatch; escalated units need an agreed
                                            plan with advice, landing units need land-check to pass; waits quietly,
                                            or returns once the brief is delivered with --send-only; a due
                                            rotation runs first, up to a minute plus the READY wait
  queue <store> <brief-path> [--replace] [--defer-rotation WHY] | <store> --clear
                                            the pair's queue; refused while the master's rotation is due unless
                                            --defer-rotation says why this brief cannot wait for it
                                            (a full or compacted master thread is never deferred)
  wait <store> [...] [--max MIN]            the pair's wait, quiet through check-ins with nothing flagged; returns
                                            for a report, steps, a block, a flagged check-in, or after --max (60)
  step <store> <sha> <summary> [--resolves n1,n2 | 001-n1]
                                            sidekick: run the touched profiles' fast gates and policy on the
                                            step's commits, then record it; exit 2 when they fail. The checks run
                                            detached: exit 4 "still running" after ~2 minutes, run it again to wait
  finish <store> <report>                   the pair's finish; a done report first reruns the brief's Verify
                                            commands as written at its head: (the checkout, clean), and goes to
                                            the master only when every one exits 0 (exit 2 otherwise, 4 while
                                            they run: run it again to wait)
  verify <store> <NNN>... [--covers NNN]... [--base REV] [--every MIN | --until-verdict] [--timeout MIN] [--kind KIND]
                                            verify one unit, or several as a batch, or a fix with the unit it
                                            fixes (--covers): gates only, or a fresh verifier in a scratch
                                            worktree at the head; returns at the interval with its progress
                                            (exit 4; --until-verdict never returns at the interval, only on
                                            the verdict, the deadline, a stall or a provider error), and with
                                            the verdict and whether to audit when it lands.
                                            A verifier stopped by its provider is retried on the sidekick's
                                            fallback; the deadline defaults to 3x the measured gate time
  verify <store> --landing [--base REV] [--parent REF|none] [--head REV]
                                            a fresh verifier at the stack tip: every behavioral gate the stack
                                            touches, from where it leaves trunk, or from the parent --parent
                                            records for later landings (--parent none clears it; --base wins
                                            for one call and may be combined with --parent);
                                            --head REV proves that commit or branch instead of HEAD
  verify <store> --landed [--head REV [--base REV]]
                                            after the stack landed, a fresh verifier checks its goals where it runs
                                            ([after_landing] in kitchen.toml; exit 5 without it). It finds the
                                            commit on trunk by the newest clean landing verdict; --head names it
                                            when a conflict changed it, --base too when there is no such verdict
  verify <store> --wait [--every MIN | --until-verdict]
                                            wait again for the open verification: exit 4 while it runs, 5 when none
                                            is open
  verify <store> --cancel                   stop the open verification that has no verdict yet: its verifier, pane
                                            and scratch go (exit 5 when none is open); a verdict written but
                                            unread is closed by the next verify (`closed:`)
  revise <store> <verdict-path>             draft the fix brief for a rejected verdict
  land-check <store>                        every accepted unit verified
  catch <store> <layer> <text> [<unit>]     record a miss found later (audit, human review): layer is
                                            gate, policy, self, verify, review, triage, or escalation;
                                            the unit (e.g. 003) gives the ledger row its area; retro, pause, close
                                            and a rejected landing print `catch:` for each miss none names yet
  pause <store> [--reason TEXT]             the pair's pause, then the run's retro rows go into the repo's ledger,
                                            as retro writes them, and it says when no feedback is filed
  new-handoff <store>                       write session-handoff.md from the template, with every unit's state
  rotate-master <store> [--model M]         record the filled handoff and this master's session, and start the
                                            next generation in a pane beside this one (MCP-free, remote control
                                            on, same permission mode and model); nudged by verify after
                                            KITCHEN_MASTER_ROTATE_UNITS (3) verified units and at every clean landing verdict
                                            and, where the master's context cannot be read, dispatch, discuss and
                                            queue then refuse (exit 9) unless given --defer-rotation WHY
  keep-master <store> <why> | --clear       the human keeps this master: dispatch, discuss and queue print that a rotation
                                            is due and go on, until rotate-master or --clear
  take-master <store>                       the new master's first command: close the old master's pane and
                                            take back the run's master name
  close <store> [--force]                   end a finished run's sidekick, consultant and verifier and close
                                            their panes; refuses while a verification is open or the sidekick
                                            works (--force overrides); the master's own pane stays. A git store
                                            is then archived: writers fenced, final state published, tag
                                            kitchen-archive/<slug>-<run id> pushed and checked, branch deleted;
                                            a rerun continues after a crash
  store-to-git <store>                      move a running local store to the branch kitchen/<slug> of origin
                                            (master only; secret scan first; a rerun changes nothing)
  retro <store>                             where the master was needed, and what repeated, from this run
                                            and the repo's ledger
  feedback <store> <file>                   file the master's kitchen gaps (see references/feedback-template.md)
                                            into the host inbox; tells the registered maintainer, else the human
  feedback --inbox                          open reports, oldest first
  feedback --close <id> <commit|none> <note>
                                            retire a report (closing twice is harmless)
  maintainer on [--pane ID] | off | status  register this session to receive FEEDBACK pointers
  fleet [--since YYYY-MM-DD] [--runs DIR] [--json]
                                            one row per run on the host (verified units, wakes, failovers,
                                            provider stops, catches, open feedback), then one per skills build;
                                            read-only, no store needed

exit codes: the pair's, plus 2 for a failed gate, a rejected or invalid verdict, or a failed land-check, and 9 for a dispatch, discuss or queue
refused because the master's thread is due to rotate (over KITCHEN_MASTER_CONTEXT_PCT percent of its context, or compacted)
""",
}


ENTRY_SCRIPTS = {
    'pair': 'pstack-pair/scripts/pair.sh',
    'guided': 'pstack-pair-guided/scripts/pair.sh',
    'trio': 'pstack-trio/scripts/pair.sh',
    'kitchen': 'pstack-kitchen/scripts/kitchen.sh',
}


class EntryScriptTests(unittest.TestCase):
    """The four entry scripts are shims; everything they print before a command runs comes from the Python behind them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {
            **inherited_env(),
            'PATH': f'{here / "bin"}:{os.environ["PATH"]}',
            'HOME': self.tmp.name,
            'XDG_STATE_HOME': f'{self.tmp.name}/state',
            'HERDR_ENV': '1',
            'HERDR_PANE_ID': 'p0',
        }
        self.env.pop('CLAUDE_CODE_SESSION_ID', None)

    def run_script(self, key, *args, env=None):
        return subprocess.run(
            ['bash', str(skills / ENTRY_SCRIPTS[key]), *args],
            env=env or self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def prog(self, key):
        return 'kitchen.sh' if key == 'kitchen' else 'pair.sh'

    def test_each_entry_script_is_a_shebang_at_most_two_comments_and_one_exec_line(
        self,
    ):
        for key, rel in ENTRY_SCRIPTS.items():
            path = skills / rel
            lines = path.read_text().splitlines()
            self.assertEqual(lines[0], '#!/usr/bin/env bash', key)
            comments = [line for line in lines[1:] if line.startswith('#')]
            code = [
                line for line in lines[1:] if line.strip() and not line.startswith('#')
            ]
            self.assertLessEqual(len(comments), 2, key)
            self.assertEqual(len(code), 1, key)
            core = 'pair.py' if key == 'pair' else '../../pstack-pair/scripts/pair.py'
            self.assertEqual(
                code[0],
                'exec python3 -I "$(dirname "$(readlink -f "$0")")/'
                + core
                + '" --skill-root "$(dirname "$(dirname "$(readlink -f "$0")")")" "$@"',
                key,
            )
            self.assertEqual(
                subprocess.run(
                    ['bash', '-n', str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                ).returncode,
                0,
                key,
            )
            self.assertTrue(os.access(path, os.X_OK), key)

    def test_help_prints_the_usage_text_of_the_dispatch_head_byte_for_byte(self):
        for key in ENTRY_SCRIPTS:
            for word in ('help', '-h', '--help'):
                r = self.run_script(key, word)
                self.assertEqual(
                    (r.returncode, r.stdout, r.stderr), (0, HELP[key], ''), (key, word)
                )

    def test_a_help_line_the_pair_guided_and_trio_share_is_written_once_in_the_source(
        self,
    ):
        sources = [
            skills / 'pstack-pair/scripts/pstack_core/variant.py',
            skills / 'pstack-pair-guided/scripts/variant.py',
            skills / 'pstack-trio/scripts/variant.py',
        ]
        literals = []
        for source in sources:
            found = set()
            for node in ast.walk(ast.parse(source.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    found.update(node.value.split('\n'))
            literals.append(found)
        twice = sorted(
            {
                line
                for key in ('pair', 'guided', 'trio')
                for line in HELP[key].split('\n')
                if len(line) >= 30 and sum(line in found for found in literals) > 1
            }
        )
        self.assertEqual(twice, [])
        self.assertTrue(
            any(
                len(line) >= 30
                and sum(line in HELP[key] for key in ('pair', 'guided', 'trio')) == 3
                for line in HELP['pair'].split('\n')
            )
        )

    def test_no_command_prints_the_usage_text_and_exits_1(self):
        for key in ENTRY_SCRIPTS:
            r = self.run_script(key)
            self.assertEqual(
                (r.returncode, r.stdout, r.stderr), (1, HELP[key], ''), key
            )

    def test_an_unknown_or_malformed_word_prints_the_usage_text_then_the_script_name_and_the_word_and_exits_1(
        self,
    ):
        for key in ENTRY_SCRIPTS:
            for word in (
                'frob',
                'Frob',
                'init2',
                '-x',
                '__permission_args',
                'new_plan',
                'a b',
            ):
                r = self.run_script(key, word)
                self.assertEqual(
                    (r.returncode, r.stdout, r.stderr),
                    (1, HELP[key], f'{self.prog(key)}: unknown command: {word}\n'),
                    (key, word),
                )

    def test_a_command_another_variant_has_is_unknown_here(self):
        for key, word in (
            ('pair', 'answer'),
            ('pair', 'consult'),
            ('guided', 'consult'),
            ('trio', 'answer'),
            ('kitchen', 'answer'),
            ('trio', 'verify'),
            ('pair', 'verify'),
            ('guided', 'new-consult'),
            ('pair', 'new-direction'),
            ('trio', 'new-answer'),
        ):
            r = self.run_script(key, word)
            self.assertEqual(
                (r.returncode, r.stdout, r.stderr),
                (1, HELP[key], f'{self.prog(key)}: unknown command: {word}\n'),
                (key, word),
            )

    def test_answer_reaches_its_command_through_the_guided_script_only(self):
        r = self.run_script('guided', 'answer')
        self.assertEqual(
            (r.returncode, r.stdout, r.stderr),
            (
                1,
                '',
                'pair.sh: usage: pair.sh answer <store> <answer-path> [--timeout MS | --every MIN]\n',
            ),
        )

    def test_a_missing_herdr_ends_every_command_including_help_with_one_line(self):
        bin_dir = Path(self.tmp.name) / 'bin-without-herdr'
        bin_dir.mkdir()
        for tool, target in (
            ('bash', shutil.which('bash')),
            ('python3', sys.executable),
            ('dirname', shutil.which('dirname')),
            ('readlink', shutil.which('readlink')),
        ):
            assert target is not None
            (bin_dir / tool).symlink_to(target)
        env = {**self.env, 'PATH': str(bin_dir)}
        for key in ENTRY_SCRIPTS:
            for words in (('help',), (), ('frob',), ('status', '/nowhere')):
                r = self.run_script(key, *words, env=env)
                self.assertEqual(
                    (r.returncode, r.stdout, r.stderr),
                    (1, '', f'{self.prog(key)}: herdr is required on PATH\n'),
                    (key, words),
                )


if __name__ == '__main__':
    unittest.main()
