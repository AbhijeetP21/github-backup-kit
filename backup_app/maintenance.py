"""Between-backup care: daily mirror refresh, failure alerts, monthly restore test.

This module never creates a recovery point and never changes state.json.
It only reads state.json, refreshes the mutable working mirrors, and writes
maintenance.json, ALERTS.txt and events.jsonl.
"""
from __future__ import annotations
import contextlib
from datetime import timedelta
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import zipfile
from .archives import check_space, safe_name, verify_archive
from .github_api import GitHubAPIError
from .runtime import BackupError, Lock, Runner, atomic_json, long_path, read_json

REFRESH_EVERY = timedelta(hours=23)       # hourly task, so this runs about once a day
SELFTEST_EVERY = timedelta(days=30)
RETRY_FAILED_TEST = timedelta(hours=24)
DEFER_BEFORE_BACKUP = timedelta(hours=3)  # leave the lock to a full backup that is about to start
ALERT_REPEAT = timedelta(hours=24)
STALE_MARGIN = timedelta(days=5)          # a full backup is stale at interval + 5 days (20 days for the default 15)
REFRESH_STALE = timedelta(days=3)
SELFTEST_STALE = timedelta(days=45)
LOW_DISK_BYTES = 3 * 1024**3
LOCK_BUSY = 'Another backup or maintenance command is running.'


def _core():
    from . import core  # late import: core imports this module from main()
    return core


def _age(value, instant):
    return instant - _core().parse_time(value)


# ---------------------------------------------------------------- refresh

def refresh_mirrors(config, root, runner):
    """Fetch new commits into the working mirrors. Returns (updated_count, failures)."""
    core = _core()
    working = root/'working'
    if not (working/'repositories').is_dir():
        raise BackupError('No working copy yet; the first full backup must finish first.')
    api = core.api_for(config)
    _, all_repos = core.inventory(api, config)
    excluded = set(config.get('excluded_repository_ids', []))
    repos = [r for r in all_repos if r['id'] not in excluded]
    core.check_space(root, 1024**3)
    failures = []
    for index, repo in enumerate(repos, 1):
        base = working/'repositories'/str(repo['id'])
        try:
            core.sync_git(repo['clone_url'], base/'repository.git', runner, config)
        except (BackupError, GitHubAPIError, subprocess.SubprocessError) as exc:
            message = str(exc) if isinstance(exc, (BackupError, GitHubAPIError)) else type(exc).__name__
            failures.append({'id': repo['id'], 'error': message})
            core.log(root, 'refresh_repository_failed', repository_id=repo['id'], error=message)
    return len(repos), failures


# ---------------------------------------------------------------- restore test

def _read_member(z, name):
    with z.open(name) as f:
        return f.read()


def selftest_restore(config, root, runner, rng=None):
    """Verify the newest ZIP, extract one random repository, clone it, and check the code."""
    core = _core()
    rng = rng or random.SystemRandom()
    archives = sorted((root/'snapshots').glob('*.zip'))
    if not archives:
        raise BackupError('No recovery points exist yet.')
    latest = archives[-1]
    manifest = verify_archive(latest)  # full SHA-256 check of every file
    ids = sorted({p.split('/')[1] for p in (r['path'] for r in manifest['files'])
                  if p.startswith('repositories/') and p.count('/') >= 3 and p.split('/')[2] == 'repository.git'})
    if not ids:
        raise BackupError('The recovery point holds no repositories.')
    rng.shuffle(ids)
    git = config['tools']['git']
    env = core.execution_environment(config)
    scratch = root/'selftest-tmp'
    if scratch.exists():
        core.remove_inside(scratch, root)
    skipped_empty = 0
    try:
        for repo_id in ids[:8]:
            prefix = f'repositories/{repo_id}/repository.git/'
            members = [r for r in manifest['files'] if r['path'].startswith(prefix)]
            check_space(root, sum(r['size'] for r in members) * 2)
            mirror = scratch/repo_id/'repository.git'
            for directory in manifest.get('directories', []):
                if directory.startswith(prefix.rstrip('/')):
                    long_path(scratch.joinpath(*safe_name(directory).parts[1:])).mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(long_path(latest)) as z:
                for record in members:
                    target = long_path(scratch.joinpath(*safe_name(record['path']).parts[1:]))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(record['path']) as src, target.open('xb') as out:
                        shutil.copyfileobj(src, out)
                try:
                    name = json.loads(_read_member(z, f'repositories/{repo_id}/source.json')).get('full_name', repo_id)
                except KeyError:
                    name = repo_id
            code, head, _ = runner.run([git, '--git-dir', mirror, 'rev-parse', '--verify', '-q', 'HEAD'], env=env, allow_failure=True)
            if code not in (0, 1):  # 1 means no commit yet; anything else means the mirror is unreadable
                raise BackupError(f'Restore test failed for {name}: the extracted mirror is not a valid Git repository.')
            if not head.strip():
                skipped_empty += 1
                core.remove_inside(scratch/repo_id, root)
                continue
            runner.run([git, '-c', 'core.longpaths=true', '--git-dir', mirror, 'fsck', '--full', '--strict'], env=env, timeout=1800)
            clone = scratch/repo_id/'clone'
            runner.run([git, '-c', 'core.longpaths=true', 'clone', '--quiet', mirror, clone],
                       env={**env, 'GIT_LFS_SKIP_SMUDGE': '1'}, timeout=1800)
            _, cloned, _ = runner.run([git, '-C', clone, 'rev-parse', 'HEAD'], env=env)
            _, files, _ = runner.run([git, '-C', clone, 'ls-files'], env=env)
            file_count = len([line for line in files.splitlines() if line.strip()])
            if cloned.strip() != head.strip():
                raise BackupError(f'Restore test failed for {name}: cloned commit differs from the mirror.')
            on_disk = sum(1 for p in long_path(clone).rglob('*') if p.is_file() and '.git' not in p.relative_to(long_path(clone)).parts)
            if file_count == 0 or on_disk == 0:
                raise BackupError(f'Restore test failed for {name}: the clone has no files.')
            return {'archive': latest.name, 'repository': name, 'commit': cloned.strip()[:12],
                    'files': file_count, 'empty_repositories_skipped': skipped_empty}
        raise BackupError('Restore test found only empty repositories; nothing could be checked.')
    finally:
        if scratch.exists():
            with contextlib.suppress(OSError, BackupError):
                core.remove_inside(scratch, root)


# ---------------------------------------------------------------- alerts

def active_alerts(config, root, state, mstate, instant, free_bytes=None):
    """Return {key: (message, grace_timedelta)} for every problem that exists right now."""
    alerts = {}
    if not state.get('last_success_at'):
        alerts['no_full_backup'] = ('No full backup has ever finished.', timedelta(0))
    else:
        age = _age(state['last_success_at'], instant)
        if age > timedelta(days=config.get('interval_days', 15)) + STALE_MARGIN:
            alerts['full_backup_stale'] = (f'The last full backup finished {age.days} days ago.', timedelta(0))
    if state.get('status') == 'failed' and state.get('last_error'):
        alerts['full_backup_failed'] = (f"The last full backup attempt failed: {state['last_error']}", timedelta(hours=12))
    if state.get('last_context_error'):
        alerts['github_access'] = (f"GitHub access check failed: {state['last_context_error']}", timedelta(hours=6))
    if state.get('retention_warning'):
        alerts['retention'] = (f"Old-archive cleanup warning: {state['retention_warning']}", timedelta(hours=12))
    if mstate.get('last_refresh_at') or state.get('last_success_at'):
        basis = mstate.get('last_refresh_at') or state.get('last_success_at')
        age = _age(basis, instant)
        if age > REFRESH_STALE:
            error = mstate.get('last_refresh_error')
            alerts['refresh_stale'] = (f'Daily mirror refresh has not succeeded for {age.days} days.'
                                       + (f' Last error: {error}' if error else ''), timedelta(0))
    if mstate.get('last_selftest_ok') is False:
        alerts['selftest_failed'] = (f"Restore test FAILED: {mstate.get('last_selftest_error')}", timedelta(0))
    elif mstate.get('last_selftest_at') and _age(mstate['last_selftest_at'], instant) > SELFTEST_STALE:
        alerts['selftest_stale'] = ('The monthly restore test has not passed for over 45 days.', timedelta(0))
    free = shutil.disk_usage(root).free if free_bytes is None else free_bytes
    if free < LOW_DISK_BYTES:
        alerts['low_disk'] = (f'Only {free/1024**3:.1f} GB free on the backup drive.', timedelta(0))
    return alerts


def update_alert_tracking(mstate, alerts, instant):
    """Return the alerts to announce now. Quiet until the grace time passes, then once a day."""
    tracked = mstate.setdefault('alerts', {})
    for key in list(tracked):
        if key not in alerts:
            del tracked[key]          # the problem is gone
    announce = []
    for key, (message, grace) in alerts.items():
        entry = tracked.setdefault(key, {'first_seen': instant.isoformat(), 'last_notified': None})
        if instant - _core().parse_time(entry['first_seen']) < grace:
            continue
        if entry['last_notified'] and instant - _core().parse_time(entry['last_notified']) < ALERT_REPEAT:
            continue
        entry['last_notified'] = instant.isoformat()
        announce.append(message)
    return announce


def write_alert_file(root, alerts):
    path = root/'ALERTS.txt'
    if not alerts:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    lines = ['GitHub backup needs attention:', *(f'- {m}' for m, _ in alerts.values()),
             '', 'Run: backup.py status    (this file is deleted when the problems are gone)']
    path.write_text('\n'.join(lines)+'\n', encoding='utf-8')


def notify(title, message):
    """Best-effort desktop notification. A failure to notify never stops maintenance."""
    try:
        if os.name == 'nt':
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null;"
                "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
                "$t=$x.GetElementsByTagName('text');"
                "$t.Item(0).AppendChild($x.CreateTextNode($env:BK_TITLE)) | Out-Null;"
                "$t.Item(1).AppendChild($x.CreateTextNode($env:BK_MSG)) | Out-Null;"
                "$n=[Windows.UI.Notifications.ToastNotification]::new($x);"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($n)")
            system = Path(os.environ.get('SystemRoot', r'C:\Windows'))/'System32'/'WindowsPowerShell'/'v1.0'/'powershell.exe'
            subprocess.run([str(system), '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', script],
                           env={**os.environ, 'BK_TITLE': title, 'BK_MSG': message[:240]}, timeout=30,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        elif sys.platform == 'darwin':
            subprocess.run(['osascript', '-e', 'display notification (system attribute "BK_MSG") with title (system attribute "BK_TITLE")'],
                           env={**os.environ, 'BK_TITLE': title, 'BK_MSG': message[:240]}, timeout=30, check=False)
        else:
            subprocess.run(['notify-send', title, message[:240]], timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- entry point

def maintain(config_path, *, force_refresh=False, force_selftest=False, test_notification=False):
    core = _core()
    config = core.load_config(config_path)
    root = Path(config['destination'])
    if test_notification:
        notify('GitHub backup', 'Test notification. Alerts will appear like this.')
        print('Sent a test notification.')
        return 0
    errors = False
    with Lock(root/'maintenance.lock'):
        instant = core.now()
        mstate = read_json(root/'maintenance.json', {})
        state = read_json(root/'state.json', {})
        try:
            backup_soon = core.is_due(state, instant + DEFER_BEFORE_BACKUP, days=config.get('interval_days', 15))
        except BackupError as exc:
            backup_soon, mstate['last_refresh_error'] = True, str(exc)
        need_refresh = force_refresh or not mstate.get('last_refresh_at') or _age(mstate['last_refresh_at'], instant) >= REFRESH_EVERY
        retry = RETRY_FAILED_TEST if mstate.get('last_selftest_ok') is False else SELFTEST_EVERY
        need_test = force_selftest or not mstate.get('last_selftest_at') or _age(mstate['last_selftest_at'], instant) >= retry
        if backup_soon and not (force_refresh or force_selftest):
            core.log(root, 'maintenance_deferred', reason='full backup is due soon')
        elif need_refresh or need_test:
            try:
                with Lock(root/'backup.lock') as backup_lock, Runner(backup_lock) as runner:
                    if need_refresh:
                        errors |= _step_refresh(config, root, runner, mstate)
                    if need_test and state.get('last_success_at'):
                        errors |= _step_selftest(config, root, runner, mstate)
            except BackupError as exc:
                if str(exc) != LOCK_BUSY:
                    raise
                core.log(root, 'maintenance_deferred', reason='a backup is running')
        alerts = active_alerts(config, root, state, mstate, core.now())
        announce = update_alert_tracking(mstate, alerts, core.now())
        write_alert_file(root, alerts)
        atomic_json(root/'maintenance.json', mstate)
        if announce:
            core.log(root, 'alert', problems=announce)
            notify('GitHub backup needs attention', ' | '.join(announce))
    return 1 if errors else 0


def _step_refresh(config, root, runner, mstate):
    core = _core()
    try:
        total, failures = refresh_mirrors(config, root, runner)
        if failures:
            raise BackupError(f'{len(failures)} of {total} repositories failed to refresh; see events.jsonl.')
        mstate.update(last_refresh_at=core.now().isoformat(), last_refresh_error=None)
        core.log(root, 'refresh_completed', repositories=total)
        return False
    except (BackupError, GitHubAPIError, OSError) as exc:
        mstate['last_refresh_error'] = str(exc) if isinstance(exc, (BackupError, GitHubAPIError)) else type(exc).__name__
        core.log(root, 'refresh_failed', error=mstate['last_refresh_error'])
        return True


def _step_selftest(config, root, runner, mstate):
    core = _core()
    try:
        result = selftest_restore(config, root, runner)
        mstate.update(last_selftest_at=core.now().isoformat(), last_selftest_ok=True, last_selftest_error=None, last_selftest_result=result)
        core.log(root, 'restore_test_passed', **result)
        return False
    except (BackupError, OSError, zipfile.BadZipFile) as exc:
        message = str(exc) if isinstance(exc, BackupError) else type(exc).__name__
        mstate.update(last_selftest_at=core.now().isoformat(), last_selftest_ok=False, last_selftest_error=message)
        core.log(root, 'restore_test_failed', error=message)
        return True
