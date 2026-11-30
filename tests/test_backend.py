import contextlib,importlib.util,io,json,os,signal,socket,stat,subprocess,sys,tempfile,threading,time,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backend import common,backup
spec=importlib.util.spec_from_file_location('view',Path(__file__).resolve().parents[1]/'status.py');view=importlib.util.module_from_spec(spec);spec.loader.exec_module(view)

class Backend(unittest.TestCase):
 def test_scope_keeps_databases_and_does_not_follow_symlinks(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   for name in ['db.sqlite','db.sqlite-wal','app/IndexedDB/store','line\nbreak','--name','.cache/excluded','app/node_modules/pkg']:
    p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('fixture')
   (root/'external').symlink_to('/etc')
   rows=set(common.selected(root,{'exclude_prefixes':common.PREFIXES,'exclude_directories':common.DIRECTORIES}))
   self.assertTrue({'db.sqlite','db.sqlite-wal','app/IndexedDB/store','line\nbreak','--name','external'}<=rows)
   self.assertNotIn('.cache/excluded',rows);self.assertFalse(any(x.startswith('external/') for x in rows))
 def test_scope_refuses_nested_subvolume_placeholder(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);child=root/'nested';child.mkdir();original=Path.lstat
   def lstat(p):
    s=original(p)
    if p==child:
     values=list(s);values[1]=2;return os.stat_result(values)
    return s
   with patch.object(Path,'lstat',lstat):
    with self.assertRaises(RuntimeError):list(common.selected(root,{'exclude_prefixes':[],'exclude_directories':[]}))
 def test_due_rejects_other_profile_and_future_receipts(self):
  now=datetime(2026,9,27,20,tzinfo=timezone.utc);c={'profile':'one','due_hour':18}
  self.assertFalse(backup.due({'profile':'one','finished':now.isoformat()},c,now))
  self.assertTrue(backup.due({'profile':'two','finished':now.isoformat()},c,now))
  self.assertTrue(backup.due({'profile':'one','finished':(now+timedelta(hours=1)).isoformat()},c,now))
 def test_backup_success_does_not_claim_verification(self):
  now=datetime.now(timezone.utc);c={'profile':'one','due_hour':0};receipt={'profile':'one','finished':now.isoformat(),'stats':{'deduplicated_size':0}}
  service={'ActiveState':'inactive'};timer={'ActiveState':'active','UnitFileState':'enabled'}
  data=view.borg_view({},receipt,{},c,service,timer,now)
  self.assertEqual(data['state'],'complete');self.assertFalse(data['checksPassed']);self.assertEqual(data['lastSize'],'0.00 GB')
  data=view.borg_view({'profile':'one','state':'failed'},receipt,{},c,service,timer,now)
  self.assertEqual(data['state'],'failure');self.assertNotEqual(data['lastSuccess'],'None recorded')
 def test_failure_always_cleans_snapshot(self):
  c={'profile':'one','require_ac':False}
  expected='/var/lib/omarchy-backup/home/'+Path.home().name
  with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'reachable',return_value=True),patch.object(backup,'read',return_value={}),patch.object(backup,'emit'),patch.object(backup,'snapshot',side_effect=[expected,'']) as snap,patch.object(backup,'capture',side_effect=RuntimeError('fixture')):
   with self.assertRaises(RuntimeError):backup.run(c)
   self.assertEqual([x.args[0] for x in snap.call_args_list],['create','delete'])
 def leftover(self,marker,audit='snapshot state exists',create_error=True):
  # Runs a backup whose first snapshot create fails; returns helper calls, error and capture count.
  expected='/var/lib/omarchy-backup/home/'+Path.home().name
  calls=[]
  def snap(action):
   calls.append(action)
   if action=='create' and calls.count('create')==1 and create_error:raise subprocess.CalledProcessError(1,'snapshot')
   return {'create':expected,'audit':audit}.get(action,'')
  with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'boot_id',return_value='boot-now'),\
       patch.object(backup,'reachable',return_value=True),patch.object(backup,'read',side_effect=lambda p,default=None:{'boot':marker} if marker and p.name=='snapshot-boot.json' else (default if default is not None else {})),\
       patch.object(backup,'emit'),patch.object(backup,'snapshot',side_effect=snap),patch.object(backup,'capture') as capture:
   try:backup.run({'profile':'one','require_ac':False});err=None
   except Exception as e:err=e
   self.assertEqual(json.loads((Path(d)/'snapshot-boot.json').read_text())['boot'],'boot-now')
  return calls,err,capture.call_count
 def test_snapshot_left_by_an_earlier_boot_is_removed_and_the_run_continues(self):
  calls,err,captured=self.leftover('boot-before')
  self.assertIsNone(err);self.assertEqual(calls,['create','audit','delete','create','delete']);self.assertEqual(captured,1)
 def test_snapshot_left_in_this_boot_still_stops_the_run(self):
  calls,err,captured=self.leftover('boot-now')
  self.assertRegex(str(err),'this boot');self.assertEqual(calls,['create','audit']);self.assertEqual(captured,0)
 def test_snapshot_of_unknown_origin_still_stops_the_run(self):
  calls,err,captured=self.leftover(None)
  self.assertRegex(str(err),'this boot');self.assertEqual(calls,['create','audit']);self.assertEqual(captured,0)
 def test_other_create_failures_are_not_treated_as_leftovers(self):
  calls,err,captured=self.leftover('boot-before',audit='ready')
  self.assertIsInstance(err,subprocess.CalledProcessError);self.assertEqual(calls,['create','audit']);self.assertEqual(captured,0)
 def test_no_snapshot_for_covered_slot(self):
  with patch.object(backup,'read',return_value={}),patch.object(backup,'due',return_value=False),patch.object(backup,'emit'),patch.object(backup,'snapshot') as snap:
   backup.run({'profile':'one'});snap.assert_not_called()
 def test_cleanup_failure_stays_visible_until_explicit_recovery(self):
  with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'reachable',return_value=True),patch.object(backup,'read',return_value={}),patch.object(backup,'emit'),patch.object(backup,'capture') as capture:
   c={'profile':'one','require_ac':False};expected='/var/lib/omarchy-backup/home/'+Path.home().name
   with patch.object(backup,'snapshot',side_effect=[expected,RuntimeError('cleanup failed')]):
    with self.assertRaises(RuntimeError):backup.run(c)
   self.assertTrue((Path(d)/'cleanup-needed.json').exists())
   with self.assertRaisesRegex(RuntimeError,'cleanup requires attention'):backup.run(c)
   self.assertEqual(capture.call_count,1)
 def test_environment_does_not_inherit_other_borg_secrets(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   for name in ['key','password','hosts']:(root/name).write_text('fixture');(root/name).chmod(0o600)
   c={'ssh_key':str(root/'key'),'password_file':str(root/'password'),'known_hosts':str(root/'hosts')}
   with patch.dict(os.environ,{'BORG_PASSPHRASE':'fixture','BORG_RELOCATED_REPO_ACCESS_IS_OK':'yes'}):
    env=backup.environment(c)
   self.assertNotIn('BORG_PASSPHRASE',env);self.assertNotIn('BORG_RELOCATED_REPO_ACCESS_IS_OK',env)
 def test_version_check_ignores_executable_name(self):
  for output,ok in [('borg 1.4.5\n',True),('borg-test 1.4.5\n',True),('borg 1.2.8\n',False),('borg 2.0.0b14\n',False),('borg-1.4 2.0.0\n',False)]:
   with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'config',return_value={'borg':'/fixture/borg'}),patch.object(backup.subprocess,'check_output',return_value=output),patch.object(backup,'environment',side_effect=RuntimeError('reached')),patch.object(sys,'argv',['omahottub','doctor']):
    with self.assertRaises(RuntimeError if ok else SystemExit):backup.main()
 def test_invalid_prefix_refused(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'config';p.write_text(json.dumps({'backend':'borg','repository':'ssh://test@example.invalid/repo','ssh_key':'/fixture/key','known_hosts':'/fixture/hosts','password_file':'/fixture/password','borg':'/usr/bin/true','exclude_prefixes':['../secret']}))
   with self.assertRaises(ValueError):common.config(p)
 def test_power_ok_ignores_device_scope_and_verify_requires_ac(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   (root/'AC').mkdir();(root/'AC/type').write_text('Mains\n');(root/'AC/online').write_text('0\n')
   (root/'BAT0').mkdir();(root/'BAT0/type').write_text('Battery\n');(root/'BAT0/capacity').write_text('35\n')
   (root/'hidpp_battery_0').mkdir();(root/'hidpp_battery_0/type').write_text('Battery\n');(root/'hidpp_battery_0/scope').write_text('Device\n');(root/'hidpp_battery_0/capacity').write_text('95\n');(root/'hidpp_battery_0/online').write_text('1\n')
   (root/'usb_dev').mkdir();(root/'usb_dev/type').write_text('USB\n');(root/'usb_dev/scope').write_text('Device\n');(root/'usb_dev/online').write_text('1\n')
   self.assertFalse(backup.ac_online(root))
   self.assertEqual(backup.battery_percent(root),35)
   with patch.object(backup,'ac_online',return_value=False),patch.object(backup,'battery_percent',return_value=35):
    self.assertFalse(backup.power_ok({'require_ac':True}))
    self.assertTrue(backup.power_ok({'require_ac':False,'min_battery_percent':30}))
    self.assertFalse(backup.power_ok({'require_ac':False,'min_battery_percent':40}))
   with patch.object(backup,'ac_online',return_value=True),patch.object(backup,'battery_percent',return_value=10):
    self.assertTrue(backup.power_ok({'require_ac':False,'min_battery_percent':40}))
   out=io.StringIO()
   with patch.object(backup,'STATE',root/'state'),patch.object(backup,'config',return_value={'profile':'p','require_ac':False,'min_battery_percent':30,'verify_require_ac':True,'targets':[{'profile':'p'}]}),\
        patch.object(backup.watch,'verify_due',return_value=True),patch.object(backup,'ac_online',return_value=False),\
        patch.object(backup.subprocess,'check_output',side_effect=AssertionError('borg ran')),patch.object(sys,'argv',['omahottub','verify']),contextlib.redirect_stdout(out):
    backup.main()
   self.assertEqual(out.getvalue().strip(),'Monthly check waits for AC power')
 def test_environment_sets_deterministic_host_id(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   for name in ['key','password','hosts']:(root/name).write_text('fixture');(root/name).chmod(0o600)
   mid=root/'machine-id';mid.write_text('deadbeef1234\n')
   c={'ssh_key':str(root/'key'),'password_file':str(root/'password'),'known_hosts':str(root/'hosts')}
   with patch.object(backup,'MACHINE_ID',mid),patch.dict(os.environ,{'BORG_HOST_ID':'stale-mac-id'}):
    env=backup.environment(c)
   self.assertEqual(env['BORG_HOST_ID'],f'{socket.gethostname()}@deadbeef1234')
 def test_borg_preserves_last_failure_stderr(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);state=root/'state';state.mkdir()
   for name in ['key','password','hosts']:(root/name).write_text('fixture');(root/name).chmod(0o600)
   fake=root/'fake-borg'
   fake.write_text('#!/bin/sh\nmode="$1"\nif [ "$mode" = "fail" ]; then echo "lock timeout" >&2; exit 2; fi\necho "ok"\n')
   fake.chmod(0o700)
   c={'borg':str(fake),'ssh_key':str(root/'key'),'password_file':str(root/'password'),'known_hosts':str(root/'hosts')}
   with patch.object(backup,'STATE',state):
    with self.assertRaisesRegex(RuntimeError,'returned 2'):backup.borg(c,['fail'],'backup')
    kept=state/'last-failure-backup.stderr'
    self.assertTrue(kept.exists())
    self.assertEqual(stat.S_IMODE(kept.stat().st_mode),0o600)
    self.assertIn('rc=2',kept.read_text());self.assertIn('lock timeout',kept.read_text())
    self.assertEqual(backup.borg(c,['ok'],'backup').strip(),'ok')
    self.assertEqual((state/'backup.stderr').read_text(),'')
    self.assertIn('lock timeout',kept.read_text())
 def test_run_defers_version_check_when_covered(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d);c={'profile':'one','borg':'/fixture/borg','targets':[{'profile':'one','receipt':'last-success.json'}]}
   out=io.StringIO()
   with patch.object(backup,'STATE',state),patch.object(backup,'config',return_value=c),patch.object(backup,'due',return_value=False),\
        patch.object(backup.subprocess,'check_output',side_effect=AssertionError('version checked')),patch.object(sys,'argv',['omahottub','run']),contextlib.redirect_stdout(out):
    backup.main()
   self.assertEqual(out.getvalue().strip(),'Skipped: already covered')
   self.assertEqual(json.loads((state/'status.json').read_text())['reason'],'covered')
 def test_reachable_requires_ssh_banner(self):
  def serve(payload):
   srv=socket.socket(socket.AF_INET,socket.SOCK_STREAM);srv.bind(('127.0.0.1',0));srv.listen(1)
   port=srv.getsockname()[1]
   def worker():
    conn,_=srv.accept()
    with conn:
     if payload is not None:conn.sendall(payload)
    srv.close()
   t=threading.Thread(target=worker,daemon=True);t.start()
   return port,t
  for payload,expected in [(b'SSH-2.0-OpenSSH_9.9\r\n',True),(b'HTTP/1.1 302 Found\r\n',False),(None,False)]:
   with self.subTest(payload):
    port,t=serve(payload)
    try:self.assertEqual(backup.reachable({'repository':f'ssh://u@127.0.0.1:{port}/repo'},timeout=2),expected)
    finally:t.join(timeout=2)
 def test_borg_graceful_sleep_interrupt_preserves_child_and_skips_failure_log(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);state=root/'state';state.mkdir()
   for name in ['key','password','hosts']:(root/name).write_text('fixture');(root/name).chmod(0o600)
   ready=state/'ready';sentinel=state/'unlocked';child_alive=state/'child-alive'
   fake=root/'fake-borg'
   fake.write_text(
    '#!/usr/bin/env python3\n'
    'import os,signal,subprocess,sys,time\n'
    'from pathlib import Path\n'
    'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"])\n'
    'def handle(s,f):\n'
    ' try:\n'
    '  os.kill(child.pid,0);Path(%r).write_text("yes")\n'
    ' except ProcessLookupError:\n'
    '  Path(%r).write_text("no")\n'
    ' Path(%r).write_text("unlocked\\n")\n'
    ' child.terminate();child.wait();sys.exit(130)\n'
    'signal.signal(signal.SIGINT,handle)\n'
    'Path(%r).write_text("ready")\n'
    'while True: time.sleep(0.1)\n' % (str(child_alive),str(child_alive),str(sentinel),str(ready))
   )
   fake.chmod(0o700)
   c={'borg':str(fake),'ssh_key':str(root/'key'),'password_file':str(root/'password'),'known_hosts':str(root/'hosts')}
   prev=signal.getsignal(signal.SIGALRM)
   def raise_sleep(s,f):raise backup.SleepInterrupt('sleep')
   signal.signal(signal.SIGALRM,raise_sleep)
   main_pid=os.getpid()
   def trigger():
    deadline=time.monotonic()+5
    while time.monotonic()<deadline and not ready.exists():time.sleep(0.02)
    os.kill(main_pid,signal.SIGALRM)
   t=threading.Thread(target=trigger,daemon=True);t.start()
   try:
    with patch.object(backup,'STATE',state),self.assertRaises(backup.SleepInterrupt):
     backup.borg(c,['create'],'backup')
   finally:
    t.join(timeout=2)
    signal.signal(signal.SIGALRM,prev)
   self.assertEqual(sentinel.read_text(),'unlocked\n')
   self.assertEqual(child_alive.read_text(),'yes')
   self.assertFalse((state/'last-failure-backup.stderr').exists())
 def test_run_sleep_interrupt_cleans_snapshot_and_records_calm_state(self):
  c={'profile':'one','require_ac':False,'name':'nas'}
  expected='/var/lib/omarchy-backup/home/'+Path.home().name
  events=[]
  with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'reachable',return_value=True),\
       patch.object(backup,'read',return_value={}),patch.object(backup,'emit',side_effect=lambda s,r,cfg,**k:events.append((s,r))),\
       patch.object(backup,'snapshot',side_effect=[expected,'']) as snap,patch.object(backup,'capture',side_effect=backup.SleepInterrupt('sleep')):
   backup.run(c)
   self.assertEqual([x.args[0] for x in snap.call_args_list],['create','delete'])
   self.assertEqual(events[-1],('skipped','interrupted'))
   dest=json.loads((Path(d)/'destinations.json').read_text())
   self.assertEqual((dest['nas']['state'],dest['nas']['reason']),('interrupted','sleep'))
 def test_capture_includes_checkpoint_interval_and_stdin_manifest(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d);src=state/'src';src.mkdir();manifest=state/'capture-paths.nul';manifest.write_bytes(b'a.txt\x00')
   c={'profile':'p','repository':'ssh://u@h/r','receipt':'last-success.json'}
   calls=[]
   def fake_borg(cfg,args,label,cwd=None,output=True,stdin_path=None,**kw):
    calls.append((args,stdin_path))
    return json.dumps({'archive':{'duration':1.0,'stats':{'deduplicated_size':0}}})
   with patch.object(backup,'STATE',state),patch.object(backup,'borg',side_effect=fake_borg):
    backup.capture(c,src,'home-20261023T010000Z-0123abcd')
    backup.capture(c,src,'home-20261023T010000Z-0123abcd',manifest=manifest)
   self.assertIn('--checkpoint-interval',calls[0][0]);self.assertIn('300',calls[0][0]);self.assertIn('auto,zstd,3',calls[0][0]);self.assertIn('--paths-from-command',calls[0][0]);self.assertIsNone(calls[0][1])
   self.assertIn('--checkpoint-interval',calls[1][0]);self.assertIn('auto,zstd,3',calls[1][0]);self.assertIn('--paths-from-stdin',calls[1][0]);self.assertEqual(calls[1][1],manifest)
 def test_selected_respects_valid_cachedir_tag_and_not_root(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   (root/'CACHEDIR.TAG').write_bytes(common.CACHEDIR_TAG_SIGNATURE+b'\n')
   (root/'keep.txt').write_text('keep')
   (root/'sub').mkdir();(root/'sub/CACHEDIR.TAG').write_bytes(common.CACHEDIR_TAG_SIGNATURE+b'\n');(root/'sub/skip.txt').write_text('skip')
   (root/'bad').mkdir();(root/'bad/CACHEDIR.TAG').write_text('not valid');(root/'bad/keep2.txt').write_text('keep2')
   rows=set(common.selected(root,{'exclude_prefixes':[],'exclude_directories':[]}))
   self.assertIn('keep.txt',rows);self.assertIn('bad/keep2.txt',rows)
   self.assertNotIn('sub',rows);self.assertNotIn('sub/skip.txt',rows)
 def test_covered_tick_preserves_existing_failed_status(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d);c={'profile':'one','targets':[{'profile':'one','receipt':'last-success.json'}]}
   (state/'status.json').write_text(json.dumps({'state':'failed','reason':'verify failed','profile':'one'}))
   with patch.object(backup,'STATE',state),patch.object(backup,'due',return_value=False):
    backup.run(c)
   self.assertEqual(json.loads((state/'status.json').read_text())['state'],'failed')
   (state/'status.json').write_text(json.dumps({'state':'success','profile':'one'}))
   with patch.object(backup,'STATE',state),patch.object(backup,'due',return_value=False):
    backup.run(c)
   self.assertEqual(json.loads((state/'status.json').read_text())['reason'],'covered')
 def test_scheduled_run_skips_quietly_on_active_lock_while_manual_errors(self):
  with tempfile.TemporaryDirectory() as d:
   state=Path(d);c={'profile':'one','borg':'/fixture/borg','targets':[{'profile':'one','receipt':'last-success.json'}]}
   out=io.StringIO()
   with patch.object(backup,'STATE',state),patch.object(backup,'config',return_value=c),\
        patch.object(backup.fcntl,'flock',side_effect=BlockingIOError),patch.object(sys,'argv',['omahottub','run']),contextlib.redirect_stdout(out):
    backup.main()
   self.assertEqual(out.getvalue().strip(),'Skipped: another backup operation is active')
   with patch.object(backup,'STATE',state),patch.object(backup,'config',return_value=c),\
        patch.object(backup.fcntl,'flock',side_effect=BlockingIOError),patch.object(sys,'argv',['omahottub','run','--now']):
    with self.assertRaisesRegex(SystemExit,'Another backup operation is active'):backup.main()
 def test_verify_pauses_on_metered_network(self):
  with tempfile.TemporaryDirectory() as d:
   out=io.StringIO()
   c={'profile':'p','borg':'/fixture/borg','skip_metered':True,'verify_require_ac':True,'targets':[{'profile':'p'}]}
   with patch.object(backup,'STATE',Path(d)),patch.object(backup,'config',return_value=c),\
        patch.object(backup.watch,'verify_due',return_value=True),patch.object(backup,'ac_online',return_value=True),\
        patch.object(backup,'is_metered',return_value=True),patch.object(backup.subprocess,'check_output',side_effect=AssertionError('borg ran')),\
        patch.object(sys,'argv',['omahottub','verify']),contextlib.redirect_stdout(out):
    backup.main()
   self.assertEqual(out.getvalue().strip(),'Monthly check pauses on metered network')
 def test_manual_now_overrides_due_power_and_metered(self):
  c={'profile':'one','require_ac':True,'skip_metered':True,'targets':[{'profile':'one','name':'nas','receipt':'last-success.json'}]}
  expected='/var/lib/omarchy-backup/home/'+Path.home().name
  with tempfile.TemporaryDirectory() as d,patch.object(backup,'STATE',Path(d)),patch.object(backup,'due',return_value=False),\
       patch.object(backup,'power_ok',return_value=False),patch.object(backup,'is_metered',return_value=True),\
       patch.object(backup,'reachable',return_value=True),patch.object(backup,'emit'),\
       patch.object(backup,'snapshot',side_effect=[expected,'']),patch.object(backup,'capture',return_value={'duration_s':1.0,'stats':{'deduplicated_size':0}}) as cap:
   backup.run(c,manual=True)
   self.assertEqual(cap.call_count,1)
   (Path(d)/'cleanup-needed.json').write_text('{}')
   with self.assertRaisesRegex(RuntimeError,'cleanup requires attention'):backup.run(c,manual=True)
 def test_verify_honors_verify_data_flag(self):
  for verify_data in (False,True):
   with tempfile.TemporaryDirectory() as d,self.subTest(verify_data=verify_data):
    state=Path(d);seen=[]
    c={'profile':'p','repository':'ssh://u@h/r','borg':'/fixture/borg','check':'last-check.json','label':'','name':'nas',
       'verify_require_ac':False,'skip_metered':False,'verify_data':verify_data,
       'targets':[{'profile':'p','repository':'ssh://u@h/r','check':'last-check.json','label':'','name':'nas','verify_data':verify_data}]}
    def fake_borg(cfg,args,label,cwd=None,output=True):seen.append(args);return ''
    with patch.object(backup,'STATE',state),patch.object(backup,'config',return_value=c),\
         patch.object(backup.watch,'verify_due',return_value=True),patch.object(backup,'reachable',return_value=True),\
         patch.object(backup,'check_version'),patch.object(backup,'borg',side_effect=fake_borg),\
         patch.object(backup.watch,'drill',return_value={'sampled':25,'compared':25,'mismatches':0,'missing':0}),\
         patch.object(sys,'argv',['omahottub','verify']):
     backup.main()
    self.assertEqual('--verify-data' in seen[0],verify_data)
    recorded=json.loads((state/'last-check.json').read_text())
    self.assertEqual(recorded['verify_data'],verify_data)
if __name__=='__main__':unittest.main()
