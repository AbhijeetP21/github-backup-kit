from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backup_app.archives import create_archive, restore_archive
from backup_app.core import is_due, inventory, reconcile, retain, remove_inside, run_backup
from backup_app.core import validate_mirror
from backup_app.core import execution_environment
from backup_app.core import main,backup_scope,init_config
from backup_app.runtime import BackupError, Runner, atomic_json, read_json


class CoreTests(unittest.TestCase):
    def test_public_setup_defaults_and_configurable_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);path=root/'config.json';data=root/'data'
            with patch('backup_app.core.GitHubAPI') as api,patch('backup_app.core.tool',side_effect=lambda name:name),patch('backup_app.core.restrict_directory'):
                api.return_value.identity.return_value={'id':1,'login':'example-user'}
                config=init_config(path,destination=data,interval_days=30,keep=3,include_stars=False)
            self.assertEqual(config['interval_days'],30)
            self.assertEqual(config['retention'],3)
            self.assertFalse(config['include_stars'])
            self.assertIsNone(config['ignored_list_name'])
            self.assertEqual(config['excluded_repository_ids'],[])

    def test_disabled_stars_are_not_fetched_or_carried_into_new_archives(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);old=root/'working'/'stars';old.mkdir(parents=True);(old/'old.json').write_text('old bookmarks')
            config={'destination':str(root),'retention':2,'account_id':1,'account':'example-user',
                    'acknowledged_missing':[],'include_stars':False,'interval_days':30,'root_id':'example'}
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.api_for') as api, \
                 patch('backup_app.core.inventory',return_value=({'id':1},[])),patch('backup_app.core.export_stars') as stars:
                api.return_value.paginate.return_value=[]
                self.assertEqual(run_backup(root/'config'),0)
                stars.assert_not_called()
            self.assertFalse(old.exists())
            import zipfile
            archive=next((root/'snapshots').glob('*.zip'))
            with zipfile.ZipFile(archive) as z:self.assertFalse(any(name.startswith('stars/') for name in z.namelist()))

    def test_custom_interval_is_used_by_the_runner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);atomic_json(root/'state.json',{'last_success_at':(datetime.now(timezone.utc)-timedelta(days=20)).isoformat()})
            config={'destination':str(root),'retention':6,'interval_days':30}
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.api_for') as api:
                self.assertEqual(run_backup(root/'config'),0)
                api.assert_not_called()

    def test_reinstall_preserves_ignore_list_unless_explicitly_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config_path=root/'config.json'
            config={'destination':str(root),'ignored_list_name':'Old list','ignored_list_id':'stable-1'}
            atomic_json(config_path,config)
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.tool',side_effect=lambda name:name):
                saved=init_config(config_path)
                self.assertEqual(saved['ignored_list_id'],'stable-1')
                saved=init_config(config_path,ignored_name='New list')
            self.assertEqual(saved['ignored_list_name'],'New list')
            self.assertIsNone(saved['ignored_list_id'])
            self.assertTrue(read_json(root/'state.json')['scope_changed'])

    def test_background_environment_retains_installed_tool_path(self):
        with patch('backup_app.core.os.environ',{'PATH':'/minimal/path'}):
            environment=execution_environment({'execution_path':'/installed/git'+os.pathsep+'/installed/gh'})
        self.assertIn('/installed/git',environment['PATH'].split(os.pathsep))
        self.assertIn('/installed/gh',environment['PATH'].split(os.pathsep))
        self.assertEqual(environment['GH_HOST'],'github.com')

    def test_due_uses_last_success_not_last_attempt(self):
        instant=datetime(2026,12,5,tzinfo=timezone.utc)
        self.assertTrue(is_due({},instant))
        state={'last_success_at':(instant-timedelta(days=15)).isoformat(),
               'last_attempt_at':instant.isoformat(),'status':'failed'}
        self.assertTrue(is_due(state,instant))
        state['last_success_at']=(instant-timedelta(days=15)+timedelta(seconds=1)).isoformat()
        self.assertFalse(is_due(state,instant))
        with self.assertRaises(BackupError):is_due({'last_success_at':(instant+timedelta(days=1)).isoformat()},instant)

    def test_reduced_visibility_fails_inventory(self):
        class API:
            def identity(self):return {'id':1,'public_repos':2,'owned_private_repos':1}
            def paginate(self,path):return [{'id':9,'owner':{'id':1}}]
        with self.assertRaisesRegex(BackupError,'smaller'):
            inventory(API(),{'account_id':1})

    def test_inventory_counts_owned_private_repos_before_collaborator_total(self):
        class API:
            def identity(self):return {'id':1,'public_repos':1,'owned_private_repos':1,'total_private_repos':4}
            def paginate(self,path):return [{'id':i,'owner':{'id':1}} for i in (10,11)]
        _,repos=inventory(API(),{'account_id':1})
        self.assertEqual(len(repos),2)

    def test_failed_run_does_not_advance_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            state={'last_success_at':'2020-01-01T00:00:00+00:00','successful_runs':4}
            atomic_json(root/'state.json',state)
            config={'destination':str(root),'retention':6,'account_id':1,'acknowledged_missing':[]}
            with patch('backup_app.core.load_config',return_value=config), patch('backup_app.core.api_for'), patch('backup_app.core.inventory',side_effect=BackupError('Offline')):
                self.assertEqual(run_backup(root/'config.json'),1)
            after=read_json(root/'state.json')
            self.assertEqual(after['last_success_at'],state['last_success_at'])
            self.assertEqual(after['successful_runs'],4)
            self.assertEqual(after['status'],'failed')

    def test_scheduled_context_failure_preserves_success_and_is_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            state={'last_success_at':datetime.now(timezone.utc).isoformat(),'successful_runs':1,'status':'success'}
            atomic_json(root/'state.json',state)
            config={'destination':str(root),'retention':6,'account_id':1}
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.api_for') as api:
                api.return_value.identity.side_effect=BackupError('Credentials unavailable')
                self.assertEqual(run_backup(root/'config',check_context=True),1)
            after=read_json(root/'state.json')
            self.assertEqual(after['last_success_at'],state['last_success_at'])
            self.assertEqual(after['last_context_error'],'Credentials unavailable')

    def test_one_repository_failure_does_not_skip_remaining_repositories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config={'destination':str(root),'retention':6,'account_id':1,'account':'test',
                'acknowledged_missing':[],'ignored_list_name':'ignore','ignored_list_id':'list-1'}
            old='2020-01-01T00:00:00+00:00'
            atomic_json(root/'state.json',{'last_success_at':old,'successful_runs':1})
            repos=[{'id':i,'name':f'repo{i}','clone_url':f'https://github.com/test/repo{i}.git','has_wiki':False} for i in (1,2)]
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.api_for') as api, \
                 patch('backup_app.core.inventory',return_value=({'id':1},repos)), \
                 patch('backup_app.core.export_stars',return_value={'ignored_list_id':'list-1','repository_count':0}), \
                 patch('backup_app.core.sync_git',side_effect=[BackupError('Unavailable'),{'status':'verified'}]) as sync, \
                 patch('backup_app.core.sync_metadata') as metadata, patch('backup_app.core.create_archive') as archive:
                api.return_value.paginate.return_value=[]
                self.assertEqual(run_backup(root/'config'),1)
                self.assertEqual(sync.call_count,2)
                self.assertEqual(metadata.call_count,1)
                archive.assert_not_called()
            after=read_json(root/'state.json')
            self.assertEqual(after['last_success_at'],old)
            self.assertEqual(after['failed_resources'][0]['id'],1)

    def test_recovery_after_publication_before_state_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);working=root/'working';working.mkdir()
            (working/'example').write_text('safe')
            _,manifest=create_archive(working,root/'snapshots','20261205-test',{
                'account_id':1,'root_id':'abc','completed_at':'2026-12-05T00:00:00+00:00','successful_runs':1})
            recovered=reconcile(root,{'account_id':1,'root_id':'abc'},{})
            self.assertEqual(recovered['last_success_at'],manifest['completed_at'])
            self.assertEqual(recovered['successful_runs'],1)

    def test_scope_change_remains_due_if_configuration_write_is_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config_path=root/'config.json'
            config={'destination':str(root),'excluded_repository_ids':[1]}
            atomic_json(config_path,config)
            atomic_json(root/'state.json',{'last_success_at':datetime.now(timezone.utc).isoformat()})
            real_write=atomic_json
            def interrupted_write(path,value):
                if Path(path).resolve()==config_path.resolve():raise OSError('simulated interrupted config write')
                return real_write(path,value)
            with patch('backup_app.core.load_config',return_value=config),patch('backup_app.core.api_for'), \
                 patch('backup_app.core.inventory',return_value=({},[{'id':1}])),patch('backup_app.core.atomic_json',side_effect=interrupted_write):
                with self.assertRaises(OSError):main(['--config',str(config_path),'include-repository','1'])
            self.assertTrue(is_due(read_json(root/'state.json')))
            self.assertEqual(read_json(config_path)['excluded_repository_ids'],[1])

    def test_recovered_scope_clears_only_a_matching_change_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);working=root/'working';working.mkdir();(working/'example').write_text('safe')
            config={'account_id':1,'root_id':'abc','excluded_repository_ids':[7],'ignored_list_id':'list-1'}
            create_archive(working,root/'snapshots','20261205-test',{'account_id':1,'root_id':'abc',
                'completed_at':'2026-12-05T00:00:00+00:00','successful_runs':1,'scope':backup_scope(config)})
            recovered=reconcile(root,config,{'scope_changed':True})
            self.assertFalse(recovered['scope_changed'])
            different=dict(config,excluded_repository_ids=[])
            recovered=reconcile(root,different,{'scope_changed':True})
            self.assertTrue(recovered['scope_changed'])

    def test_scope_mismatch_is_due_even_when_archive_timestamp_is_not_newer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);working=root/'working';working.mkdir();(working/'example').write_text('safe')
            config={'account_id':1,'root_id':'abc','excluded_repository_ids':[1],'ignored_list_id':'list-1'}
            completed=datetime.now(timezone.utc).isoformat()
            create_archive(working,root/'snapshots','point',{'account_id':1,'root_id':'abc',
                'completed_at':completed,'successful_runs':1,'scope':backup_scope(config)})
            config['excluded_repository_ids']=[]
            recovered=reconcile(root,config,{'last_success_at':completed,'scope_changed':False})
            self.assertTrue(is_due(recovered))

    def test_retention_keeps_six_and_never_cleans_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);snaps=root/'snapshots';snaps.mkdir()
            for i in range(8):(snaps/f'{i}.zip').write_bytes(b'archive')
            with patch('backup_app.core.verify_archive') as verify:
                retain(root)
                self.assertEqual({call.args[0].name for call in verify.call_args_list},{f'{i}.zip' for i in range(2,8)})
            self.assertEqual([p.name for p in sorted(snaps.glob('*.zip'))],[f'{i}.zip' for i in range(2,8)])
            with self.assertRaises(BackupError):remove_inside(root.parent,root)

    def test_retention_preserves_old_points_when_latest_is_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);snaps=root/'snapshots';snaps.mkdir()
            for i in range(7):(snaps/f'{i}.zip').write_bytes(b'broken archive')
            with self.assertRaises(BackupError):retain(root)
            self.assertEqual(len(list(snaps.glob('*.zip'))),7)

    def test_retention_preserves_old_points_when_another_kept_point_is_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);snaps=root/'snapshots';snaps.mkdir()
            for i in range(7):(snaps/f'{i}.zip').write_bytes(b'test')
            def verify(path):
                if path.name=='5.zip':raise BackupError('corrupt')
            with patch('backup_app.core.verify_archive',side_effect=verify):
                with self.assertRaises(BackupError):retain(root,verified_latest=snaps/'6.zip')
            self.assertEqual(len(list(snaps.glob('*.zip'))),7)

    def test_retention_failure_is_saved_and_reported_when_backup_is_not_due(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);atomic_json(root/'state.json',{'last_success_at':datetime.now(timezone.utc).isoformat()})
            with patch('backup_app.core.load_config',return_value={'destination':str(root),'retention':6}), \
                 patch('backup_app.core.retain',side_effect=BackupError('corrupt recovery point')):
                self.assertEqual(run_backup(root/'config'),1)
            self.assertIn('corrupt',read_json(root/'state.json')['retention_warning'])
            self.assertIn('retention_failed',(root/'events.jsonl').read_text())

    @unittest.skipUnless(shutil.which('git'),'Git is needed for offline restore drill')
    def test_offline_git_restore_retains_force_pushed_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source';source.mkdir()
            def git(*args,cwd=source):
                result=subprocess.run(['git',*map(str,args)],cwd=cwd,capture_output=True,text=True)
                self.assertEqual(result.returncode,0,result.stderr)
                return result.stdout.strip()
            git('init','-b','main');git('config','user.email','test@example.invalid');git('config','user.name','Backup test')
            (source/'file.txt').write_text('first version');git('add','.');git('commit','-m','initial')
            first=git('rev-parse','HEAD')
            git('branch','saved-feature')
            work=root/'working';work.mkdir();mirror=work/'repository.git'
            git('clone','--mirror',source,mirror)
            archive,_=create_archive(work,root/'snapshots','first',{'account_id':1})
            (source/'file.txt').write_text('replacement');git('add','.');git('commit','--amend','-m','replacement')
            git('branch','-D','saved-feature')
            git('--git-dir',mirror,'fetch','--force','--prune','origin','+refs/*:refs/*')
            restored=root/'restored';restore_archive(archive,restored)
            self.assertEqual(git('--git-dir',restored/'repository.git','rev-parse','refs/heads/main'),first)
            self.assertEqual(git('--git-dir',restored/'repository.git','rev-parse','refs/heads/saved-feature'),first)
            self.assertEqual(git('--git-dir',restored/'repository.git','show','main:file.txt'),'first version')
            remote=root/'new-local-remote.git';git('init','--bare',remote)
            git('--git-dir',restored/'repository.git','push','--mirror',remote)
            self.assertEqual(git('--git-dir',remote,'rev-parse','refs/heads/main'),first)

    @unittest.skipUnless(shutil.which('git-lfs'),'Git LFS is needed for the offline LFS drill')
    def test_all_history_lfs_objects_restore_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source';source.mkdir()
            def git(*args,cwd=source):
                result=subprocess.run(['git',*map(str,args)],cwd=cwd,capture_output=True,text=True,
                                      env=dict(os.environ,GIT_LFS_SKIP_SMUDGE='1',GIT_TERMINAL_PROMPT='0'))
                self.assertEqual(result.returncode,0,result.stderr)
                return result.stdout.strip()
            git('init','-b','main');git('config','user.email','test@example.invalid');git('config','user.name','Backup test')
            git('lfs','install','--local')
            (source/'.gitattributes').write_text('*.bin filter=lfs diff=lfs merge=lfs -text\n')
            (source/'large.bin').write_bytes(b'old-version'*10000);git('add','.');git('commit','-m','old')
            (source/'large.bin').write_bytes(b'new-version'*10000);git('add','.');git('commit','-m','new')
            work=root/'working';work.mkdir();mirror=work/'repository.git'
            git('clone','--mirror',source,mirror);git('--git-dir',mirror,'lfs','fetch','--all','origin')
            with Runner() as runner:
                self.assertEqual(validate_mirror(mirror,runner,{'tools':{'git':shutil.which('git')}}),2)
            archive,_=create_archive(work,root/'snapshots','lfs',{'account_id':1})
            restored=root/'restored';restore_archive(archive,restored)
            checkout=root/'checkout';git('clone',restored/'repository.git',checkout)
            shutil.copytree(restored/'repository.git'/'lfs'/'objects',checkout/'.git'/'lfs'/'objects',dirs_exist_ok=True)
            git('lfs','checkout',cwd=checkout)
            self.assertEqual((checkout/'large.bin').read_bytes(),b'new-version'*10000)


if __name__=='__main__':unittest.main()
