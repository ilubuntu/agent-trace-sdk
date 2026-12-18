import http.client
import io
import json
import shutil
import subprocess
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

from agent_trace import TraceSDK
from agent_trace.cli import main
from agent_trace.content import excerpt
from agent_trace.export import read_export
from agent_trace.install import configure
from agent_trace.storage import Receiver, connect, snapshot
from tests.cases import ProjectCase
from tests.demo import demo, seed


class ExportTests(ProjectCase):
    def test_all_engines_retain_original_arguments(self):
        cases = {
            "opencode": dict(type="tool.execute.before", callID="x", tool="bash",
                             args={"command": "npm run build --token PRIVATE_1"}),
            "codex": dict(type="item.started", item=dict(type="command_execution", id="x",
                          command=["npm", "run", "build", "--token", "PRIVATE_1"])),
            "claude-code": dict(type="assistant", message={"content": [dict(type="tool_use", id="x",
                            name="Bash", input={"command": "npm run build --token PRIVATE_1"})]}),
        }
        with TraceSDK("demo") as sdk:
            for engine, raw in cases.items():
                self.assertTrue(sdk.ingest(engine, raw))
            sdk.flush()
            self.assertEqual(len(sdk.snapshot()), 3)
            for trace in sdk.snapshot():
                data = sdk.export(trace_id=trace["trace_id"])
                self.assertEqual(data["schema_version"], "2.0")
                self.assertEqual(data["turns"], sdk.export(session_id=trace["session_id"])["turns"])
                self.assertIn("--token PRIVATE_1", str(data))
                tool = next(x for x in data["turns"][0]["spans"] if x["kind"] == "tool")
                self.assertIn("npm run build", tool["target"])
                self.assertEqual(tool["input"]["command"], tool["target"])
                self.assertEqual(data["turns"][0]["tools"], 1)
                self.assertIsNone(data["turns"][0]["duration_ms"])

    def test_private_reasoning_is_not_a_summary(self):
        with TraceSDK("demo", content_limits={"reasoning": 4, "output": 6}) as sdk:
            sdk.ingest("codex", dict(type="item.completed", item=dict(id="i", type="reasoning",
                       text="HIDDEN", summary=[{"type": "summary_text", "text": "检查构建结果"}])))
            sdk.ingest("opencode", dict(type="reasoning", part={"type": "reasoning", "text": "HIDDEN"}))
            sdk.ingest("claude-code", dict(type="assistant", message={"id": "m", "content": [
                {"type": "thinking", "thinking": "HIDDEN"}, {"type": "redacted_thinking", "data": "HIDDEN"},
                {"type": "text", "text": "Hello world"}]}))
            sdk.flush()
            serialized = [str(sdk.export(trace_id=t["trace_id"])) for t in sdk.snapshot()]
            self.assertNotIn("HIDDEN", str(serialized))
            self.assertIn("检查构…", serialized[0])
            self.assertNotIn("summary", serialized[1])
            self.assertIn("Hello…", serialized[2])

    def test_plain_text_retains_paths_flags_urls_and_repeated_spaces(self):
        path = "/Users/demo/projects/example/src/module/long-filename.py"
        for value in (path, f"<path>{path}</path>", "pwd && ls -la", "curl https://example.com/a?x=1",
                      "echo 'a  b'", "git log --oneline --max-count=5"):
            self.assertEqual(excerpt(value, 1000), value)
            self.assertEqual(excerpt(value, 5), value[:4] + "…")
        with self.assertRaises(ValueError):
            TraceSDK("test", content_limits={"reasoning": 0})

    def test_cli_export_and_file_safety(self):
        seed(self.path)
        with Receiver(self.path), closing(connect(self.path)) as db:
            trace = snapshot(db)["traces"][0]
            for scope in ("trace", "session"):
                key = trace[scope + "_id"]
                output = self.project / (scope + ".json")
                args = ["export", "--project", str(self.project), "--" + scope, key, "-o", str(output)]
                self.assertEqual(main(args), 0)
                data = json.loads(output.read_text())
                self.assertEqual(data, read_export(db, scope, key))
                self.assertEqual(len(data["turns"]), 1 if scope == "trace" else 2)
                self.assertNotIn("PRIVATE_THOUGHT", output.read_text())
                self.assertEqual(output.stat().st_mode & 0o077, 0)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(main(args), 1)
            self.assertEqual(data["turns"][0]["usage"]["turn"]["input"], 0)
            self.assertEqual(data["turns"][1]["duration_ms"], 5330)

    def test_documented_example_is_a_complete_export(self):
        # Project name participates in the deterministic session and span IDs.
        self.path = self.path.parent / "demo"
        seed(self.path)
        root = Path(__file__).resolve().parents[1]
        self.assertIn("](examples/trace.json)", (root / "README.md").read_text())
        example = (root / "examples/trace.json").read_text()
        with Receiver(self.path), closing(connect(self.path)) as db:
            trace = snapshot(db)["traces"][0]
            self.assertEqual(json.loads(example), read_export(db, "trace", trace["trace_id"]))

    def test_retries_and_safe_failure_summary(self):
        with TraceSDK("demo") as sdk:
            for attempt in (1, 2):
                sdk.ingest("codex", dict(hook_event_name="PreModelRequest", request_id="req",
                                          attempt_number=attempt))
                sdk.ingest("codex", dict(hook_event_name="PostModelRequest", request_id="req",
                                          attempt_number=attempt, status="failed", error="model offline token=PRIVATE"))
            sdk.ingest("codex", dict(type="turn.failed", error={"message": "timeout api_key=PRIVATE"}))
            sdk.flush()
            turn = sdk.export(trace_id=sdk.snapshot()[0]["trace_id"])["turns"][0]
            attempts = [s for s in turn["spans"] if s["kind"] == "model"]
            self.assertEqual(attempts[1]["retry_of"], attempts[0]["span_id"])
            self.assertEqual(turn["retries"], 1)
            self.assertIn("timeout", turn["error"])
            self.assertIn("model offline", attempts[0]["error"])
            self.assertIn("api_key=PRIVATE", turn["error"])

    def test_hook_config_and_queue(self):
        configure(self.project, "claude-code")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["capture", "--project", str(self.project), "--command", "12"]), 0)
        self.hook(dict(hook_event_name="PreToolUse", tool_name="Read", tool_use_id="x",
                       tool_input={"file_path": "src/example-file.py", "body": "PRIVATE"}))
        self.hook(dict(hook_event_name="PostToolUseFailure", tool_name="Read", tool_use_id="x",
                       error="no file password=example"))
        with closing(connect(self.path, "queue.db")) as db:
            queued = str(db.execute("select data from inbox").fetchall())
            self.assertNotIn("PRIVATE", queued)
            self.assertIn("src/example", queued)
            self.assertIn("no file password=example", queued)

    @unittest.skipUnless(shutil.which("node"), "node required")
    def test_opencode_plugin_content(self):
        configure(self.project, "opencode")
        subprocess.run(["node", "--input-type=module", "-e", """
            import {AgentTrace} from './.opencode/plugins/agent-trace.js'
            const plugin = await AgentTrace()
            await plugin['tool.execute.before']({tool:'bash',callID:'test',sessionID:'s'},
                {args:{command:'npm run build --token example'}})
            await plugin.event({event:{type:'message.part.updated',properties:{
                part:{type:'reasoning',sessionID:'s',id:'r',text:'PRIVATE',summary:'check build',time:{end:42}}}}})
            await plugin.event({event:{type:'message.part.updated',properties:{
                part:{type:'reasoning',sessionID:'s',id:'r2',time:{end:51},
                  summary:[{type:'summary_text',text:'check tests'},{type:'other',text:'PRIVATE'}]}}}})
            await new Promise(resolve=>setTimeout(resolve,180))
        """], check=True, cwd=self.project, timeout=5)
        with closing(connect(self.path, "queue.db")) as db:
            queue = str(db.execute("select data from inbox").fetchall())
            self.assertIn("check build", queue)
            self.assertIn("check tests", queue)
            self.assertIn("npm run build --token example", queue)
            self.assertNotIn("PRIVATE", queue)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        fixture = demo()
        try:
            self.viewer, self.model, self.trace = fixture.__enter__()
        except PermissionError:
            self.skipTest("loopback unavailable")
        self.addCleanup(fixture.__exit__, None, None, None)
        self.url = f"http://127.0.0.1:{self.model.server_port}/v1"
        self.key = "demo-private-key"
        self.config = dict(base_url=self.url, api_key=self.key, model="fixture")
        self.scope = dict(scope="trace", id=self.trace["trace_id"])

    def request(self, action, values=None, expected=200, origin=None):
        with closing(http.client.HTTPConnection(self.viewer.host, timeout=5)) as conn:
            path = "/v1/projects/demo/"
            if action.startswith("export/"):
                conn.request("GET", path + action)
            else:
                conn.request("POST", path + "analysis/" + action, json.dumps(values or {}),
                             {"Origin": origin or self.viewer.origin, "Content-Type": "application/json"})
            response = conn.getresponse()
            payload = response.read()
            self.assertNotIn(self.key.encode(), payload)
            self.assertEqual(response.status, expected, payload[:200])
            return json.loads(payload)

    def test_manual_only_exact_preview_one_use_and_scopes(self):
        self.request("save", self.config)
        self.assertEqual(self.viewer.analysis.file.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.request("settings")["configured"])
        trace = self.request("export/trace/" + self.trace["trace_id"])
        session = self.request("export/session/" + self.trace["session_id"])
        self.assertEqual(len(session["turns"]), 2)
        tool = next(x for x in trace["turns"][0]["spans"] if x["kind"] == "tool")
        for i, scope in enumerate((dict(scope="tool", id=tool["span_id"]), self.scope,
                                   dict(scope="session", id=self.trace["session_id"]))):
            preview = self.request("preview", scope)
            self.assertEqual(len(self.model.records), i)
            data = json.loads(preview["payload"])
            if i == 0:
                self.assertEqual(data["span"], tool)
                self.assertNotIn("turns", data)
            else:
                self.assertEqual(data, trace if i == 1 else session)
            confirm = dict(scope, confirmed=True, token=preview["token"])
            self.assertEqual(self.request("analyze", confirm)["confidence"], "高")
            self.request("analyze", confirm, 400)
            path, auth, body = self.model.records[-1]
            self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer " + self.key))
            self.assertEqual(body["messages"][1]["content"], preview["payload"])
        self.request("test")
        self.assertEqual(len(self.model.records), 4)
        self.assertNotIn("npm", repr(self.model.records[-1]))
        self.request("save", {"clear": True})
        self.assertFalse(self.viewer.analysis.file.exists())

    def test_no_automatic_upload_on_stale_or_invalid_requests(self):
        self.request("save", self.config, 403, origin="http://other.test")
        self.request("save", dict(self.config, base_url="http://outside.example"), 400)
        self.request("save", self.config)
        self.request("save", dict(self.config, base_url=self.url + "/other", api_key=""), 400)
        self.request("analyze", self.scope, 400)
        token = self.request("preview", self.scope)["token"]
        self.request("save", dict(self.config, model="other", api_key=""))
        self.request("analyze", dict(self.scope, confirmed=True, token=token), 400)
        token = self.request("preview", self.scope)["token"]
        with closing(connect(self.viewer.path)) as db, db:
            db.execute("UPDATE traces SET data=json_set(data,'$.status','changed')")
        self.request("analyze", dict(self.scope, confirmed=True, token=token), 400)
        self.assertEqual(self.model.records, [])
        self.model.reply = "echo " + self.key
        self.request("test", expected=400)
