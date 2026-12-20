#!/usr/bin/env python3
"""Register the Windows task that runs `backup.py maintain` (hourly check, about daily work).

Run with the isolated Python:  .venv\\Scripts\\python.exe register_maintenance.py [--dry-run | --remove]
The main GithubLocalBackup task is not changed.
"""
from __future__ import annotations
import argparse
from pathlib import Path
import tempfile

import setup_device as sd

TASK_NAME = "GithubLocalBackup-Maintenance"
ROOT = Path(__file__).resolve().parent


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print the task XML only")
    parser.add_argument("--remove", action="store_true", help="delete the maintenance task")
    parser.add_argument("--config", type=Path, default=ROOT/"config.local.json")
    args = parser.parse_args(argv)
    if sd.os.name != "nt":
        raise SystemExit("This helper registers a Windows task only. Schedule `backup.py maintain` hourly on other systems.")
    if args.remove:
        sd.run(["schtasks.exe", "/Delete", "/TN", TASK_NAME, "/F"], timeout=60)
        print(f"Removed {TASK_NAME}")
        return 0
    python = sd.venv_python(ROOT, "windows")
    command = sd.backup_command(ROOT, python, args.config.resolve(), "maintain")
    whoami = "DOMAIN\\CurrentUser" if args.dry_run else sd.run(["whoami"], capture=True, timeout=30).stdout.strip()
    xml = sd.windows_task_xml(command, ROOT, whoami)
    if args.dry_run:
        print(xml.decode("utf-16"))
        return 0
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as stream:
        task_file = Path(stream.name)
        stream.write(xml)
    try:
        sd.run(["schtasks.exe", "/Create", "/TN", TASK_NAME, "/XML", task_file, "/F"], timeout=60)
        sd.run(["schtasks.exe", "/Query", "/TN", TASK_NAME], capture=True, timeout=30)
    finally:
        task_file.unlink(missing_ok=True)
    print(f"Registered {TASK_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
