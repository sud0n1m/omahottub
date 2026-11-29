#!/usr/bin/env python3
"""Unprivileged Borg runner. Snapshot privileges are confined to snapshot.py."""
import argparse,contextlib,fcntl,ipaddress,json,os,re,shlex,shutil,signal,socket,subprocess,sys,time,uuid
from urllib.parse import urlsplit
from datetime import datetime,timedelta,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from common import CONFIG,STATE,config,read,write
import browse,watch
HELPER='/usr/local/libexec/omarchy-backup/snapshot'
BOOT=Path('/proc/sys/kernel/random/boot_id')
MACHINE_ID=Path('/etc/machine-id')

def now():return datetime.now().astimezone().isoformat()
def due(receipt,c,at=None):
    at=at or datetime.now().astimezone();slot=at.replace(hour=c.get('due_hour',18),minute=0,second=0,microsecond=0)
    if at<slot:slot-=timedelta(days=1)
    try:
        stamp=datetime.fromisoformat(receipt['finished'])
        return receipt.get('profile')!=c['profile'] or not slot<=stamp<=at
    except (KeyError,TypeError,ValueError):return True

def device_scope(p):
    try:return (p/'scope').read_text().strip()=='Device'
    except OSError:return False

def ac_online(root=Path('/sys/class/power_supply')):
    try:entries=list(root.iterdir())
    except OSError:return False
    for p in entries:
        if device_scope(p):continue
        try:
            if (p/'type').read_text().strip()!='Battery' and (p/'online').read_text().strip()=='1':return True
        except OSError:pass
    return False

def battery_percent(root=Path('/sys/class/power_supply')):
    try:entries=list(root.iterdir())
    except OSError:return None
    values=[]
    for p in entries:
        if device_scope(p):continue
        try:
            if (p/'type').read_text().strip()=='Battery':
                v=int((p/'capacity').read_text().strip())
                if 0<=v<=100:values.append(v)
        except (OSError,ValueError):pass
    return max(values) if values else None

def power_ok(c):
    if ac_online():return True
    if c.get('require_ac',True):return False
    floor=c.get('min_battery_percent')
    if floor is not None:
        pct=battery_percent()
        if pct is not None and pct<floor:return False
    return True

def host_id(path=None):
    try:mid=(path or MACHINE_ID).read_text().strip()
    except OSError:return None
    return f'{socket.gethostname()}@{mid}' if mid else None

def environment(c):
    for key in ['ssh_key','password_file']:
        s=Path(c[key]).stat()
        if s.st_uid!=os.getuid() or s.st_mode&0o077:raise ValueError(key+' must be owned by you and mode 0600')
    if not Path(c['known_hosts']).is_file():raise ValueError('Pinned known_hosts file is required')
    env={k:v for k,v in os.environ.items() if not k.startswith('BORG_')}
    env.update(BORG_PASSCOMMAND=shlex.join(['/usr/bin/cat',c['password_file']]),BORG_CACHE_DIR=str(STATE/'cache'),BORG_SECURITY_DIR=str(STATE/'security'),
        BORG_RSH=shlex.join(['ssh','-i',c['ssh_key'],'-o','IdentitiesOnly=yes','-o','IdentityAgent=none','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+c['known_hosts'],'-o','ConnectTimeout=8','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3']))
    hid=host_id()
    if hid:env['BORG_HOST_ID']=hid
    return env

def emit(state,reason,c,**extra):
    write(STATE/'status.json',dict(state=state,reason=reason,time=now(),profile=c['profile'],**extra))

def borg(c,args,label,cwd=None,output=True):
    env=environment(c)
    with (STATE/(label+'.stdout')).open('wb') as out,(STATE/(label+'.stderr')).open('wb') as err:
        result=subprocess.Popen([c['borg'],*args],cwd=cwd,env=env,stdout=out,stderr=err,start_new_session=True)
        try:result.wait(timeout=14400)
        except BaseException:
            if result.poll() is None:
                os.killpg(result.pid,signal.SIGTERM)
                try:result.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(result.pid,signal.SIGKILL);result.wait(timeout=10)
            raise
    if result.returncode:
        failure_log=STATE/('last-failure-'+label+'.stderr')
        try:
            text=(STATE/(label+'.stderr')).read_text(errors='replace')
            tmp=failure_log.with_suffix('.tmp');tmp.write_text(f'# {now()} rc={result.returncode}\n'+text);tmp.chmod(0o600);os.replace(tmp,failure_log)
        except OSError:pass
        raise RuntimeError('Borg '+label+' returned '+str(result.returncode)+'; inspect private '+label+'.stderr')
    # Large listings are streamed from the private stdout file instead of loaded.
    return (STATE/(label+'.stdout')).read_text() if output else STATE/(label+'.stdout')

def snapshot(action):
    return subprocess.check_output(['/usr/bin/sudo','-n',HELPER,action],text=True,timeout=60).strip()

def boot_id():return BOOT.read_text().strip()

def create_snapshot():
    # The boot that made the last snapshot is recorded before each attempt, so a
    # snapshot that outlives its run (power loss, reboot) can be traced to its boot.
    marker=STATE/'snapshot-boot.json';left=read(marker,{}).get('boot');boot=boot_id()
    write(marker,{'boot':boot,'time':now()})
    try:return snapshot('create')
    except subprocess.CalledProcessError:
        if snapshot('audit')=='ready':raise
        # A reboot ends every process that could still read the snapshot, so one left
        # by an earlier boot is safe to remove. One from this boot still needs a person.
        if not left or left==boot:raise RuntimeError('Snapshot left by a run in this boot; see RECOVERY.md')
        snapshot('delete')
        return snapshot('create')

def local_addresses():
    ip_bin=shutil.which('ip') or '/usr/bin/ip'
    try:
        out=subprocess.check_output([ip_bin,'-j','addr','show','up'],text=True,timeout=5)
        ifaces=json.loads(out)
    except (OSError,subprocess.SubprocessError,ValueError):return None
    addrs=[]
    for iface in ifaces:
        if iface.get('ifname')=='lo' or 'LOWER_UP' not in iface.get('flags',[]):continue
        for info in iface.get('addr_info',[]):
            if info.get('scope')=='global' and isinstance(info.get('local'),str):
                try:addrs.append(ipaddress.ip_address(info['local']))
                except ValueError:pass
    return addrs

def subnet_allowed(t,addrs=None):
    nets=t.get('local_subnets')
    if not nets:return True
    addrs=local_addresses() if addrs is None else addrs
    if not addrs:return False
    return any(ip in ipaddress.ip_network(net,strict=False) for ip in addrs for net in nets)

def reachable(t,timeout=5):
    # A destination that cannot be reached (away from home, offline) is skipped, not failed.
    if not subnet_allowed(t):return False
    url=urlsplit(t['repository'])
    if not url.hostname:return True
    try:
        with socket.create_connection((url.hostname,url.port or 22),timeout=timeout) as s:
            s.settimeout(timeout)
            return s.recv(64).startswith(b'SSH-')
    except OSError:return False

def wait_reachable(targets,wait_s=0,poll_s=3,settle_s=5):
    ready=[t for t in targets if reachable(t)]
    if ready or wait_s<=0:return ready
    deadline=time.monotonic()+wait_s
    while time.monotonic()<deadline:
        step=min(poll_s,max(0.0,deadline-time.monotonic()))
        if step>0:time.sleep(step)
        ready=[t for t in targets if reachable(t)]
        if ready:
            if len(ready)<len(targets) and settle_s>0:
                pause=min(settle_s,max(0.0,deadline-time.monotonic()))
                if pause>0:time.sleep(pause);ready=[t for t in targets if reachable(t)]
            return ready
    return []

@contextlib.contextmanager
def inhibit_idle(why='Backup in progress'):
    # Inhibit idle suspend only; closing the lid must still sleep safely.
    cmd=shutil.which('systemd-inhibit');proc=None
    if cmd:
        try:proc=subprocess.Popen([cmd,'--what=idle','--who=Omahottub','--why='+why,'--mode=block','/usr/bin/cat'],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        except OSError:proc=None
    try:yield
    finally:
        if proc is not None:
            if proc.stdin:
                try:proc.stdin.close()
                except OSError:pass
            try:proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:proc.wait(timeout=5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()

def check_version(c):
    version=subprocess.check_output([c['borg'],'--version'],text=True,timeout=10)
    # The first word is the executable's own name, e.g. 'borg-1.4.5 1.4.5' for a pinned download.
    if not re.fullmatch(r'\S+ 1\.4\.\d+\s*',version):raise SystemExit('This alpha requires Borg 1.4.x')

def run(c,before_snapshot=None):
    if (STATE/'cleanup-needed.json').exists():raise RuntimeError('Snapshot cleanup requires attention; clean up and run doctor')
    pending=[t for t in c.get('targets',[c]) if due(read(STATE/t.get('receipt','last-success.json'),{}),t)]
    if not pending:emit('skipped','covered',c);print('Skipped: already covered',flush=True);return
    if not power_ok(c):
        emit('skipped','power',c)
        if c.get('require_ac',True):print('Skipped: waiting for power (AC required)',flush=True)
        else:
            pct=battery_percent()
            print(f"Skipped: waiting for power (battery {pct if pct is not None else '?'}% < {c.get('min_battery_percent')}%)",flush=True)
        return
    ready=wait_reachable(pending,c.get('network_wait_seconds',0))
    if not ready:
        emit('skipped','network',c)
        print('Skipped: no reachable destination (due: '+', '.join(t.get('name','nas') for t in pending)+')',flush=True)
        return
    ready_names={t.get('name','nas') for t in ready}
    for t in pending:
        if t.get('name','nas') not in ready_names:print('Skipped destination '+t.get('name','nas')+': unreachable',flush=True)
    if before_snapshot:before_snapshot()
    made=False;failed=[]
    with inhibit_idle('Backup in progress'):
        try:
            emit('running','snapshot',c)
            # The root helper never executes this user-owned runner.
            source=Path(create_snapshot());made=True
            expected=Path('/var/lib/omarchy-backup/home')/Path.home().name
            if source!=expected:raise RuntimeError('Unexpected snapshot path')
            # One frozen snapshot feeds every destination, so their archives match.
            name='home-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
            for t in ready:
                dest=t.get('name','nas')
                emit('running','backup',c,destination=dest)
                try:
                    receipt=capture(t,source,name)
                    if isinstance(receipt,dict):
                        new_gb=(receipt.get('stats') or {}).get('deduplicated_size',0)/1e9
                        print(f"Saved {dest}: {name} ({receipt.get('duration_s',0):.1f}s, {new_gb:.2f} GB new)",flush=True)
                    else:
                        print(f"Saved {dest}: {name}",flush=True)
                except Exception as e:
                    failed.append(dest)
                    print(f"Failed {dest}: {e}",flush=True)
        finally:
            if made:
                try:snapshot('delete')
                except BaseException:
                    write(STATE/'cleanup-needed.json',{'time':now()})
                    raise
    if failed:raise RuntimeError('Backup failed for '+', '.join(failed)+'; inspect private backup logs')
    emit('success','saved',c)

def capture(c,source,name):
    write(STATE/'capture-config.json',c)
    output=borg(c,['create','--json','--compression','zstd,3','--lock-wait','30','--paths-from-command','--paths-delimiter','\\0',c['repository']+'::'+name,'--','/usr/bin/python3','-I',str(Path(__file__).with_name('paths.py')),str(STATE/'capture-config.json')],'backup'+c.get('label',''),source)
    archive=json.loads(output)['archive']
    receipt={'archive':name,'finished':now(),'profile':c['profile'],'destination':c.get('name','nas'),'duration_s':archive['duration'],'stats':archive['stats']}
    # Saved evidence survives a later snapshot cleanup or verification failure.
    write(STATE/c.get('receipt','last-success.json'),receipt)
    return receipt

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['doctor','init','run','check','verify','watch','restore','export-key','archives','ls']);parser.add_argument('--archive');parser.add_argument('--path');parser.add_argument('--destination',type=Path);parser.add_argument('--json',action='store_true');a=parser.parse_args()
    STATE.mkdir(parents=True,exist_ok=True,mode=0o700)
    c=config()
    # Browsing an already-indexed archive is local: no lock, NAS or Borg needed.
    if a.action=='ls' and browse.indexed(browse.archive_name(a.archive)):return show(browse.listing(a.archive,a.path or ''),a.json)
    if a.action=='watch':print('Problems: '+(', '.join(watch.watch(c)) or 'none'));return
    if a.action=='verify' and not any(watch.verify_due(t) for t in c.get('targets',[c])):print('Monthly check not due');return
    if a.action=='verify' and c.get('verify_require_ac',True) and not ac_online():print('Monthly check waits for AC power');return
    with (STATE/'runner.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            # A scheduled check simply waits for tomorrow rather than reporting a failure.
            if a.action=='verify':print('A backup is running; the monthly check will retry');return
            raise SystemExit('Another backup operation is active')
        if a.action!='run':check_version(c)
        def stop(signum,frame):raise InterruptedError('Backup operation interrupted')
        signal.signal(signal.SIGTERM,stop)
        try:
            if a.action=='doctor':
                environment(c)
                if snapshot('audit')!='ready':raise RuntimeError('Snapshot state needs cleanup before another run')
                (STATE/'cleanup-needed.json').unlink(missing_ok=True)
                print('Config, local credentials and snapshot helper ready; NAS access not tested.')
            elif a.action=='init':
                borg(c,['init','--encryption=repokey',c['repository']],'init');print('Encrypted repository initialized. Export its key before scheduling.')
            elif a.action=='run':run(c,before_snapshot=lambda:check_version(c))
            elif a.action=='check':
                emit('running','verify',c);borg(c,['check','--verify-data','--lock-wait','30',c['repository']],'check')
                write(STATE/'last-check.json',{'finished':now(),'profile':c['profile']});emit('success','verified',c)
            elif a.action=='verify':
                failed=[]
                with inhibit_idle('Backup verification in progress'):
                    for t in c.get('targets',[c]):
                        if not watch.verify_due(t) or not reachable(t):continue
                        try:
                            emit('running','verify',c,destination=t.get('name','nas'));borg(t,['check','--verify-data','--lock-wait','30',t['repository']],'check'+t.get('label',''))
                            emit('running','drill',c,destination=t.get('name','nas'));result=watch.drill(t,borg)
                            write(STATE/t.get('check','last-check.json'),{'finished':now(),'profile':t['profile'],'drill':result})
                            print('%s: data check passed; restore drill compared %d of %d sampled files with 0 mismatches.'%(t.get('name','nas'),result['compared'],result['sampled']))
                        except Exception as e:failed.append(t.get('name','nas'));print('%s: %s'%(t.get('name','nas'),e))
                if failed:raise RuntimeError('Data check failed for '+', '.join(failed))
                emit('success','verified',c)
            elif a.action=='export-key':
                if not a.destination or a.destination.exists():raise ValueError('Choose a new destination for the encrypted key export')
                borg(c,['key','export',c['repository'],str(a.destination.absolute())],'export-key');print('Exported encrypted key. Store it and the password off this machine.')
            elif a.action=='archives':show({'archives':browse.archives(c,borg)},a.json)
            elif a.action=='ls':
                browse.build_index(c,borg,browse.archive_name(a.archive));show(browse.listing(a.archive,a.path or ''),a.json)
            elif a.action=='restore' and a.path is not None:
                if a.destination:raise ValueError('Partial restores always go to ~/Restored/ARCHIVE; omit --destination')
                if not browse.indexed(browse.archive_name(a.archive)):browse.build_index(c,borg,a.archive)
                show({'restored':str(browse.restore(c,borg,a.archive,a.path))},a.json)
            elif a.action=='restore':
                if not a.archive or not re.fullmatch(r'home-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}',a.archive):raise ValueError('Select an exact archive name from last-success.json or Borg list')
                if not a.destination or a.destination.exists():raise ValueError('Restore requires a new, nonexistent directory')
                a.destination.mkdir(parents=True,mode=0o700)
                borg(c,['extract',c['repository']+'::'+a.archive],'restore',a.destination.absolute())
                print('Extracted. Verify files and application recovery before using them; foreign ownership may map to your user.')
        except BaseException:
            # Runner errors name destinations and private log files, never paths or secrets.
            if a.action in ['run','check','verify']:emit('failed',str(sys.exc_info()[1]) if sys.exc_info()[0] is RuntimeError else 'operation failed; inspect private runner logs',c)
            raise
def show(value,as_json):
    if as_json:print(json.dumps(value));return
    if 'archives' in value:
        for x in value['archives']:print(x['time'][:16].replace('T',' '),x['name'])
    elif 'entries' in value:
        for x in value['entries']:print(('%12s '%('-' if x['type']=='d' else x['size']))+x['name']+('/' if x['type']=='d' else ''))
    else:print('Restored to '+value['restored']+'. Nothing in your home folder was changed.')

if __name__=='__main__':
    try:main()
    except (ValueError,RuntimeError,OSError,SystemExit) as e:
        # The panel reads one JSON object either way; a traceback stays a CLI-only detail.
        if '--json' not in sys.argv or (isinstance(e,SystemExit) and not isinstance(e.code,str)):raise
        print(json.dumps({'error':str(e.code if isinstance(e,SystemExit) else e)}));sys.exit(1)
