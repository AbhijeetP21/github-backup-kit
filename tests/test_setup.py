import datetime as dt
import plistlib
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from pathlib import PurePosixPath
from unittest.mock import patch

import setup_device


class SchedulerDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("C:/Folder With Spaces/backup project")
        self.config = self.root / "config.local.json"
        self.python = self.root / ".venv/Scripts/python.exe"
        self.command = setup_device.backup_command(self.root, self.python, self.config)

    def test_windows_definition_is_interactive_single_instance_and_hourly(self):
        data = setup_device.windows_task_xml(
            self.command,
            self.root,
            "DOMAIN\\A User",
            dt.datetime(2026, 12, 6, 10, 30, tzinfo=dt.timezone.utc),
        )
        root = ET.fromstring(data)
        ns = {"t": setup_device.WINDOWS_TASK_NS}
        self.assertEqual(root.findtext(".//t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")
        self.assertEqual(root.findtext(".//t:StartWhenAvailable", namespaces=ns), "true")
        self.assertEqual(root.findtext(".//t:LogonType", namespaces=ns), "InteractiveToken")
        self.assertEqual(root.findtext(".//t:Repetition/t:Interval", namespaces=ns), "PT1H")
        self.assertEqual(root.findtext(".//t:WorkingDirectory", namespaces=ns), str(self.root))
        arguments = root.findtext(".//t:Arguments", namespaces=ns)
        self.assertEqual(arguments, subprocess.list2cmdline(self.command[1:]))
        rendered = data.decode("utf-16").lower()
        self.assertNotIn("authorization", rendered)
        self.assertNotIn("github_token", rendered)
        self.assertNotIn("gh_token", rendered)

    def test_macos_plist_uses_argument_array_and_signed_in_agent(self):
        payload = plistlib.loads(setup_device.macos_plist(self.command, self.root, self.root / "data/logs"))
        self.assertEqual(payload["Label"], setup_device.MAC_LABEL)
        self.assertEqual(payload["ProgramArguments"], self.command)
        self.assertTrue(payload["RunAtLoad"])
        self.assertEqual(payload["StartInterval"], 3600)
        self.assertNotIn("EnvironmentVariables", payload)

    def test_linux_units_quote_spaces_and_percent(self):
        command = ["/opt/My Python/python", "/tmp/100% backup/backup.py", "run"]
        service = setup_device.linux_service(command, PurePosixPath("/tmp/100% backup"))
        timer = setup_device.linux_timer()
        self.assertIn('ExecStart="/opt/My Python/python" "/tmp/100%% backup/backup.py" "run"', service)
        self.assertIn('WorkingDirectory="/tmp/100%% backup"', service)
        self.assertIn("OnStartupSec=1min", timer)
        self.assertIn("OnCalendar=hourly", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn(f"Unit={setup_device.LINUX_UNIT}.service", timer)
        self.assertEqual(setup_device.systemd_quote('/tmp/$abc/100%'), '"/tmp/$$abc/100%%"')
        self.assertIn('100%%', setup_device.desktop_exec_quote('/tmp/100%'))

    def test_fallback_loop_serializes_arguments_without_shell(self):
        source = setup_device.fallback_loop_source(["python", "/tmp/name; touch bad/backup.py", "run"])
        compile(source, "scheduler_loop.py", "exec")
        self.assertIn('"/tmp/name; touch bad/backup.py"', source)
        self.assertNotIn("shell=True", source)

    def test_dry_run_does_not_require_existing_venv(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = setup_device.backup_command(root, setup_device.venv_python(root, "linux"), root / "config.local.json")
            result = setup_device.install_linux(command, root, True, use_systemd=True)
            self.assertIn("github-backup-kit.service", result)
            self.assertIn("backup.py", result)

    def test_scheduler_identifiers_do_not_collide_with_earlier_installers(self):
        self.assertEqual(setup_device.TASK_NAME, "GitHubBackupKit")
        self.assertEqual(setup_device.MAC_LABEL, "io.github.backupkit")
        self.assertEqual(setup_device.LINUX_UNIT, "github-backup-kit")


class ArgumentTests(unittest.TestCase):
    def test_setup_rerun_checks_due_time_without_forcing_an_extra_recovery_point(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/'config.local.json').write_text('{}')
            with patch('setup_device.__file__',str(root/'setup_device.py')), \
                 patch('setup_device.check_prerequisites',return_value={'login':'test'}), \
                 patch('setup_device.install_environment'),patch('setup_device.runner_call',return_value=0) as calls:
                self.assertEqual(setup_device.main(['--no-schedule']),0)
            arguments=[call.args[3] for call in calls.call_args_list]
            self.assertIn(['run'],arguments)
            self.assertNotIn(['run','--force'],arguments)

    def test_dry_uninstall_has_no_mutations(self):
        with patch('setup_device.uninstall_scheduler') as uninstall:
            self.assertEqual(setup_device.main(['--uninstall','--dry-run']),0)
            uninstall.assert_not_called()

    def test_uninstall_and_destination_are_accepted(self):
        parsed = setup_device.parse_args(["--uninstall", "--destination", "C:/Backup"])
        self.assertTrue(parsed.uninstall)
        self.assertEqual(parsed.destination, Path("C:/Backup"))

    def test_optional_settings_default_to_preserve_existing_configuration(self):
        parsed = setup_device.parse_args([])
        self.assertIsNone(parsed.ignore_list)
        self.assertFalse(parsed.clear_ignore_list)
        self.assertIsNone(parsed.interval_days)
        self.assertIsNone(parsed.keep)
        self.assertIsNone(parsed.include_stars)

    def test_positive_settings_are_validated(self):
        parsed = setup_device.parse_args(["--interval-days", "30", "--keep", "12"])
        self.assertEqual(parsed.interval_days, 30)
        self.assertEqual(parsed.keep, 12)
        for arguments in (["--interval-days", "0"], ["--keep", "-1"], ["--keep", "many"]):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                setup_device.parse_args(arguments)

    def test_star_and_ignore_choices_are_mutually_exclusive(self):
        for arguments in (
            ["--with-stars", "--no-stars"],
            ["--ignore-list", "Archive", "--clear-ignore-list"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                setup_device.parse_args(arguments)

    def test_setup_forwards_only_explicit_optional_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch("setup_device.__file__", str(root / "setup_device.py")), \
                 patch("setup_device.check_prerequisites", return_value={"login": "example-user"}), \
                 patch("setup_device.install_environment"), \
                 patch("setup_device.runner_call", return_value=0) as calls:
                result = setup_device.main([
                    "--no-schedule", "--skip-initial", "--interval-days", "30",
                    "--keep", "12", "--no-stars", "--ignore-list", "Archive",
                ])
        self.assertEqual(result, 0)
        initialization = calls.call_args_list[0].args[3]
        self.assertEqual(
            initialization,
            [
                "init", "--destination", str((root / "data").resolve()),
                "--account", "example-user", "--interval-days", "30", "--keep", "12",
                "--no-stars", "--ignore-list", "Archive",
            ],
        )

    def test_setup_omits_unset_optional_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch("setup_device.__file__", str(root / "setup_device.py")), \
                 patch("setup_device.check_prerequisites", return_value={"login": "example-user"}), \
                 patch("setup_device.install_environment"), \
                 patch("setup_device.runner_call", return_value=0) as calls:
                result = setup_device.main(["--no-schedule", "--skip-initial"])
        self.assertEqual(result, 0)
        initialization = calls.call_args_list[0].args[3]
        self.assertEqual(
            initialization,
            ["init", "--destination", str((root / "data").resolve()), "--account", "example-user"],
        )

    def test_clear_ignore_list_is_forwarded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch("setup_device.__file__", str(root / "setup_device.py")), \
                 patch("setup_device.check_prerequisites", return_value={"login": "example-user"}), \
                 patch("setup_device.install_environment"), \
                 patch("setup_device.runner_call", return_value=0) as calls:
                result = setup_device.main([
                    "--no-schedule", "--skip-initial", "--with-stars", "--clear-ignore-list",
                ])
        self.assertEqual(result, 0)
        initialization = calls.call_args_list[0].args[3]
        self.assertEqual(initialization[-2:], ["--with-stars", "--clear-ignore-list"])


if __name__ == "__main__":
    unittest.main()
