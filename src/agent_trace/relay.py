"""Fast isolated hook entrypoint. No stdout or decisions, even on failure."""
import json
import os
import sqlite3
import sys
import time

if not __package__:
    # Installed hooks execute this file by absolute path under python -I -S.
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_trace.content import read_policy
from agent_trace.engines import ENGINES
from agent_trace.native import decode

LIMIT = 32 * 1024 * 1024


def notify(directory):
    import socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(b"+", os.path.join(directory, "wake.sock"))
    except OSError:
        pass  # Polling also works for long socket paths and offline receivers.


def enqueue(directory, facts, engine, *, hook=None, policy=None):
    if not facts:
        return
    db = sqlite3.connect(os.path.join(directory, "queue.db"), timeout=.012, isolation_level=None)
    try:
        checkpoint = None
        if hook:
            try:
                extra, checkpoint = ENGINES[engine].supplement(db, hook, policy)
                facts = extra + facts
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                pass  # Reading supplemental timestamps must never suppress a hook.
        data = json.dumps(facts, separators=(",", ":"))
        db.execute("BEGIN IMMEDIATE")
        size = db.execute("SELECT size FROM stats").fetchone()[0]
        if len(data) + size > LIMIT:
            db.execute("UPDATE stats SET lost=lost+1")
        else:
            if checkpoint:
                checkpoint()
            db.execute("INSERT INTO inbox(data) VALUES (?)", (data,))
            db.execute("UPDATE stats SET size=size+?", (len(data),))
        db.execute("INSERT OR REPLACE INTO activity VALUES (?,?)", (engine, int(time.time())))
        db.execute("COMMIT")
    finally:
        db.close()
    notify(directory)


def receive(directory, engine, line):
    try:
        if line is None or len(line) > 1048576:
            raise ValueError
        raw = json.loads(line)
        adapter = ENGINES[engine]
        if isinstance(raw, dict) and not adapter.accepts(directory, raw):
            return
        policy = read_policy(directory)
        facts = decode(engine, raw, channel=adapter.channel, policy=policy)
    except Exception:
        raw = policy = None
        facts = decode(engine, {"type": "invalid_record"}, channel="hook")
        facts[0]["reason"] = "invalid_record"
    try:
        enqueue(directory, facts, engine, hook=raw, policy=policy)
    except Exception:
        # Best-effort marker even if the queue database is busy or absent.
        try:
            os.close(os.open(os.path.join(directory, "loss"), os.O_CREAT | os.O_WRONLY, 0o600))
        except OSError:
            pass


if __name__ == "__main__":
    try:
        os.umask(0o077)
        directory, engine = sys.argv[1:3]
        if ENGINES[engine].channel == "plugin":
            for line in sys.stdin.buffer:
                receive(directory, engine, line)
        else:
            receive(directory, engine, sys.stdin.buffer.read(1048577))
    except Exception:
        pass
