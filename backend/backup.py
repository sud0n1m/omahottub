#!/usr/bin/env python3
"""Unprivileged Borg runner. Snapshot privileges are confined to snapshot.py."""
import argparse,contextlib,fcntl,ipaddress,json,os,re,shlex,shutil,signal,socket,subprocess,sys,threading,time,uuid
from urllib.parse import urlsplit
from datetime import datetime,timedelta,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from common import CONFIG,STATE,config,read,selected,write
import browse,watch
HELPER='/usr/local/libexec/omarchy-backup/snapshot'
BOOT=Path('/proc/sys/kernel/random/boot_id')
MACHINE_ID=Path('/etc/machine-id')

class SleepInterrupt(BaseException):
    """Raised when logind PrepareForSleep(true) fires so Borg unlocks cleanly before suspend."""

class BackupFailure(RuntimeError):
    def __init__(self,message,transient=False,consecutive_failures=1):
        super().__init__(message)
        self.transient=transient
        self.consecutive_failures=consecutive_failures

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

_DEST_LOCK=threading.Lock()
_ACTIVE_BORG_LOCK=threading.Lock()
_ACTIVE_BORG=set()
_SLEEP_ABORTING=threading.Event()

def _stop_borg_proc(result,grace):
    if result.poll() is not None:return
    # Signal only the Borg PID first so SSH stays up to flush a checkpoint and release remote locks.
    first_wait=min(2,grace)
    try:result.send_signal(signal.SIGINT)
    except ProcessLookupError:pass
    try:result.wait(timeout=first_wait)
    except subprocess.TimeoutExpired:
        try:result.terminate()
        except ProcessLookupError:pass
        try:result.wait(timeout=max(3,grace-first_wait))
        except subprocess.TimeoutExpired:
            try:os.killpg(result.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            try:result.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:os.killpg(result.pid,signal.SIGKILL)
                except ProcessLookupError:pass
                result.wait(timeout=5)

def _stop_active_borg(grace):
    with _ACTIVE_BORG_LOCK:procs=[p for p in _ACTIVE_BORG if p.poll() is None]
    if not procs:return
    if len(procs)==1:_stop_borg_proc(procs[0],grace);return
    threads=[threading.Thread(target=_stop_borg_proc,args=(p,grace),daemon=True) for p in procs]
    for th in threads:th.start()
    for th in threads:th.join(timeout=grace+9)

def borg(c,args,label,cwd=None,output=True,stdin_path=None,sleep_grace_s=9,stop_grace_s=15):
    env=environment(c)
    with (STATE/(label+'.stdout')).open('wb') as out,(STATE/(label+'.stderr')).open('wb') as err:
        with (stdin_path.open('rb') if stdin_path is not None else contextlib.nullcontext()) as inp:
            result=subprocess.Popen([c['borg'],*args],cwd=cwd,env=env,stdin=inp,stdout=out,stderr=err,start_new_session=True)
            with _ACTIVE_BORG_LOCK:_ACTIVE_BORG.add(result)
            try:
                try:result.wait(timeout=14400)
                except BaseException as exc:
                    _stop_borg_proc(result,sleep_grace_s if isinstance(exc,SleepInterrupt) else stop_grace_s)
                    raise
            finally:
                with _ACTIVE_BORG_LOCK:_ACTIVE_BORG.discard(result)
    if result.returncode:
        if _SLEEP_ABORTING.is_set():raise SleepInterrupt('System preparing for sleep')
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

def nm_properties():
    cmd=shutil.which('gdbus') or '/usr/bin/gdbus'
    try:
        out=subprocess.check_output([cmd,'call','--system','--dest','org.freedesktop.NetworkManager',
            '--object-path','/org/freedesktop/NetworkManager','--method','org.freedesktop.DBus.Properties.GetAll',
            'org.freedesktop.NetworkManager'],text=True,timeout=3,stderr=subprocess.DEVNULL)
    except (OSError,subprocess.SubprocessError):return {}
    props={}
    for key in ('State','Connectivity','Metered'):
        m=re.search(r"'%s':\s*<(?:uint32\s+)?(\d+)>"%key,out)
        if m:props[key]=int(m.group(1))
    return props

def is_metered(nm=None):
    nm=nm_properties() if nm is None else nm
    return nm.get('Metered') in (1,3)

HARD_ERROR_MARKERS=(
    'permission denied',
    'host key verification failed',
    'remote host identification has changed',
    'failed to create/acquire the lock',
    'passphrase',
    'data integrity',
    'nested subvolume',
    'no space left on device',
    'does not exist',
    'repository already exists',
    'unencrypted repository',
)
TRANSIENT_ERROR_MARKERS=(
    'connection closed by remote host',
    'connection reset by peer',
    'broken pipe',
    'client_loop: send disconnect',
    'remote: connection closed',
    'connection timed out',
    'operation timed out',
    'network is unreachable',
    'no route to host',
    'temporary failure in name resolution',
    'could not resolve hostname',
    'connectionclosed',
    'packet_write_wait:',
)

def is_transient_error(text):
    if not text:return False
    low=text.lower()
    if any(m in low for m in HARD_ERROR_MARKERS):return False
    return any(m in low for m in TRANSIENT_ERROR_MARKERS)

def record_dest(name,state,reason,transient=False,reset_failures=False,increment_failures=False):
    with _DEST_LOCK:
        data=read(STATE/'destinations.json',{})
        if not isinstance(data,dict):data={}
        prev=data.get(name) if isinstance(data.get(name),dict) else {}
        try:prev_streak=int(prev.get('consecutive_failures',0))
        except (TypeError,ValueError):prev_streak=0
        streak=0 if reset_failures else (prev_streak+1 if increment_failures else prev_streak)
        entry={'state':state,'time':now(),'reason':reason,'transient':bool(transient),'consecutive_failures':streak}
        data[name]=entry;write(STATE/'destinations.json',data);return entry

def wait_reachable(targets,wait_s=0,poll_s=3,settle_s=5):
    ready=[t for t in targets if reachable(t)]
    if ready or wait_s<=0:return ready
    start=time.monotonic();deadline=start+wait_s
    while time.monotonic()<deadline:
        step=min(poll_s,max(0.0,deadline-time.monotonic()))
        if step>0:time.sleep(step)
        ready=[t for t in targets if reachable(t)]
        if ready:
            if len(ready)<len(targets) and settle_s>0:
                pause=min(settle_s,max(0.0,deadline-time.monotonic()))
                if pause>0:time.sleep(pause);ready=[t for t in targets if reachable(t)]
            return ready
        if wait_s>6 and time.monotonic()>=start+6:
            nm=nm_properties()
            if nm.get('State') in (10,20):return []
            if nm.get('Connectivity')==2 and all(not t.get('local_subnets') for t in targets):return []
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

class _SleepGuardState:
    def __init__(self):self.armed=True;self.triggered=False
    def disarm(self):self.armed=False

@contextlib.contextmanager
def sleep_guard(why='Backup in progress'):
    guard=_SleepGuardState()
    dbus_bin=shutil.which('dbus-monitor')
    inhibit_bin=shutil.which('systemd-inhibit')
    can_signal=threading.current_thread() is threading.main_thread()
    proc=None;reader=None;prev_sig=None;main_pid=os.getpid()
    if can_signal:
        prev_sig=signal.getsignal(signal.SIGUSR1)
        def on_sleep(signum,frame):
            if guard.armed:
                guard.armed=False;guard.triggered=True
                raise SleepInterrupt('System preparing for sleep')
        signal.signal(signal.SIGUSR1,on_sleep)
    with inhibit_idle(why):
        if can_signal and dbus_bin and inhibit_bin:
            try:
                proc=subprocess.Popen(
                    [inhibit_bin,'--what=sleep','--who=Omahottub','--why='+why,'--mode=delay',
                     dbus_bin,'--system',"type='signal',sender='org.freedesktop.login1',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'"],
                    stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                    text=True,bufsize=1,start_new_session=True)
            except OSError:proc=None
        if proc is not None and proc.stdout is not None:
            def watch_sleep():
                in_prepare=False
                try:
                    for raw in proc.stdout:
                        line=raw.rstrip('\r\n')
                        if line.startswith('signal ') or line.startswith('method '):
                            in_prepare='member=PrepareForSleep' in line
                        elif in_prepare and 'boolean true' in line:
                            in_prepare=False
                            if guard.armed:
                                try:os.kill(main_pid,signal.SIGUSR1)
                                except OSError:pass
                except (OSError,ValueError):pass
            reader=threading.Thread(target=watch_sleep,daemon=True)
            reader.start()
        try:yield guard
        finally:
            guard.disarm()
            if proc is not None:
                if proc.poll() is None:
                    try:os.killpg(proc.pid,signal.SIGTERM)
                    except ProcessLookupError:pass
                    try:proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        try:os.killpg(proc.pid,signal.SIGKILL)
                        except ProcessLookupError:pass
                        try:proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:pass
                if proc.stdout is not None:
                    try:proc.stdout.close()
                    except OSError:pass
            if reader is not None:reader.join(timeout=1)
            if can_signal and prev_sig is not None:signal.signal(signal.SIGUSR1,prev_sig)

def check_version(c):
    version=subprocess.check_output([c['borg'],'--version'],text=True,timeout=10)
    # The first word is the executable's own name, e.g. 'borg-1.4.5 1.4.5' for a pinned download.
    if not re.fullmatch(r'\S+ 1\.4\.\d+\s*',version):raise SystemExit('This alpha requires Borg 1.4.x')

def write_manifest(source,c):
    manifest=STATE/'capture-paths.nul';tmp=manifest.with_suffix('.tmp')
    try:
        with tmp.open('wb') as f:
            for rel in selected(source,c):f.write(os.fsencode(rel)+b'\0')
        tmp.chmod(0o600);os.replace(tmp,manifest)
        return manifest
    except BaseException:
        tmp.unlink(missing_ok=True);raise

def _stderr_for(t,err):
    err_file=STATE/('backup'+t.get('label','')+'.stderr')
    try:text=err_file.read_text(errors='replace') if err_file.is_file() else ''
    except OSError:text=''
    return text or str(err)

def _save_dest(t,dest,name,receipt):
    record_dest(dest,'saved','saved',reset_failures=True)
    if isinstance(receipt,dict):
        new_gb=(receipt.get('stats') or {}).get('deduplicated_size',0)/1e9
        print(f"Saved {dest}: {name} ({receipt.get('duration_s',0):.1f}s, {new_gb:.2f} GB new)",flush=True)
    else:
        print(f"Saved {dest}: {name}",flush=True)

def _backup_one(t,source,name,manifest,retry_wait_s,cancel_event):
    dest=t.get('name','nas')
    try:
        receipt=capture(t,source,name,manifest=manifest) if manifest is not None else capture(t,source,name)
        _save_dest(t,dest,name,receipt)
        return ('saved',dest,None)
    except Exception as e:
        if _SLEEP_ABORTING.is_set() or cancel_event.is_set():
            return ('interrupted',dest,None)
        transient=is_transient_error(_stderr_for(t,e))
        if transient and retry_wait_s>=0:
            print(f"Transient error on {dest}; retrying once in {retry_wait_s}s...",flush=True)
            if retry_wait_s>0 and cancel_event.wait(retry_wait_s):
                return ('interrupted',dest,None)
            if reachable(t):
                try:
                    receipt=capture(t,source,name,manifest=manifest) if manifest is not None else capture(t,source,name)
                    _save_dest(t,dest,name,receipt)
                    return ('saved',dest,None)
                except Exception as e2:
                    if _SLEEP_ABORTING.is_set() or cancel_event.is_set():
                        return ('interrupted',dest,None)
                    e=e2;transient=is_transient_error(_stderr_for(t,e))
            else:
                print(f"Transient error on {dest}; destination no longer reachable",flush=True)
        entry=record_dest(dest,'failed','temporary connection drop' if transient else 'failed',transient=transient,increment_failures=True)
        print(f"Failed {dest}: {e}",flush=True)
        return ('failed',dest,entry)

def run(c,before_snapshot=None,manual=False,retry_wait_s=15):
    if (STATE/'cleanup-needed.json').exists():raise RuntimeError('Snapshot cleanup requires attention; clean up and run doctor')
    if manual:pending=list(c.get('targets',[c]))
    else:pending=[t for t in c.get('targets',[c]) if due(read(STATE/t.get('receipt','last-success.json'),{}),t)]
    if not pending:
        prev=read(STATE/'status.json',{})
        if not (isinstance(prev,dict) and prev.get('state')=='failed' and prev.get('profile')==c['profile']):
            emit('skipped','covered',c)
        print('Skipped: already covered',flush=True);return
    if not manual and not power_ok(c):
        emit('skipped','power',c)
        if c.get('require_ac',True):print('Skipped: waiting for power (AC required)',flush=True)
        else:
            pct=battery_percent()
            print(f"Skipped: waiting for power (battery {pct if pct is not None else '?'}% < {c.get('min_battery_percent')}%)",flush=True)
        return
    if not manual and c.get('skip_metered',False) and is_metered():
        for t in pending:record_dest(t.get('name','nas'),'skipped','metered')
        emit('skipped','metered',c);print('Skipped: metered network',flush=True);return
    ready=wait_reachable(pending,0 if manual else c.get('network_wait_seconds',0))
    if not ready:
        for t in pending:record_dest(t.get('name','nas'),'skipped','unreachable')
        emit('skipped','network',c)
        print('Skipped: no reachable destination (due: '+', '.join(t.get('name','nas') for t in pending)+')',flush=True)
        return
    ready_names={t.get('name','nas') for t in ready}
    for t in pending:
        dest=t.get('name','nas')
        if dest not in ready_names:
            record_dest(dest,'skipped','unreachable')
            print('Skipped destination '+dest+': unreachable',flush=True)
    if before_snapshot:before_snapshot()
    made=False;manifest=None;failed=[];failed_info=[];interrupted=False;current_idx=0
    cancel_event=threading.Event();_SLEEP_ABORTING.clear()
    with sleep_guard('Backup in progress') as guard:
        try:
            emit('running','snapshot',c)
            # The root helper never executes this user-owned runner.
            source=Path(create_snapshot());made=True
            expected=Path('/var/lib/omarchy-backup/home')/Path.home().name
            if source!=expected:raise RuntimeError('Unexpected snapshot path')
            if len(ready)>1 and source.is_dir():
                emit('running','scan',c)
                manifest=write_manifest(source,c)
            # One frozen snapshot feeds every destination, so their archives match.
            name='home-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
            if len(ready)>1 and c.get('parallel_destinations',False):
                emit('running','backup',c,destination=', '.join(t.get('name','nas') for t in ready))
                results={};workers=[]
                def worker(t):
                    dest=t.get('name','nas')
                    try:results[dest]=_backup_one(t,source,name,manifest,retry_wait_s,cancel_event)
                    except SleepInterrupt:results[dest]=('interrupted',dest,None)
                    except BaseException as exc:
                        entry=record_dest(dest,'failed','failed',increment_failures=True)
                        results[dest]=('failed',dest,entry)
                        print(f"Failed {dest}: {exc}",flush=True)
                try:
                    for t in ready:
                        th=threading.Thread(target=worker,args=(t,),daemon=True);workers.append(th);th.start()
                    while any(th.is_alive() for th in workers):time.sleep(0.1)
                except SleepInterrupt:
                    guard.disarm();_SLEEP_ABORTING.set();cancel_event.set()
                    _stop_active_borg(9)
                    for th in workers:th.join(timeout=5)
                    for t in ready:
                        dest=t.get('name','nas')
                        if dest not in results or results[dest][0]=='interrupted':
                            record_dest(dest,'interrupted','sleep')
                    raise
                except BaseException:
                    cancel_event.set();_stop_active_borg(15)
                    for th in workers:th.join(timeout=5)
                    raise
                for t in ready:
                    st,dest,entry=results[t.get('name','nas')]
                    if st=='failed':failed.append(dest);failed_info.append(entry)
            else:
                for idx,t in enumerate(ready):
                    current_idx=idx;dest=t.get('name','nas')
                    emit('running','backup',c,destination=dest)
                    st,_,entry=_backup_one(t,source,name,manifest,retry_wait_s,cancel_event)
                    if st=='failed':failed.append(dest);failed_info.append(entry)
        except SleepInterrupt:
            guard.disarm();interrupted=True
            if not (len(ready)>1 and c.get('parallel_destinations',False)):
                for t in ready[current_idx:]:record_dest(t.get('name','nas'),'interrupted','sleep')
        finally:
            guard.disarm();_SLEEP_ABORTING.clear()
            if manifest is not None:manifest.unlink(missing_ok=True)
            if made:
                try:snapshot('delete')
                except BaseException:
                    write(STATE/'cleanup-needed.json',{'time':now()})
                    raise
    if interrupted:
        emit('skipped','interrupted',c);print('Interrupted: system preparing for sleep',flush=True);return
    if failed:
        all_transient=all(x['transient'] for x in failed_info)
        max_streak=max(x['consecutive_failures'] for x in failed_info)
        raise BackupFailure('Backup failed for '+', '.join(failed)+'; inspect private backup logs',transient=all_transient,consecutive_failures=max_streak)
    emit('success','saved',c)

def capture(c,source,name,manifest=None):
    if manifest is not None:
        output=borg(c,['create','--json','--compression','auto,zstd,3','--lock-wait','30','--checkpoint-interval','300','--paths-from-stdin','--paths-delimiter','\\0',c['repository']+'::'+name],'backup'+c.get('label',''),source,stdin_path=manifest)
    else:
        cfg_path=STATE/('capture-config'+c.get('label','')+'.json')
        write(cfg_path,c)
        output=borg(c,['create','--json','--compression','auto,zstd,3','--lock-wait','30','--checkpoint-interval','300','--paths-from-command','--paths-delimiter','\\0',c['repository']+'::'+name,'--','/usr/bin/python3','-I',str(Path(__file__).with_name('paths.py')),str(cfg_path)],'backup'+c.get('label',''),source)
    archive=json.loads(output)['archive']
    receipt={'archive':name,'finished':now(),'profile':c['profile'],'destination':c.get('name','nas'),'duration_s':archive['duration'],'stats':archive['stats']}
    # Saved evidence survives a later snapshot cleanup or verification failure.
    write(STATE/c.get('receipt','last-success.json'),receipt)
    return receipt

def pick_target(c,name=None):
    all_targets=c.get('targets',[c])
    if name:
        for t in all_targets:
            if t.get('name','nas')==name:return t
        raise ValueError('Unknown backup target: '+name)
    for t in all_targets:
        if reachable(t):return t
    raise RuntimeError('No backup destination is reachable')

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['doctor','init','run','check','verify','watch','restore','export-key','archives','ls','trigger']);parser.add_argument('--archive');parser.add_argument('--path');parser.add_argument('--destination',type=Path);parser.add_argument('--target');parser.add_argument('--now',action='store_true');parser.add_argument('--json',action='store_true');a=parser.parse_args()
    STATE.mkdir(parents=True,exist_ok=True,mode=0o700)
    if a.action=='trigger':
        import trigger
        trigger.run_daemon();return
    c=config()
    # Browsing an already-indexed archive is local: no lock, NAS or Borg needed.
    if a.action=='ls' and browse.indexed(browse.archive_name(a.archive)):return show(browse.listing(a.archive,a.path or ''),a.json)
    if a.action=='watch':print('Problems: '+(', '.join(watch.watch(c)) or 'none'));return
    if a.action=='verify' and not any(watch.verify_due(t) for t in c.get('targets',[c])):print('Monthly check not due');return
    if a.action=='verify' and c.get('verify_require_ac',True) and not ac_online():print('Monthly check waits for AC power');return
    if a.action=='verify' and c.get('skip_metered',True) and is_metered():print('Monthly check pauses on metered network');return
    with (STATE/'runner.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            # Scheduled checks wait for the next tick instead of failing and triggering OnFailure.
            if a.action=='verify':print('A backup is running; the monthly check will retry');return
            if a.action=='run' and not a.now and not a.json:print('Skipped: another backup operation is active');return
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
            elif a.action=='run':run(c,before_snapshot=lambda:check_version(c),manual=a.now)
            elif a.action=='check':
                emit('running','verify',c);borg(c,['check','--verify-data','--lock-wait','30',c['repository']],'check')
                write(STATE/'last-check.json',{'finished':now(),'profile':c['profile']});emit('success','verified',c)
            elif a.action=='verify':
                failed=[];interrupted=False
                with sleep_guard('Backup verification in progress') as guard:
                    try:
                        for t in c.get('targets',[c]):
                            if not watch.verify_due(t) or not reachable(t):continue
                            try:
                                full_data=t.get('verify_data',True)
                                check_args=['check',*(['--verify-data'] if full_data else []),'--lock-wait','30',t['repository']]
                                emit('running','verify',c,destination=t.get('name','nas'));borg(t,check_args,'check'+t.get('label',''))
                                emit('running','drill',c,destination=t.get('name','nas'));result=watch.drill(t,borg)
                                write(STATE/t.get('check','last-check.json'),{'finished':now(),'profile':t['profile'],'verify_data':full_data,'drill':result})
                                kind='data check' if full_data else 'repository check'
                                print('%s: %s passed; restore drill compared %d of %d sampled files with 0 mismatches.'%(t.get('name','nas'),kind,result['compared'],result['sampled']))
                            except Exception as e:failed.append(t.get('name','nas'));print('%s: %s'%(t.get('name','nas'),e))
                    except SleepInterrupt:
                        guard.disarm();interrupted=True
                if interrupted:
                    emit('skipped','interrupted',c);print('Interrupted: system preparing for sleep',flush=True);return
                if failed:raise RuntimeError('Data check failed for '+', '.join(failed))
                emit('success','verified',c)
            elif a.action=='export-key':
                if not a.destination or a.destination.exists():raise ValueError('Choose a new destination for the encrypted key export')
                t=pick_target(c,a.target) if a.target else c
                borg(t,['key','export',t['repository'],str(a.destination.absolute())],'export-key'+t.get('label',''));print('Exported encrypted key. Store it and the password off this machine.')
            elif a.action=='archives':
                t=pick_target(c,a.target)
                show({'target':t.get('name','nas'),'archives':browse.archives(t,borg)},a.json)
            elif a.action=='ls':
                t=pick_target(c,a.target)
                browse.build_index(t,borg,browse.archive_name(a.archive));show(browse.listing(a.archive,a.path or ''),a.json)
            elif a.action=='restore' and a.path is not None:
                if a.destination:raise ValueError('Partial restores always go to ~/Restored/ARCHIVE; omit --destination')
                t=pick_target(c,a.target)
                if not browse.indexed(browse.archive_name(a.archive)):browse.build_index(t,borg,a.archive)
                show({'target':t.get('name','nas'),'restored':str(browse.restore(t,borg,a.archive,a.path))},a.json)
            elif a.action=='restore':
                if not a.archive or not re.fullmatch(r'home-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}',a.archive):raise ValueError('Select an exact archive name from last-success.json or Borg list')
                if not a.destination or a.destination.exists():raise ValueError('Restore requires a new, nonexistent directory')
                t=pick_target(c,a.target)
                a.destination.mkdir(parents=True,mode=0o700)
                borg(t,['extract',t['repository']+'::'+a.archive],'restore'+t.get('label',''),a.destination.absolute())
                print('Extracted. Verify files and application recovery before using them; foreign ownership may map to your user.')
        except BaseException as exc:
            # Runner errors name destinations and private log files, never paths or secrets.
            if a.action in ['run','check','verify']:
                extra={'transient':exc.transient,'consecutive_failures':exc.consecutive_failures} if isinstance(exc,BackupFailure) else {}
                emit('failed',str(exc) if isinstance(exc,RuntimeError) else 'operation failed; inspect private runner logs',c,**extra)
            raise
def show(value,as_json):
    if as_json:print(json.dumps(value));return
    if 'archives' in value:
        if value.get('target'):print('Source: '+value['target'],file=sys.stderr)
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
