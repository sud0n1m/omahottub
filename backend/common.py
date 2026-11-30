"""Configuration and scope shared by the unprivileged alpha runner."""
import hashlib,ipaddress,json,os,re,shutil,threading
from pathlib import Path
CONFIG=Path.home()/'.config/omarchy-backup/config.json'
STATE=Path.home()/'.local/state/omarchy-backup'
PREFIXES=['.cache','.local/state/omarchy-backup','.local/state/xps-nas-backup','.local/share/Trash','.npm/_cacache','.npm/_logs']
DIRECTORIES=['node_modules','.venv','__pycache__','.pytest_cache','.mypy_cache','.ruff_cache','Cache','Code Cache','GPUCache','ShaderCache','GrShaderCache','Crashpad','Crash Reports']
CACHEDIR_TAG_SIGNATURE=b'Signature: 8a477f597d28d172789f06886806bc55'

def read(path,default=None):
    try:
        if path.stat().st_size>1024*1024:raise ValueError('JSON exceeds size limit')
        return json.loads(path.read_text())
    except FileNotFoundError:return default

def write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    tmp=path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(value,indent=2)+'\n');tmp.chmod(0o600);os.replace(tmp,path)

def subnets(value,prefix=''):
    if not isinstance(value,list) or any(not isinstance(x,str) or not x for x in value):raise ValueError(prefix+'local_subnets must be a list of CIDR subnets')
    try:return [str(ipaddress.ip_network(x,strict=False)) for x in value]
    except ValueError:raise ValueError(prefix+'local_subnets must be a list of CIDR subnets')

def config(path=CONFIG):
    c=read(path)
    if not isinstance(c,dict) or c.get('backend')!='borg':raise ValueError('Configure the Borg backend first')
    repo=c.get('repository','')
    if not isinstance(repo,str) or not repo.startswith('ssh://') or any(x in repo for x in ['\n','\r','\0','::']):raise ValueError('repository must be an ssh:// Borg URL')
    if type(c.get('due_hour',18)) is not int or not 0<=c.get('due_hour',18)<=23:raise ValueError('due_hour must be 0..23')
    if type(c.get('require_ac',True)) is not bool:raise ValueError('require_ac must be boolean')
    if type(c.get('verify_require_ac',True)) is not bool:raise ValueError('verify_require_ac must be boolean')
    if type(c.get('verify_data',True)) is not bool:raise ValueError('verify_data must be boolean')
    c['verify_data']=c.get('verify_data',True)
    if type(c.get('skip_metered',True)) is not bool:raise ValueError('skip_metered must be boolean')
    c['skip_metered']=c.get('skip_metered',True)
    if type(c.get('parallel_destinations',True)) is not bool:raise ValueError('parallel_destinations must be boolean')
    c['parallel_destinations']=c.get('parallel_destinations',True)
    for key,low,high in [('stale_hours',12,24*14),('verify_days',1,365),('min_battery_percent',1,100),('network_wait_seconds',0,120)]:
        if key in c and (type(c[key]) is not int or not low<=c[key]<=high):raise ValueError(key+' must be an integer from %d to %d'%(low,high))
    if 'min_battery_percent' in c and c.get('require_ac',True):raise ValueError('Set require_ac to false when using min_battery_percent')
    c['network_wait_seconds']=c.get('network_wait_seconds',30)
    c['local_subnets']=subnets(c.get('local_subnets',[]))
    for key in ['ssh_key','known_hosts','password_file']:
        if not isinstance(c.get(key),str) or not c[key]:raise ValueError('Missing '+key)
        c[key]=str(Path(c[key]).expanduser().absolute())
    c['borg']=shutil.which(c.get('borg','borg')) or ''
    if not c['borg']:raise ValueError('Borg 1.4.x is required')
    for key,default in [('exclude_prefixes',PREFIXES),('exclude_directories',DIRECTORIES)]:
        values=c.get(key,default)
        if not isinstance(values,list) or any(not isinstance(x,str) or not x or '\x00' in x or '\n' in x or Path(x).is_absolute() or '..' in Path(x).parts or (key=='exclude_directories' and '/' in x) for x in values):raise ValueError('Invalid '+key)
        c[key]=list(dict.fromkeys(default+values))
    c['profile']=profile(c,c['repository'])
    c['targets']=targets(c)
    return c

def profile(c,repository):
    return hashlib.sha256(json.dumps(dict(repository=repository,exclude_prefixes=c['exclude_prefixes'],exclude_directories=c['exclude_directories']),sort_keys=True).encode()).hexdigest()

def targets(c):
    """The primary repository plus optional extra destinations, each with its own receipts."""
    out=[dict(c,name=c.get('name','nas'),receipt='last-success.json',check='last-check.json',label='',verify_days=c.get('verify_days',30))]
    extra=c.get('destinations',[])
    if not isinstance(extra,list):raise ValueError('destinations must be a list')
    for d in extra:
        if not isinstance(d,dict) or not isinstance(d.get('name'),str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,30}',d['name']):raise ValueError('Each destination needs a short lowercase name')
        if d['name'] in [t['name'] for t in out]:raise ValueError('Duplicate destination '+d['name'])
        repo=d.get('repository','')
        if not isinstance(repo,str) or not repo.startswith('ssh://') or any(x in repo for x in ['\n','\r','\0','::']):raise ValueError(d['name']+': repository must be an ssh:// Borg URL')
        t=dict(c,name=d['name'],repository=repo,receipt='last-success.'+d['name']+'.json',check='last-check.'+d['name']+'.json',label='-'+d['name'])
        for key in ['ssh_key','known_hosts','password_file']:
            value=d.get(key,c[key] if key=='password_file' else None)
            if not isinstance(value,str) or not value:raise ValueError(d['name']+': missing '+key)
            t[key]=str(Path(value).expanduser().absolute())
        for key,default,low,high in [('verify_days',90,1,365)]:
            t[key]=d.get(key,default)
            if type(t[key]) is not int or not low<=t[key]<=high:raise ValueError(d['name']+': '+key+' must be an integer from %d to %d'%(low,high))
        t['local_subnets']=subnets(d.get('local_subnets',[]),d['name']+': ')
        t['verify_data']=d.get('verify_data',c['verify_data'])
        if type(t['verify_data']) is not bool:raise ValueError(d['name']+': verify_data must be boolean')
        t['profile']=profile(c,repo);t.pop('destinations',None);out.append(t)
    return out

def _is_cachedir_tag(path):
    try:
        with open(path,'rb') as f:
            return f.read(len(CACHEDIR_TAG_SIGNATURE))==CACHEDIR_TAG_SIGNATURE
    except OSError:return False

def selected(root,c):
    root=Path(root);device=root.stat().st_dev
    ex_pref={p.strip('/') for p in c['exclude_prefixes']}
    ex_dirs=set(c['exclude_directories'])
    def walk(dir_path,rel_prefix):
        with os.scandir(dir_path) as it:
            entries=sorted(it,key=lambda e:e.name)
        if rel_prefix and any(e.name=='CACHEDIR.TAG' and e.is_file(follow_symlinks=False) and _is_cachedir_tag(e.path) for e in entries):return
        if rel_prefix:yield rel_prefix
        for e in entries:
            rel=f'{rel_prefix}/{e.name}' if rel_prefix else e.name
            if rel in ex_pref:continue
            if e.is_dir(follow_symlinks=False):
                if e.name in ex_dirs:continue
                s=Path(e.path).lstat()
                # Parent snapshots leave empty subvolume placeholders (inode 2).
                if s.st_dev!=device or s.st_ino in (2,256):raise RuntimeError('Nested subvolume or mount needs explicit coverage: '+rel)
                yield from walk(e.path,rel)
            elif e.is_symlink() or e.is_file(follow_symlinks=False):yield rel
    yield from walk(str(root),'')
