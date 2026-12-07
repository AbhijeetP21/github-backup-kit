from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from backup_app.runtime import BackupError, Lock, Runner, atomic_json, read_json,hidden_child_windows


class RuntimeTests(unittest.TestCase):
    def test_upstream_helpers_are_hidden_and_popen_is_restored(self):
        calls=[]
        class FakePopen:
            def __init__(self,*args,**kwargs):calls.append(kwargs)
        with patch('backup_app.runtime.subprocess.Popen',FakePopen):
            with self.assertRaisesRegex(RuntimeError,'test'):
                with hidden_child_windows():
                    subprocess.Popen(['helper'],creationflags=0)
                    raise RuntimeError('test')
            self.assertIs(subprocess.Popen,FakePopen)
        if os.name=='nt':self.assertTrue(calls[0]['creationflags']&subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == 'nt', 'Windows job-object behavior')
    def test_killing_supervisor_kills_nested_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            ready=Path(temporary)/'ready'
            unwanted=Path(temporary)/'unwanted'
            writer="import pathlib,time,sys;pathlib.Path(sys.argv[1]).write_text('ready');time.sleep(3);pathlib.Path(sys.argv[2]).write_text('bad')"
            supervisor=("import sys;from backup_app.runtime import Runner;"
                        "r=Runner();r.run([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]],timeout=20)")
            process=subprocess.Popen([getattr(sys,'_base_executable',sys.executable),'-c',supervisor,writer,str(ready),str(unwanted)],
                                     cwd=Path(__file__).resolve().parents[1],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                deadline=time.monotonic()+10
                while not ready.exists() and process.poll() is None and time.monotonic()<deadline:time.sleep(.05)
                self.assertTrue(ready.exists(),'Nested writer failed to start')
                process.kill();process.wait(timeout=10)
                time.sleep(3.2)
                self.assertFalse(unwanted.exists(),'A child kept writing after its supervisor died')
            finally:
                if process.poll() is None:process.kill();process.wait(timeout=10)

    def test_atomic_json_round_trip_and_corruption(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "state.json")
            atomic_json(path, {"ok": True, "value": "ü"})
            self.assertEqual(read_json(path), {"ok": True, "value": "ü"})
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(BackupError, "Cannot read state.json"):
                read_json(path)

    def test_lock_blocks_another_process_and_releases_after_kill(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_path = root / "backup.lock"
            ready_path = root / "ready"
            script = (
                "import pathlib,sys,time; "
                "from backup_app.runtime import Lock; "
                "lock=Lock(sys.argv[1]); lock.__enter__(); "
                "pathlib.Path(sys.argv[2]).write_text('ready'); time.sleep(60)"
            )
            child = subprocess.Popen(
                [getattr(sys, '_base_executable', sys.executable), "-c", script, str(lock_path), str(ready_path)],
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10
                while not ready_path.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not ready_path.exists():
                    error = child.stderr.read().decode("utf-8", errors="replace") if child.stderr else ""
                    self.fail(f"lock holder did not start: {error}")
                with self.assertRaisesRegex(BackupError, "Another backup"):
                    with Lock(lock_path):
                        pass
                child.kill()
                child.wait(timeout=10)
                with Lock(lock_path):
                    self.assertTrue(lock_path.exists())
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
                if child.stderr:
                    child.stderr.close()

    def test_runner_success_and_environment(self):
        code = (
            "import os,sys; "
            "sys.stdout.write(os.environ.get('GH_PROMPT_DISABLED','')); "
            "sys.stderr.write('note')"
        )
        with Runner() as runner:
            returncode, stdout, stderr = runner.run([sys.executable, "-c", code], timeout=10)
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout, "1")
        self.assertEqual(stderr, "note")

    def test_runner_failure_is_sanitized_and_allow_failure_returns_output(self):
        code = "import sys;sys.stderr.write('ghp_sensitive');sys.exit(7)"
        with Runner() as runner:
            with self.assertRaises(BackupError) as raised:
                runner.run([sys.executable, "-c", code], timeout=10)
            self.assertNotIn("ghp_sensitive", str(raised.exception))
            returncode, stdout, stderr = runner.run(
                [sys.executable, "-c", code], timeout=10, allow_failure=True
            )
        self.assertEqual(returncode, 7)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "ghp_sensitive")

    def test_runner_timeout_kills_child_and_remains_usable(self):
        with Runner() as runner:
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.run([sys.executable, "-c", "import time;time.sleep(60)"], timeout=0.2)
            returncode, stdout, _ = runner.run(
                [sys.executable, "-c", "print('recovered')"], timeout=10
            )
        self.assertEqual(returncode, 0)
        self.assertEqual(stdout.strip(), "recovered")


if __name__ == "__main__":
    unittest.main()
