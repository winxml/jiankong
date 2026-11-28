import base64
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sqlite3
import zlib
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('MONITOR_DATA', ROOT / 'data'))

@contextmanager
def connect():
    db = sqlite3.connect(DATA / 'monitor.db', timeout=20)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        with db:
            yield db
    finally:
        db.close()

def init():
    DATA.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sites(
          id INTEGER PRIMARY KEY, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
          version INTEGER NOT NULL DEFAULT 1, next_run REAL NOT NULL DEFAULT 0,
          failures INTEGER NOT NULL DEFAULT 0, incident INTEGER NOT NULL DEFAULT 0,
          last_alert REAL NOT NULL DEFAULT 0, last_result TEXT, checked REAL);
        CREATE TABLE IF NOT EXISTS checks(
          id INTEGER PRIMARY KEY, site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
          time REAL NOT NULL, result TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS checks_site_time ON checks(site_id,time);
        CREATE TABLE IF NOT EXISTS failure_snapshots(
          check_id INTEGER PRIMARY KEY REFERENCES checks(id) ON DELETE CASCADE,
          payload BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS outages(
          id INTEGER PRIMARY KEY, site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
          started REAL NOT NULL, ended REAL, reason TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS outages_site_time ON outages(site_id,started);
        CREATE TABLE IF NOT EXISTS mail(
          id INTEGER PRIMARY KEY, site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
          created REAL NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, recipients TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
          next_try REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS sms(
          id INTEGER PRIMARY KEY, site_id INTEGER REFERENCES sites(id) ON DELETE CASCADE,
          created REAL NOT NULL, mobile TEXT NOT NULL, payload TEXT NOT NULL,
          message TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
          attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0,
          error TEXT NOT NULL DEFAULT '', batch_id TEXT NOT NULL DEFAULT '');
        ''')
        if not db.execute("SELECT 1 FROM settings WHERE key='outages_migrated'").fetchone():
            for row in db.execute('SELECT site_id,time,result FROM checks ORDER BY time,id').fetchall():
                record_outage(db,row['site_id'],row['time'],json.loads(row['result']))
            db.execute("INSERT INTO settings VALUES('outages_migrated','true')")

def record_outage(db,site_id,now,result):
    current=db.execute('SELECT id FROM outages WHERE site_id=? AND ended IS NULL',(site_id,)).fetchone()
    if result['ok']:
        if current:
            db.execute('UPDATE outages SET ended=? WHERE id=?',(now,current['id']))
    elif not current:
        db.execute('INSERT INTO outages(site_id,started,reason) VALUES(?,?,?)',(site_id,now,result.get('reason','未知原因')))

def get_setting(key, default=None):
    with connect() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else default

def set_setting(key, value):
    with connect() as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',(key,json.dumps(value)))

def protect(value, decrypt=False):
    """Machine DPAPI permits the scheduled service account to decrypt on the same server.
    Folder ACLs in install.ps1 restrict access to Administrators and SYSTEM.
    """
    if not value:
        return ''
    if os.name != 'nt':
        raise RuntimeError('SMTP 密码存储需要 Windows DPAPI')
    class Blob(ctypes.Structure):
        _fields_ = [('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_char))]
    raw = base64.b64decode(value) if decrypt else value.encode('utf-8')
    buffer = ctypes.create_string_buffer(raw)
    source, output = Blob(len(raw),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_char))), Blob()
    crypt = ctypes.windll.crypt32
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source),None,None,None,None,1 if decrypt else 5,ctypes.byref(output)):
        raise ctypes.WinError()
    try:
        result = ctypes.string_at(output.pbData,output.cbData)
        return result.decode('utf-8') if decrypt else base64.b64encode(result).decode('ascii')
    finally:
        ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.LocalFree(output.pbData)
