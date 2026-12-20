from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backup_app import maintenance as m
from backup_app.archives import create_archive
from backup_app.runtime import BackupError, Runner, atomic_json, read_json

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
HEALTHY_STATE = {'last_success_at': (NOW - timedelta(days=5)).isoformat(), 'status': 'success'}
HEALTHY_M = {'last_refresh_at': (NOW - timedelta(hours=2)).isoformat(),
             'last_selftest_at': (NOW - timedelta(days=3)).isoformat(), 'last_selftest_ok': True}
GB = 1024**3


def alerts(state=None, mstate=None, free=50*GB):
    return m.active_alerts({}, Path('.'), state if state is not None else dict(HEALTHY_STATE),
                           mstate if mstate is not None else dict(HEALTHY_M), NOW, free_bytes=free)


class AlertTests(unittest.TestCase):
    def test_healthy_system_has_no_alerts(self):
        self.assertEqual(alerts(), {})

    def test_stale_full_backup_alerts_after_twenty_days(self):
        state = dict(HEALTHY_STATE, last_success_at=(NOW - timedelta(days=21)).isoformat())
        self.assertIn('full_backup_stale', alerts(state))
        state['last_success_at'] = (NOW - timedelta(days=19)).isoformat()
        self.assertNotIn('full_backup_stale', alerts(state))

    def test_each_problem_has_its_own_key(self):
        state = dict(HEALTHY_STATE, status='failed', last_error='boom', last_context_error='gh down', retention_warning='cleanup')
        mstate = dict(HEALTHY_M, last_selftest_ok=False, last_selftest_error='bad clone',
                      last_refresh_at=(NOW - timedelta(days=4)).isoformat())
        found = alerts(state, mstate, free=1*GB)
        self.assertEqual(set(found), {'full_backup_failed', 'github_access', 'retention', 'refresh_stale', 'selftest_failed', 'low_disk'})

    def test_missing_first_backup_alerts(self):
        self.assertIn('no_full_backup', alerts({}, {}))

    def test_stale_restore_test_alerts(self):
        mstate = dict(HEALTHY_M, last_selftest_at=(NOW - timedelta(days=46)).isoformat())
        self.assertIn('selftest_stale', alerts(mstate=mstate))


class TrackingTests(unittest.TestCase):
    def test_grace_period_then_one_alert_per_day_then_clear(self):
        found = {'github_access': ('gh down', timedelta(hours=6))}
        mstate = {}
        self.assertEqual(m.update_alert_tracking(mstate, found, NOW), [])
        self.assertEqual(m.update_alert_tracking(mstate, found, NOW + timedelta(hours=5)), [])
        self.assertEqual(m.update_alert_tracking(mstate, found, NOW + timedelta(hours=7)), ['gh down'])
        self.assertEqual(m.update_alert_tracking(mstate, found, NOW + timedelta(hours=20)), [])
        self.assertEqual(m.update_alert_tracking(mstate, found, NOW + timedelta(hours=32)), ['gh down'])
        self.assertEqual(m.update_alert_tracking(mstate, {}, NOW + timedelta(hours=40)), [])
        self.assertEqual(mstate['alerts'], {})

    def test_zero_grace_alerts_at_once(self):
        self.assertEqual(m.update_alert_tracking({}, {'low_disk': ('low', timedelta(0))}, NOW), ['low'])

    def test_alert_file_is_written_and_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m.write_alert_file(root, {'a': ('first problem', timedelta(0))})
            self.assertIn('first problem', (root/'ALERTS.txt').read_text())
            m.write_alert_file(root, {})
            self.assertFalse((root/'ALERTS.txt').exists())


def git(*args, cwd=None):
    result = subprocess.run(['git', *map(str, args)], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@unittest.skipUnless(shutil.which('git'), 'Git is needed')
class RestoreTestTests(unittest.TestCase):
    def build_archive(self, root, repos):
        working = root/'working'
        for repo_id, make_commit in repos.items():
            source = root/f'src{repo_id}'
            source.mkdir()
            git('init', '-b', 'main', cwd=source)
            git('config', 'user.email', 'a@example.invalid', cwd=source)
            git('config', 'user.name', 'T', cwd=source)
            if make_commit:
                (source/'a.txt').write_text('hello')
                git('add', '.', cwd=source)
                git('commit', '-m', 'one', cwd=source)
            base = working/'repositories'/str(repo_id)
            base.mkdir(parents=True)
            git('clone', '--mirror', source, base/'repository.git')
            atomic_json(base/'source.json', {'full_name': f'me/repo{repo_id}'})
        (root/'snapshots').mkdir()
        return create_archive(working, root/'snapshots', 'run1', {'account_id': 1})[0]

    def config(self):
        return {'tools': {'git': shutil.which('git')}, 'execution_path': ''}

    def test_selftest_clones_a_nonempty_repository_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.build_archive(root, {1: False, 2: True})
            with Runner() as runner:
                result = m.selftest_restore(self.config(), root, runner)
            self.assertEqual(result['repository'], 'me/repo2')
            self.assertEqual(result['files'], 1)
            self.assertFalse((root/'selftest-tmp').exists())

    def test_selftest_fails_when_every_repository_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.build_archive(root, {1: False})
            with Runner() as runner, self.assertRaises(BackupError):
                m.selftest_restore(self.config(), root, runner)

    def test_selftest_detects_a_corrupt_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = self.build_archive(root, {1: True})
            data = bytearray(archive.read_bytes())
            data[len(data)//2] ^= 0xFF
            archive.write_bytes(bytes(data))
            with Runner() as runner, self.assertRaises(BackupError):
                m.selftest_restore(self.config(), root, runner)


class MaintainFlowTests(unittest.TestCase):
    def setup_root(self, tmp, state):
        root = Path(tmp)
        config = {'destination': str(root), 'tools': {'git': 'git', 'gh': 'gh'}, 'interval_days': 15}
        atomic_json(root/'state.json', state)
        return root, config

    def test_defers_when_a_full_backup_is_due_within_three_hours(self):
        with tempfile.TemporaryDirectory() as tmp:
            due_soon = (datetime.now(timezone.utc) - timedelta(days=15) + timedelta(hours=1)).isoformat()
            root, config = self.setup_root(tmp, {'last_success_at': due_soon, 'status': 'success'})
            with patch('backup_app.core.load_config', return_value=config), \
                 patch('backup_app.maintenance._step_refresh') as refresh, patch('backup_app.maintenance.notify'):
                self.assertEqual(m.maintain(root/'config.json'), 0)
            refresh.assert_not_called()

    def test_runs_refresh_and_test_then_records_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            root, config = self.setup_root(tmp, {'last_success_at': recent, 'status': 'success'})
            def fake_refresh(config, root, runner, mstate):
                mstate['last_refresh_at'] = datetime.now(timezone.utc).isoformat()
                return False
            def fake_test(config, root, runner, mstate):
                mstate.update(last_selftest_at=datetime.now(timezone.utc).isoformat(), last_selftest_ok=True)
                return False
            with patch('backup_app.core.load_config', return_value=config), \
                 patch('backup_app.maintenance._step_refresh', side_effect=fake_refresh) as refresh, \
                 patch('backup_app.maintenance._step_selftest', side_effect=fake_test) as test, \
                 patch('backup_app.maintenance.notify') as notify:
                self.assertEqual(m.maintain(root/'config.json'), 0)
                # Second call right away does nothing: both are recent.
                self.assertEqual(m.maintain(root/'config.json'), 0)
            self.assertEqual(refresh.call_count, 1)
            self.assertEqual(test.call_count, 1)
            notify.assert_not_called()
            self.assertTrue(read_json(root/'maintenance.json')['last_selftest_ok'])

    def test_failure_raises_a_notification_and_alert_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = (datetime.now(timezone.utc) - timedelta(days=21)).isoformat()
            root, config = self.setup_root(tmp, {'last_success_at': old, 'status': 'failed', 'last_error': 'x'})
            with patch('backup_app.core.load_config', return_value=config), \
                 patch('backup_app.maintenance._step_refresh', return_value=True), \
                 patch('backup_app.maintenance._step_selftest', return_value=False), \
                 patch('backup_app.maintenance.notify') as notify:
                self.assertEqual(m.maintain(root/'config.json', force_refresh=True), 1)
            notify.assert_called_once()
            self.assertTrue((root/'ALERTS.txt').exists())
            events = [json.loads(line)['event'] for line in (root/'events.jsonl').read_text().splitlines()]
            self.assertIn('alert', events)

    def test_busy_backup_lock_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            root, config = self.setup_root(tmp, {'last_success_at': recent, 'status': 'success'})
            from backup_app.runtime import Lock
            with patch('backup_app.core.load_config', return_value=config), patch('backup_app.maintenance.notify'), \
                 Lock(root/'backup.lock'):
                self.assertEqual(m.maintain(root/'config.json', force_refresh=True), 0)


if __name__ == '__main__':
    unittest.main()
