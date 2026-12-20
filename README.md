# GitHub Backup Kit

Automatic local backups of your GitHub repositories, account profile, and starred bookmarks. Runs on **Windows, macOS, and Linux** using your own GitHub CLI credentials.

The default is a backup every **15 days**, with **six independent recovery points**. Choose a different interval, retention count, destination, or bookmark policy during setup.

## What it saves

| Data | Local copy |
|---|---|
| Owned repositories | Public/private repositories, forks, archived repositories, branches, tags, and Git history |
| Large files | Git LFS objects for all fetched history |
| Gists and wikis | Owned gists and accessible initialized wikis |
| GitHub metadata | Issues, comments, events, timelines, pull requests, reviews, discussions, labels, milestones, releases, and release assets |
| Starred bookmarks | JSON plus an offline searchable HTML catalog, grouped by GitHub lists with an Unsorted group |
| Account information | Profile, repository inventory, and backup coverage report |

Starred repositories are saved as **bookmarks**, not cloned. All stars are included by default. You can exclude one named list or disable the bookmark export entirely. No accounts, repository exclusions, or ignored-list names are built in.

Repository updates fetch missing Git objects. Metadata updates are incremental, with a full metadata reconciliation on the first and every sixth successful run. Each recovery archive contains a complete local copy, so it can be restored independently.

## Requirements

Install these before setup:

- [Python](https://www.python.org/downloads/) **3.11 or newer**, including `venv`.
- [Git](https://git-scm.com/downloads).
- [Git LFS](https://git-lfs.com/) using a current security-patched release.
- [GitHub CLI](https://cli.github.com/) (`gh`).

Download this repository using **Code → Download ZIP**, then extract it to a permanent location. Or clone it using its repository URL. Keep that folder in place: the scheduler uses absolute paths to its scripts and virtual environment.

Authenticate the account you want to back up:

```sh
gh auth login --hostname github.com
gh auth status --hostname github.com
```

Credentials must have read access to the repositories and resources you want to save. Private repository visibility depends on the token's permissions. Never paste a token into a script or Git URL.

## Windows setup

Open PowerShell in the extracted repository:

```powershell
python setup_device.py
```

Or use the wrapper:

```powershell
.\scripts\setup-windows.ps1
```

Example: monthly backups, twelve recovery points, and a different disk:

```powershell
python setup_device.py --destination 'D:\GitHub Backups' --interval-days 30 --keep 12
```

If PowerShell blocks `.ps1` files, use the Python command directly. No execution-policy change is needed. Scheduled checks use `pythonw.exe` and hidden helper processes to avoid terminal flashes.

## macOS setup

Open Terminal in the extracted repository:

```sh
python3 setup_device.py --destination "$HOME/GitHub Backups"
```

Or run the wrapper:

```sh
sh scripts/setup-macos.sh
```

Setup installs a per-user LaunchAgent. Allow access to the GitHub CLI credential store if macOS asks, then verify the installed job can authenticate without an interactive prompt.

## Linux setup

Open a terminal in the extracted repository:

```sh
python3 setup_device.py --destination "$HOME/GitHub Backups"
```

Or run the wrapper:

```sh
sh scripts/setup-linux.sh
```

Some distributions require a separate package for Python's `venv` module. Setup prefers a systemd user timer. If a user systemd manager is unavailable, it uses a graphical desktop autostart helper. The fallback requires a graphical login and is not a headless service.

## Setup options

These options work with `setup_device.py` and all three wrapper scripts.

| Option | Purpose |
|---|---|
| `--account YOUR_LOGIN` | Refuse setup if a different GitHub account is signed in |
| `--destination PATH` | Select an independent local backup folder |
| `--interval-days N` | Days between successful backups; default 15 |
| `--keep N` | Number of recovery points to retain; default 6 |
| `--ignore-list 'LIST NAME'` | Exclude bookmarks in one GitHub star list; ignore wins on overlaps |
| `--clear-ignore-list` | Remove a configured list exclusion |
| `--no-stars` | Disable bookmarks and list export |
| `--with-stars` | Enable bookmarks again |
| `--skip-initial` | Install scheduling without waiting for the first due backup |
| `--no-schedule` | Prepare a manual-only setup |
| `--dry-run` | Print the platform scheduler definition without installing it |
| `--uninstall` | Remove scheduling while keeping backup data |

For example:

```sh
python3 setup_device.py --interval-days 30 --keep 4 --ignore-list 'Archive'
python3 setup_device.py --no-stars
python3 setup_device.py --with-stars --clear-ignore-list
```

Omitted options preserve existing device settings on setup reruns. Changing bookmark scope makes a new backup due. Reinstalling unchanged settings does not force another recovery point. Use a separate destination on every device; shared network backup roots are not supported.

## How scheduling survives missed runs

The operating system runs a lightweight check at login and approximately hourly. The program stores the last complete successful backup time on disk and starts a backup only when its interval has elapsed.

| Platform | Scheduler |
|---|---|
| Windows | Task Scheduler: `GitHubBackupKit`, signed-in user, hourly and logon triggers |
| macOS | LaunchAgent: `io.github.backupkit`, login activation and hourly checks |
| Linux | systemd user timer: `github-backup-kit.timer`, or a graphical autostart fallback |

A failed or interrupted attempt does not reset the due date. An operating-system lock prevents overlapping backups. On the next available signed-in check, overdue work is retried. Nothing needs to stay open in a terminal.

The machine must be awake, online, signed in as the configured user, and able to access the backup disk and credentials. Before-login operation and headless service installation are outside this setup.

## Manual commands

Windows:

```powershell
.\.venv\Scripts\python.exe backup.py status
.\.venv\Scripts\python.exe backup.py preflight
.\.venv\Scripts\python.exe backup.py run
.\.venv\Scripts\python.exe backup.py run --force
.\.venv\Scripts\python.exe backup.py verify
```

macOS/Linux:

```sh
./.venv/bin/python backup.py status
./.venv/bin/python backup.py preflight
./.venv/bin/python backup.py run
./.venv/bin/python backup.py run --force
./.venv/bin/python backup.py verify
```

`run --force` intentionally creates a new point immediately and counts toward retention. `verify` checks every retained archive's SHA-256 manifest. Use `verify --archive PATH` to check one archive. Put `--config PATH` **before** the command when selecting another configuration.

Open `data/working/stars/starred_repositories.html` in a browser to browse saved bookmarks. Custom destinations use the same `working/stars` layout. Search and list filters work offline; following a repository link still requires its host.

### Exclude or include owned repositories

Find numeric repository IDs in `data/working/inventory.json`, then use:

```sh
./.venv/bin/python backup.py exclude-repository REPOSITORY_ID
./.venv/bin/python backup.py include-repository REPOSITORY_ID
```

These are local backup choices; they do not modify GitHub. Scope changes make a new backup due and preserve existing saved data. If a previously seen repository disappears, check token access first. After confirming a deletion or transfer, use `accept-missing REPOSITORY_ID` to preserve its existing local copy without blocking future backups.

## Storage and recovery points

```text
config.local.json       Device settings and paths; never commit this file
data/
  .backup-root.json     Destination identity guard
  state.json           Last attempt, last success, and due-time state
  events.jsonl         Progress and controlled error messages
  working/             Incrementally updated Git and metadata
  snapshots/           Independent ZIP recovery points
```

Allow space for the working copy, retained points, and the next new archive. Each point includes the full payload, not just changes. GitHub's reported repository size does not include every LFS object or release asset. Archives use ZIP64 support and store payloads without recompression.

A new archive is verified before atomic publication. Older points are expired only after verifying every point that would remain. If cleanup encounters corruption, it preserves older points and records a warning. The number of archives can temporarily exceed `--keep` until cleanup is safe.

Prior points preserve branch tips that were later deleted or force-pushed. This protects states captured by retained backups, not every intermediate change or expired point. Keep a second physical copy if disk loss is part of your recovery plan.

## Between backups: daily refresh, alerts, restore test

A second Windows task, `GithubLocalBackup-Maintenance`, runs `backup.py maintain` at sign-in and hourly. Register it once with `.venv\Scripts\python.exe register_maintenance.py` (`--dry-run` shows it, `--remove` deletes it). It does three jobs and never creates a recovery point:

1. **Daily mirror refresh.** About once a day it fetches new commits into `data\working\repositories\ID\repository.git`, and clones new repositories. This working copy is a normal bare Git mirror, so you can clone it directly. It is fresher than the ZIP but is **not** a verified, independent recovery point. It skips when a full backup is due within 3 hours or is running.
2. **Alerts.** It raises a Windows notification and writes `data\ALERTS.txt` when: no full backup for more than the interval plus 5 days (20 days by default), the last full backup failed, the GitHub access check keeps failing (over 6 hours), the daily refresh has not succeeded for 3 days, the restore test failed or has not passed for 45 days, or the backup drive has under 3 GB free. It repeats once a day until fixed. Test it with `backup.py maintain --test-notification`.
3. **Monthly restore test.** It verifies every checksum in the newest ZIP, extracts one random non-empty repository, runs `git fsck`, clones it, and checks that the commit and files match. It deletes its temporary files afterward. Run it now with `backup.py maintain --selftest`.

`backup.py status` shows the maintenance state. Force a refresh with `backup.py maintain --refresh`.

## Restore without GitHub

Restore into a **new directory**. Examples for macOS/Linux:

```sh
./.venv/bin/python backup.py restore data/snapshots/ARCHIVE.zip "$HOME/Recovered GitHub"
GIT_LFS_SKIP_SMUDGE=1 git clone "$HOME/Recovered GitHub/repositories/REPOSITORY_ID/repository.git" "$HOME/Recovered project"
```

Windows:

```powershell
.\.venv\Scripts\python.exe backup.py restore 'data\snapshots\ARCHIVE.zip' 'C:\Recovery\GitHub'
$env:GIT_LFS_SKIP_SMUDGE = '1'
git clone 'C:\Recovery\GitHub\repositories\REPOSITORY_ID\repository.git' 'C:\Recovery\Project'
Remove-Item Env:GIT_LFS_SKIP_SMUDGE
```

The restore command validates the archive and recreates required empty Git directories. Use the included inventory to map IDs to repository names. Bare mirrors can also be read using `git --git-dir PATH show BRANCH:path/to/file`.

For offline LFS recovery, copy the restored mirror's `lfs/objects` directory into the new checkout's `.git/lfs/objects`, then run `git lfs checkout` in that checkout. Git files and LFS objects are verified independently. Wikis and gists are separate mirrors.

To restore to another Git host, create an empty destination repository and use `git push --mirror NEW_URL` from the recovered bare mirror. This replaces the destination refs. Transfer LFS objects separately with `git lfs push --all NEW_URL`.

GitHub metadata remains readable archival JSON. It cannot recreate original issue/PR numbers, authors, timestamps, or every cross-reference exactly.

## Privacy and limitations

- The program reads GitHub and writes local files. It does not push repository changes or upload backups.
- Credentials stay in the device's GitHub CLI credential store. Tokens are not placed in command arguments, Git remotes, logs, HTML, or archives.
- Backup data can contain private source code and discussions. Keep it outside published repositories and unrelated cloud-sync folders. `.gitignore` does not exclude files from ordinary folder copying.
- GitHub.com personal-owned repositories are supported. Organization-owned repositories and GitHub Enterprise are outside this scope.
- A token can hide private resources. Inventory checks detect many visibility problems but cannot prove access to resources GitHub does not reveal.
- Uninitialized and inaccessible wiki endpoints cannot always be distinguished; coverage records that uncertainty. Previously backed-up wiki failures stop a run.
- Linked attachments, external images, Actions history/artifacts, packages, secrets/settings, external submodules, and build dependencies are not downloaded automatically.
- API exports can change while a backup runs. Manifests record a capture interval, not an account-wide atomic instant.
- Physical power-loss recovery and real scheduler registration on every OS require device testing. See [testing](docs/testing.md).

## Updating and uninstalling

Scheduled checks never upgrade dependencies. Review source and `requirements.txt`, keep a verified recovery point, then rerun setup to update the isolated environment and scheduler.

```sh
python3 setup_device.py --uninstall
```

On Windows use `python` instead of `python3`. Uninstall removes scheduling and preserves configuration and backups. Moving the program folder requires updating the scheduler by rerunning setup. Moving the data root is a separate migration; setup refuses to overwrite or silently adopt an unrelated nonempty folder.

## Development

```sh
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python -m unittest discover -s tests -v
```

On Windows use `.venv\Scripts\python.exe`. Tests use temporary local repositories and mocked GitHub responses; no personal token is needed. CI runs the suite on Windows, Linux, and macOS.

Metadata export uses the pinned [python-github-backup](https://github.com/josegonzalez/python-github-backup) package. The wrapper owns Git copies, LFS verification, star-list filtering, scheduling, checkpoint recovery, retention, and archive restore.

Licensed under the [MIT License](LICENSE).
