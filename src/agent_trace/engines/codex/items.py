"""Read only new structured items of the Codex turn that invoked a project hook."""
import json
import os
import re
import stat
import time
from pathlib import Path

from ...facts import digest
from ...native import decode


MAX_BYTES = 1024 * 1024
HOOKS = {"UserPromptSubmit", "PreModelRequest", "PostModelRequest", "PostToolUse", "Stop", "Interrupt"}


def _open(raw):
    session, path = raw["session_id"], Path(raw["transcript_path"])
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    if not path.is_absolute() or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session):
        return None
    if not path.name.startswith("rollout-") or not path.name.endswith("-" + session + ".jsonl"):
        return None
    if not re.fullmatch(r"\d{4}/\d{2}/\d{2}", path.parent.resolve().relative_to(root.resolve()).as_posix()):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


def collect(db, raw, policy=None):
    """Unavailable or ephemeral transcripts leave the ordinary hook intact."""
    event = raw.get("hook_event_name")
    if event not in HOOKS or not all(isinstance(raw.get(k), str) and raw[k]
                                     for k in ("session_id", "turn_id", "transcript_path")):
        return [], None
    file = _open(raw)
    if file is None:
        return [], None
    with file:
        info = os.fstat(file.fileno())
        key = digest(raw["session_id"], raw["turn_id"], info.st_dev, info.st_ino)
        db.execute("CREATE TABLE IF NOT EXISTS codex_offsets(key TEXT PRIMARY KEY,pos INTEGER,seen INTEGER)")
        row = db.execute("SELECT pos FROM codex_offsets WHERE key=?", (key,)).fetchone()
        # Start at EOF. Never backfill earlier conversations, even on session resume.
        if row is None or info.st_size < row[0]:
            return [], (key, info.st_size)
        offset = row[0]
        start = max(offset, info.st_size - MAX_BYTES)
        file.seek(start)
        skipped = start > offset
        content = file.read(MAX_BYTES)
    end = content.rfind(b"\n") + 1
    position = start + end
    facts = []
    if skipped:
        gap = decode("codex", dict(type="error", session_id=raw["session_id"],
                                   turn_id=raw["turn_id"]), channel="transcript")[0]
        facts.append(dict(gap, reason="codex_item_limit"))
    for line in content[:end].splitlines()[int(skipped):]:
        if b'"item_completed"' not in line:
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "item_completed":
                continue
            if payload.get("thread_id") != raw["session_id"] or payload.get("turn_id") != raw["turn_id"]:
                continue
            facts.extend(decode("codex", record, channel="transcript", policy=policy))
        except (ValueError, TypeError, RecursionError):
            continue
    return facts, (key, position)


def checkpoint(db, cursor):
    key, position = cursor
    now = int(time.time())
    db.execute("DELETE FROM codex_offsets WHERE seen < ?", (now - 86400,))
    db.execute("INSERT INTO codex_offsets VALUES(?,?,?) ON CONFLICT(key) DO UPDATE "
               "SET pos=max(pos,excluded.pos),seen=excluded.seen", (key, position, now))
