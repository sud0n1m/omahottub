import hashlib,ipaddress,json,os,sys,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backend import common,backup
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import watch
import importlib.util
spec=importlib.util.spec_from_file_location('view',Path(__file__).resolve().parents[1]/'status.py');view=importlib.util.module_from_spec(spec);spec.loader.exec_module(view)
AT=datetime(2026,10,28,20,tzinfo=timezone.utc)

def write_config(d,**extra):
    p=Path(d)/'config.json'
    p.write_text(json.dumps(dict(backend='borg',repository='ssh://u@nas.example/r',ssh_key='/k/nas',known_hosts='/k/hosts',password_file='/k/pw',borg='/usr/bin/true',**extra)))
    return common.config(p)

class Config(unittest.TestCase):
    def test_primary_profile_is_unchanged_by_destinations(self):
        with tempfile.TemporaryDirectory() as d:
            plain=write_config(d);multi=write_config(d,destinations=[dict(name='offsite',repository='ssh://x@off.example/./repo',ssh_key='/k/off',known_hosts='/k/offhosts')])
        old=hashlib.sha256(json.dumps({k:plain[k] for k in ['repository','exclude_prefixes','exclude_directories']},sort_keys=True).encode()).hexdigest()
        self.assertEqual(plain['profile'],old);self.assertEqual(multi['profile'],old)
        self.assertEqual([t['name'] for t in multi['targets']],['nas','offsite'])
        off=multi['targets'][1]
        self.assertEqual((off['receipt'],off['check'],off['label'],off['password_file'],off['verify_days']),('last-success.offsite.json','last-check.offsite.json','-offsite','/k/pw',90))
        self.assertNotEqual(off['profile'],old)
    def test_bad_destinations_refused(self):
        good=dict(repository='ssh://x@off.example/./repo',ssh_key='/k/off',known_hosts='/k/h')
        for bad in [[dict(good,name='Off Site')],[dict(good,name='nas')],[dict(good,name='a'),dict(good,name='a')],[dict(good,name='a',repository='/local')],[dict(good,name='a',ssh_key='')],[dict(good,name='a',verify_days=0)],[dict(good,name='a',local_subnets=['not-cidr'])],'x']:
            with self.subTest(bad),tempfile.TemporaryDirectory() as d,self.assertRaises(ValueError):write_config(d,destinations=bad)
    def test_travel_options_keep_profile_and_do_not_inherit_local_subnets(self):
        with tempfile.TemporaryDirectory() as d:
            plain=write_config(d,destinations=[dict(name='offsite',repository='ssh://x@off.example/./repo',ssh_key='/k/off',known_hosts='/k/offhosts')])
            travel=write_config(d,require_ac=False,min_battery_percent=30,verify_require_ac=False,network_wait_seconds=45,local_subnets=['10.0.0.0/23'],
                destinations=[dict(name='offsite',repository='ssh://x@off.example/./repo',ssh_key='/k/off',known_hosts='/k/offhosts')])
        self.assertEqual(travel['profile'],plain['profile'])
        self.assertEqual(travel['targets'][0]['local_subnets'],['10.0.0.0/23'])
        self.assertEqual(travel['targets'][1]['local_subnets'],[])
        self.assertEqual(travel['network_wait_seconds'],45)
        self.assertFalse(travel['verify_require_ac'])
    def test_bad_travel_options_refused(self):
        for bad in [{'min_battery_percent':30},{'require_ac':False,'min_battery_percent':0},{'require_ac':False,'min_battery_percent':101},{'require_ac':False,'min_battery_percent':True},{'verify_require_ac':'yes'},{'verify_data':'yes'},{'verify_data':1},{'skip_metered':'yes'},{'skip_metered':1},{'parallel_destinations':'yes'},{'parallel_destinations':1},{'network_wait_seconds':-1},{'network_wait_seconds':121},{'local_subnets':'10.0.0.0/23'},{'local_subnets':['not-a-cidr']},{'local_subnets':['']}]:
            with self.subTest(bad),tempfile.TemporaryDirectory() as d,self.assertRaises(ValueError):write_config(d,**bad)
    def test_verify_data_inheritance_override_and_validation(self):
        good_off=dict(name='offsite',repository='ssh://x@off.example/./repo',ssh_key='/k/off',known_hosts='/k/offhosts')
        with tempfile.TemporaryDirectory() as d:
            plain=write_config(d,destinations=[good_off])
            fast=write_config(d,verify_data=False,destinations=[dict(good_off,verify_data=True)])
            with self.assertRaises(ValueError):write_config(d,destinations=[dict(good_off,verify_data='no')])
        self.assertTrue(plain['targets'][0]['verify_data']);self.assertTrue(plain['targets'][1]['verify_data'])
        self.assertFalse(fast['targets'][0]['verify_data']);self.assertTrue(fast['targets'][1]['verify_data'])
        self.assertEqual(plain['profile'],fast['profile'])
    def test_skip_metered_and_parallel_defaults_and_profile_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            plain=write_config(d);metered=write_config(d,skip_metered=False,parallel_destinations=False)
        self.assertTrue(plain['skip_metered']);self.assertFalse(metered['skip_metered'])
        self.assertTrue(plain['parallel_destinations']);self.assertFalse(metered['parallel_destinations'])
        self.assertEqual(plain['profile'],metered['profile'])
        self.assertFalse(metered['targets'][0]['skip_metered'])
        self.assertFalse(metered['targets'][0]['parallel_destinations'])

class Run(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.state=Path(self.tmp.name)
        self.c=dict(profile='p1',repository='ssh://u@nas/r',require_ac=False)
        self.c['targets']=[dict(self.c,name='nas',receipt='last-success.json',check='last-check.json',label=''),
            dict(self.c,name='offsite',repository='ssh://x@off/./repo',profile='p2',receipt='last-success.offsite.json',check='last-check.offsite.json',label='-offsite')]
        self.home='/var/lib/omarchy-backup/home/'+Path.home().name
    def tearDown(self):self.tmp.cleanup()
    def go(self,reach,capture_fail=()):
        captured=[];events=[]
        def capture(t,source,name):
            if t['name'] in capture_fail:raise RuntimeError('boom')
            captured.append((t['name'],name))
        with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',side_effect=lambda t:t['name'] in reach),\
             patch.object(backup,'snapshot',side_effect=lambda a:self.home if a=='create' else '') as snap,\
             patch.object(backup,'capture',side_effect=capture),patch.object(backup,'emit',side_effect=lambda s,r,c,**k:events.append((s,r,k.get('destination')))):
            try:backup.run(self.c);err=None
            except RuntimeError as e:err=str(e)
        return captured,events,err,[x.args[0] for x in snap.call_args_list]
    def test_unreachable_destination_is_skipped_not_failed(self):
        captured,events,err,snap=self.go({'offsite'})
        self.assertIsNone(err);self.assertEqual([n for n,_ in captured],['offsite']);self.assertEqual(events[-1][:2],('success','saved'));self.assertEqual(snap,['create','delete'])
    def test_one_snapshot_feeds_every_destination_with_one_archive_name(self):
        captured,_,err,snap=self.go({'nas','offsite'})
        self.assertIsNone(err);self.assertEqual([n for n,_ in captured],['nas','offsite']);self.assertEqual(len({a for _,a in captured}),1);self.assertEqual(snap,['create','delete'])
    def test_failure_of_one_destination_does_not_stop_the_other(self):
        captured,events,err,snap=self.go({'nas','offsite'},capture_fail={'nas'})
        self.assertEqual([n for n,_ in captured],['offsite']);self.assertIn('Backup failed for nas',err);self.assertEqual(snap,['create','delete'])
        self.assertNotIn(('success','saved',None),events)
    def test_nothing_reachable_takes_no_snapshot(self):
        captured,events,err,snap=self.go(set())
        self.assertEqual((captured,snap,err),([],[],None));self.assertEqual(events,[('skipped','network',None)])
    def test_only_due_destinations_run(self):
        (self.state/'last-success.json').write_text(json.dumps({'finished':datetime.now().astimezone().isoformat(),'profile':'p1'}))
        with patch.object(backup,'due',side_effect=lambda r,t,at=None:t['name']=='offsite'):
            captured,_,err,_=self.go({'nas','offsite'})
        self.assertEqual([n for n,_ in captured],['offsite'])
    def test_subnet_allowed_matches_active_global_ips(self):
        t={'local_subnets':['10.0.0.0/23']}
        self.assertTrue(backup.subnet_allowed(t,[ipaddress.ip_address('10.0.1.186')]))
        self.assertFalse(backup.subnet_allowed(t,[ipaddress.ip_address('10.0.3.208')]))
        self.assertFalse(backup.subnet_allowed(t,[ipaddress.ip_address('192.168.29.125')]))
        self.assertFalse(backup.subnet_allowed(t,[]))
        self.assertTrue(backup.subnet_allowed({'local_subnets':[]},[]))
    def test_wait_reachable_retries_and_settles(self):
        nas,off=self.c['targets']
        clock={'now':0.0,'sleeps':[]}
        def fake_sleep(s):clock['sleeps'].append(s);clock['now']+=s
        # Pass 1 (t=0): offline. Pass 2 (t=3): off reachable. Settle pass (t=8): both reachable.
        seq=[False,False,False,True,True,True]
        with patch.object(backup.time,'monotonic',side_effect=lambda:clock['now']),patch.object(backup.time,'sleep',side_effect=fake_sleep),\
             patch.object(backup,'reachable',side_effect=lambda t:seq.pop(0)):
            got=backup.wait_reachable([nas,off],wait_s=30,poll_s=3,settle_s=5)
        self.assertEqual([t['name'] for t in got],['nas','offsite'])
        self.assertEqual(clock['sleeps'],[3,5])
        clock={'now':0.0,'sleeps':[]}
        with patch.object(backup.time,'monotonic',side_effect=lambda:clock['now']),patch.object(backup.time,'sleep',side_effect=fake_sleep),\
             patch.object(backup,'reachable',return_value=False):
            self.assertEqual(backup.wait_reachable([nas,off],wait_s=5,poll_s=3,settle_s=5),[])
        self.assertEqual(clock['sleeps'],[3,2])
    def test_wait_reachable_fast_exits_when_offline_and_waits_when_connecting(self):
        nas,off=self.c['targets']
        clock={'now':0.0,'sleeps':[]}
        def fake_sleep(s):clock['sleeps'].append(s);clock['now']+=s
        with patch.object(backup.time,'monotonic',side_effect=lambda:clock['now']),patch.object(backup.time,'sleep',side_effect=fake_sleep),\
             patch.object(backup,'reachable',return_value=False),patch.object(backup,'nm_properties',return_value={'State':20,'Connectivity':1}):
            self.assertEqual(backup.wait_reachable([nas,off],wait_s=30,poll_s=3,settle_s=5),[])
        self.assertEqual(clock['sleeps'],[3,3])
        clock={'now':0.0,'sleeps':[]}
        seq=[False]*7+[True]
        with patch.object(backup.time,'monotonic',side_effect=lambda:clock['now']),patch.object(backup.time,'sleep',side_effect=fake_sleep),\
             patch.object(backup,'reachable',side_effect=lambda t:seq.pop(0)),patch.object(backup,'nm_properties',return_value={'State':40,'Connectivity':1}):
            got=backup.wait_reachable([nas,off],wait_s=30,poll_s=3,settle_s=0)
        self.assertEqual([t['name'] for t in got],['offsite'])
        self.assertEqual(clock['sleeps'],[3,3,3])
    def test_metered_network_skips_without_snapshot(self):
        c=dict(self.c,skip_metered=True)
        sample="({'State': <uint32 70>, 'Connectivity': <uint32 4>, 'Metered': <uint32 1>},)"
        with patch.object(backup.subprocess,'check_output',return_value=sample):
            nm=backup.nm_properties()
            self.assertEqual(nm,{'State':70,'Connectivity':4,'Metered':1})
            self.assertTrue(backup.is_metered(nm))
        self.assertTrue(backup.is_metered({'Metered':3}));self.assertFalse(backup.is_metered({'Metered':4}));self.assertFalse(backup.is_metered({}))
        with patch.object(backup,'STATE',self.state),patch.object(backup,'is_metered',return_value=True),patch.object(backup,'snapshot') as snap:
            backup.run(c)
        snap.assert_not_called()
        st=json.loads((self.state/'status.json').read_text());dest=json.loads((self.state/'destinations.json').read_text())
        self.assertEqual((st['state'],st['reason']),('skipped','metered'))
        self.assertEqual(dest['nas']['reason'],'metered');self.assertEqual(dest['offsite']['reason'],'metered')
    def test_single_walk_manifest_feeds_multiple_destinations_and_cleans_up(self):
        src=self.state/'src';(src/'dir').mkdir(parents=True);(src/'dir/b.txt').write_text('hi');(src/'a.txt').write_text('hello')
        m=backup.write_manifest(src,{'exclude_prefixes':[],'exclude_directories':[]})
        self.assertEqual(m.read_bytes(),b'a.txt\x00dir\x00dir/b.txt\x00')
        seen=[]
        def cap(t,source,name,manifest=None):
            seen.append((t['name'],manifest,manifest.read_bytes() if manifest else None))
            return {'duration_s':1.0,'stats':{'deduplicated_size':0}}
        with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',return_value=True),\
             patch.object(backup,'snapshot',side_effect=[self.home,'']),patch.object(Path,'is_dir',return_value=True),\
             patch.object(backup,'selected',return_value=['a.txt','dir/b.txt']) as sel,patch.object(backup,'capture',side_effect=cap):
            backup.run(self.c)
        self.assertEqual(sel.call_count,1)
        self.assertEqual([(x[0],x[2]) for x in seen],[('nas',b'a.txt\x00dir/b.txt\x00'),('offsite',b'a.txt\x00dir/b.txt\x00')])
        self.assertFalse((self.state/'capture-paths.nul').exists())
    def test_transient_error_classification_and_single_retry(self):
        self.assertTrue(backup.is_transient_error('Connection closed by remote host'))
        self.assertTrue(backup.is_transient_error('client_loop: send disconnect: Broken pipe'))
        self.assertTrue(backup.is_transient_error('ssh: connect to host example port 22: Connection timed out'))
        self.assertFalse(backup.is_transient_error('Permission denied (publickey).'))
        self.assertFalse(backup.is_transient_error('Failed to create/acquire the lock'))
        self.assertFalse(backup.is_transient_error(''))
        single=dict(self.c,targets=[self.c['targets'][0]])
        attempts={'n':0}
        def fail_once_then_ok(t,source,name):
            attempts['n']+=1
            if attempts['n']==1:
                (self.state/'backup.stderr').write_text('Connection closed by remote host')
                raise RuntimeError('Borg backup returned 2')
            return {'duration_s':1.0,'stats':{'deduplicated_size':0}}
        with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',return_value=True),\
             patch.object(backup,'snapshot',side_effect=[self.home,'']),patch.object(backup,'capture',side_effect=fail_once_then_ok):
            backup.run(single,retry_wait_s=0)
        self.assertEqual(attempts['n'],2)
        dest=json.loads((self.state/'destinations.json').read_text())
        self.assertEqual((dest['nas']['state'],dest['nas']['consecutive_failures']),('saved',0))
        # Persistent transient drop fails after one retry and bumps consecutive_failures each run.
        def always_drop(t,source,name):
            (self.state/'backup.stderr').write_text('Broken pipe')
            raise RuntimeError('Borg backup returned 2')
        with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',return_value=True),\
             patch.object(backup,'snapshot',side_effect=[self.home,'',self.home,'']),patch.object(backup,'capture',side_effect=always_drop):
            with self.assertRaises(backup.BackupFailure) as e1:backup.run(single,retry_wait_s=0)
            self.assertTrue(e1.exception.transient);self.assertEqual(e1.exception.consecutive_failures,1)
            with self.assertRaises(backup.BackupFailure) as e2:backup.run(single,retry_wait_s=0)
            self.assertTrue(e2.exception.transient);self.assertEqual(e2.exception.consecutive_failures,2)
    def test_pick_target_explicit_and_fallback(self):
        with patch.object(backup,'reachable',side_effect=lambda t:t['name']=='offsite'):
            self.assertEqual(backup.pick_target(self.c)['name'],'offsite')
            self.assertEqual(backup.pick_target(self.c,'nas')['name'],'nas')
        with self.assertRaises(ValueError):backup.pick_target(self.c,'unknown')
        with patch.object(backup,'reachable',return_value=False),self.assertRaises(RuntimeError):
            backup.pick_target(self.c)
    def test_parallel_run_executes_concurrently_and_isolates_failure(self):
        import threading
        c=dict(self.c,parallel_destinations=True)
        barrier=threading.Barrier(2,timeout=2)
        def concurrent_cap(t,source,name):
            barrier.wait()
            if t['name']=='nas':raise RuntimeError('nas boom')
            return {'duration_s':1.0,'stats':{'deduplicated_size':10}}
        with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',return_value=True),\
             patch.object(backup,'snapshot',side_effect=[self.home,'']),patch.object(backup,'capture',side_effect=concurrent_cap):
            with self.assertRaisesRegex(RuntimeError,'Backup failed for nas'):backup.run(c)
        dest=json.loads((self.state/'destinations.json').read_text())
        self.assertEqual(dest['nas']['state'],'failed');self.assertEqual(dest['offsite']['state'],'saved')
    def test_parallel_run_sleep_interrupt_stops_both_cleanly(self):
        import signal,threading,time
        for name in ['key','password','hosts']:(self.state/name).write_text('fixture');(self.state/name).chmod(0o600)
        fake=self.state/'fake-borg'
        fake.write_text(
            '#!/usr/bin/env python3\n'
            'import os,signal,sys,time\n'
            'from pathlib import Path\n'
            'repo=[a for a in sys.argv if "::" in a][0].split("::")[0]\n'
            'state=Path(%r)\n'
            'def h(s,f):\n'
            ' (state/(repo+"-unlocked")).write_text("unlocked")\n'
            ' sys.exit(130)\n'
            'signal.signal(signal.SIGINT,h)\n'
            '(state/(repo+"-ready")).write_text("ready")\n'
            'while True: time.sleep(0.05)\n' % str(self.state)
        )
        fake.chmod(0o700)
        creds={'borg':str(fake),'ssh_key':str(self.state/'key'),'password_file':str(self.state/'password'),'known_hosts':str(self.state/'hosts')}
        c=dict(self.c,parallel_destinations=True,**creds)
        c['targets']=[dict(c,name='nas',repository='rnas',receipt='last-success.json',label=''),
            dict(c,name='offsite',repository='roff',profile='p2',receipt='last-success.offsite.json',label='-offsite')]
        prev=signal.getsignal(signal.SIGALRM)
        signal.signal(signal.SIGALRM,lambda s,f:(_ for _ in ()).throw(backup.SleepInterrupt('sleep')))
        main_pid=os.getpid()
        orig_borg=backup.borg
        def run_borg(cfg,args,label,cwd=None,**kw):return orig_borg(cfg,args,label,cwd=self.state,**kw)
        def fire():
            deadline=time.monotonic()+5
            while time.monotonic()<deadline and not ((self.state/'rnas-ready').exists() and (self.state/'roff-ready').exists()):
                time.sleep(0.02)
            os.kill(main_pid,signal.SIGALRM)
        th=threading.Thread(target=fire,daemon=True);th.start()
        try:
            with patch.object(backup,'STATE',self.state),patch.object(backup,'reachable',return_value=True),\
                 patch.object(backup,'borg',side_effect=run_borg),\
                 patch.object(backup,'snapshot',side_effect=[self.home,'']) as snap:
                backup.run(c)
        finally:
            th.join(timeout=2);signal.signal(signal.SIGALRM,prev)
        self.assertEqual([x.args[0] for x in snap.call_args_list],['create','delete'])
        self.assertEqual((self.state/'rnas-unlocked').read_text(),'unlocked')
        self.assertEqual((self.state/'roff-unlocked').read_text(),'unlocked')
        self.assertFalse((self.state/'last-failure-backup.stderr').exists())
        self.assertFalse((self.state/'last-failure-backup-offsite.stderr').exists())
        dest=json.loads((self.state/'destinations.json').read_text())
        self.assertEqual((dest['nas']['state'],dest['offsite']['state']),('interrupted','interrupted'))

class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.state=Path(self.tmp.name);self.p=patch.object(watch,'STATE',self.state);self.p.start()
        self.c={'profile':'p1','targets':[dict(name='nas',receipt='last-success.json',check='last-check.json',verify_days=30),dict(name='offsite',receipt='last-success.offsite.json',check='last-check.offsite.json',verify_days=90)]}
    def tearDown(self):self.p.stop();self.tmp.cleanup()
    def put(self,name,hours):(self.state/name).write_text(json.dumps({'finished':(AT-timedelta(hours=hours)).isoformat()}))
    def test_travel_keeps_backups_fresh_but_flags_home_copy_later(self):
        self.put('last-success.json',24*3);self.put('last-success.offsite.json',10);self.put('last-check.json',1);self.put('last-check.offsite.json',1)
        self.assertEqual(watch.watch(self.c,AT,lambda t,b:None),[])
        self.put('last-success.json',24*9);bodies={}
        self.assertEqual(watch.watch(self.c,AT,lambda t,b:bodies.update({t:b})),['behind']);self.assertIn('nas',bodies['Some backups are behind'])
    def test_stale_only_when_no_destination_saved(self):
        self.put('last-success.json',40);self.put('last-success.offsite.json',38);self.put('last-check.json',1);self.put('last-check.offsite.json',1)
        self.assertEqual(watch.watch(self.c,AT,lambda t,b:None),['stale'])
    def test_overdue_check_names_the_destination(self):
        self.put('last-success.json',2);self.put('last-success.offsite.json',2);self.put('last-check.json',24);self.put('last-check.offsite.json',24*110);bodies={}
        self.assertEqual(watch.watch(self.c,AT,lambda t,b:bodies.update({t:b})),['unverified']);self.assertIn('for offsite',bodies['Backup data check overdue'])
    def test_verify_due_reads_each_destinations_own_record(self):
        nas=dict(self.c['targets'][0],profile='p1');off=dict(self.c['targets'][1],profile='p2')
        (self.state/'last-check.json').write_text(json.dumps({'finished':(AT-timedelta(days=1)).isoformat(),'profile':'p1'}))
        self.assertFalse(watch.verify_due(nas,AT));self.assertTrue(watch.verify_due(off,AT))
        (self.state/'last-check.offsite.json').write_text(json.dumps({'finished':(AT-timedelta(days=60)).isoformat(),'profile':'p2'}))
        self.assertFalse(watch.verify_due(off,AT));self.assertTrue(watch.verify_due(off,AT+timedelta(days=31)))
    def test_failure_alert_carries_the_reason(self):
        self.put('last-success.json',2);self.put('last-success.offsite.json',2);self.put('last-check.json',1);self.put('last-check.offsite.json',1)
        (self.state/'status.json').write_text(json.dumps({'state':'failed','reason':'Backup failed for offsite; inspect private backup logs'}));bodies={}
        watch.watch(self.c,AT,lambda t,b:bodies.update({t:b}));self.assertTrue(bodies['Backup failed'].startswith('Backup failed for offsite'))

class Panel(unittest.TestCase):
    def test_offsite_save_counts_while_away_and_details_list_each(self):
        now=datetime.now(timezone.utc);c={'profile':'p1','due_hour':0,'name':'nas'};off={'name':'offsite','profile':'p2','due_hour':0}
        svc={'ActiveState':'inactive'};tmr={'ActiveState':'active','UnitFileState':'enabled'}
        old={'profile':'p1','finished':(now-timedelta(days=3)).isoformat(),'stats':{'deduplicated_size':1}}
        fresh={'profile':'p2','finished':now.isoformat(),'stats':{'deduplicated_size':5*10**8}}
        data=view.borg_view({'state':'skipped','reason':'network','profile':'p1'},old,{},c,svc,tmr,now,[(off,fresh,{})])
        self.assertEqual(data['state'],'complete');self.assertEqual(data['lastSize'],'0.50 GB')
        self.assertTrue(data['destinations'].startswith('nas: ') and '\noffsite: Today' in data['destinations'])
        data=view.borg_view({'state':'skipped','reason':'network','profile':'p1'},old,{},c,svc,tmr,now,[(off,{},{})])
        self.assertEqual((data['state'],data['headline']),('nas','Waiting for network'))
        self.assertEqual(view.borg_view({},old,{},c,svc,tmr,now)['destinations'],'')
    def test_failed_destination_keeps_can_start_and_battery_floor_reason(self):
        now=datetime.now(timezone.utc);c={'profile':'p1','due_hour':0,'name':'nas','require_ac':False,'min_battery_percent':30};off={'name':'offsite','profile':'p2','due_hour':0}
        svc={'ActiveState':'inactive'};tmr={'ActiveState':'active','UnitFileState':'enabled'}
        old={'profile':'p1','finished':(now-timedelta(days=3)).isoformat(),'stats':{'deduplicated_size':1}}
        fresh={'profile':'p2','finished':now.isoformat(),'stats':{'deduplicated_size':5*10**8}}
        data=view.borg_view({'state':'failed','reason':'Backup failed for nas','profile':'p1'},old,{},c,svc,tmr,now,[(off,fresh,{})])
        self.assertEqual(data['state'],'failure');self.assertTrue(data['canStart'])
        data=view.borg_view({'state':'skipped','reason':'power','profile':'p1'},old,{},c,svc,tmr,now,[(off,{},{})])
        self.assertEqual(data['state'],'power');self.assertIn('at least 30% battery',data['reason'])
    def test_metered_interrupted_transient_complete_start_and_recovery_summary(self):
        now=datetime.now(timezone.utc);c={'profile':'p1','due_hour':0,'name':'nas'};off={'name':'offsite','profile':'p2','due_hour':0}
        svc={'ActiveState':'inactive'};tmr={'ActiveState':'active','UnitFileState':'enabled'}
        old={'profile':'p1','finished':(now-timedelta(days=3)).isoformat(),'stats':{'deduplicated_size':1}}
        fresh={'profile':'p1','finished':now.isoformat(),'stats':{'deduplicated_size':0}}
        # Metered and interrupted are calm amber states and still allow manual Back up now.
        data=view.borg_view({'state':'skipped','reason':'metered','profile':'p1'},old,{},c,svc,tmr,now,[(off,{},{})],trigger={'ActiveState':'active'})
        self.assertEqual((data['state'],data['timerState'],data['canStart']),('metered','Active (event + timer)',True))
        data=view.borg_view({'state':'skipped','reason':'interrupted','profile':'p1'},old,{},c,svc,tmr,now,[(off,{},{})])
        self.assertEqual((data['state'],data['headline']),('interrupted','Paused for sleep'))
        # Single transient failure renders calmly rather than critical failure.
        data=view.borg_view({'state':'failed','transient':True,'consecutive_failures':1,'profile':'p1'},old,{},c,svc,tmr,now)
        self.assertEqual((data['state'],data['headline']),('interrupted','Temporary connection drop'))
        # Even when complete, Back up now is enabled via omarchy-backup-now.service.
        data=view.borg_view({'state':'success','profile':'p1'},fresh,{},c,svc,tmr,now)
        self.assertEqual(data['state'],'complete');self.assertTrue(data['canStart'])
        # Manual unit active shows running.
        data=view.borg_view({'state':'running','reason':'scan','profile':'p1'},fresh,{},c,svc,tmr,now,now_service={'ActiveState':'active'})
        self.assertEqual((data['state'],data['currentActivity']),('running','Scanning files'))
        # Per-destination notes and truthful recovery summary.
        dest_status={'nas':{'state':'failed','reason':'temporary connection drop','time':now.isoformat()},'offsite':{'state':'saved','reason':'saved','time':now.isoformat()}}
        chk1={'profile':'p1','finished':now.isoformat(),'drill':{'sampled':25,'compared':25}}
        data=view.borg_view({},old,chk1,c,svc,tmr,now,[(off,{},{})],dest_status=dest_status)
        self.assertIn('(failed: temporary connection drop)',data['destinations'])
        self.assertIn('nas verify:',data['recoverySummary']);self.assertIn('25/25 drill files matched',data['recoverySummary'])
        self.assertIn('offsite verify: not run yet',data['recoverySummary'])
    def test_units_properties_batch_and_overdue_secondary_check(self):
        sample=('Id=omarchy-backup.service\nLoadState=loaded\nActiveState=inactive\n\n'
                'Id=omarchy-backup-trigger.service\nLoadState=loaded\nActiveState=active\n\n'
                'Id=missing.service\nLoadState=not-found\n\n')
        class R:
            returncode=0;stdout=sample
        with patch.object(view.subprocess,'run',return_value=R()):
            units=view.units_properties(['omarchy-backup.service','omarchy-backup-trigger.service','missing.service'])
        self.assertEqual(set(units),{'omarchy-backup.service','omarchy-backup-trigger.service'})
        now=datetime.now(timezone.utc);c={'profile':'p1','due_hour':0,'name':'nas'};off={'name':'offsite','profile':'p2','due_hour':0,'verify_days':90}
        svc={'ActiveState':'inactive'};tmr={'ActiveState':'active','UnitFileState':'enabled'}
        saved1={'profile':'p1','finished':now.isoformat(),'stats':{'deduplicated_size':0}}
        saved2={'profile':'p2','finished':now.isoformat(),'stats':{'deduplicated_size':0}}
        chk1={'profile':'p1','finished':now.isoformat(),'drill':{'sampled':25,'compared':25}}
        data=view.borg_view({},saved1,chk1,c,svc,tmr,now,[(off,saved2,{})])
        self.assertFalse(data['checksPassed']);self.assertEqual(data['verificationSummary'],'Monthly data check overdue (offsite)')
        chk2={'profile':'p2','finished':(now-timedelta(days=10)).isoformat(),'drill':{'sampled':25,'compared':25}}
        data=view.borg_view({},saved1,chk1,c,svc,tmr,now,[(off,saved2,chk2)])
        self.assertTrue(data['checksPassed'])
        chk_repo_only={'profile':'p1','finished':now.isoformat(),'verify_data':False,'drill':{'sampled':25,'compared':25}}
        data=view.borg_view({},saved1,chk_repo_only,c,svc,tmr,now)
        self.assertEqual(data['verificationSummary'],'✓ Repository check and restore drill passed')
if __name__=='__main__':unittest.main()
