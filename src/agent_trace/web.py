"""Loopback viewer for a single project."""
import json
import secrets
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .analysis import Analysis, AnalysisError
from .content import read_policy
from .export import read_export
from .storage import connect, delete_records, snapshot, updates


class Viewer(ThreadingHTTPServer):
    # Restart immediately after closing a stream, without sharing a live listener.
    allow_reuse_address = True
    allow_reuse_port = False

    def __init__(self, directory, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.path = directory
        self.analysis = Analysis(directory)
        self.host = "127.0.0.1:" + str(self.server_port)
        self.origin = "http://" + self.host
        self.html = Path(__file__).with_name("index.html").read_text()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            # Closing a tab can cancel either an SSE response or an idle HTTP connection.
            self.close_connection = True

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def _local(self):
        return (self.headers.get("Host") == self.server.host and
                self.headers.get("Origin", self.server.origin) == self.server.origin and
                self.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none"))

    def _headers(self, code, mime, size=None):
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                         "style-src 'unsafe-inline'; script-src 'nonce-" + self.nonce + "'")
        if size is not None:
            self.send_header("Content-Length", str(size))

    def _reply(self, code, body=None, *, html=False):
        b = (body if html else json.dumps(body)).encode()
        self._headers(code, "text/html" if html else "application/json", len(b))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        self.nonce = secrets.token_hex(16)
        self.close_connection = True
        prefix = f"/v1/projects/{self.server.path.name}/analysis/"
        action = self.path.removeprefix(prefix)
        if self.path == action or action not in ("settings", "save", "test", "preview", "analyze"):
            return self._reply(404)
        if not self._local() or self.headers.get("Origin") != self.server.origin:
            return self._reply(403)
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            return self._reply(400)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                return self._reply(400)
            values = json.loads(self.rfile.read(size))
            if not isinstance(values, dict):
                return self._reply(400)
            analysis = self.server.analysis
            if action in ("settings", "save"):
                result = analysis.settings(values if action == "save" else None)
            else:
                with closing(connect(self.server.path)) as db:
                    result = analysis.run(db, action, values)
            self._reply(200, result)
        except AnalysisError as exc:
            self._reply(400, {"error": str(exc)})
        except (ValueError, TypeError, OSError, RecursionError, sqlite3.Error, LookupError, StopIteration):
            self._reply(400, {"error": "无法读取配置或所选记录，请刷新后重试"})

    def do_DELETE(self):
        self.nonce = secrets.token_hex(16)
        self.close_connection = True
        if not self._local() or self.headers.get("Origin") != self.server.origin:
            return self._reply(403)
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            return self._reply(400)
        parts = urlsplit(self.path).path.split("/")
        if (len(parts) != 6 or parts[:4] != ["", "v1", "projects", self.server.path.name]
                or parts[4] not in ("traces", "sessions") or not parts[5]):
            return self._reply(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1048576:
                return self._reply(400)
            expected = json.loads(self.rfile.read(size))
            if not isinstance(expected, dict) or not expected or not all(type(v) is int for v in expected.values()):
                return self._reply(400)
            with closing(connect(self.server.path)) as db:
                code, result = delete_records(db, parts[4], parts[5], expected)
            self._reply(code, result)
        except (ValueError, RecursionError):
            self._reply(400)
        except sqlite3.Error:
            self._reply(503, {"error": "storage"})

    def do_GET(self):
        self.nonce = secrets.token_hex(16)
        if not self._local():
            return self._reply(403)
        url = urlsplit(self.path)
        if url.path == "/":
            html = self.server.html.replace("__NONCE__", self.nonce).replace("__PROJECT__", self.server.path.name)
            mode = "已启用内容摘要" if read_policy(self.server.path) else "仅采集元数据"
            return self._reply(200, html.replace("__CAPTURE__", mode), html=True)
        try:
            _, version, collection, key, *rest = url.path.split("/")
            if version != "v1" or not key:
                return self._reply(404)
            params = parse_qs(url.query)
            with closing(connect(self.server.path)) as db:
                if collection == "projects" and key == self.server.path.name:
                    if len(rest) == 3 and rest[0] == "export":
                        try:
                            data = read_export(db, rest[1], rest[2])
                        except LookupError:
                            return self._reply(404)
                        body = json.dumps(data, ensure_ascii=False, indent=2).encode()
                        self._headers(200, "application/json", len(body))
                        self.send_header("Content-Disposition", f'attachment; filename="{rest[1]}.json"')
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if rest == ["traces"]:
                        limit = min(200, max(1, int(params.get("limit", [100])[0])))
                        before = int(params["before"][0]) if "before" in params else None
                        return self._reply(200, snapshot(db, limit=limit, before=before))
                    tid = None
                elif collection == "traces":
                    if rest == ["snapshot"]:
                        state = snapshot(db, key)
                        return self._reply(200 if state else 404, state)
                    tid = key
                elif collection == "spans" and not rest:
                    row = db.execute("SELECT data FROM spans WHERE sid=?", (key,)).fetchone()
                    return self._reply(200 if row else 404, json.loads(row[0]) if row else None)
                else:
                    return self._reply(404)
                if rest == ["events"]:
                    after = int(self.headers.get("Last-Event-ID") or params.get("after", [0])[0])
                    return self._stream(db, tid, after)
            self._reply(404)
        except (ValueError, OverflowError):
            self._reply(400)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _stream(self, db, tid, after):
        bounds = db.execute("SELECT min(id),max(id) FROM changes").fetchone()
        self._headers(200, "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if after and (after > (bounds[1] or 0) or after < (bounds[0] or 0) - 1):
            self.wfile.write(b"event: stream.reset\ndata: {}\n\n")
            return
        beat = 0
        while True:
            rows = updates(db, after, tid)
            if rows:
                s = "".join(f"id: {i}\nevent: {kind}\ndata: {data}\n\n" for i, kind, data in rows)
                self.wfile.write(s.encode())
                after = rows[-1][0]
                continue
            if time.monotonic() - beat > 5:
                self.wfile.write(b": keep-alive\n\n")
                beat = time.monotonic()
            time.sleep(.05)
