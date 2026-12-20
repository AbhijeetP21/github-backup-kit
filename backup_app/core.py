"""Local backup lifecycle. GitHub is read-only; recovery points are independent."""
from __future__ import annotations
import argparse
from datetime import datetime, timedelta, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import time
import subprocess
import uuid
from . import __version__
from .archives import create_archive, verify_archive, restore_archive, check_space, digest_file
from .github_api import GitHubAPI, GitHubAPIError
from .runtime import BackupError, Lock, Runner, atomic_json, read_json, restrict_directory, long_path
from .stars import export_stars, StarExportError, DEFAULT_IGNORED_LIST

PROJECT = Path(__file__).resolve().parents[1]
PINNED_ENGINE = '0.69.1'


def now():
    return datetime.now(timezone.utc)


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise BackupError('Invalid backup timestamp; inspect state before proceeding.') from None


def is_due(state, instant=None, days=15):
    instant = instant or now()
    if state.get('scope_changed'):
        return True
    if not state.get('last_success_at'):
        return True
    last = parse_time(state['last_success_at'])
    if last > instant + timedelta(minutes=5):
        raise BackupError('Last success is in the future; check the device clock.')
    return instant >= last + timedelta(days=days)


def tool(name):
    value = shutil.which(name)
    if not value:
        raise BackupError(f'Required program is missing: {name}. See README.md.')
    return os.path.abspath(value)


def log(root, event, **fields):
    record = {'time':now().isoformat(), 'event':event, **fields}
    with (root/'events.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False)+'\n')
    print(event.replace('_',' '), json.dumps(fields, ensure_ascii=False), flush=True)


def mark_scope_changed(root):
    state=read_json(root/'state.json',{})
    state['scope_changed']=True
    atomic_json(root/'state.json',state)


def positive_integer(value):
    try:
        result=int(value)
        if result<1:raise ValueError()
        return result
    except (ValueError,TypeError):
        raise argparse.ArgumentTypeError('must be a positive integer') from None


def init_config(config_path, destination=None, account=None, ignored_name=None, *, interval_days=None,keep=None,include_stars=None,clear_ignore=False):
    for value in (interval_days,keep):
        if value is not None and (type(value) is not int or value<1):
            raise BackupError('Interval and retention must be positive integers.')
    if config_path.exists():
        config = load_config(config_path)
        if destination and Path(destination).resolve() != Path(config['destination']):
            raise BackupError('Existing setup uses another destination; existing configuration was preserved.')
        if account and account.casefold() != config['account'].casefold():
            raise BackupError('Existing setup uses another account; existing configuration was preserved.')
        with Lock(Path(config['destination'])/'backup.lock'):
            config=load_config(config_path)
            previous_scope=backup_scope(config)
            if clear_ignore:
                config['ignored_list_name']=None
                config['ignored_list_id']=None
            elif ignored_name is not None and ignored_name!=config.get('ignored_list_name'):
                config['ignored_list_name']=ignored_name
                config['ignored_list_id']=None
            if interval_days is not None:config['interval_days']=interval_days
            if keep is not None:config['retention']=keep
            if include_stars is not None:config['include_stars']=include_stars
            if backup_scope(config)!=previous_scope:mark_scope_changed(Path(config['destination']))
            config['tools']={name:tool(name) for name in ('git','gh')}
            config['execution_path']=os.environ.get('PATH','')
            atomic_json(config_path,config)
        return config
    api = GitHubAPI(tool('gh'))
    profile = api.identity()
    if account and account.casefold() != profile['login'].casefold():
        raise BackupError('The signed-in GitHub account differs from --account.')
    root = Path(destination or PROJECT/'data').expanduser().resolve()
    if root == PROJECT or PROJECT.is_relative_to(root):
        raise BackupError('Choose a data folder separate from the program files.')
    if root.exists() and any(root.iterdir()):
        raise BackupError('Destination is not empty. Existing backup roots require their original config.local.json.')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    restrict_directory(root)
    marker = str(uuid.uuid4())
    config = {'schema_version':1, 'account':profile['login'], 'account_id':profile['id'],
              'destination':str(root), 'root_id':marker, 'interval_days':interval_days or 15, 'retention':keep or 6,
              'ignored_list_name':None if clear_ignore else ignored_name, 'ignored_list_id':None,
              'include_stars':True if include_stars is None else include_stars,
              'tools':{name:tool(name) for name in ('git','gh')}, 'python':sys.executable,
              'execution_path':os.environ.get('PATH',''),
              'acknowledged_missing':[], 'excluded_repository_ids':[]}
    atomic_json(root/'.backup-root.json', {'root_id':marker,'account_id':profile['id']})
    atomic_json(config_path, config)
    return config


def load_config(path):
    config = read_json(path)
    if not config or config.get('schema_version') != 1:
        raise BackupError('Run setup_device.py first; configuration is missing or unsupported.')
    root = Path(config['destination'])
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise BackupError('Configured backup destination is unavailable.')
    marker = read_json(root/'.backup-root.json', {})
    if marker.get('root_id') != config['root_id'] or marker.get('account_id') != config['account_id']:
        raise BackupError('Backup destination marker does not match; refusing to write to another device/folder.')
    if any(type(config.get(key)) is not int or config[key]<1 for key in ('interval_days','retention')):
        raise BackupError('Interval and retention must be positive integers.')
    if type(config.get('include_stars',True)) is not bool:
        raise BackupError('include_stars must be a boolean.')
    return config


def api_for(config):
    return GitHubAPI(config['tools']['gh'])


def inventory(api, config):
    profile = api.identity()
    if profile['id'] != config['account_id']:
        raise BackupError('GitHub is signed into a different account. No backup was changed.')
    repos = api.paginate('user/repos?affiliation=owner&per_page=100&sort=full_name')
    if any(r['owner']['id'] != profile['id'] for r in repos) or len({r['id'] for r in repos}) != len(repos):
        raise BackupError('Repository inventory has inconsistent ownership or duplicate entries.')
    # REST pagination alone cannot prove that a restricted token sees all private repositories.
    expected = profile.get('public_repos',0) + profile.get('owned_private_repos', profile.get('total_private_repos',0))
    if len(repos) < expected:
        raise BackupError('Repository inventory is smaller than the account profile count; check token access.')
    return profile, sorted(repos, key=lambda r:r['id'])


def preflight(config):
    check_engine()
    with Runner() as runner:
        runner.run([config['tools']['git'], '--version'])
        runner.run([config['tools']['git'], 'lfs', 'version'],env=execution_environment(config))
    profile, repos = inventory(api_for(config), config)
    check_space(Path(config['destination']), sum(r.get('size',0) for r in repos)*1024*2)
    return {'account':profile['login'], 'repositories':len(repos),
            'git_reported_bytes':sum(r.get('size',0) for r in repos)*1024,
            'note':'GitHub size excludes some LFS and release assets; disk usage may be larger.'}


def check_engine():
    if importlib.metadata.version('github-backup') != PINNED_ENGINE:
        raise BackupError('Backup engine version differs from requirements.txt; run setup again.')


def execution_environment(config):
    paths=[str(Path(sys.executable).parent),*config.get('execution_path','').split(os.pathsep),*os.environ.get('PATH','').split(os.pathsep)]
    return {'PATH':os.pathsep.join(dict.fromkeys(p for p in paths if p)),'GH_HOST':'github.com'}


def git_environment(config):
    helper = '!'+shlex.quote(config['tools']['gh'].replace('\\','/'))+' auth git-credential'
    return {**execution_environment(config), 'GIT_CONFIG_COUNT':'4', 'GIT_CONFIG_KEY_0':'credential.helper', 'GIT_CONFIG_VALUE_0':'',
            'GIT_CONFIG_KEY_1':'credential.https://github.com.helper', 'GIT_CONFIG_VALUE_1':helper,
            'GIT_CONFIG_KEY_2':'credential.https://gist.github.com.helper', 'GIT_CONFIG_VALUE_2':helper,
            'GIT_CONFIG_KEY_3':'core.longpaths', 'GIT_CONFIG_VALUE_3':'true',
            'GH_HOST':'github.com', 'GIT_LFS_SKIP_SMUDGE':'1'}


def validate_mirror(path, runner, config):
    git = config['tools']['git']
    runner.run([git,'-c','core.longpaths=true','--git-dir',path,'fsck','--full','--strict'], timeout=1800,env=execution_environment(config))
    _, remotes, _ = runner.run([git,'--git-dir',path,'config','--get-regexp',r'remote\..*\.url'], allow_failure=True)
    if re.search(r'https?://[^/\s]*@', remotes):
        raise BackupError('A Git remote contains embedded credentials; refusing to archive it.')
    _, files, _ = runner.run([git,'--git-dir',path,'lfs','ls-files','--all','--long'], timeout=1800,env=execution_environment(config))
    oids = {line.split()[0] for line in files.splitlines() if line.strip()}
    for oid in oids:
        if not re.fullmatch('[0-9a-f]{64}', oid):
            raise BackupError('Invalid LFS inventory.')
        obj = long_path(path/'lfs'/'objects'/oid[:2]/oid[2:4]/oid)
        if not obj.is_file() or digest_file(obj) != oid:
            raise BackupError('Missing or corrupt LFS object; recovery point was not published.')
    return len(oids)


def sync_git(url, path, runner, config, *, optional_wiki=False):
    git, env = config['tools']['git'], git_environment(config)
    if not url.startswith(('https://github.com/', 'https://gist.github.com/')) or '@' in url:
        raise BackupError('Unexpected Git source URL.')
    for attempt in range(3):
        code, remote, error = runner.run([git,'ls-remote','--refs',url], env=env, timeout=300, allow_failure=True)
        if not code or 'repository not found' in error.casefold():
            break
        if attempt<2:time.sleep(2**attempt)
    if code:
        # Enabled-but-never-created wikis return repository-not-found. Record the limitation explicitly.
        if optional_wiki and 'repository not found' in error.casefold() and not path.exists():
            return {'status':'not_initialized_or_not_accessible'}
        raise BackupError('Git source is unavailable; check network and credential access.')
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        partial = path.with_name(path.name+'.partial')
        if partial.exists():
            remove_inside(partial, Path(config['destination']))
        runner.run([git,'clone','--mirror',url,partial], env=env, timeout=7200)
        os.replace(partial,path)
    else:
        runner.run([git,'--git-dir',path,'remote','set-url','origin',url],env=env)
        runner.run([git,'--git-dir',path,'fetch','--force','--prune','origin','+refs/*:refs/*'],env=env,timeout=7200)
    runner.run([git,'--git-dir',path,'config','gc.auto','0'])
    _, default, _ = runner.run([git,'ls-remote','--symref',url,'HEAD'],env=env,timeout=300)
    for line in default.splitlines():
        if line.startswith('ref: refs/heads/') and line.endswith('\tHEAD'):
            runner.run([git,'--git-dir',path,'symbolic-ref','HEAD',line.split()[1]])
    if remote.strip():
        runner.run([git,'--git-dir',path,'lfs','fetch','--all','origin'], env=env,timeout=7200)
    _, local, _ = runner.run([git,'--git-dir',path,'show-ref'], allow_failure=True)
    # Ref equality also detects an upstream update during the fetch; retry instead of recording a mixed success.
    normalize=lambda text: sorted(tuple(line.split()) for line in text.splitlines() if line.strip())
    if normalize(remote) != normalize(local):
        raise BackupError('Remote refs changed during backup; the next attempt will reconcile them.')
    return {'status':'verified','lfs_objects':validate_mirror(path,runner,config)}


def remove_inside(path, root):
    physical=long_path(path)
    resolved, parent = physical.resolve(), long_path(root).resolve()
    if resolved == parent or not resolved.is_relative_to(parent) or physical.is_symlink():
        raise BackupError('Unsafe backup cleanup path.')
    if physical.is_dir():
        def writable_retry(function, target, exc_info):
            import stat
            if isinstance(exc_info[1], PermissionError):
                Path(target).chmod(stat.S_IWRITE | stat.S_IREAD)
                function(target)
            else:
                raise exc_info[1]
        shutil.rmtree(physical,onerror=writable_retry)
    elif physical.exists():
        physical.unlink()


def sync_metadata(repo, base, root, runner, config, full, generation=None):
    base.mkdir(parents=True, exist_ok=True)
    marker=base/'full-metadata-generation.json'
    if full and generation is not None and read_json(marker,{}).get('generation')==generation and (base/'metadata').exists():
        full=False
    previous = read_json(base/'source.json', {})
    old_name = previous.get('name')
    if old_name and old_name != repo['name']:
        src, dst = base/'metadata'/'repositories'/old_name, base/'metadata'/'repositories'/repo['name']
        if src.exists() and not dst.exists():
            src.rename(dst)
    output = base/('metadata-full' if full else 'metadata')
    if full and output.exists():
        remove_inside(output,root)
    spec = root/'backend-spec.json'
    atomic_json(spec, {'account':config['account'], 'repository':repo, 'output':str(output), 'full':full})
    code, out, _ = runner.run([sys.executable,'-m','backup_app.backend',spec],cwd=PROJECT,timeout=7200,allow_failure=True,env=execution_environment(config))
    result = json.loads(out) if out.strip().startswith('{') else {}
    if code or not result.get('ok'):
        detail = result.get('http_status') or result.get('error_type') or 'warnings or incomplete resources'
        raise BackupError(f'Metadata backup failed for repository ID {repo["id"]}: {detail}.')
    if full:
        if (base/'metadata').exists():
            remove_inside(base/'metadata',root)
        if output.exists():
            output.rename(base/'metadata')
    atomic_json(base/'source.json',repo)
    if full and generation is not None:
        atomic_json(marker,{'generation':generation})


def read_archive_header(path):
    import zipfile
    try:
        with zipfile.ZipFile(long_path(path)) as z:
            return json.loads(z.read('manifest.json'))
    except (OSError,KeyError,ValueError,zipfile.BadZipFile):
        raise BackupError('A published recovery point is damaged; run verify and preserve the file.') from None


def backup_scope(config):
    return {'excluded_repository_ids':sorted(config.get('excluded_repository_ids',[])),
            'include_stars':config.get('include_stars',True),
            'ignored_list':(config.get('ignored_list_id') or config.get('ignored_list_name')) if config.get('include_stars',True) else None}


def reconcile(root, config, state):
    archives = sorted((root/'snapshots').glob('*.zip'))
    if archives:
        candidate = read_archive_header(archives[-1])
        if candidate.get('account_id') != config['account_id'] or candidate.get('root_id') != config['root_id']:
            raise BackupError('Recovery points belong to a different backup root.')
        changed_scope=(candidate.get('scope') is not None and candidate['scope']!=backup_scope(config))
        # Older archives predate the full scope field but already record repository exclusions.
        if 'excluded_repository_ids' in candidate:
            changed_scope=changed_scope or sorted(candidate['excluded_repository_ids'])!=sorted(config.get('excluded_repository_ids',[]))
        if changed_scope and not state.get('scope_changed'):
            state['scope_changed']=True
            atomic_json(root/'state.json',state)
        if not state.get('last_success_at') or parse_time(candidate['completed_at']) > parse_time(state['last_success_at']):
            verify_archive(archives[-1])
            state.update(last_success_at=candidate['completed_at'], successful_runs=candidate['successful_runs'],
                         last_archive=str(archives[-1]), status='success', last_error=None)
            if not changed_scope and candidate.get('scope')==backup_scope(config):
                state['scope_changed']=False
            atomic_json(root/'state.json',state)
    return state


def retain(root, count=6, verified_latest=None):
    snapshots = sorted((root/'snapshots').glob('*.zip'))
    if len(snapshots)<=count:
        return
    verified=long_path(verified_latest).resolve() if verified_latest is not None else None
    for candidate in reversed(snapshots[-count:]):
        if long_path(candidate).resolve()==verified:
            continue
        try:
            verify_archive(candidate)
        except BackupError as exc:
            raise BackupError(f'Recovery point {candidate.name} failed verification; all older points were preserved.') from exc
    for path in snapshots[:-count]:
        remove_inside(path,root)


def run_backup(config_path, *, force=False, check_context=False):
    check_engine()
    config=load_config(config_path)
    root=Path(config['destination'])
    with Lock(root/'backup.lock') as lock, Runner(lock) as runner:
        state = reconcile(root,config,read_json(root/'state.json',{}))
        # Retention is recoverable after publication/state-update interruptions too.
        maintenance_failed=False
        try:
            retain(root,config['retention'])
            if state.pop('retention_warning',None) is not None:
                atomic_json(root/'state.json',state)
        except (OSError,BackupError) as exc:
            maintenance_failed=True
            state['retention_warning']=str(exc) if isinstance(exc,BackupError) else 'Old recovery point cleanup failed; verified points were preserved.'
            atomic_json(root/'state.json',state)
            log(root,'retention_failed',error=state['retention_warning'])
        if not force and not is_due(state,days=config.get('interval_days',15)):
            if check_context:
                try:
                    if api_for(config).identity()['id'] != config['account_id']:
                        raise BackupError('Scheduled credential account does not match this backup.')
                except (BackupError, GitHubAPIError) as exc:
                    state['last_context_error']=str(exc)
                    atomic_json(root/'state.json',state)
                    log(root,'context_check_failed',error=str(exc))
                    return 1
                state.pop('last_context_error',None)
                state['last_context_check_at']=now().isoformat()
                atomic_json(root/'state.json',state)
            print('Backup is not due. Last complete success:',state['last_success_at'])
            return 1 if maintenance_failed else 0
        run_id=now().strftime('%Y%m%dT%H%M%S%fZ')+'-'+uuid.uuid4().hex[:8]
        state.update(status='running',last_attempt_at=now().isoformat(),run_id=run_id,last_error=None)
        atomic_json(root/'state.json',state)
        started=now().isoformat()
        try:
            for incomplete in (root/'snapshots').glob('*.zip.part'):
                remove_inside(incomplete,root)
            api=api_for(config)
            profile,all_repos=inventory(api,config)
            excluded=set(config.get('excluded_repository_ids',[]))
            repos=[r for r in all_repos if r['id'] not in excluded]
            working=root/'working'
            working.mkdir(exist_ok=True)
            previous=read_json(working/'inventory.json',[])
            missing={r['id'] for r in previous}-{r['id'] for r in all_repos}-set(config['acknowledged_missing'])-excluded
            if missing:
                raise BackupError('Previously backed-up repositories disappeared: '+','.join(map(str,sorted(missing)))+'. Check access, then use accept-missing only for confirmed deletions/transfers.')
            size=sum(r.get('size',0) for r in repos)*1024
            check_space(root,size*2)
            if config.get('include_stars',True):
                stars=export_stars(api,working/'stars',config.get('ignored_list_name'),config.get('ignored_list_id'))
                if config.get('ignored_list_id') != stars['ignored_list_id']:
                    config['ignored_list_id']=stars['ignored_list_id']
                    atomic_json(config_path,config)
            else:
                if (working/'stars').exists():remove_inside(working/'stars',root)
                stars={'enabled':False,'repository_count':0}
            atomic_json(working/'profile.json',profile)
            # Preserve previously seen repositories that were explicitly acknowledged as missing.
            ids={r['id'] for r in all_repos}
            kept=[dict(r,backup_status='excluded_by_user') if r['id'] in excluded else r for r in all_repos]
            kept += [dict(r,backup_status='previously_owned_unavailable') for r in previous if r['id'] not in ids]
            full=(state.get('successful_runs',0)%6==5 or not state.get('last_success_at'))
            coverage=[]
            failures=[]
            log(root,'backup_started',run_id=run_id,repositories=len(repos),full_metadata=full)
            for index,repo in enumerate(repos,1):
                base=working/'repositories'/str(repo['id'])
                log(root,'repository_progress',index=index,total=len(repos),repository_id=repo['id'])
                try:
                    code=sync_git(repo['clone_url'],base/'repository.git',runner,config)
                    wiki={'status':'disabled'}
                    if repo.get('has_wiki'):
                        wiki=sync_git(repo['clone_url'][:-4]+'.wiki.git',base/'wiki.git',runner,config,optional_wiki=True)
                    sync_metadata(repo,base,root,runner,config,full,state.get('successful_runs',0)+1)
                    coverage.append({'id':repo['id'],'code':code,'wiki':wiki,'metadata':'verified'})
                except (BackupError,GitHubAPIError,subprocess.SubprocessError) as exc:
                    message=str(exc) if isinstance(exc,(BackupError,GitHubAPIError)) else type(exc).__name__
                    failures.append({'id':repo['id'],'error':message})
                    coverage.append({'id':repo['id'],'status':'failed','error':message})
                    log(root,'repository_failed',repository_id=repo['id'],error=message)
            gists=api.paginate('gists?per_page=100')
            for gist in gists:
                base=working/'gists'/str(gist['id'])
                sync_git(gist['git_pull_url'],base/'repository.git',runner,config)
                atomic_json(base/'source.json',gist)
            atomic_json(working/'gists.json',gists)
            atomic_json(working/'inventory.json',kept)
            atomic_json(working/'coverage.json',{'repositories':coverage,'excluded_repository_ids':sorted(excluded),'gists':len(gists), 'stars':stars,
                         'limits':['Uninitialized and inaccessible wikis cannot be distinguished by the Git endpoint.',
                                   'Linked attachments, Actions history, packages, secrets, and external content are excluded.',
                                   'Private repository coverage is limited to the authenticated token visibility.']})
            state['failed_resources']=failures
            if failures:
                raise BackupError(f'{len(failures)} required repositories failed; remaining repositories were processed. See failed_resources in status.')
            completed=now().isoformat()
            archive,manifest=create_archive(working,root/'snapshots',run_id,{
                'account_id':config['account_id'],'root_id':config['root_id'], 'account':config['account'],
                'started_at':started,'completed_at':completed, 'successful_runs':state.get('successful_runs',0)+1,
                'versions':{'wrapper':__version__,'github-backup':PINNED_ENGINE,'python':sys.version.split()[0]},
                'scope':backup_scope(config),
                'repository_count':len(repos),'excluded_repository_ids':sorted(excluded),'star_count':stars['repository_count']})
            state.update(last_success_at=now().isoformat(),successful_runs=manifest['successful_runs'],last_archive=str(archive),status='success',last_error=None,scope_changed=False)
            atomic_json(root/'state.json',state)
            try:
                retain(root,config['retention'],verified_latest=archive)
            except (OSError,BackupError) as exc:
                state['retention_warning']=str(exc) if isinstance(exc,BackupError) else 'New backup is verified, but old archive cleanup failed.'
                atomic_json(root/'state.json',state)
                log(root,'retention_failed',error=state['retention_warning'])
            log(root,'backup_completed',run_id=run_id,archive=archive.name,repositories=len(repos),stars=stars['repository_count'])
            return 0
        except Exception as exc:
            # All library/remote output remains private. Only our controlled errors are persisted.
            message=str(exc) if isinstance(exc,(BackupError,GitHubAPIError,StarExportError)) else type(exc).__name__
            state.update(status='failed',last_error=message)
            atomic_json(root/'state.json',state)
            log(root,'backup_failed',run_id=run_id,error=message)
            return 1


def status(config):
    root=Path(config['destination'])
    state=read_json(root/'state.json',{})
    result=dict(state,account=config['account'],destination=str(root),recovery_points=len(list((root/'snapshots').glob('*.zip'))))
    result['due']=is_due(state,days=config.get('interval_days',15))
    result['interval_days']=config.get('interval_days',15)
    result['keep']=config.get('retention',6)
    result['next_due_at']='now' if result['due'] else (parse_time(state['last_success_at'])+timedelta(days=result['interval_days'])).isoformat()
    result['maintenance']=read_json(root/'maintenance.json',{})
    result['catalog']=str(root/'working'/'stars'/'starred_repositories.html') if config.get('include_stars',True) else None
    result['excluded_repository_ids']=config.get('excluded_repository_ids',[])
    print(json.dumps(result,indent=2))


def main(argv=None):
    parser=argparse.ArgumentParser(description='Independent local GitHub backups')
    parser.add_argument('--config',type=Path,default=PROJECT/'config.local.json')
    subs=parser.add_subparsers(dest='command',required=True)
    init=subs.add_parser('init'); init.add_argument('--destination');init.add_argument('--account')
    init.add_argument('--interval-days',type=positive_integer);init.add_argument('--keep',type=positive_integer)
    stars=init.add_mutually_exclusive_group()
    stars.add_argument('--with-stars',dest='include_stars',action='store_true')
    stars.add_argument('--no-stars',dest='include_stars',action='store_false')
    init.set_defaults(include_stars=None)
    ignore=init.add_mutually_exclusive_group()
    ignore.add_argument('--ignore-list');ignore.add_argument('--clear-ignore-list',action='store_true')
    subs.add_parser('preflight');subs.add_parser('status')
    run=subs.add_parser('run');run.add_argument('--force',action='store_true');run.add_argument('--check-context',action='store_true')
    maintain=subs.add_parser('maintain',help='Daily mirror refresh, failure alerts, monthly restore test')
    maintain.add_argument('--refresh',action='store_true',help='Refresh mirrors now');maintain.add_argument('--selftest',action='store_true',help='Run the restore test now')
    maintain.add_argument('--test-notification',action='store_true',help='Send a test desktop notification')
    verify=subs.add_parser('verify');verify.add_argument('--archive',type=Path)
    restore=subs.add_parser('restore');restore.add_argument('archive',type=Path);restore.add_argument('destination',type=Path)
    missing=subs.add_parser('accept-missing');missing.add_argument('repository_id',type=int)
    for name in ('exclude-repository','include-repository'):
        change=subs.add_parser(name);change.add_argument('repository_id',type=int)
    args=parser.parse_args(argv)
    try:
        args.config=args.config.expanduser().resolve()
        if args.command=='init':
            c=init_config(args.config,args.destination,args.account,args.ignore_list,interval_days=args.interval_days,keep=args.keep,
                          include_stars=args.include_stars,clear_ignore=args.clear_ignore_list)
            print('Initialized backup for',c['account'],'at',c['destination']);return 0
        if args.command=='restore':
            m=restore_archive(args.archive.resolve(),args.destination.resolve())
            print('Restored',m['run_id'],'to',args.destination.resolve());return 0
        c=load_config(args.config)
        if args.command=='run':return run_backup(args.config,force=args.force,check_context=args.check_context)
        if args.command=='maintain':
            from .maintenance import maintain
            return maintain(args.config,force_refresh=args.refresh,force_selftest=args.selftest,test_notification=args.test_notification)
        if args.command=='preflight':print(json.dumps(preflight(c),indent=2));return 0
        if args.command=='status':status(c);return 0
        root=Path(c['destination'])
        with Lock(root/'backup.lock') as lock, Runner(lock) as runner:
            if args.command in ('exclude-repository','include-repository'):
                _,repos=inventory(api_for(c),c)
                if args.repository_id not in {r['id'] for r in repos}:
                    raise BackupError('Repository ID is not currently visible in your owned inventory.')
                excluded=set(c.get('excluded_repository_ids',[]))
                if args.command=='exclude-repository':excluded.add(args.repository_id)
                else:excluded.discard(args.repository_id)
                c['excluded_repository_ids']=sorted(excluded)
                mark_scope_changed(root)
                atomic_json(args.config,c)
                print('Updated local repository scope; existing data is preserved and a backup is due.');return 0
            if args.command=='accept-missing':
                if args.repository_id not in {r['id'] for r in read_json(root/'working'/'inventory.json',[])}:
                    raise BackupError('Repository ID was not in the previous successful inventory.')
                c['acknowledged_missing']=sorted(set(c['acknowledged_missing'])|{args.repository_id})
                atomic_json(args.config,c);print('Acknowledged missing repository; existing local data will remain.');return 0
            paths=[args.archive.resolve()] if args.archive else sorted((root/'snapshots').glob('*.zip'))
            if not paths:raise BackupError('No recovery points exist yet.')
            for path in paths:
                m=verify_archive(path);print('Verified',path.name,'with',len(m['files']),'files')
            return 0
    except (BackupError,GitHubAPIError,StarExportError,importlib.metadata.PackageNotFoundError) as exc:
        print('Backup error:',str(exc),file=sys.stderr);return 1


if __name__=='__main__':
    sys.exit(main())
