#!/usr/bin/env python3
"""Install the local GitHub backup and its per-user scheduler.

This file deliberately uses only the Python standard library.  Scheduled jobs
call the isolated virtual environment created by this installer; they never
perform package upgrades themselves.
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import plistlib
import signal
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable, Sequence


TASK_NAME = "GitHubBackupKit"
MAC_LABEL = "io.github.backupkit"
LINUX_UNIT = "github-backup-kit"
WINDOWS_TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class SetupError(RuntimeError):
    """A setup failure whose message is safe to show to the user."""


def run(
    command: Sequence[str | os.PathLike[str]],
    *,
    check: bool = True,
    capture: bool = False,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    args = [os.fspath(item) for item in command]
    try:
        return subprocess.run(
            args,
            check=check,
            text=True,
            capture_output=capture,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,
        )
    except FileNotFoundError as exc:
        raise SetupError(f"Required command was not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"Command timed out: {Path(args[0]).name}") from exc
    except subprocess.CalledProcessError as exc:
        raise SetupError(f"{Path(args[0]).name} failed with exit code {exc.returncode}; check prerequisites and backup status") from None


def current_platform(override: str | None = None) -> str:
    if override:
        return override
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    raise SetupError(f"Unsupported operating system: {sys.platform}")


def venv_python(root: Path, platform_name: str) -> Path:
    return root / ".venv" / ("Scripts/python.exe" if platform_name == "windows" else "bin/python")


def backup_command(root: Path, python: Path, config: Path, command: str = "run") -> list[str]:
    pythonw = python.with_name('pythonw.exe')
    executable = pythonw if os.name == 'nt' and pythonw.exists() else python
    result = [os.fspath(executable), os.fspath(root / "backup.py"), "--config", os.fspath(config), command]
    if command == 'run':
        result.append('--check-context')
    return result


def check_prerequisites(root: Path) -> dict[str, str]:
    if sys.version_info < (3, 11):
        raise SetupError("Python 3.11 or newer is required")
    if not (root / "backup.py").is_file():
        raise SetupError(f"backup.py is missing from {root}")
    if not (root / "requirements.txt").is_file():
        raise SetupError(f"requirements.txt is missing from {root}")

    found: dict[str, str] = {}
    for name in ("git", "gh"):
        executable = shutil.which(name)
        if not executable:
            raise SetupError(f"{name} is required and was not found on PATH")
        found[name] = executable
    lfs = run([found["git"], "lfs", "version"], capture=True, timeout=30)
    found["git-lfs"] = (lfs.stdout or "git-lfs available").strip().splitlines()[0]
    run([found["gh"], "auth", "status"], capture=True, timeout=30)
    identity = run([found["gh"], "api", "user", "--jq", ".login"], capture=True, timeout=30)
    login = identity.stdout.strip()
    if not login:
        raise SetupError("GitHub CLI did not return an authenticated account")
    found["login"] = login
    return found


def install_environment(root: Path, python: Path) -> None:
    if not python.exists():
        run([sys.executable, "-m", "venv", root / ".venv"], timeout=300)
    run([python, "-m", "pip", "install", "--disable-pip-version-check", "-r", root / "requirements.txt"], timeout=900)


def windows_task_xml(command: Sequence[str], root: Path, user_id: str, start: dt.datetime | None = None) -> bytes:
    start = start or (dt.datetime.now().astimezone() + dt.timedelta(minutes=2))
    ET.register_namespace("", WINDOWS_TASK_NS)
    task = ET.Element(f"{{{WINDOWS_TASK_NS}}}Task", {"version": "1.4"})
    registration = ET.SubElement(task, f"{{{WINDOWS_TASK_NS}}}RegistrationInfo")
    ET.SubElement(registration, f"{{{WINDOWS_TASK_NS}}}Description").text = (
        "Checks hourly after sign-in and runs the local GitHub backup when it is due."
    )
    triggers = ET.SubElement(task, f"{{{WINDOWS_TASK_NS}}}Triggers")
    logon = ET.SubElement(triggers, f"{{{WINDOWS_TASK_NS}}}LogonTrigger")
    ET.SubElement(logon, f"{{{WINDOWS_TASK_NS}}}Enabled").text = "true"
    ET.SubElement(logon, f"{{{WINDOWS_TASK_NS}}}UserId").text = user_id
    calendar = ET.SubElement(triggers, f"{{{WINDOWS_TASK_NS}}}CalendarTrigger")
    ET.SubElement(calendar, f"{{{WINDOWS_TASK_NS}}}StartBoundary").text = start.isoformat(timespec="seconds")
    ET.SubElement(calendar, f"{{{WINDOWS_TASK_NS}}}Enabled").text = "true"
    repetition = ET.SubElement(calendar, f"{{{WINDOWS_TASK_NS}}}Repetition")
    ET.SubElement(repetition, f"{{{WINDOWS_TASK_NS}}}Interval").text = "PT1H"
    ET.SubElement(repetition, f"{{{WINDOWS_TASK_NS}}}Duration").text = "P1D"
    ET.SubElement(repetition, f"{{{WINDOWS_TASK_NS}}}StopAtDurationEnd").text = "false"
    schedule = ET.SubElement(calendar, f"{{{WINDOWS_TASK_NS}}}ScheduleByDay")
    ET.SubElement(schedule, f"{{{WINDOWS_TASK_NS}}}DaysInterval").text = "1"
    principals = ET.SubElement(task, f"{{{WINDOWS_TASK_NS}}}Principals")
    principal = ET.SubElement(principals, f"{{{WINDOWS_TASK_NS}}}Principal", {"id": "Author"})
    ET.SubElement(principal, f"{{{WINDOWS_TASK_NS}}}UserId").text = user_id
    ET.SubElement(principal, f"{{{WINDOWS_TASK_NS}}}LogonType").text = "InteractiveToken"
    ET.SubElement(principal, f"{{{WINDOWS_TASK_NS}}}RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, f"{{{WINDOWS_TASK_NS}}}Settings")
    values = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "StartWhenAvailable": "true",
        "RunOnlyIfNetworkAvailable": "false",
        "Enabled": "true",
        "Hidden": "false",
        "ExecutionTimeLimit": "PT12H",
    }
    for key, value in values.items():
        ET.SubElement(settings, f"{{{WINDOWS_TASK_NS}}}{key}").text = value
    restart = ET.SubElement(settings, f"{{{WINDOWS_TASK_NS}}}RestartOnFailure")
    ET.SubElement(restart, f"{{{WINDOWS_TASK_NS}}}Interval").text = "PT5M"
    ET.SubElement(restart, f"{{{WINDOWS_TASK_NS}}}Count").text = "3"
    actions = ET.SubElement(task, f"{{{WINDOWS_TASK_NS}}}Actions", {"Context": "Author"})
    execute = ET.SubElement(actions, f"{{{WINDOWS_TASK_NS}}}Exec")
    ET.SubElement(execute, f"{{{WINDOWS_TASK_NS}}}Command").text = command[0]
    ET.SubElement(execute, f"{{{WINDOWS_TASK_NS}}}Arguments").text = subprocess.list2cmdline(list(command[1:]))
    ET.SubElement(execute, f"{{{WINDOWS_TASK_NS}}}WorkingDirectory").text = os.fspath(root)
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def macos_plist(command: Sequence[str], root: Path, logs: Path) -> bytes:
    payload = {
        "Label": MAC_LABEL,
        "ProgramArguments": list(command),
        "WorkingDirectory": os.fspath(root),
        "RunAtLoad": True,
        "StartInterval": 3600,
        "ProcessType": "Background",
        "StandardOutPath": os.fspath(logs / "scheduler.stdout.log"),
        "StandardErrorPath": os.fspath(logs / "scheduler.stderr.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def systemd_quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise SetupError("Scheduler paths cannot contain line breaks")
    return '"' + value.replace("%", "%%").replace('$', '$$').replace("\\", "\\\\").replace('"', '\\"') + '"'


def linux_service(command: Sequence[str], root: Path) -> str:
    arguments = " ".join(systemd_quote(item) for item in command)
    return "\n".join(
        (
            "[Unit]",
            "Description=Periodic local GitHub backup due check",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={systemd_quote(os.fspath(root))}",
            f"ExecStart={arguments}",
            "TimeoutStartSec=12h",
            "Restart=on-failure",
            "RestartSec=5min",
            "",
        )
    )


def linux_timer() -> str:
    return "\n".join(
        (
            "[Unit]",
            "Description=Check whether the local GitHub backup is due",
            "",
            "[Timer]",
            "OnStartupSec=1min",
            "OnCalendar=hourly",
            "Persistent=true",
            f"Unit={LINUX_UNIT}.service",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        )
    )


def desktop_exec_quote(value: str) -> str:
    # Desktop Entry Exec quoting: backslashes and quotes are escaped inside a
    # double-quoted argument.  A leading path remains a single argument.
    return '"' + value.replace('%','%%').replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$") + '"'


def fallback_loop_source(command: Sequence[str]) -> str:
    serialized = json.dumps(list(command), ensure_ascii=True)
    return (
        "import subprocess, time, fcntl, pathlib, sys, os\n"
        "lock = pathlib.Path(__file__).with_suffix('.lock').open('a')\n"
        "try:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except BlockingIOError:\n"
        "    sys.exit(0)\n"
        "pathlib.Path(__file__).with_suffix('.pid').write_text(str(os.getpid()))\n"
        f"command = {serialized}\n"
        "while True:\n"
        "    try:\n"
        "        subprocess.run(command, check=False, timeout=43200)\n"
        "    except (OSError, subprocess.TimeoutExpired):\n"
        "        pass\n"
        "    time.sleep(3600)\n"
    )


def stop_linux_fallback() -> None:
    loop_file = Path.home() / '.local' / 'share' / LINUX_UNIT / 'scheduler_loop.py'
    pid_file = loop_file.with_suffix('.pid')
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text())
            command_line = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
            if os.fsencode(loop_file) in command_line:
                os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError):
            pass
        pid_file.unlink(missing_ok=True)


def install_windows(command: Sequence[str], root: Path, dry_run: bool) -> str:
    whoami = run(["whoami"], capture=True, timeout=30).stdout.strip() if not dry_run else "DOMAIN\\CurrentUser"
    xml = windows_task_xml(command, root, whoami)
    if dry_run:
        return xml.decode("utf-16")
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as stream:
        task_file = Path(stream.name)
        stream.write(xml)
    try:
        run(["schtasks.exe", "/Create", "/TN", TASK_NAME, "/XML", task_file, "/F"], timeout=60)
        run(["schtasks.exe", "/Query", "/TN", TASK_NAME], capture=True, timeout=30)
    finally:
        task_file.unlink(missing_ok=True)
    return f"Windows task {TASK_NAME} registered"


def install_macos(command: Sequence[str], root: Path, logs: Path, dry_run: bool) -> str:
    data = macos_plist(command, root, logs)
    destination = Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
    if dry_run:
        return data.decode("utf-8")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, os.fspath(destination)], check=False, capture_output=True)
    run(["launchctl", "bootstrap", domain, destination], timeout=60)
    run(["launchctl", "print", f"{domain}/{MAC_LABEL}"], capture=True, timeout=30)
    return f"LaunchAgent {MAC_LABEL} registered"


def systemd_available() -> bool:
    if not shutil.which("systemctl"):
        return False
    result = subprocess.run(
        ["systemctl", "--user", "show-environment"],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return result.returncode == 0


def install_linux(command: Sequence[str], root: Path, dry_run: bool, use_systemd: bool | None = None) -> str:
    service = linux_service(command, root)
    timer = linux_timer()
    available = systemd_available() if use_systemd is None and not dry_run else (use_systemd is not False)
    if dry_run:
        return service + "\n--- timer ---\n" + timer
    if available:
        stop_linux_fallback()
        (Path.home()/'.config'/'autostart'/f'{LINUX_UNIT}.desktop').unlink(missing_ok=True)
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / f"{LINUX_UNIT}.service").write_text(service, encoding="utf-8")
        (unit_dir / f"{LINUX_UNIT}.timer").write_text(timer, encoding="utf-8")
        run(["systemctl", "--user", "daemon-reload"], timeout=30)
        run(["systemctl", "--user", "enable", "--now", f"{LINUX_UNIT}.timer"], timeout=60)
        run(["systemctl", "--user", "is-enabled", f"{LINUX_UNIT}.timer"], capture=True, timeout=30)
        return f"systemd user timer {LINUX_UNIT}.timer registered"

    runtime = Path.home() / ".local" / "share" / LINUX_UNIT
    autostart = Path.home() / ".config" / "autostart"
    runtime.mkdir(parents=True, exist_ok=True)
    autostart.mkdir(parents=True, exist_ok=True)
    loop_file = runtime / "scheduler_loop.py"
    loop_file.write_text(fallback_loop_source(command), encoding="utf-8")
    desktop = "\n".join(
        (
            "[Desktop Entry]",
            "Type=Application",
            "Name=GitHub Local Backup",
            f"Exec={desktop_exec_quote(sys.executable)} {desktop_exec_quote(os.fspath(loop_file))}",
            "Terminal=false",
            "X-GNOME-Autostart-enabled=true",
            "",
        )
    )
    (autostart / f"{LINUX_UNIT}.desktop").write_text(desktop, encoding="utf-8")
    subprocess.Popen([sys.executable, os.fspath(loop_file)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return "desktop autostart fallback registered (runs only during a graphical sign-in session)"


def uninstall_scheduler(platform_name: str) -> None:
    if platform_name == "windows":
        result = subprocess.run(["schtasks.exe", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
        if result.returncode != 0:
            raise SetupError(f"Windows task {TASK_NAME} was not removed; it may be absent or inaccessible")
    elif platform_name == "macos":
        destination = Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", domain, os.fspath(destination)], check=False, capture_output=True)
        destination.unlink(missing_ok=True)
    else:
        stop_linux_fallback()
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        if shutil.which('systemctl'):
            subprocess.run(["systemctl", "--user", "disable", "--now", f"{LINUX_UNIT}.timer"], check=False)
        (unit_dir / f"{LINUX_UNIT}.timer").unlink(missing_ok=True)
        (unit_dir / f"{LINUX_UNIT}.service").unlink(missing_ok=True)
        if shutil.which('systemctl'):
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        (Path.home() / ".config" / "autostart" / f"{LINUX_UNIT}.desktop").unlink(missing_ok=True)
        (Path.home() / ".local" / "share" / LINUX_UNIT / "scheduler_loop.py").unlink(missing_ok=True)


def register_scheduler(platform_name: str, command: Sequence[str], root: Path, logs: Path, dry_run: bool) -> str:
    if not dry_run:
        logs.mkdir(parents=True, exist_ok=True)
    if platform_name == "windows":
        return install_windows(command, root, dry_run)
    if platform_name == "macos":
        return install_macos(command, root, logs, dry_run)
    return install_linux(command, root, dry_run)


def exercise_scheduler(platform_name: str, config: Path | None = None) -> None:
    """Start one due check through the installed per-user scheduler.

    This is called only after a successful initial backup, so the action should
    be a fast no-op.  It proves that the scheduler can launch in its real user
    context without starting another full transfer.
    """
    started=dt.datetime.now(dt.timezone.utc)
    if platform_name == "windows":
        run(["schtasks.exe", "/Run", "/TN", TASK_NAME], timeout=30)
    elif platform_name == "macos":
        run(["launchctl", "kickstart", f"gui/{os.getuid()}/{MAC_LABEL}"], timeout=30)
    elif systemd_available():
        run(["systemctl", "--user", "start", f"{LINUX_UNIT}.service"], timeout=43200)
    else:
        stop_linux_fallback()
        time.sleep(1)
        loop_file=Path.home()/'.local'/'share'/LINUX_UNIT/'scheduler_loop.py'
        subprocess.Popen([sys.executable,os.fspath(loop_file)],stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    if config:
        settings=json.loads(config.read_text(encoding='utf-8'))
        state_path=Path(settings['destination'])/'state.json'
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            state=json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
            checked=state.get('last_context_check_at')
            if checked and dt.datetime.fromisoformat(checked)>=started:
                return
            time.sleep(1)
        raise SetupError('The scheduler launched, but its signed-in credential check was not confirmed. Inspect task status and credentials.')


def runner_call(python: Path, root: Path, config: Path, arguments: Iterable[str], *, check: bool = True) -> int:
    result = run([python, root / "backup.py", "--config", config, *arguments], check=check, timeout=43200)
    return result.returncode


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    def positive_integer(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError("must be a positive integer") from None
        if number <= 0:
            raise argparse.ArgumentTypeError("must be a positive integer")
        return number

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, help="Local backup data directory (default: project/data)")
    parser.add_argument("--account", help="Expected GitHub login (default: current gh login)")
    parser.add_argument(
        "--interval-days",
        type=positive_integer,
        default=None,
        metavar="DAYS",
        help="Days between recovery points (new setup default: 15; preserves existing settings when omitted)",
    )
    parser.add_argument(
        "--keep",
        type=positive_integer,
        default=None,
        metavar="COUNT",
        help="Recovery points to retain (new setup default: 6; preserves existing settings when omitted)",
    )
    stars = parser.add_mutually_exclusive_group()
    stars.add_argument(
        "--with-stars",
        dest="include_stars",
        action="store_true",
        help="Export starred repositories and GitHub lists (enabled for new setups)",
    )
    stars.add_argument(
        "--no-stars",
        dest="include_stars",
        action="store_false",
        help="Do not export starred repositories or GitHub lists",
    )
    parser.set_defaults(include_stars=None)
    ignored = parser.add_mutually_exclusive_group()
    ignored.add_argument(
        "--ignore-list",
        help="GitHub star-list name to exclude (default: none; preserves existing settings when omitted)",
    )
    ignored.add_argument(
        "--clear-ignore-list",
        action="store_true",
        help="Clear a previously configured ignored GitHub star list",
    )
    parser.add_argument("--skip-initial", action="store_true", help="Install without the first backup due check")
    parser.add_argument("--no-schedule", action="store_true", help="Prepare and validate the backup without scheduling it")
    parser.add_argument("--uninstall", action="store_true", help="Remove scheduling; preserve configuration and backups")
    parser.add_argument("--dry-run", action="store_true", help="Print the scheduler definition without changing the scheduler")
    parser.add_argument("--platform", choices=("windows", "macos", "linux"), help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(__file__).resolve().parent
    platform_name = current_platform(args.platform)
    if args.uninstall:
        if args.dry_run:
            print(f'Would remove the {platform_name} scheduler; backup data would be preserved.')
            return 0
        uninstall_scheduler(platform_name)
        print("Scheduling removed. Existing configuration and backup data were preserved.")
        return 0
    config = root / "config.local.json"
    existing = json.loads(config.read_text(encoding='utf-8')) if config.exists() else {}
    destination = (args.destination or Path(existing.get('destination', root / 'data'))).expanduser().resolve()
    if not destination.is_absolute():
        raise SetupError("The backup destination must be an absolute path")

    if args.dry_run:
        python = venv_python(root, platform_name)
        scheduled = backup_command(root, python, config)
        print(register_scheduler(platform_name, scheduled, root, destination / "logs", True))
        return 0

    dependencies = check_prerequisites(root)
    account = args.account or dependencies["login"]
    if account.casefold() != dependencies["login"].casefold():
        raise SetupError(
            f"GitHub CLI is authenticated as {dependencies['login']}, but setup expected {account}. "
            "Authenticate the intended account before retrying."
        )
    python = venv_python(root, platform_name)
    install_environment(root, python)
    initialization = ["init", "--destination", os.fspath(destination), "--account", account]
    if args.interval_days is not None:
        initialization += ["--interval-days", str(args.interval_days)]
    if args.keep is not None:
        initialization += ["--keep", str(args.keep)]
    if args.include_stars is True:
        initialization.append("--with-stars")
    elif args.include_stars is False:
        initialization.append("--no-stars")
    if args.ignore_list is not None:
        initialization += ["--ignore-list", args.ignore_list]
    elif args.clear_ignore_list:
        initialization.append("--clear-ignore-list")
    runner_call(python,root,config,initialization)
    runner_call(python, root, config, ["preflight"])
    scheduled = backup_command(root, python, config)
    schedule_result = "Scheduling disabled by request"
    if not args.no_schedule:
        schedule_result = register_scheduler(platform_name, scheduled, root, destination / "logs", False)
    print(schedule_result)

    if not args.skip_initial:
        initial = runner_call(python, root, config, ["run"], check=False)
        if initial:
            schedule_note = 'Scheduling remains installed for retries.' if not args.no_schedule else 'Scheduling was not installed.'
            raise SetupError('The initial backup failed. '+schedule_note+' Run backup.py status for details.')
        if not args.no_schedule:
            exercise_scheduler(platform_name, config)
    runner_call(python, root, config, ["status"])
    print(f"Setup complete for GitHub account {account}. Configuration: {config}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SetupError as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        raise SystemExit(1)
