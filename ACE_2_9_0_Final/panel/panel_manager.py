#!/usr/bin/env python3
"""COSMOS Fluidd/Mainsail overlay; /etc/webui and stock files are never modified."""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
ROOT = Path('/etc/webui')
STOCK = Path('/var/www/fluidd')
MAINSAIL = Path('/var/www/mainsail')
MAINSAIL_MAIN_SHA = 'c8698c0bc6be76c897ae00865676b05e9aa4b833fc9b046f2d0c59692d60713b'

def selected_stock():
    if not ROOT.is_symlink(): return None
    return next((p for p in (STOCK,MAINSAIL) if p.is_dir() and not p.is_symlink() and ROOT.resolve()==p.resolve()),None)

def check_mainsail(src):
    if json.loads((src/'release_info.json').read_text()).get('version')!='v2.19.0':
        raise RuntimeError('Unsupported Mainsail version')
    main=src/'assets/index-jNhnvCHe.js'
    if not main.is_file() or hashlib.sha256(main.read_bytes()).hexdigest()!=MAINSAIL_MAIN_SHA:
        raise RuntimeError('Unsupported Mainsail AFC bundle')
STATE = Path('/etc/ace-fluidd-panel')
INIT = Path('/etc/init.d/ace-fluidd-panel')
USER_CATALOG = Path('/etc/klipper/config/filament_catalog.json')
MARK = 'ACE Fluidd Panel 2.2.19-native-dev34\n'


def run(*args):
    subprocess.run(args, check=True)


def mounted(path):
    # All managed paths are fixed ASCII paths without whitespace.
    return any(line.split()[4] == str(path) for line in Path('/proc/self/mountinfo').read_text().splitlines())


def same(a, b):
    return a.exists() and b.exists() and os.path.samestat(a.stat(), b.stat())


def owned():
    return STATE.is_dir() and not STATE.is_symlink() and (STATE/'owner').is_file() and (STATE/'owner').read_text() == MARK


def require_owned():
    if not owned(): raise RuntimeError('Panel state not owned; refusing changes')


def links():
    return [Path('/etc/rc%d.d/S97ace-fluidd-panel' % n) for n in (2,3,4,5) if Path('/etc/rc%d.d' % n).is_dir()]


def check_html(src):
    html = (src/'index.html').read_text()
    if len(re.findall(r'</head\s*>',html,re.I)) != 1 or 'ace-fluidd/loader.js' in html:
        raise RuntimeError('Unexpected stock HTML')
    if (src/'ace-fluidd').exists(): raise RuntimeError('Conflicting stock panel path')
    return html


def check():
    target=selected_stock()
    if target is None: raise RuntimeError('/etc/webui must point to stock Fluidd or Mainsail; no changes made')
    if any(mounted(p) for p in (STOCK,MAINSAIL)): raise RuntimeError('Webroot already has a mount; no changes made')
    if target==MAINSAIL: check_mainsail(target)
    if STATE.exists() or STATE.is_symlink() or INIT.exists() or INIT.is_symlink() or any(p.exists() or p.is_symlink() for p in links()):
        raise RuntimeError('Panel state or startup hook already exists; inspect before installing')
    check_html(target)
    if not all(shutil.which(x) for x in ('mount','umount','python3')):
        raise RuntimeError('Required command missing')
    if not links(): raise RuntimeError('No supported SysV startup directories found')
    print('OK: stock Fluidd link, HTML and startup paths; no changes made')
    print('Bind-mount capability not yet tested. Next action: probe')


def probe():
    check()
    # Test bind mounts on disposable directories only, not on the UI.
    d=Path(tempfile.mkdtemp(prefix='ace-fluidd-probe-',dir='/etc'))
    a,b=d/'source',d/'target'
    a.mkdir(); b.mkdir(); (a/'test').write_text('ACE')
    try:
        run('mount','--bind',str(a),str(b))
        if not mounted(b) or not same(a,b) or (b/'test').read_text()!='ACE':
            raise RuntimeError('Bind-mount verification failed')
    finally:
        if mounted(b): run('umount',str(b))
        if not mounted(b): shutil.rmtree(d)
    print('OK: bind mount and unmount verified; Fluidd untouched')


def validated_catalog(path):
    # This file is data only. It is not a Klipper config or an executable script.
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 2_000_000:
        raise ValueError('Expected regular JSON catalog (max 2 MB)')
    def unique_pairs(pairs):
        result={}
        for k,v in pairs:
            if k in result: raise ValueError('Duplicate JSON key: '+k)
            result[k]=v
        return result
    raw=json.loads(path.read_text(encoding='utf-8'),object_pairs_hook=unique_pairs)
    if not isinstance(raw,dict) or not raw.get('Generic'):
        raise ValueError('Missing Generic catalog')
    result={'Generic':[]}; excluded=[]; vendors=set()
    for vendor,rows in raw.items():
        if (not isinstance(vendor,str) or not vendor.strip() or vendor.startswith('__') or
            vendor in ('constructor','prototype') or vendor.casefold() in vendors or
            not isinstance(rows,list)):
            raise ValueError('Invalid vendor')
        vendors.add(vendor.casefold()); entries=[]; names=set()
        for row in rows:
            if not isinstance(row,dict): raise ValueError('Invalid material record')
            name=row.get('name')
            if (not isinstance(name,str) or not name.strip() or name.casefold() in names or
                any(ord(c)<32 for c in name)):
                raise ValueError('Invalid or duplicate material name')
            names.add(name.casefold())
            def midpoint(key):
                values=row.get(key)
                if values is None: return None
                if (not isinstance(values,list) or len(values)!=2 or
                    any(type(v) is not int or v<0 or v>1000 for v in values) or values[0]>values[1]):
                    raise ValueError('Invalid '+key+' range for '+vendor+' / '+name)
                return (sum(values)+1)//2
            n,b=midpoint('nozzle'),midpoint('bed')
            fid=row.get('filament_id')
            if fid is None: fid='' 
            if not isinstance(fid,str) or len(fid)>128 or any(not c.isprintable() or c.isspace() for c in fid):
                raise ValueError('Invalid filament_id for '+vendor+' / '+name)
            outside=(n is not None and not 180<=n<=320) or (b is not None and not 0<=b<=110)
            if outside: excluded.append(vendor+' / '+name)
            entries.append({'name':name,'extruder_temp':n,'bed_temp':b,
                            'filament_id':fid,'outside_cc1':outside})
        if entries: result[vendor]=entries
    if not result['Generic']: raise ValueError('Empty Generic catalog')
    return result,excluded


def load_filament_catalog():
    fallback=STATE/'web/filament_catalog.json'
    warning=''
    try:
        if not USER_CATALOG.exists() and not USER_CATALOG.is_symlink():
            raise ValueError('User catalog missing')
        catalog,excluded=validated_catalog(USER_CATALOG)
    except (OSError,ValueError,TypeError) as e:
        print('ACE panel: user filament catalog not used:',e,file=sys.stderr)
        warning='fallback'
        try: catalog,excluded=validated_catalog(fallback)
        except (OSError,ValueError,TypeError) as e:
            # Never prevent stock Fluidd from starting because of catalog data.
            print('ACE panel: factory filament catalog invalid:',e,file=sys.stderr)
            return {'vendors':None,'warning':'unavailable'}
    if excluded:
        print('ACE panel: material recommendations outside CC1 limits:',', '.join(excluded),file=sys.stderr)
        if not warning: warning='temperature'
    return {'vendors':catalog,'warning':warning}


def build(src, view, frontend="fluidd"):
    html = check_html(src)
    if frontend=="mainsail":
        check_mainsail(src)
        html,count=re.subn(r"<html(?=\s|>)",r'\g<0> data-ace-frontend="mainsail"',html,count=1,flags=re.I)
        if count!=1: raise RuntimeError("Unexpected Mainsail HTML")
    catalog=load_filament_catalog()
    catalog_tag='<script type="application/json" id="ace-filament-catalog">'+json.dumps(catalog,ensure_ascii=True).replace('<','\\u003c')+'</script>'
    html = re.sub(r'</head\s*>',lambda m:catalog_tag+'<link rel="stylesheet" href="/ace-fluidd/native.css?v=2.9.0"><script defer src="/ace-fluidd/loader.js?v=2.9.0"></script></head>',html,flags=re.I)
    for f in src.iterdir():
        if f.name not in ('index.html','sw.js'): (view/f.name).symlink_to(f)
    shutil.copytree(STATE/'web', view/'ace-fluidd')
    (view/'index.html').write_text(html)
    if (src/'sw.js').is_file():
        sw=(src/'sw.js').read_text()
        rev=hashlib.md5(html.encode()).hexdigest()
        sw,n=re.subn(r'(url\s*:\s*["\']index\.html["\']\s*,\s*revision\s*:\s*["\'])[a-f0-9]+(["\'])',lambda m:m[1]+rev+m[2],sw)
        if not n:
            # Fluidd 1.38.1 emits Workbox entries in revision-first order.
            sw,n=re.subn(r'("revision"\s*:\s*")[a-f0-9]+("\s*,\s*"url"\s*:\s*"index\.html")',lambda m:m[1]+rev+m[2],sw)
        if n != 1: raise RuntimeError('Unexpected service worker index revision')
        (view/'sw.js').write_text(sw)


def disable():
    require_owned()
    original,view=STATE/'original',STATE/'view'
    # The same owned view is mounted on at most one stock webroot. Check
    # both paths even when the COSMOS selection has changed in the meantime.
    mounted_targets=[p for p in (STOCK,MAINSAIL) if mounted(p)]
    ours=[p for p in mounted_targets if same(p,view)]
    if len(ours)>1: raise RuntimeError('Unexpected duplicate panel mounts')
    if any(p not in ours for p in mounted_targets):
        raise RuntimeError('Foreign webroot mount; refusing changes')
    for p in ours: run('umount',str(p))
    if mounted(original):
        if not any(same(p,original) for p in (STOCK,MAINSAIL)):
            raise RuntimeError('Unexpected original mount; refusing unmount')
        run('umount',str(original))
    print('Stock web UI visible; /etc/webui unchanged')


def enable():
    require_owned()
    original,view=STATE/'original',STATE/'view'
    if original.is_symlink() or view.is_symlink(): raise RuntimeError('Unexpected state symlink')
    target=selected_stock()
    mounts=[p for p in (STOCK,MAINSAIL) if mounted(p)]
    if any(not same(p,view) for p in mounts): raise RuntimeError('Unexpected webroot mount')
    if target is not None and mounts==[target] and mounted(original):
        print('Panel already active'); return
    if mounts or mounted(original): disable()
    if target is None:
        print('Unsupported or missing COSMOS webroot; panel not mounted'); return
    frontend='mainsail' if target==MAINSAIL else 'fluidd'
    if frontend=='mainsail':
        try: check_mainsail(target)
        except (OSError,ValueError,RuntimeError) as e:
            print('ACE panel: '+str(e)+'; stock Mainsail left visible',file=sys.stderr);return
    if any(original.iterdir()): raise RuntimeError('Original mountpoint not empty')
    shutil.rmtree(view); view.mkdir(mode=0o755)
    try:
        run('mount','--bind',str(target),str(original))
        if not same(target,original): raise RuntimeError('Stock bind verification failed')
        build(original,view,frontend)
        if selected_stock()!=target: raise RuntimeError('COSMOS frontend changed during overlay build')
        run('mount','--bind',str(view),str(target))
        if not same(target,view) or not ROOT.is_symlink(): raise RuntimeError('Panel mount verification failed')
    except BaseException:
        disable(); raise
    print('Panel active: '+frontend+'; /etc/webui remains a symlink. Reload browser.')


HOOK='''#!/bin/sh
### BEGIN INIT INFO
# Provides: ace-fluidd-panel
# Required-Start: moonraker
# Default-Start: 2 3 4 5
# Default-Stop:
### END INIT INFO
case "$1" in
 start) exec python3 /etc/ace-fluidd-panel/panel_manager.py enable ;;
 stop) exec python3 /etc/ace-fluidd-panel/panel_manager.py disable ;;
 restart|force-reload) python3 /etc/ace-fluidd-panel/panel_manager.py disable && exec python3 /etc/ace-fluidd-panel/panel_manager.py enable ;;
 *) exit 1 ;;
esac
'''


def install():
    probe()
    STATE.mkdir(mode=0o755)
    (STATE/'owner').write_text(MARK)
    try:
        for name in ('original','view'): (STATE/name).mkdir(mode=0o755)
        shutil.copy2(HERE/'panel_manager.py',STATE/'panel_manager.py')
        shutil.copytree(HERE/'web',STATE/'web')
        enable()
        if not any(mounted(p) for p in (STOCK,MAINSAIL)): raise RuntimeError('Panel not mounted')
        with INIT.open('x') as f: f.write(HOOK)
        INIT.chmod(0o755)
        for p in links(): p.symlink_to('../init.d/ace-fluidd-panel')
    except BaseException:
        uninstall(); raise
    print('Startup hook installed; no Moonraker or Klipper restart performed')


def uninstall():
    require_owned()
    # Refuse foreign hooks before touching the mounts.
    if INIT.exists() and (INIT.is_symlink() or INIT.read_text()!=HOOK): raise RuntimeError('Foreign init script')
    for p in links():
        if (p.exists() or p.is_symlink()) and (not p.is_symlink() or os.readlink(p)!='../init.d/ace-fluidd-panel'):
            raise RuntimeError('Foreign startup link')
    disable()
    for p in links():
        if p.is_symlink(): p.unlink()
    if INIT.exists(): INIT.unlink()
    if any(mounted(p) for p in (STOCK,MAINSAIL,STATE/'original')): raise RuntimeError('Mount remains; state retained')
    shutil.rmtree(STATE)
    print('Panel removed. Driver, printer.cfg and /etc/webui unchanged.')


if __name__=='__main__':
    try:
        action=sys.argv[1] if len(sys.argv)==2 else 'check'
        {'check':check,'probe':probe,'install':install,'enable':enable,'disable':disable,'uninstall':uninstall}[action]()
    except (OSError,RuntimeError,KeyError,ValueError,subprocess.CalledProcessError) as e:
        print('REFUSED:',e,file=sys.stderr);sys.exit(1)
