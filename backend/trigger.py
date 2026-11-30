#!/usr/bin/env python3
"""Event-driven backup trigger daemon watching logind, NetworkManager, and UPower."""
import fcntl,re,shutil,signal,subprocess,sys,threading,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from common import STATE,config,read
import backup

MATCH_RULES=[
    "type='signal',sender='org.freedesktop.login1',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'",
    "type='signal',interface='org.freedesktop.NetworkManager',member='StateChanged'",
    "type='signal',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',path='/org/freedesktop/NetworkManager'",
    "type='signal',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',path='/org/freedesktop/UPower'",
]

def _props_source(header,body_lines):
    if 'path=/org/freedesktop/NetworkManager' in header or 'interface=org.freedesktop.NetworkManager' in header:
        return 'nm'
    if 'path=/org/freedesktop/UPower' in header or 'interface=org.freedesktop.UPower' in header:
        return 'upower'
    for line in body_lines[:4]:
        s=line.strip()
        if s=='string "org.freedesktop.NetworkManager"':return 'nm'
        if s=='string "org.freedesktop.UPower"':return 'upower'
    return None

def parse_signal_event(header,body_lines):
    if 'member=PrepareForSleep' in header:
        if any('boolean false' in line for line in body_lines):return 'wake'
        return None
    if 'interface=org.freedesktop.NetworkManager' in header and 'member=StateChanged' in header:
        if any(re.search(r'\buint32\s+(?:60|70)\b',line) for line in body_lines):return 'network'
        return None
    if 'member=PropertiesChanged' in header:
        src=_props_source(header,body_lines)
        if not src:return None
        prop=None
        for line in body_lines:
            s=line.strip()
            if src=='nm':
                if 'string "Connectivity"' in s:prop='Connectivity';continue
                if 'string "Metered"' in s:prop='Metered';continue
            elif src=='upower':
                if 'string "OnBattery"' in s:prop='OnBattery';continue
            if s.startswith(('string "','dict entry(','array [',']',')')):
                prop=None
            elif prop=='Connectivity' and re.search(r'\buint32\s+4\b',s):return 'network'
            elif prop=='Metered' and re.search(r'\buint32\s+(?:2|4)\b',s):return 'unmetered'
            elif prop=='OnBattery' and 'boolean false' in s:return 'power'
        return None
    return None

def runner_busy(state=None):
    path=(state or backup.STATE)/'runner.lock'
    if not path.exists():return False
    try:
        with path.open('r') as lock:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return True
            return False
    except OSError:return False

def should_trigger(c):
    state=backup.STATE
    if (state/'cleanup-needed.json').exists():return False
    if runner_busy(state):return False
    if not any(backup.due(read(state/t.get('receipt','last-success.json'),{}),t) for t in c.get('targets',[c])):return False
    if not backup.power_ok(c):return False
    if c.get('skip_metered',True) and backup.is_metered():return False
    return True

def start_backup(reason):
    subprocess.run(['systemctl','--user','start','--no-block','omarchy-backup.service'],timeout=10,check=False)
    print(f'Triggered backup after {reason}',flush=True)

class TriggerController:
    def __init__(self,debounce_s=10.0,cooldown_s=120.0,config_fn=None,start_fn=None,now_fn=None,check_fn=None):
        self.debounce_s=debounce_s
        self.cooldown_s=cooldown_s
        self.config_fn=config_fn or config
        self.start_fn=start_fn or start_backup
        self.now_fn=now_fn or time.monotonic
        self.check_fn=check_fn or should_trigger
        self._lock=threading.Lock()
        self._timer=None
        self._pending_reason=None
        self._last_started=None

    def notify(self,reason):
        with self._lock:
            self._pending_reason=reason
            if self._timer is not None:self._timer.cancel()
            t=threading.Timer(self.debounce_s,self._fire)
            t.daemon=True
            self._timer=t
            t.start()

    def stop(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer=None

    def _fire(self):
        with self._lock:
            self._timer=None
            reason=self._pending_reason or 'event'
            self._pending_reason=None
            now_t=self.now_fn()
            if self._last_started is not None and (now_t-self._last_started)<self.cooldown_s:
                return
        try:c=self.config_fn()
        except Exception:return
        if not self.check_fn(c):return
        with self._lock:
            now_t=self.now_fn()
            if self._last_started is not None and (now_t-self._last_started)<self.cooldown_s:
                return
            self._last_started=now_t
        self.start_fn(reason)

def run_daemon(controller=None):
    dbus_bin=shutil.which('dbus-monitor')
    if not dbus_bin:raise SystemExit('dbus-monitor is required for omahottub trigger')
    ctrl=controller or TriggerController()
    stopping=threading.Event()
    proc=subprocess.Popen([dbus_bin,'--system',*MATCH_RULES],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,bufsize=1)
    def handle_stop(signum,frame):
        stopping.set()
        ctrl.stop()
        if proc.poll() is None:proc.terminate()
    signal.signal(signal.SIGTERM,handle_stop)
    signal.signal(signal.SIGINT,handle_stop)
    header=None;body=[]
    try:
        for raw in proc.stdout:
            if stopping.is_set():break
            line=raw.rstrip('\r\n')
            if line.startswith('signal ') or line.startswith('method '):
                if header is not None:
                    reason=parse_signal_event(header,body)
                    if reason:ctrl.notify(reason)
                header=line;body=[]
            elif header is not None:
                body.append(line)
        if header is not None and not stopping.is_set():
            reason=parse_signal_event(header,body)
            if reason:ctrl.notify(reason)
    finally:
        ctrl.stop()
        if proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=3)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
        try:proc.stdout.close()
        except OSError:pass
    rc=proc.returncode
    if not stopping.is_set() and rc:sys.exit(1)

if __name__=='__main__':
    run_daemon()
