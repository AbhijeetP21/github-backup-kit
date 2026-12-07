from pathlib import Path
import hashlib
import json
import tempfile
import unittest
from types import SimpleNamespace
from backup_app.backend import atomic_asset_download,validate_release_assets,engine_arguments


class AssetTests(unittest.TestCase):
    def test_pinned_engine_enables_issue_data_without_unfiltered_stars(self):
        from github_backup.github_backup import parse_args
        args=parse_args(engine_arguments({'account':'test','output':'unused','full':False}))
        self.assertTrue(args.include_issues)
        self.assertTrue(args.include_issue_comments)
        self.assertTrue(args.include_issue_events)
        self.assertTrue(args.include_issue_timeline)
        self.assertTrue(args.include_pulls)
        self.assertTrue(args.incremental)
        self.assertFalse(args.include_starred)
        self.assertFalse(args.all_starred)
        self.assertFalse(args.include_everything)

    def test_cache_requires_identity_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'asset.bin';guard=SimpleNamespace(warnings=0);calls=[]
            def download(url,path):calls.append(url);Path(path).write_bytes(url.encode())
            atomic_asset_download(download,guard,'asset/1',target)
            atomic_asset_download(download,guard,'asset/1',target)
            self.assertEqual(len(calls),1)
            target.write_bytes(b'corrupt')
            atomic_asset_download(download,guard,'asset/1',target)
            self.assertEqual(len(calls),2)
            atomic_asset_download(download,guard,'asset/2',target)
            self.assertEqual(target.read_bytes(),b'asset/2')

    def test_partial_download_does_not_replace_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'asset.bin';target.write_bytes(b'previous');guard=SimpleNamespace(warnings=0)
            def download(url,path):Path(path).write_bytes(b'partial');guard.warnings+=1
            with self.assertRaises(RuntimeError):atomic_asset_download(download,guard,'asset/2',target)
            self.assertEqual(target.read_bytes(),b'previous')
            self.assertFalse(list(Path(tmp).glob('*.download')))

    def test_incomplete_asset_is_rejected_and_removed_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);releases=root/'repositories'/'project'/'releases';releases.mkdir(parents=True)
            payload={'assets':[{'name':'file.bin','size':4,'digest':'sha256:'+hashlib.sha256(b'good').hexdigest()}]}
            (releases/'v1.json').write_text(json.dumps(payload))
            assets=releases/'v1';assets.mkdir();target=assets/'file.bin';target.write_bytes(b'bad!')
            with self.assertRaises(RuntimeError):validate_release_assets(root)
            self.assertFalse(target.exists())
            target.write_bytes(b'good');validate_release_assets(root)


if __name__=='__main__':unittest.main()
