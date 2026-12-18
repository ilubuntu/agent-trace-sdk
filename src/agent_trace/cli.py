"""The CLI configures observers and reads their results. Never starts an agent."""
import argparse
import errno
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from .content import DEFAULTS, read_policy, save_policy
from .export import read_export
from .install import configure, doctor
from .engines import AGENTS
from .storage import Receiver, connect, cursor, storage_path, updates


def tail(path, receiver, args):
    with closing(connect(path)) as db:
        after = args.after
        if after is None:
            after = max(0, cursor(db) - 50)
        while True:
            receiver.check()
            rows = updates(db, after, args.trace)
            for after, kind, payload in rows:
                event = json.loads(payload)
                if args.json:
                    print(json.dumps(dict(id=after, type=kind, data=event)), flush=True)
                elif kind != "trace.upsert":
                    detail = event.get("reason") or event.get("status") or event.get("counts")
                    print(after, event["trace_id"], event.get("name", kind),
                          event.get("span_id", ""), detail, flush=True)
            if not rows:
                if not args.follow:
                    return
                time.sleep(.05)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-trace")
    subs = parser.add_subparsers(dest="action", required=True)
    for name in ("init", "uninstall", "doctor", "live", "tail", "export", "capture"):
        sub = subs.add_parser(name)
        sub.add_argument("--project", type=Path, default=Path.cwd())
        if name in ("init", "uninstall", "doctor"):
            sub.add_argument("--agent", choices=AGENTS, required=True)
            if name != "doctor":
                sub.add_argument("--dry-run", action="store_true")
        if name == "capture":
            sub.add_argument("--mode", choices=("metadata", "content"))
            for key in DEFAULTS:
                sub.add_argument("--" + key, type=int)
        if name == "export":
            group = sub.add_mutually_exclusive_group(required=True)
            group.add_argument("--trace")
            group.add_argument("--session")
            sub.add_argument("-o", "--output", type=Path, help="new JSON file (default stdout)")
        if name == "tail":
            sub.add_argument("--follow", action="store_true")
            sub.add_argument("--trace")
            sub.add_argument("--json", action="store_true")
            sub.add_argument("--after", type=int)
        if name == "live":
            sub.add_argument("--port", type=int, default=60628,
                             help="local viewer port (default: %(default)s, 0 for an available port)")
    args = parser.parse_args(argv)
    if args.action == "live" and not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    project = args.project.resolve()
    if not project.is_dir():
        parser.error("project directory does not exist")
    path = storage_path(project)
    previous_mask = os.umask(0o077)
    try:
        if args.action == "capture":
            policy = read_policy(path)
            changes = {k: getattr(args, k) for k in DEFAULTS if getattr(args, k) is not None}
            if args.mode:
                result = save_policy(path, args.mode, {**(policy or {}), **changes})
            elif changes:
                raise ValueError("specify --mode content to set lengths")
            else:
                result = dict(mode="content" if policy else "metadata", limits=policy or DEFAULTS)
            print(json.dumps(result))
        elif args.action in ("init", "uninstall"):
            result = configure(project, args.agent, uninstall=args.action == "uninstall", dry_run=args.dry_run)
            print(json.dumps(result))
        elif args.action == "doctor":
            print(json.dumps(doctor(project, args.agent)))
        else:
            with Receiver(path) as receiver:
                if args.action == "export":
                    with closing(connect(path)) as db:
                        try:
                            data = read_export(db, "trace" if args.trace else "session", args.trace or args.session)
                        except LookupError as exc:
                            raise ValueError(str(exc)) from exc
                    text = json.dumps(data, ensure_ascii=False, indent=2)
                    if args.output:
                        with args.output.open("x", encoding="utf-8") as file:
                            print(text, file=file)
                    else:
                        print(text)
                elif args.action == "tail":
                    tail(path, receiver, args)
                else:
                    from .web import Viewer
                    try:
                        viewer = Viewer(path, args.port)
                    except OSError as error:
                        if error.errno != errno.EADDRINUSE:
                            raise
                        raise RuntimeError(f"127.0.0.1:{args.port} is already in use. "
                                           "Stop the existing viewer or choose another --port.") from error
                    with viewer as server:
                        print(f"Agent Trace   {server.origin}/", flush=True)
                        server.timeout = .5
                        while True:
                            receiver.check()
                            server.handle_request()
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
        print(f"agent-trace: {error}", file=sys.stderr)
        return 1
    finally:
        os.umask(previous_mask)
    return 0
