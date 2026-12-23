import json
import os
import sqlite3
import threading
from copy import deepcopy
from .latency import Monitor
from contextlib import contextmanager, closing
from pathlib import Path

from cryptography.fernet import Fernet


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.owner = None
        self.writer = None
        self.monitor = Monitor()
        self._summaries = {}
        self._revision = {}
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS objects(kind TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, session_id TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP, payload TEXT);
            ''')
        key_path = self.root / 'secrets.key'
        if not key_path.exists():
            try:
                with key_path.open('xb') as f:
                    f.write(Fernet.generate_key())
            except FileExistsError:
                pass
        self.cipher = Fernet(key_path.read_bytes())

    @contextmanager
    def db(self):
        with self.lock:
            conn = self.writer or sqlite3.connect(self.root/'workbench.sqlite3', timeout=15)
            if conn is not self.writer:conn.execute('PRAGMA synchronous=FULL')
            try:
                with conn:
                    yield conn
            finally:
                if conn is not self.writer:conn.close()

    def put(self, kind, key, value, event=None):
        payload = json.dumps(value, allow_nan=False, separators=(',', ':'))
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO objects VALUES (?,?,?)', (kind, key, payload))
            self._revision[kind]=self._revision.get(kind,0)+1
            if event:
                db.execute('INSERT INTO events(session_id,payload) VALUES (?,?)',
                           (key, json.dumps(event, allow_nan=False)))
        if kind in {'stock_session','session','job','engine','settings','stock_settings','nifty_buy_settings',
                    'dataset_summary','nifty_buy_summary','stock_dataset','stock_backtest','stock_universe','auth'}:
            self.monitor.publish(kind)

    def get(self, kind, key, default=None):
        with self.db() as db:
            row = db.execute('SELECT payload FROM objects WHERE kind=? AND id=?', (kind, key)).fetchone()
        return json.loads(row[0]) if row else default

    def list(self, kind, limit=-1):
        with self.db() as db:
            rows=db.execute('SELECT id,payload FROM objects WHERE kind=? ORDER BY rowid DESC LIMIT ?', (kind,limit)).fetchall()
        return [{**json.loads(p), 'id': k} for k,p in rows]

    def recent(self,kind,field,value,limit,default=None):
        with self.db() as db:
            rows=db.execute('''SELECT id,payload FROM objects WHERE kind=?
                AND COALESCE(json_extract(payload,?),?)=? ORDER BY rowid DESC LIMIT ?''',
                (kind,'$.'+field,default,value,limit)).fetchall()
        return [{**json.loads(p),'id':k} for k,p in rows]

    def summaries(self,kind,fields):
        """Decode large historical rows only once. Never cache mutable trading state."""
        key=kind,tuple(fields)
        with self.lock:
            revision=self._revision.get(kind,0)
            cached=self._summaries.get(key)
        if cached is None or cached[0]!=revision:
            summaries=[]
            with closing(sqlite3.connect(self.root/'workbench.sqlite3',timeout=15)) as db:
                for k,p in db.execute('SELECT id,payload FROM objects WHERE kind=? ORDER BY rowid DESC',(kind,)):
                    record=json.loads(p)
                    summaries.append(dict({f:record[f] for f in fields if f in record},id=k))
            cached=revision,summaries
            with self.lock:
                if revision==self._revision.get(kind,0):self._summaries[key]=cached
        return deepcopy(cached[1])

    def events(self, key):
        with self.db() as db:
            return [dict(at=a, **json.loads(p)) for a,p in db.execute('SELECT at,payload FROM events WHERE session_id=? ORDER BY id DESC LIMIT 100', (key,))]

    def queue_command(self, kind, key, command):
        """Protect an unprocessed exit from a subsequent resume click."""
        with self.lock:
            if command['action']=='resume':
                prior=self.get(kind,key)
                if prior and prior['action']=='exit':
                    session=self.get('stock_session' if kind=='stock_command' else 'session',key)
                    if not session or session.get('last_command')!=prior['id']:
                        raise ValueError('Exit is pending. Wait for the engine to process it before resuming.')
            self.put(kind,key,command)

    def credentials(self, value=None):
        if value is not None:
            self.put('private', 'dhan', {'encrypted': self.cipher.encrypt(json.dumps(value).encode()).decode()})
        row = self.get('private', 'dhan')
        return json.loads(self.cipher.decrypt(row['encrypted']).decode()) if row else None

    def acquire(self):
        if self.owner:
            return
        f = open(self.root/'executor.lock', 'a+b')
        try:
            f.seek(0)
            if os.name == 'nt':
                import msvcrt
                if not f.read(1):
                    f.write(b'0'); f.flush()
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            f.close()
            raise RuntimeError('Another trading process owns this data directory; use one worker') from None
        self.owner = f
        # Keep WAL open while this process owns the executor lock. Each db()
        # still commits before returning and every intent stays FULL synchronous.
        with self.lock:
            self.writer=sqlite3.connect(self.root/'workbench.sqlite3', timeout=15,check_same_thread=False)
            self.writer.execute('PRAGMA synchronous=FULL')

    def release(self):
        if self.owner:
            with self.lock:
                if self.writer:self.writer.close()
                self.writer=None
            self.owner.close()
            self.owner = None
