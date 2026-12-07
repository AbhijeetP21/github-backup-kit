from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
import warnings
import zipfile

from backup_app.archives import create_archive, restore_archive, verify_archive
from backup_app.runtime import BackupError, long_path
from backup_app.core import remove_inside


def _record(name: str, content: bytes) -> dict[str, object]:
    return {
        "path": name,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def _write_zip(path: Path, entries: list[tuple[str, bytes]], records=None) -> None:
    if records is None:
        records = [_record(name, content) for name, content in entries]
    manifest = {"schema_version": 1, "run_id": "test", "files": records}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(path, "w", allowZip64=True) as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for name, content in entries:
                archive.writestr(name, content)


class ArchiveTests(unittest.TestCase):
    def test_deep_paths_restore_beyond_windows_legacy_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            working=long_path(root/'working')
            destination=root/('restore-'+'x'*70)
            snapshots=root/'snapshot-parent'/('d'*120)/('e'*120)
            try:
                relative=Path('a'*65)/('b'*65)/('c'*65+'.json')
                source=working/relative
                source.parent.mkdir(parents=True)
                source.write_text('deep backup data',encoding='utf-8')
                archive,_=create_archive(working,snapshots,'deep',{})
                restore_archive(archive,destination)
                self.assertEqual((long_path(destination)/relative).read_text(encoding='utf-8'),'deep backup data')
            finally:
                for folder in (root/'working',destination,root/'snapshot-parent'):
                    if long_path(folder).exists():remove_inside(folder,root)

    def test_create_verify_and_restore_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            working = root / "working"
            snapshots = root / "snapshots"
            working.joinpath("nested").mkdir(parents=True)
            working.joinpath("nested", "data.txt").write_text("hello\n", encoding="utf-8")
            working.joinpath("unicode-ü.bin").write_bytes(b"\x00\x01\xff")

            archive, created_manifest = create_archive(
                working, snapshots, "run-001", {"started_at": "2026-01-01T00:00:00Z"}
            )
            verified_manifest = verify_archive(archive)
            destination = root / "restored"
            restored_manifest = restore_archive(archive, destination)

            self.assertEqual(created_manifest, verified_manifest)
            self.assertEqual(verified_manifest, restored_manifest)
            self.assertEqual(destination.joinpath("nested", "data.txt").read_text(encoding="utf-8"), "hello\n")
            self.assertEqual(destination.joinpath("unicode-ü.bin").read_bytes(), b"\x00\x01\xff")
            self.assertTrue(destination.joinpath("manifest.json").is_file())
            self.assertFalse(snapshots.joinpath("run-001.zip.part").exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX symbolic-link paths')
    def test_linked_parent_is_supported_but_payload_links_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real = root / 'real'
            real.mkdir()
            linked = root / 'linked'
            linked.symlink_to(real, target_is_directory=True)
            working = linked / 'working'
            working.mkdir()
            (working / 'data').write_text('payload')
            archive, _ = create_archive(working, linked / 'snapshots', 'valid', {})
            self.assertEqual(len(verify_archive(archive)['files']), 1)
            (working / 'unsafe-link').symlink_to(real)
            with self.assertRaisesRegex(BackupError, 'Symlinks'):
                create_archive(working, linked / 'snapshots', 'invalid', {})

    def test_checksum_tamper_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary, "tampered.zip")
            expected = _record("data.txt", b"original")
            _write_zip(archive, [("data.txt", b"modified")], records=[expected])
            with self.assertRaisesRegex(BackupError, "checksum mismatch"):
                verify_archive(archive)

    def test_path_traversal_is_rejected_before_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "traversal.zip"
            _write_zip(archive, [("../outside.txt", b"escape")])
            with self.assertRaisesRegex(BackupError, "Unsafe archive path"):
                verify_archive(archive)
            with self.assertRaises(BackupError):
                restore_archive(archive, root / "restored")
            self.assertFalse(root.joinpath("outside.txt").exists())
            self.assertFalse(root.joinpath("restored").exists())

    def test_duplicate_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary, "duplicate.zip")
            entries = [("same.txt", b"one"), ("same.txt", b"two")]
            _write_zip(archive, entries, records=[_record("same.txt", b"one")])
            with self.assertRaisesRegex(BackupError, "Duplicate archive names"):
                verify_archive(archive)

    def test_case_colliding_members_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary, "collision.zip")
            entries = [("Folder/File.txt", b"one"), ("folder/file.TXT", b"two")]
            _write_zip(archive, entries)
            with self.assertRaisesRegex(BackupError, "Duplicate archive names"):
                verify_archive(archive)

    def test_restore_requires_a_new_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "valid.zip"
            _write_zip(archive, [("data.txt", b"value")])
            destination = root / "existing"
            destination.mkdir()
            with self.assertRaisesRegex(BackupError, "new folder"):
                restore_archive(archive, destination)


if __name__ == "__main__":
    unittest.main()
