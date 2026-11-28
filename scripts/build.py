"""Build an offline Windows x64 zip without copying local settings or credentials."""
from pathlib import Path
import hashlib
import json
import shutil
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = '3.13.12'
archive = ROOT / 'dist' / ('python-'+VERSION+'-embed-amd64.zip')
archive.parent.mkdir(exist_ok=True)
if not archive.exists():
    urllib.request.urlretrieve('https://www.python.org/ftp/python/'+VERSION+'/'+archive.name, archive)
runtime = ROOT / 'runtime'
runtime.mkdir(exist_ok=True)
with zipfile.ZipFile(archive) as z:
    for member in z.infolist():
        target=runtime/member.filename
        if not target.is_file() or hashlib.sha256(target.read_bytes()).digest()!=hashlib.sha256(z.read(member)).digest():
            z.extract(member,runtime)
(runtime / 'python313._pth').write_text('python313.zip\n.\n..\n../vendor\nimport site\n',encoding='utf-8')
# Pin the official self-contained WinSW runtime; never package local service logs.
wrapper = ROOT / 'service' / 'SiteMonitorService.exe'
if not wrapper.exists():
    urllib.request.urlretrieve('https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe', wrapper)
if hashlib.sha256(wrapper.read_bytes()).hexdigest() != '05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da':
    raise RuntimeError('WinSW checksum mismatch')
output = ROOT / 'dist' / 'SiteMonitor-Windows-x64.zip'
included = ['app.py','assertions.py','monitor.py','storage.py','reporting.py','sms.py','requirements.txt','requirements-lock.txt','README.md','install.cmd','start.cmd','stop.cmd','uninstall-task.cmd','install.ps1','install-service.cmd','uninstall-service.cmd','service.ps1','service','templates','static','runtime','vendor']
with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
    for name in included:
        path = ROOT/name
        for file in ([path] if path.is_file() else path.rglob('*')):
            if file.is_file() and '__pycache__' not in file.parts and file.suffix not in ('.pyc','.log'):
                z.write(file,Path('SiteMonitor')/file.relative_to(ROOT))
manifest = dict(package=output.name,sha256=hashlib.sha256(output.read_bytes()).hexdigest(),runtime=VERSION,
                runtime_sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
(ROOT/'dist'/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
print(output)
