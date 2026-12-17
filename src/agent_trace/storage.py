"""Project-local WAL inbox and single-writer, transactional trace materialization."""
import fcntl
import json
import os
import socket
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .native import decode, digest
from .state import Reducer


def storage_path(project: Path) -> Path:
    base = Path(os.environ.get("AGENT_TRACE_HOME", Path.home() / ".agent-trace"))
    return base.expanduser().absolute() / digest(str(project.resolve()))


def connect(path, name="state.db"):
    c = sqlite3.connect(path / name, timeout=2)
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def initialize(path):
    path.mkdir(mode=0o700, exist_ok=True, parents=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise PermissionError("project data directory must be private (0700)")
    with closing(connect(path, "queue.db")) as db:
        db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS stats(size INTEGER,lost INTEGER);
          INSERT INTO stats SELECT 0,0 WHERE NOT EXISTS(SELECT 1 FROM stats);
          CREATE TABLE IF NOT EXISTS activity(engine TEXT PRIMARY KEY, seen INTEGER);
        """)
    with closing(connect(path)) as db:
        db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, at INTEGER, data TEXT);
          CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY AUTOINCREMENT, tid TEXT, type TEXT, data TEXT);
          CREATE INDEX IF NOT EXISTS bytrace ON changes(tid,id);
          CREATE TABLE IF NOT EXISTS traces(tid TEXT PRIMARY KEY, cursor INTEGER, data TEXT);
          CREATE TABLE IF NOT EXISTS spans(sid TEXT PRIMARY KEY, tid TEXT, data TEXT);
          CREATE INDEX IF NOT EXISTS byparent ON spans(tid);
        """)


def cursor(db):
    return db.execute("SELECT coalesce(max(id),0) FROM changes").fetchone()[0]


def snapshot(db, tid=None, limit=100, before=None):
    db.execute("BEGIN")
    try:
        latest = cursor(db)
        if tid:
            item = db.execute("SELECT data FROM traces WHERE tid=?", (tid,)).fetchone()
            if not item:
                return None
            spans = [json.loads(r[0]) for r in db.execute("SELECT data FROM spans WHERE tid=?", (tid,))]
            return dict(trace=json.loads(item[0]), spans=spans, cursor=latest)
        page = db.execute("SELECT cursor,data FROM traces WHERE cursor<? ORDER BY cursor DESC LIMIT ?",
                          (before if before is not None else latest + 1, limit)).fetchall()
        return dict(traces=[json.loads(r[1]) for r in page], cursor=latest,
                    next_before=page[-1][0] if len(page) == limit else None)
    finally:
        db.rollback()


def updates(db, after, tid=None):
    if tid:
        return db.execute("SELECT id,type,data FROM changes WHERE tid=? AND id>? ORDER BY id LIMIT 256",
                          (tid, after)).fetchall()
    return db.execute("SELECT id,type,data FROM changes WHERE id>? ORDER BY id LIMIT 256", (after,)).fetchall()


def materialize(db, reducer, facts):
    for fact in facts:
        _, changes = reducer.apply(fact)
        for change in changes:
            payload = json.dumps(change.data, separators=(",", ":"))
            tid = change.data["trace_id"]
            cur = db.execute("INSERT INTO changes(tid,type,data) VALUES(?,?,?)", (tid, change.type, payload))
            if change.type == "trace.upsert":
                db.execute("INSERT OR REPLACE INTO traces VALUES(?,?,?)", (tid, cur.lastrowid, payload))
            elif change.type == "span.upsert":
                db.execute("INSERT INTO spans VALUES(?,?,?) ON CONFLICT(sid) DO UPDATE SET data=excluded.data",
                           (change.data["span_id"], tid, payload))


class Receiver:
    """Only one writer per project. Other tail/web clients can still subscribe."""
    def __init__(self, directory):
        self.path = Path(directory)
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.failure = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        initialize(self.path)
        self.thread.start()
        self.ready.wait()
        self.check()
        return self

    def check(self):
        if self.failure:
            raise RuntimeError("local receiver failed") from self.failure

    def __exit__(self, *exc):
        self.stopped.set()
        self.thread.join(2)

    def _run(self):
        try:
            with (self.path / "writer.lock").open("a") as lock:
                while not self.stopped.is_set():
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.ready.set()
                        self.stopped.wait(.15)
                        continue
                    self._serve()
                    return
        except Exception as exc:
            self.failure = exc
        finally:
            self.ready.set()

    def _serve(self):
        sockpath = self.path / "wake.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock, \
             closing(connect(self.path)) as db, closing(connect(self.path, "queue.db")) as inbox:
            sockpath.unlink(missing_ok=True)
            try:
                sock.bind(str(sockpath))
                sock.settimeout(.1)
                wake = True
            except OSError:
                wake = False
            try:
                state = Reducer(self.path.name)
                cutoff = int(time.time()) - 7 * 86400
                with db:
                    expired = db.execute("DELETE FROM facts WHERE at<?", (cutoff,)).rowcount
                    if expired:
                        for table in ("changes", "traces", "spans"):
                            db.execute("DELETE FROM " + table)
                    for row in db.execute("SELECT data FROM facts ORDER BY id"):
                        facts = json.loads(row[0])
                        if expired:
                            materialize(db, state, facts)
                        else:
                            for fact in facts:
                                state.apply(fact)
                # Drain records already on disk before a one-shot tail takes its snapshot.
                watermark = inbox.execute("SELECT max(id) FROM inbox").fetchone()[0]
                while watermark and inbox.execute("SELECT 1 FROM inbox WHERE id<=? LIMIT 1",
                                                  (watermark,)).fetchone():
                    self._drain(db, inbox, state)
                self.ready.set()
                while not self.stopped.is_set():
                    if self._drain(db, inbox, state):
                        continue
                    if wake:
                        try:
                            sock.recv(1)
                        except socket.timeout:
                            pass
                    else:
                        self.stopped.wait(.08)
            finally:
                sockpath.unlink(missing_ok=True)

    def _drain(self, db, inbox, state):
        marker = self.path / "loss"
        lost = inbox.execute("SELECT lost FROM stats").fetchone()[0]
        if lost or marker.exists():
            fact = decode("codex", {"type": "gap"}, stream="receiver", channel="receiver")[0]
            fact.update(engine="receiver", reason="transport_loss")
            data = json.dumps([fact])
            with inbox:
                inbox.execute("INSERT INTO inbox(data) VALUES(?)", (data,))
                inbox.execute("UPDATE stats SET size=size+?, lost=lost-?", (len(data), lost))
            marker.unlink(missing_ok=True)
        rows = inbox.execute("SELECT id,data FROM inbox ORDER BY id LIMIT 128").fetchall()
        if not rows:
            return False
        # The queue is acknowledged only after the durable commit. A crash in between
        # is harmless because the inbox ID is also the journal's primary key.
        with db:
            for ordinal, data in rows:
                cur = db.execute("INSERT OR IGNORE INTO facts VALUES(?,?,?)", (ordinal, int(time.time()), data))
                if cur.rowcount:
                    materialize(db, state, json.loads(data))
        with inbox:
            inbox.execute("DELETE FROM inbox WHERE id<=?", (rows[-1][0],))
            inbox.execute("UPDATE stats SET size=max(0,size-?)", (sum(len(row[1]) for row in rows),))
        return True
