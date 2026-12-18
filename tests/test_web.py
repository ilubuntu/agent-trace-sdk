import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_trace.relay import receive
from agent_trace.storage import Receiver
from agent_trace.web import Viewer


class WebTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "isolated"
        rx = Receiver(self.path)
        rx.__enter__()
        self.addCleanup(rx.__exit__)
        try:
            self.server = Viewer(self.path)
        except PermissionError:
            self.skipTest("loopback unavailable")
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.api = "/v1/projects/isolated/"

    def call(self, path, method="GET", body=None, **headers):
        c = http.client.HTTPConnection(self.server.host, timeout=3)
        self.addCleanup(c.close)
        c.request(method, path, body, headers)
        return c.getresponse()

    def test_direct_read_without_pairing(self):
        page = self.call("/")
        self.assertEqual(page.status, 200)
        self.assertIsNone(page.getheader("Set-Cookie"))
        index = page.read()
        self.assertNotIn(b'/pair', index)
        # API credentials have a password field, but reading traces still needs no sign-in.
        self.assertEqual(index.count(b'type="password"'), 1)
        self.assertIn(b'id="apiKey" type="password"', index)
        traces = self.call(self.api + "traces")
        self.assertEqual(traces.status, 200)
        self.assertIsNone(traces.getheader("Set-Cookie"))
        self.assertEqual(json.load(traces)["traces"], [])
        self.assertIn(self.call("/pair", "POST", "unused").status, (404, 405, 501))

    def test_local_project_access(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.call(self.api + "traces", Host="elsewhere").status, 403)
        self.assertEqual(self.call(self.api + "traces", Origin="http://untrusted.test").status, 403)
        self.assertEqual(self.call(self.api + "events", **{"Sec-Fetch-Site": "cross-site"}).status, 403)
        self.assertEqual(self.call("/v1/projects/other/traces").status, 404)
        self.assertEqual(self.call(self.api + "traces", Origin=self.server.origin).status, 200)

    def test_delete_requires_same_origin_exact_versions_and_finished_turns(self):
        def emit(event, turn):
            receive(str(self.path), "codex", json.dumps({
                "hook_event_name": event, "session_id": "same", "turn_id": turn}).encode())

        def turns(count, finished):
            for _ in range(100):
                data = json.load(self.call(self.api + "traces"))
                if len(data["traces"]) == count and sum(
                        t["status"] == "finished" for t in data["traces"]) == finished:
                    return data["traces"]
                time.sleep(.02)
            self.fail("missing test turns")

        emit("UserPromptSubmit", "one")
        emit("Stop", "one")
        emit("UserPromptSubmit", "two")
        active, done = turns(2, 1)
        by_session = self.api + "sessions/" + done["session_id"]
        by_turn = self.api + "traces/" + done["trace_id"]
        headers = {"Content-Type": "application/json", "Origin": self.server.origin}
        body = json.dumps({done["trace_id"]: done["version"]})
        self.assertEqual(self.call(by_turn, "DELETE", body).status, 403)
        self.assertEqual(self.call(by_turn, "DELETE", body, **dict(headers, Origin="http://example.com")).status, 403)
        self.assertEqual(self.call(by_turn, "DELETE", body, **dict(headers, Host="bad")).status, 403)
        self.assertEqual(self.call(by_turn, "DELETE", "{}", **headers).status, 400)
        self.assertEqual(self.call(by_session, "DELETE", body, **headers).status, 409)
        emit("Stop", "two")
        turns(2, 2)
        self.assertEqual(self.call(by_session, "DELETE", body, **headers).status, 409)
        start = json.load(self.call(self.api + "traces"))["cursor"]
        stream = self.call(self.api + "events?after=" + str(start))
        self.assertEqual(json.load(self.call(by_turn, "DELETE", body, **headers))["deleted"], [done["trace_id"]])
        for _ in range(10):
            if stream.readline().strip() == b"event: trace.deleted":
                break
        else:
            self.fail("missing deletion event")
        stream.close()
        self.assertEqual(self.call("/v1/traces/" + done["trace_id"] + "/snapshot").status, 404)
        self.assertEqual(self.call("/v1/spans/" + done["root_span_id"]).status, 404)
        remaining, = turns(1, 1)
        self.assertEqual(remaining["trace_id"], active["trace_id"])
        body = json.dumps({remaining["trace_id"]: remaining["version"]})
        self.assertEqual(self.call(by_session, "DELETE", body, **headers).status, 200)
        turns(0, 0)

    def test_stream_reconnect_and_result(self):
        def emit(t):
            receive(str(self.path), "codex", json.dumps(dict(
                type="item." + t, item={"id": "tool", "type": "command_execution",
                                        "status": "completed" if t == "completed" else "in_progress"})).encode())

        def wait_span(response, status):
            seq = 0
            for _ in range(100):
                line = response.readline().decode()
                if line.startswith("id: "):
                    seq = int(line.split(": ")[1])
                if line.startswith("data: "):
                    item = json.loads(line[6:])
                    if item.get("name") == "shell" and item["status"] == status:
                        return seq, item
            self.fail("no matching event")

        before = self.call(self.api + "events?after=0")
        emit("started")
        seq, first = wait_span(before, "running")
        before.close()
        emit("completed")
        after = self.call("/v1/traces/" + first["trace_id"] + "/events?after=0",
                          **{"Last-Event-ID": str(seq)})
        last, final = wait_span(after, "succeeded")
        self.assertGreater(last, seq)
        self.assertEqual(first["span_id"], final["span_id"])
        self.assertEqual(final["version"], 2)
        state = json.load(self.call("/v1/traces/" + first["trace_id"] + "/snapshot"))
        self.assertEqual(state["cursor"], last)
        self.assertEqual(len(state["spans"]), 2)
        self.assertEqual(json.load(self.call("/v1/spans/" + final["span_id"])), final)
        after.close()
        reset = self.call(self.api + "events?after=99999")
        self.assertEqual(reset.readline().strip(), b"event: stream.reset")
        reset.close()
