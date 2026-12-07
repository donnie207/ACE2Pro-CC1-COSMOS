#!/usr/bin/env python3
"""ACE 2 Pro / COSMOS CC1 2.9.0 installer (offline, no historical backups)."""
import argparse
import configparser
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELEASE = json.loads((HERE/'release.json').read_text())
TARGET = RELEASE['version']
OWNER = b'ACE Fluidd Panel 2.2.19-native-dev34\n'
LINK = '../init.d/ace-fluidd-panel'
MOTION = 'ace2_cc1_motion.cfg'
OLD_MOTION = 'cc1-motion-preview.cfg'
BEGIN = b'# BEGIN ACE2Pro managed configuration'
END = b'# END ACE2Pro managed configuration'
PAYLOAD = {'plugin':'ace2_cc1.py','manager':'panel/panel_manager.py',
           'loader':'panel/web/loader.js','css':'panel/web/native.css',
           'catalog':'panel/web/filament_catalog.json','motion':MOTION,
           'hook':'panel/ace-fluidd-panel.init'}

def sha(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def read_regular(path):
    require(path.is_file() and not path.is_symlink(), 'Expected regular file: '+str(path))
    return path.read_bytes()


def read_optional(path):
    if not path.exists() and not path.is_symlink():
        return None
    return read_regular(path)


def metadata(path):
    st = path.stat()
    return [stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid]


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def atomic(path, data, expected, attrs):
    require(sha(read_optional(path)) == expected, 'Live file changed: '+str(path))
    if data is None:
        if expected is not None:
            path.unlink()
            sync_directory(path.parent)
        return
    fd, temp = tempfile.mkstemp(prefix='.ace-install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        mode, uid, gid = attrs
        os.chown(temp, uid, gid)
        os.chmod(temp, mode)
        require(sha(read_optional(path)) == expected, 'Live file changed: '+str(path))
        if expected is None:
            # Refuse to overwrite an unexpected file appearing after the check.
            os.link(temp, path)
        else:
            os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temp): os.unlink(temp)


def offline(wait_seconds=15):
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            offline_once()
            return
        except RuntimeError as exc:
            if str(exc) != "Klipper/Moonraker still running" or time.monotonic() >= deadline:
                raise
            time.sleep(.5)

def offline_once():
    mounts={line.split()[4] for line in Path('/proc/self/mountinfo').read_text().splitlines()}
    require(not mounts.intersection({'/var/www/fluidd','/var/www/mainsail','/etc/ace-fluidd-panel/original'}),'Stop ACE panel before update/rollback')
    for proc in Path('/proc').glob('[0-9]*/cmdline'):
        try: args=proc.read_bytes().split(b'\0')
        except OSError: continue
        require(not any(x.endswith(b'/klippy.py') or x==b'moonraker.moonraker' or x.endswith(b'/moonraker.py') for x in args),'Klipper/Moonraker still running')


def exists(p):
    return p.exists() or p.is_symlink()


def directory(p):
    require(p.is_dir() and not p.is_symlink(), 'Expected real directory: '+str(p))


HEADER = re.compile(r'^[ \t]*\[([^]\r\n]+)\][ \t]*(?:[#;][^\r\n]*)?\r?$',re.M)
OPT = re.compile(r'^[ \t]*([^#;\s][^:=\r\n]*?)[ \t]*[:=][ \t]*([^\r\n]*)$',re.M)


def split_save(raw):
    m=re.search(br'(?m)^#\*#',raw)
    pos=m.start() if m else len(raw)
    return raw[:pos],raw[pos:]


def include_alias(name):
    if name.startswith('include /etc/klipper/config/'):
        return 'include '+name[len('include /etc/klipper/config/'):]
    return name

def records(raw):
    s=split_save(raw)[0].decode('utf-8'); hs=list(HEADER.finditer(s))
    return [(include_alias(m[1].strip().lower()),m,s[m.end():hs[i+1].start() if i+1<len(hs) else len(s)])
            for i,m in enumerate(hs)]


def options(body):
    # Only used for simple, non-macro ACE sections, not G-code/Jinja bodies.
    result={}
    for m in OPT.finditer(body):
        key=m[1].strip().lower()
        require(key not in result,'Duplicate option: '+key)
        result[key]=m[2].split('#',1)[0].split(';',1)[0].strip()
    return result


def version(data):
    if data is None:return None
    m=re.search(br"(?m)^VERSION\s*=\s*['\"]([^'\"]+)['\"]",data)
    return m[1].decode() if m else 'unknown'


def version_key(v):
    m=re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-native-dev(\d+))?',v or '')
    require(m is not None,'Unrecognized installed version: '+str(v))
    return tuple(map(int,m.groups()[:3]))+(int(m[4]) if m[4] else 1000000,)


def rename_include(raw,source,target):
    a,b=split_save(raw); text=a.decode('utf-8')
    pattern=r'(?im)^([ \t]*\[include[ \t]+(?:/etc/klipper/config/)?)'+re.escape(source)+r'([ \t]*\][^\r\n]*)(\r?)$'
    text,n=re.subn(pattern,lambda m:m[1]+target+m[2]+m[3],text)
    require(n<=1,'Duplicate motion include')
    return text.encode()+b


def template():
    data=read_regular(HERE/'cc1-first-install.cfg')
    require(sha(data)==RELEASE['sha256']['cc1-first-install.cfg'],'First-install template checksum mismatch')
    return data


def fresh_config(raw):
    a,b=split_save(raw)
    return a+(b'' if a.endswith(b'\n') else b'\n')+b'\n'+BEGIN+b'\n'+template()+END+b'\n\n'+b


def migrate_config(raw):
    # The only automatic migration from the tested native dev80–83 schema.
    raw=rename_include(raw,OLD_MOTION,MOTION)
    by={}
    for name,m,body in records(raw):by.setdefault(name,[]).append(body)
    insert=[]
    for name,m,body in records(template()):
        require(len(by.get(name,[]))==1,'Missing or duplicate required section: '+name)
        if name.startswith(('include ','!','gcode_macro ')):continue
        wanted=options(body); current=options(by[name][0])
        missing={k:v for k,v in wanted.items() if k not in current}
        # Never invent missing geometry or machine wiring on a partially configured update.
        critical={'dist_hub','hub_clear_move_dis','afc_bowden_length','switch_pin','pin_tool_start',
                  'unit','map','hub','extruder','ace_index','mode','tool_stn','tool_stn_unload'}
        require(not critical.intersection(missing),'Incomplete existing geometry/wiring: '+name+'; repair manually')
        # Omitted unload length and auto flag have native defaults; preserve those defaults.
        missing.pop('afc_unload_bowden_length',None);missing.pop('auto_initial_distance',None)
        if missing:insert.append((name,missing))
    for name,missing in insert:
        a,b=split_save(raw);t=a.decode(); matches=[m for n,m,_ in records(raw) if n==name]
        at=matches[0].end(); t=t[:at]+'\n'+''.join(k+': '+v+'\n' for k,v in missing.items())+t[at:];raw=t.encode()+b
    by={n:options(body) for n,_,body in records(raw) if n.startswith(('afc_','ace2_cc1'))}
    h=by['afc_hub ace_1'];unit=by['afc_ace2 ace_1']
    try:
        load=float(h['afc_bowden_length']);unload=float(h.get('afc_unload_bowden_length',load));park=float(h['hub_clear_move_dis'])
        require(50<=load<=3000 and 50<=unload<=3000 and load==unload,'Bowden load/unload differ or invalid: review before installation')
        require(1<=park<=500,'Invalid park distance')
        for i in range(1,5):
            lane=by['afc_lane lane'+str(i)];d=float(lane['dist_hub']);require(park+100<=d<=10000,'Invalid lane geometry')
            require(lane['unit'].lower()=='ace_1:'+str(i),'Unexpected lane mapping')
        for k in ('max_feed_speed','feed_speed','retract_speed','load_approach_speed'):
            if k in unit:require(0<float(unit[k])<=100,'Unsafe speed: '+k)
        require(by['ace2_cc1']['unit'].lower()=='ace_1','Unexpected CC1 unit')
        require(unit['hub'].lower()=='ace_1' and unit['extruder'].lower()=='extruder' and unit['ace_index']=='1' and unit['mode'].lower()=='combined','Unsupported ACE topology')
    except (ValueError,KeyError) as e:raise RuntimeError('Invalid ACE geometry/configuration: '+str(e))
    return raw


class Installer:
    def __init__(self,root=Path('/')):
        self.root=Path(root);self.cfg=self.p('etc/klipper/config/printer.cfg')
        self.state=self.p('etc/ace2-cc1-install');self.panel=self.p('etc/ace-fluidd-panel')
        self.plugin=self.p('etc/klipper/plugins/ace2_cc1/__init__.py')
        self.user_catalog=self.cfg.parent/'filament_catalog.json'
        self.workspace=self.p('user-resource')
        self.work=self.workspace/'ACE2Pro-installation-in-progress'
        self.paths={'plugin':self.plugin,'manifest':self.state/'manifest.json',
                    'config':self.cfg,'motion':self.cfg.parent/MOTION,
                    'manager':self.panel/'panel_manager.py','loader':self.panel/'web/loader.js',
                    'css':self.panel/'web/native.css','catalog':self.panel/'web/filament_catalog.json',
                    'owner':self.panel/'owner','hook':self.p('etc/init.d/ace-fluidd-panel'),
                    'config_backup':self.cfg.parent/'printer.cfg.bak','user_catalog':self.user_catalog,
                    'afc_vars':self.cfg.parent/'AFC.var.unit',
                    'old_motion':self.cfg.parent/OLD_MOTION}
        self.links=[self.p(f'etc/rc{n}.d/S97ace-fluidd-panel') for n in (2,3,4,5) if self.p(f'etc/rc{n}.d').is_dir()]

    def p(self,s):return self.root/s

    def baseline(self):
        require(re.search(r'^VERSION_ID=[\"\']?26\.11\.0[\"\']?\s*$',self.p('etc/os-release').read_text(),re.M),'COSMOS 26.11.0 required')
        for name,digest in RELEASE['sha256'].items():require(sha(read_regular(HERE/name))==digest,'Package checksum mismatch: '+name)
        # Stock Klipper init can delete SAVE_CONFIG and create its own backup on
        # a config-schema transition. Require that COSMOS has completed that step.
        require(self.p('etc/klipper-config.ver').is_file() and self.p('etc/klipper-config.ver').read_text().strip()=='0.0.8-2','Boot original COSMOS once to initialize its configuration schema before installing')
        native=json.loads(read_regular(HERE/'native-hashes.json'));native.update(json.loads(read_regular(HERE/'recovery-native-hashes.json')))
        for n,d in native.items():
            require(sha(read_regular(self.p('usr/share/klipper/klippy/extras')/n))==d,'Incompatible native AFC: '+n)
        # Verify the stock machine and stock macro dependencies, NOT printer.cfg or user backups.
        for n,d in RELEASE['stock_cc1'].items():
            p=self.cfg.parent/n
            require(p.is_file() and sha(p.read_bytes())==d,'Unsupported stock CC1 dependency: '+n)
        directory(self.cfg.parent);directory(self.p('etc/init.d'))
        cosmos=self.cfg.parent/'cosmos.conf'
        if cosmos.is_file():
            c=configparser.ConfigParser(interpolation=None);c.read_string(cosmos.read_text())
            require(not c.getboolean('extras','elegoo_canvas',fallback=False),'Disable COSMOS Elegoo CANVAS and reboot first')
        zextra=self.cfg.parent/'klipper-readonly/zextras.cfg'
        if zextra.is_file():require(not any('canvas.cfg' in n for n,_,_ in records(zextra.read_bytes())),'Active CANVAS include: disable and reboot first')
        require(not list(self.cfg.parent.rglob('*.cc1-supply-calibration')),'Finish or cancel supply calibration before installation')
        for p in (self.state,self.panel,self.panel/'web',self.panel/'original',self.panel/'view',self.plugin.parent,self.plugin.parent.parent,self.workspace,self.work):
            if exists(p):directory(p)
        directory(self.p('user-resource'))
        require(self.links,'No supported SysV runlevel directories')
        for p in self.links:
            directory(p.parent)
            if exists(p):require(p.is_symlink() and os.readlink(p)==LINK,'Foreign startup link: '+str(p))
        require(all(self.p('etc/init.d/'+n).is_file() and os.access(self.p('etc/init.d/'+n),os.X_OK) for n in ('klipper','moonraker')),'Missing executable services')
        # A legacy pending transaction is not safe to ignore. Do not inspect historical backups' contents otherwise.
        journals=self.state/'transactions'
        if journals.is_dir():
            for d in journals.iterdir():
                j=d/'journal.json'
                if j.is_file():
                    require(json.loads(j.read_text()).get('status')!='pending','Unfinished legacy installation: '+str(d))

    def payload(self):
        new={k:read_regular(HERE/n) for k,n in PAYLOAD.items()}
        require(all(sha(new[k])==RELEASE['sha256'][n] for k,n in PAYLOAD.items()),'Payload checksum mismatch')
        compile(new['plugin'],'ace2_cc1.py','exec');compile(new['manager'],'panel_manager.py','exec')
        require(version(new['plugin'])==TARGET,'Wrong payload version')
        new['owner']=OWNER
        return new

    def check_includes(self,raw,fresh):
        # Read custom includes recursively; allow harmless local macros/settings.
        # Stock dependencies are validated separately; do not treat their intentional overrides as conflicts.
        root=self.cfg.parent.resolve(); seen={self.cfg.resolve()}; local=[]
        trusted={'klipper-readonly/*.cfg','extras-readonly/afc.cfg','extras-readonly/canvas-toolhead.cfg',MOTION,OLD_MOTION}
        def visit(data,path,top=False):
            for name,m,body in records(data):
                if not name.startswith('include '):
                    local.append((name,top));continue
                # retain case in filenames
                spec=m[1].strip()[len('include '):].strip()
                require(not any(l.strip() and not l.lstrip().startswith(('#',';')) for l in body.splitlines()),'Parameterized include needs manual compatibility review: '+spec)
                if spec.startswith('/etc/klipper/config/'):spec=spec[len('/etc/klipper/config/'):];base=self.cfg.parent
                else:base=path.parent
                if spec in trusted:
                    require(top,'Stock/ACE include nested in user file: '+str(path));continue
                require(not os.path.isabs(spec),'Absolute custom include needs manual review: '+spec)
                hits=sorted(glob.glob(str(base/spec),recursive=True))
                require(hits or glob.has_magic(spec),'Missing include: '+spec)
                for item in hits:
                    p=Path(item);resolved=p.resolve()
                    require(root in resolved.parents and resolved not in seen and p.is_file(),'Repeated/unsafe include: '+str(p))
                    require(not any(part in ('klipper-readonly','extras-readonly') for part in resolved.relative_to(root).parts),'Additional stock include needs review: '+str(p))
                    seen.add(resolved);visit(p.read_bytes(),p)
        topnames=[n for n,_,_ in records(raw)]
        require(topnames.count('include klipper-readonly/*.cfg')==1,'Expected stock COSMOS include')
        visit(raw,self.cfg,True)
        managed={n for n,_,_ in records(template()) if not n.startswith('include ')}
        conflicting=managed|{'gcode_macro move_to_tray','gcode_macro clean_nozzle','gcode_macro cut_filament','filament_switch_sensor filament_sensor','gcode_macro unload_filament','gcode_macro manual_load_filament','gcode_macro manual_unload_filament','gcode_macro _cg28','gcode_macro _pre_unload','gcode_macro kick','gcode_button toolhead_front_cover_detection','filament_switch_sensor extruder_tool_start','gcode_macro _cosmos_settings'}
        for n,top in local:
            clean=n.lstrip('!')
            afc=clean.startswith(('afc','ace2_cc1'))
            if n in conflicting or clean in conflicting or afc:
                require(not fresh and top and n in managed,'Existing feeder or conflicting section: '+n)
        for n in ('include extras-readonly/afc.cfg','include extras-readonly/canvas-toolhead.cfg','include '+MOTION,'include '+OLD_MOTION):
            require(topnames.count(n)<=1,'Duplicate include: '+n)
            if fresh:require(n not in topnames,'Existing feeder include: '+n)
        if not fresh:require(sum(topnames.count('include '+x) for x in (MOTION,OLD_MOTION))==1,'Expected exactly one ACE motion include')

    def snapshot(self,keys=None):return {k:read_optional(self.paths[k]) for k in (self.paths if keys is None else keys)}

    def check(self,repair=False,downgrade=False):
        self.baseline();require(not exists(self.work),'Interrupted installation: use recover, do not delete the working folder')
        fresh=not exists(self.plugin) and not exists(self.paths['manifest'])
        keys=[k for k in self.paths if fresh or k not in ('config_backup','old_motion')]
        if not fresh and any(n=='include '+OLD_MOTION for n,_,_ in records(read_regular(self.cfg))):keys.append('old_motion')
        old=self.snapshot(keys);new=dict(old);payload=self.payload()
        meta=json.loads(old['manifest']) if old['manifest'] is not None else None
        if fresh:
            require(old['motion'] is None and old['old_motion'] is None,'Existing ACE config file: review legacy installation first')
            require(not any(old[k] is not None for k in ('owner','hook','loader','css','manager','catalog')) and not any(exists(p) for p in self.links),'Existing panel or foreign installation: review first')
            if exists(self.panel):
                require(all(p.name in ('web','original','view') and p.is_dir() and not p.is_symlink() and not any(p.iterdir()) for p in self.panel.iterdir()),'Existing panel directory contains unowned files: review first')
            if exists(self.plugin.parent):require(not any(self.plugin.parent.iterdir()),'Existing plugin directory contains unowned files: review first')
            self.check_includes(old['config'],True);new['config']=fresh_config(old['config'])
            require(old['config_backup'] is None,'printer.cfg.bak already exists; preserve it elsewhere manually before first install')
            new['config_backup']=old['config']
            if old['afc_vars'] is not None:
                saved=json.loads(old['afc_vars']);require(isinstance(saved,dict) and not any(k!='system' for k in saved),'Existing AFC lane data: review before first installation')
                require(not any(v.get('lane_loaded') for v in saved.get('system',{}).get('extruders',{}).values()),'Existing loaded lane')
            else:new['afc_vars']=b'{}\n'
            self.web_check();mode='first installation';owned_config=True
        else:
            require(isinstance(meta,dict) and isinstance(meta.get('plugin'),str),'Unowned/foreign driver: review before replacing')
            installed=meta.get('version') or version(old['plugin'])
            if installed is None:
                require(repair,'Missing legacy driver: repair needs a verifiable version');installed='2.9.0-native-dev83'
            key=version_key(installed)
            require(key>=version_key('2.9.0-native-dev80'),'Legacy/Hybrid version: manual migration required')
            owned_config=meta.get('managed_config',False)
            require(old['owner'] in (None,OWNER),'Foreign panel directory')
            require(old['owner']==OWNER or (repair and meta.get('schema')==2),'Panel ownership missing; use repair after review')
            require(not exists(self.panel/'install.py'),'Legacy panel script present: review manual migration')
            if old['hook'] is not None:require(old['hook']==payload['hook'],'Foreign startup hook')
            self.check_includes(old['config'],False)
            old_motion_active=any(n=='include '+OLD_MOTION for n,_,_ in records(old['config']))
            active='old_motion' if old_motion_active else 'motion'
            if old[active] is not None:
                require(sha(old[active])==meta.get('motion'),'Modified motion macros: review manually (not overwritten)')
            else:require(repair and meta.get('schema')==2,'Missing motion config: use repair')
            if old_motion_active and old['motion'] is not None:
                require(old['motion']==payload['motion'],'New motion filename already exists with different contents')
            new['config']=migrate_config(old['config'])
            expected=meta.get('files',{})
            if meta.get('schema')!=2:
                known=json.loads(read_regular(HERE/'legacy-native-releases.json')).get(installed)
                require(known is not None,'Unknown legacy release; manual migration required')
                require(meta.get('plugin')==known['ace2_cc1.py'],'Legacy plugin manifest is not a known release')
                expected={k:known[n] for k,n in PAYLOAD.items() if k!='motion'}
                expected[active]=known[OLD_MOTION]
            damaged=sha(old['plugin'])!=meta.get('plugin') or any(old[k] is None for k in ('manager','loader','css','catalog','hook','owner',active)) or any(sha(old.get(k))!=v for k,v in expected.items()) or not all(exists(p) for p in self.links)
            require(not damaged or repair,'Incomplete/modified installation: use repair to confirm replacement')
            require(key<=version_key(TARGET) or downgrade,'Newer version installed; explicit --allow-downgrade required')
            mode='repair' if damaged or repair else 'update' if key<version_key(TARGET) else 'downgrade' if key>version_key(TARGET) else 'same version'
        new.update(payload)
        if old['user_catalog'] is None:new['user_catalog']=payload['catalog']
        # Never rewrite user catalog or AFC variables during an update.
        manifest={'schema':2,'version':TARGET,'plugin':sha(new['plugin']),'motion':sha(new['motion']),
                  'managed_config':owned_config,'files':{k:sha(new[k]) for k in payload}}
        new['manifest']=(json.dumps(manifest,indent=2,sort_keys=True)+'\n').encode()
        if old==new and all(exists(p) for p in self.links):mode='already installed'
        return mode,old,new

    def legacy_downgrade(self,package):
        """Install the exact archived dev80–83 payload using the new transaction policy.

        The old install.py is deliberately not executed (its backup/schema policy differs).
        No historical printer.cfg copies are needed for this bridge.
        """
        mode,old,new=self.check()
        require(mode=='already installed','Install/repair the Final release first')
        package=Path(package).resolve();directory(package)
        info=json.loads(read_regular(package/'release.json'));target=info.get('version')
        known=json.loads(read_regular(HERE/'legacy-native-releases.json')).get(target)
        require(known is not None and info.get('sha256')==known,'Only the verified dev80–83 packages are supported by this bridge')
        payload={}
        for k,n in PAYLOAD.items():
            if k=='motion':continue
            v=read_regular(package/n);require(sha(v)==known[n],'Legacy payload checksum mismatch: '+n);payload[k]=v
        motion=read_regular(package/OLD_MOTION);require(sha(motion)==known[OLD_MOTION],'Legacy motion checksum mismatch')
        old['old_motion']=read_optional(self.paths['old_motion']);new['old_motion']=old['old_motion']
        require(old['old_motion'] in (None,motion),'Existing legacy motion file differs; preserve it and review manually')
        new.update(payload);new['old_motion']=motion
        new['config']=rename_include(old['config'],MOTION,OLD_MOTION)
        meta=json.loads(old['manifest']);meta.update(version=target,plugin=sha(new['plugin']),motion=sha(motion),files={k:sha(new[k]) for k in (*payload,'owner','old_motion')})
        new['manifest']=(json.dumps(meta,indent=2,sort_keys=True)+'\n').encode()
        return 'downgrade',old,new

    def web_check(self):
        # Called after the owned overlay was stopped (stock files now visible).
        web=self.p('etc/webui');require(web.is_symlink(),'Unknown COSMOS web UI path')
        sel=os.readlink(web).rstrip('/')
        targets={'/var/www/fluidd':self.p('var/www/fluidd'),'/var/www/mainsail':self.p('var/www/mainsail')}
        if sel not in targets:
            sel=next((k for k,p in targets.items() if web.resolve()==p.resolve()),None)
        require(sel in targets,'Unknown COSMOS web UI path')
        stock=targets[sel];html=read_regular(stock/'index.html').decode()
        require(len(re.findall(r'</head\s*>',html,re.I))==1 and 'ace-fluidd/loader.js' not in html and not exists(stock/'ace-fluidd'),'Unexpected stock web UI layout')
        if sel.endswith('fluidd'):
            require(json.loads(read_regular(stock/'release_info.json')).get('version')=='v1.38.1','Unsupported Fluidd version')
        if sel.endswith('mainsail'):
            require(json.loads(read_regular(stock/'release_info.json')).get('version')=='v2.19.0','Unsupported Mainsail version')
            require(sha(read_regular(stock/'assets/index-jNhnvCHe.js'))=='c8698c0bc6be76c897ae00865676b05e9aa4b833fc9b046f2d0c59692d60713b','Unsupported Mainsail bundle')

    def transaction(self,old,new,enable_links=True,start=None,stop=None):
        require(not exists(self.work),'Unfinished installation: recover first')
        require(self.snapshot(old)==old,'Files changed since review; rerun check')
        changed=[k for k in old if old[k]!=new[k]]
        if not changed and all(exists(p)==enable_links for p in self.links):return
        directory(self.workspace)
        self.work.mkdir(mode=0o700);sync_directory(self.workspace)
        attrs={k:metadata(self.paths[k]) for k in changed if old[k] is not None}
        uid,gid=metadata(self.cfg)[1:]
        defaults={k:[0o644,uid,gid] for k in changed};defaults.update(hook=[0o755,0,0],manifest=[0o600,0,0],config_backup=metadata(self.cfg))
        dirs=[p for p in (self.state,self.plugin.parent.parent,self.plugin.parent,self.panel,self.panel/'web',self.panel/'original',self.panel/'view') if not exists(p)] if enable_links else []
        journal={'schema':2,'before':{k:sha(old[k]) for k in changed},'after':{k:sha(new[k]) for k in changed},'attrs':attrs,'links':{str(p.relative_to(self.root)):exists(p) for p in self.links},'dirs':[str(p.relative_to(self.root)) for p in dirs]}
        # Complete and sync the fixed workspace before touching any live file.
        try:
            for k in changed:
                if old[k] is not None:atomic(self.work/(k+'.before'),old[k],None,[0o600,0,0])
            atomic(self.work/'journal.json',(json.dumps(journal,indent=2)+'\n').encode(),None,[0o600,0,0])
            self.verify_journal(journal);sync_directory(self.work)
        except BaseException:
            # No live changes have occurred. Remove only this invocation's work files.
            self.finish_work();raise
        try:
            for p in dirs:p.mkdir(mode=0o755);sync_directory(p.parent)
            # Backup first; config last. Never write into a historical backup directory.
            order=['config_backup','user_catalog','afc_vars','plugin','motion','manager','loader','css','catalog','owner','hook','old_motion','manifest','config']
            for k in order:
                if k in changed:
                    a=list(attrs.get(k,defaults[k]));
                    if k=='hook':a[0]|=0o111
                    atomic(self.paths[k],new[k],journal['before'][k],a)
            for p in self.links:
                if enable_links and not exists(p):p.symlink_to(LINK);sync_directory(p.parent)
                if not enable_links and exists(p):p.unlink();sync_directory(p.parent)
            require(self.snapshot(new)==new,'Post-write verification failed')
            if start:start()
        except BaseException:
            if stop:stop()
            self.restore_work()
            raise
        self.finish_work()

    def verify_journal(self,j):
        require(j.get('schema')==2 and set(j['before'])==set(j['after']) and set(j['before'])<=set(self.paths),'Invalid recovery journal')
        for k,h in j['before'].items():require(sha(read_optional(self.work/(k+'.before')))==h,'Recovery data changed: '+k)
        require(set(j['links'])=={str(p.relative_to(self.root)) for p in self.links},'Unexpected recovery links')
        allow={str(p.relative_to(self.root)) for p in (self.state,self.plugin.parent.parent,self.plugin.parent,self.panel,self.panel/'web',self.panel/'original',self.panel/'view')}
        require(set(j['dirs'])<=allow,'Unexpected recovery directories')

    def finish_work(self):
        # Only the fixed, current transaction, never historical backups.
        allowed={'journal.json','journal.complete'}|{k+'.before' for k in self.paths}
        require(all(p.name in allowed and p.is_file() and not p.is_symlink() for p in self.work.iterdir()),'Unexpected work folder contents: manual review')
        # Rename complete journal to a fixed committed marker before deleting files,
        # so a power loss during cleanup can never be mistaken for pending recovery.
        j=self.work/'journal.json'
        if j.exists():
            os.rename(j,self.work/'journal.complete');sync_directory(self.work)
        for p in self.work.iterdir():
            if p.name!='journal.complete':p.unlink()
        marker=self.work/'journal.complete'
        if marker.exists():marker.unlink()
        self.work.rmdir();sync_directory(self.workspace)

    def restore_work(self):
        directory(self.work)
        if exists(self.work/'journal.complete'):
            self.finish_work();print('Completed transaction workspace removed.');return
        j=json.loads(read_regular(self.work/'journal.json'));self.verify_journal(j)
        keep=set()
        for k in j['before']:
            live=sha(read_optional(self.paths[k]))
            if k in ('afc_vars','user_catalog') and j['before'][k] is None and live not in (None,j['after'][k]):
                # Native services may write new data after startup. Do not lose it.
                keep.add(k);print('Preserving newly generated user data: '+str(self.paths[k]));continue
            require(live in (j['before'][k],j['after'][k]),'Live file changed after interruption: '+str(self.paths[k]))
        for p in self.links:require(not exists(p) or (p.is_symlink() and os.readlink(p)==LINK),'Foreign startup link')
        for k in reversed(tuple(j['before'])):
            if k in keep:continue
            p=self.paths[k];live=sha(read_optional(p))
            if live!=j['before'][k]:atomic(p,read_optional(self.work/(k+'.before')),live,j['attrs'].get(k))
        for p in self.links:
            was=j['links'][str(p.relative_to(self.root))]
            if was and not exists(p):p.symlink_to(LINK);sync_directory(p.parent)
            if not was and exists(p):p.unlink();sync_directory(p.parent)
        # Only directories made by this transaction; do not recursively clean anything.
        for rel in reversed(j['dirs']):
            p=self.p(rel)
            if p.is_dir():
                try:p.rmdir();sync_directory(p.parent)
                except OSError:pass
        self.finish_work()
        print('Previous file state restored.')

    def uninstall_generated(self):
        # Called only by explicit uninstall, after the overlay was unmounted.
        # view is generated by panel_manager, not a backup or user configuration.
        view=self.panel/'view'
        if view.is_dir() and not view.is_symlink():shutil.rmtree(view)
        cache=self.plugin.parent/'__pycache__'
        if cache.is_dir() and not cache.is_symlink():
            for p in cache.glob('__init__.*.pyc'):
                if p.is_file() and not p.is_symlink():p.unlink()
            try:cache.rmdir()
            except OSError:pass
        for p in (self.panel/'web',self.panel/'original',self.panel,self.plugin.parent,self.state):
            if p.is_dir() and not p.is_symlink():
                try:p.rmdir()
                except OSError:pass

    def uninstall_plan(self):
        self.baseline();require(not exists(self.work),'Recover unfinished installation first')
        old=self.snapshot(k for k in self.paths if k not in ('config_backup','old_motion'));meta=json.loads(old['manifest'] or b'{}')
        require(meta.get('schema')==2 and meta.get('version')==TARGET,'Install the Final release before uninstalling')
        require(old['owner']==OWNER and old['hook']==self.payload()['hook'],'Foreign or damaged panel; repair first')
        require(all(sha(old.get(k))==v for k,v in meta.get('files',{}).items()),'Managed files changed: review before uninstall')
        a,b=split_save(old['config']);expected=records(template());names=[n for n,_,_ in expected]
        if meta.get('managed_config'):
            require(a.count(BEGIN)==a.count(END)==1,'Managed config markers missing or duplicated')
            start=a.index(BEGIN);end=a.index(END)+len(END)
            block=a[start:end];outside=a[:start]+a[end:]+b
            actual=records(block)
            require([n for n,_,_ in actual]==names,'Managed block contains extra/missing user sections; remove manually')
        else:
            # Legacy installs have no ownership markers. Accept only the known
            # contiguous section sequence with original macro bodies; otherwise
            # refuse rather than deleting a user's interleaved configuration.
            all_records=records(a);loc=[i for i,(n,_,_) in enumerate(all_records) if n==names[0]]
            require(len(loc)==1,'Legacy config is ambiguous; manual uninstall required')
            i=loc[0];actual=all_records[i:i+len(names)]
            require([n for n,_,_ in actual]==names,'Legacy config not contiguous; manual uninstall required')
            t=a.decode();start=actual[0][1].start();last=actual[-1];body=last[2]
            # Preserve trailing user comments and all following sections.
            data_lines=[m for m in re.finditer(r'[^\r\n]+',body) if m[0].strip() and not m[0].lstrip().startswith(('#',';'))]
            require(data_lines,'Missing legacy macro body')
            end=last[1].end()+data_lines[-1].end()
            outside=(t[:start]+t[end:]).encode()+b
        def signature(body):return tuple(l.strip() for l in body.splitlines() if l.strip() and not l.lstrip().startswith(('#',';')))
        for (name,_,wanted),(_,_,found) in zip(expected,actual):
            if name.startswith('gcode_macro '):require(signature(wanted)==signature(found),'Custom macro contents in '+name+'; manual uninstall required')
        self.check_includes(outside,True)
        new=dict(old)
        for k in ('plugin','manifest','motion','manager','loader','css','catalog','owner','hook'):new[k]=None
        new['config']=outside
        return 'uninstall',old,new


def service(name,action):subprocess.run(['/etc/init.d/'+name,action],check=True)


def stop_services(u):
    if exists(u.paths['hook']):service('ace-fluidd-panel','stop')
    service('moonraker','stop');service('klipper','stop');offline()


def klippy_info(path):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
        conn.settimeout(2);conn.connect(str(path));conn.sendall(b'{"id":1,"method":"info","params":{}}\x03')
        data=b''
        while b'\x03' not in data:
            part=conn.recv(65536)
            if not part:raise OSError('Klippy socket closed')
            data+=part;require(len(data)<1000000,'Oversized Klippy reply')
        reply=json.loads(data.split(b'\x03',1)[0]);require(reply.get('id')==1 and isinstance(reply.get('result'),dict),'Invalid Klippy reply')
        return reply['result']


def wait_ready(u,timeout=90):
    deadline=time.monotonic()+timeout;last='no reply'
    while True:
        try:info=klippy_info(u.p('run/klippy.sock'))
        except (OSError,ValueError,RuntimeError) as exc:last=str(exc)
        else:
            state=info.get('state');last=str(info.get('state_message',state))
            if state=='ready':return
            require(state not in ('error','shutdown'),'Klipper startup failed: '+last)
        require(time.monotonic()<deadline,'Klipper did not become ready: '+last)
        time.sleep(1)


def start_services(u):
    service('klipper','start');service('moonraker','start')
    wait_ready(u)
    if exists(u.paths['hook']):service('ace-fluidd-panel','start')


def describe(u,mode,old,new):
    print('ACE 2 Pro | COSMOS CC1 26.11.0 | target '+str(version(new['plugin']) or 'uninstalled'))
    print('Installed:',version(old['plugin']) or 'none','| Mode:',mode)
    for k in old:
        if old[k]!=new[k]:print(('remove' if new[k] is None else 'create' if old[k] is None else 'update'),u.paths[k])
    if old['config']!=new['config']:print('printer.cfg: only managed ACE additions/migration; review with check --diff')
    if mode=='first installation':print('All filament must be removed. Calibrate supply and Bowden before normal operation.')


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['check','status','install','apply','repair','uninstall','recover','rollback','downgrade-legacy']);p.add_argument('--idle-confirmed',action='store_true');p.add_argument('--empty-path-confirmed',action='store_true');p.add_argument('--allow-downgrade',action='store_true');p.add_argument('--yes',action='store_true');p.add_argument('--diff',action='store_true');p.add_argument('--package-dir',type=Path);a=p.parse_args();u=Installer()
    if a.action=='status':
        print('Installed:',version(read_optional(u.plugin)) or 'none','| package:',TARGET)
        print('Interrupted work:',exists(u.work));return
    if a.action=='check':
        mode,old,new=u.check(downgrade=a.allow_downgrade);describe(u,mode,old,new)
        if a.diff:
            import difflib
            print(''.join(difflib.unified_diff(old['config'].decode().splitlines(True),new['config'].decode().splitlines(True),fromfile='printer.cfg',tofile='planned printer.cfg')))
        return
    require(os.geteuid()==0 and a.idle_confirmed,'Root and idle printer confirmation required')
    lock=u.p('run/ace2-cc1-install.lock')
    with open(lock,'a') as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.action in ('recover','rollback'):
            require(exists(u.work),'No interrupted installation. Reinstall desired release for version changes.')
            stop_services(u);u.restore_work();start_services(u);return
        if a.action=='uninstall':mode,old,new=u.uninstall_plan()
        elif a.action=='downgrade-legacy':
            require(a.package_dir is not None and a.allow_downgrade,'Supply --package-dir and --allow-downgrade');mode,old,new=u.legacy_downgrade(a.package_dir)
        else:mode,old,new=u.check(repair=a.action=='repair',downgrade=a.allow_downgrade)
        describe(u,mode,old,new)
        if mode=='already installed':print('No changes, no service restart.');return
        require(mode not in ('first installation','uninstall') or a.empty_path_confirmed,'Remove all filament and use --empty-path-confirmed')
        if a.action in ('repair','uninstall','downgrade-legacy') or mode=='downgrade':
            require(a.yes or (sys.stdin.isatty() and input('Proceed? [y/N] ').strip().lower() in ('y','j','yes','ja')),'Cancelled')
        elif sys.stdin.isatty() and not a.yes and a.action!='apply':
            require(input('Proceed? [y/N] ').strip().lower() in ('y','j','yes','ja'),'Cancelled')
        if a.action=='apply':
            offline();u.web_check();u.transaction(old,new);print('Files applied offline. Start services manually and verify Klipper Ready.');return
        try:
            stop_services(u);u.web_check();u.transaction(old,new,enable_links=a.action!='uninstall',start=lambda:start_services(u),stop=lambda:stop_services(u))
        except BaseException:
            # Only restart the previous system if all file writes were rolled back.
            if not exists(u.work):
                try:start_services(u)
                except Exception as e:print('Previous services need manual restart:',e,file=sys.stderr)
            raise
        if a.action=='uninstall':u.uninstall_generated()
        print('Done. Verify Klipper Ready and reload browser (Ctrl+F5).')
        if mode=='first installation':print('Do not load/print until supply and Bowden calibration are complete.')

if __name__=='__main__':
    try:main()
    except Exception as e:print('ERROR:',e,file=sys.stderr);sys.exit(1)
