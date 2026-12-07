"""Pinned github-backup adapter. Runs in a supervised child; never emits secrets."""
from __future__ import annotations
import json
import hashlib
import logging
from pathlib import Path
import socket
import sys
from .runtime import long_path,hidden_child_windows


def file_hash(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def atomic_asset_download(original, guard, url, path, *args, **kwargs):
    """An interrupted asset must never become an apparently complete cached file."""
    target=Path(path)
    records=target.parent/'.asset-records'
    record=records/(hashlib.sha256(target.name.encode()).hexdigest()+'.json')
    try:
        old=json.loads(record.read_text(encoding='utf-8')) if record.exists() else {}
    except (ValueError,OSError):
        old={}
    if target.is_file() and old.get('url')==url and old.get('size')==target.stat().st_size and old.get('sha256')==file_hash(target):
        return
    partial=target.with_name('.'+hashlib.sha256(target.name.encode()).hexdigest()+'.download')
    partial.unlink(missing_ok=True)
    warnings=guard.warnings
    try:
        original(url,str(partial),*args,**kwargs)
        if guard.warnings!=warnings or not partial.is_file():
            raise RuntimeError('Release asset download did not finish')
        partial.replace(target)
        records.mkdir(exist_ok=True)
        temp=record.with_suffix('.tmp')
        temp.write_text(json.dumps({'url':url,'size':target.stat().st_size,'sha256':file_hash(target)}),encoding='utf-8')
        temp.replace(record)
    finally:
        partial.unlink(missing_ok=True)


def validate_release_assets(output):
    for descriptor in Path(output).glob('repositories/*/releases/*.json'):
        release=json.loads(descriptor.read_text(encoding='utf-8'))
        assets=release.get('assets')
        if not isinstance(assets,list):
            raise RuntimeError('Release asset inventory is incomplete')
        for asset in assets:
            name=asset['name']
            if Path(name).name!=name or '\\' in name or '/' in name:
                raise RuntimeError('Unsafe release asset filename')
            path=descriptor.with_suffix('')/name
            valid=path.is_file() and path.stat().st_size==asset['size']
            expected=asset.get('digest')
            if valid and expected and expected.startswith('sha256:'):
                valid=file_hash(path)==expected.removeprefix('sha256:')
            if not valid:
                path.unlink(missing_ok=True)
                raise RuntimeError('Release asset size or digest is incomplete')


def engine_arguments(spec):
    return [spec['account'], '--token-from-gh', '--private', '--fork',
                              '--issues', '--issue-comments', '--issue-events', '--issue-timeline',
                              '--pulls', '--pull-comments', '--pull-reviews', '--pull-commits', '--pull-details',
                              '--discussions', '--labels', '--milestones', '--releases', '--assets',
                              '--retries', '2', '-o', spec['output']] + ([] if spec['full'] else ['--incremental'])


def main():
    from github_backup import github_backup as engine
    spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    spec['output']=str(long_path(Path(spec['output'])))
    socket.setdefaulttimeout(60)
    args = engine.parse_args(engine_arguments(spec))
    # Never let the package construct token-bearing Git URLs, even though Git is handled outside it.
    engine.get_github_repo_url = lambda a, repo: repo['clone_url']
    class Guard(logging.Handler):
        warnings = 0
        errors = 0
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                self.warnings += 1
            if record.levelno >= logging.ERROR:
                self.errors += 1
    guard = Guard()
    logging.root.handlers[:] = [guard]
    logging.root.setLevel(logging.WARNING)
    engine.logger.handlers[:] = []
    engine.logger.propagate = True
    original_download=engine.download_file
    engine.download_file=lambda url,path,*a,**kw:atomic_asset_download(original_download,guard,url,path,*a,**kw)
    try:
        with hidden_child_windows():
            engine.backup_repositories(args, spec['output'], [spec['repository']])
        validate_release_assets(spec['output'])
        if guard.errors or guard.warnings:
            print(json.dumps({'ok':False, 'warnings':guard.warnings, 'errors':guard.errors}))
            return 1
        print(json.dumps({'ok':True}))
        return 0
    except BaseException as exc:
        # Exception strings can contain URLs or headers. Emit only the type and HTTP status.
        print(json.dumps({'ok':False, 'error_type':type(exc).__name__, 'http_status':getattr(exc, 'code', None)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
