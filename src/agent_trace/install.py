"""Conservative project-only hook editing. Never execute project-supplied commands."""
import hashlib
import json
import os
import shlex
import shutil
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from .curlmeta import PUBLIC_HOSTS, SIGNAL
from .native import COMMANDS
from .storage import connect, initialize, storage_path

CONFIG = {"claude-code": ".claude/settings.local.json", "codex": ".codex/hooks.json",
          "opencode": ".opencode/plugins/agent-trace.js"}
COMMON = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
          "PostToolUse", "SubagentStart", "SubagentStop", "Stop"]
HOOKS = {"claude-code": COMMON + ["PostToolUseFailure"],
         "codex": COMMON + ["Interrupt", "PreModelRequest", "PostModelRequest"]}


def _file(project, agent):
    path = project
    for part in Path(CONFIG[agent]).parts:
        path /= part
        if path.is_symlink():
            raise ValueError("will not edit symlinked configuration")
    return path


def _save(path, text):
    path.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(text.encode())
    try:
        if path.exists():
            os.chmod(tmp.name, path.stat().st_mode & 0o777)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _json(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _parse(text):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate fields in existing configuration")
        return data
    data = json.loads(text, object_pairs_hook=unique)
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError("invalid project configuration")
    return data


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _plugin(command):
    template = Path(__file__).with_name("plugin.mjs").read_text()
    for name, value in (("COMMANDS", list(COMMANDS)), ("PUBLIC_HOSTS", PUBLIC_HOSTS),
                        ("SIGNAL", SIGNAL), ("RELAY", command)):
        template = template.replace(f"__{name}__", json.dumps(value))
    return template


def _owned(agent, text, meta):
    if agent == "opencode":
        return _hash(text) == meta["sha"]
    hooks = _parse(text).get("hooks", {})
    return all(isinstance(hooks.get(t), list) and hooks[t].count(meta["entry"]) == 1
               for t in meta["events"])


def configure(project: Path, agent: str, *, uninstall=False, dry_run=False) -> dict:
    target = _file(project, agent)
    directory = storage_path(project)
    manifest = directory / (agent + ".json")
    existing = target.exists()
    text = target.read_text() if existing else "{}"
    command = [sys.executable, "-I", "-B", "-S", str(Path(__file__).with_name("relay.py")),
               str(directory), agent]
    meta = json.loads(manifest.read_text()) if manifest.exists() else None
    result = {"agent": agent, "file": CONFIG[agent], "dry_run": dry_run,
              "capture": "metadata", "events": HOOKS.get(agent, ["plugin"])}
    if meta:
        if not existing or not _owned(agent, text, meta):
            raise ValueError("managed configuration has changed; no files modified")
        if uninstall:
            state = "uninstall"
            new = None
        else:
            if meta["command"] != command:
                raise ValueError("interpreter has changed; uninstall before reinstalling")
            if agent != "opencode":
                return dict(result, state="installed")
            new = _plugin(command)
            if text == new:
                return dict(result, state="installed")
            state = "update"
            meta["sha"] = _hash(new)
        if uninstall and agent != "opencode":
            config = _parse(text)
            hooks = config["hooks"]
            for key in meta["events"]:
                hooks[key].remove(meta["entry"])
                if not hooks[key] and key not in meta["keys"]:
                    del hooks[key]
            if not hooks and not meta["had_hooks"]:
                del config["hooks"]
            if config or meta["existing"]:
                new = _json(config)
    elif uninstall:
        return dict(result, state="absent")
    else:
        state = "install"
        meta = dict(command=command, existing=existing)
        if agent == "opencode":
            if existing:
                raise ValueError("plugin already exists and is unmanaged")
            new = _plugin(command)
            meta["sha"] = _hash(new)
        else:
            config = _parse(text)
            entry = {"hooks": [{"type": "command", "command": shlex.join(command), "timeout": 1}]}
            meta.update(entry=entry, events=HOOKS[agent], had_hooks="hooks" in config,
                        keys=list(config.get("hooks", {})))
            hooks = config.setdefault("hooks", {})
            for key in HOOKS[agent]:
                group = hooks.setdefault(key, [])
                if not isinstance(group, list) or entry in group:
                    raise ValueError("conflicting project hook configuration")
                group.append(entry)
            new = _json(config)
    if not dry_run:
        initialize(directory)
        if target.exists() != existing or (existing and target.read_text() != text):
            raise ValueError("concurrent configuration edit detected")
        if new is None:
            target.unlink()
        else:
            _save(target, new)
        if uninstall:
            manifest.unlink()
        else:
            _save(manifest, _json(meta))
            with closing(connect(directory, "queue.db")) as db, db:
                db.execute("DELETE FROM activity WHERE engine=?", (agent,))
    return dict(result, state=state)


def doctor(project: Path, agent: str) -> dict:
    path = _file(project, agent)
    directory = storage_path(project)
    manifest = directory / (agent + ".json")
    configured = False
    if manifest.exists() and path.exists():
        meta = json.loads(manifest.read_text())
        configured = _owned(agent, path.read_text(), meta)
    seen = None
    if (directory / "queue.db").exists():
        with closing(connect(directory, "queue.db")) as db:
            seen = db.execute("SELECT seen FROM activity WHERE engine=?", (agent,)).fetchone()
    executable = shutil.which("claude" if agent == "claude-code" else agent)
    version = None
    if executable:
        binary = Path(executable).resolve()
        expected = {"claude-code": "@anthropic-ai/claude-code", "opencode": "opencode-ai", "codex": "@openai/codex"}
        for folder in list(binary.parents)[:2]:
            package = folder / "package.json"
            if not package.is_file() or package.stat().st_size > 262144:
                continue
            try:
                info = json.loads(package.read_text())
                if isinstance(info, dict) and info.get("name") == expected[agent]:
                    version = info.get("version")
                    break
            except (ValueError, OSError):
                continue
    return dict(agent=agent, executable=bool(executable), version=version,
                configured=configured, last_event_unix=seen[0] if seen else None,
                host="events_observed" if configured and seen else "unverified",
                hint=("Review project trust and /hooks in Codex. Start a fresh session."
                      if agent == "codex" else "Verify project trust and plugin settings. Start a fresh session."))
