"""Independent portable ZIP64 recovery points with validated extraction."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import zipfile
from .runtime import BackupError, restrict_directory, long_path


def digest_file(path):
    with long_path(Path(path)).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def safe_name(name):
    p = PurePosixPath(name)
    if not name or '\\' in name or p.is_absolute() or any(x in ('', '.', '..') for x in name.split('/')):
        raise BackupError('Unsafe archive path.')
    for part in p.parts:
        if ':' in part or part.endswith((' ', '.')) or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)', part, re.I):
            raise BackupError('Archive path is not portable to Windows.')
    return p


def check_space(root, required):
    if shutil.disk_usage(root).free < required + 512 * 1024**2:
        raise BackupError('Insufficient disk space; previous recovery points were preserved.')


def create_archive(working: Path, snapshots: Path, run_id: str, metadata: dict):
    working=long_path(working)
    display_snapshots=Path(snapshots)
    snapshots=long_path(snapshots)
    snapshots.mkdir(parents=True, exist_ok=True)
    entries = sorted(working.rglob('*'))
    if any(p.is_symlink() for p in entries):
        raise BackupError('Symlinks are not allowed in the backup working directory.')
    paths = [p for p in entries if p.is_file()]
    directories = [p.relative_to(working).as_posix() for p in entries if p.is_dir()]
    for directory in directories:
        safe_name(directory)
    check_space(snapshots, sum(p.stat().st_size for p in paths) + len(paths)*512)
    records, names = [], set()
    for p in paths:
        if p.is_symlink() or any(a.is_symlink() for a in p.parents if a != working.parent):
            raise BackupError('Symlinks are not allowed in the backup working directory.')
        name = p.relative_to(working).as_posix()
        safe_name(name)
        if name.casefold() in names or name == 'manifest.json':
            raise BackupError('Archive contains a reserved or case-colliding path.')
        names.add(name.casefold())
        records.append({'path':name, 'size':p.stat().st_size, 'sha256':digest_file(p)})
    manifest = dict(metadata, schema_version=1, run_id=run_id, files=records, directories=directories)
    part = snapshots / f'{run_id}.zip.part'
    final = snapshots / f'{run_id}.zip'
    if part.exists() or final.exists():
        raise BackupError('Recovery archive name already exists.')
    # Store the payload directly: Git packs and many binary assets are already compressed.
    with zipfile.ZipFile(part, 'x', compression=zipfile.ZIP_STORED, allowZip64=True) as z:
        z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        for record in records:
            z.write(working / record['path'], record['path'])
    verify_archive(part)
    with part.open('r+b') as f:
        os.fsync(f.fileno())
    os.replace(part, final)
    return display_snapshots/final.name, manifest


def verify_archive(path: Path):
    try:
        with zipfile.ZipFile(long_path(path)) as z:
            infos = z.infolist()
            names = [i.filename for i in infos]
            folded_names = {n.casefold() for n in names}
            if len(names) != len(folded_names):
                raise BackupError('Duplicate archive names.')
            for i in infos:
                safe_name(i.filename)
                if i.is_dir() or stat.S_ISLNK(i.external_attr >> 16):
                    raise BackupError('Unexpected directory or link in archive.')
            if 'manifest.json' not in names or z.getinfo('manifest.json').file_size > 128 * 1024**2:
                raise BackupError('Missing or excessive archive manifest.')
            manifest = json.loads(z.read('manifest.json'))
            if manifest.get('schema_version') != 1 or not isinstance(manifest.get('files'), list):
                raise BackupError('Unsupported recovery manifest.')
            records = manifest['files']
            directories = manifest.get('directories', [])
            if not isinstance(directories,list) or len(directories) != len(set(d.casefold() for d in directories)):
                raise BackupError('Invalid archive directory inventory.')
            for directory in directories:
                safe_name(directory)
                if directory.casefold() in folded_names:
                    raise BackupError('A directory conflicts with an archive file.')
            if len(records) != len({r['path'] for r in records}) or set(names) != {'manifest.json'} | {r['path'] for r in records}:
                raise BackupError('Archive contents do not match the manifest.')
            for r in records:
                i = z.getinfo(r['path'])
                if i.file_size != r['size']:
                    raise BackupError('Archive file size mismatch.')
                with z.open(i) as f:
                    if hashlib.file_digest(f, 'sha256').hexdigest() != r['sha256']:
                        raise BackupError('Archive checksum mismatch.')
            return manifest
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise BackupError('Invalid or damaged recovery archive.') from exc


def restore_archive(path: Path, destination: Path):
    destination=long_path(destination)
    if destination.exists():
        raise BackupError('Restore destination must be a new folder.')
    manifest = verify_archive(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    check_space(destination.parent, sum(r['size'] for r in manifest['files']))
    destination.mkdir(mode=0o700)
    restrict_directory(destination)
    for directory in manifest.get('directories',[]):
        destination.joinpath(*safe_name(directory).parts).mkdir(parents=True, exist_ok=True)
    # Every path and hash was checked before writing. Do not restore executable mode bits.
    with zipfile.ZipFile(long_path(path)) as z:
        for info in z.infolist():
            target = destination.joinpath(*safe_name(info.filename).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as source, target.open('xb') as out:
                shutil.copyfileobj(source, out)
    return manifest
