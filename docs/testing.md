# Testing and platform verification

Run `python -m unittest discover -s tests -v` using the project's isolated Python environment. Git and Git LFS must be on PATH for the offline Git/LFS integration tests.

The suite covers due-time boundaries, configurable scheduling, failed attempts, scope changes, interrupted publication, retention with corrupt points, archive checksums and traversal, long Windows paths, kernel locks, child-process cleanup, release-asset downloads, star-list pagination/exclusions, and HTML escaping.

Integration fixtures create temporary local Git repositories. They test recovery after a force push and branch deletion, a push into a new local bare remote, and restoration of current and historical LFS objects. They do not contact GitHub or require credentials.

GitHub Actions runs the tests on Windows, Linux, and macOS. CI validates the code and generated scheduler definitions. It does not sign into a real GitHub account, register a real desktop scheduler, unlock a keychain, reboot a computer, or induce physical power loss.

Before relying on a new device:

1. Run setup and inspect `backup.py status`.
2. Confirm a complete recovery point exists and `backup.py verify` passes.
3. Restore it into a new folder and read important files offline.
4. Check Task Scheduler, `launchctl`, or `systemctl --user` for a successful real scheduled run.
5. Confirm the next due date persists after signing out or restarting.

No automated suite proves recovery from every hardware, permission, or service failure. Coverage reports and logs identify skipped or inaccessible resources.
