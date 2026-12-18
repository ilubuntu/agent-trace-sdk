import copy
import json
import threading
import time

from agent_trace import TraceSDK

from tests.cases import Bus, SDKCase, item


class SDKTests(SDKCase):
    def test_engines_isolate_identical_session_and_tool_ids(self):
        self.feed({"type": "item.started", "thread_id": "s", "item": {
            "type": "command_execution", "id": "call"}}, engine="codex")
        self.feed({"type": "tool_progress", "session_id": "s", "tool_use_id": "call",
                   "tool_name": "Bash"}, engine="claude-code")
        self.feed({"type": "tool.execute.before", "sessionID": "s", "callID": "call",
                   "tool": "bash"}, engine="opencode")
        self.feed({"type": "item.completed", "thread_id": "s", "item": {
            "type": "command_execution", "id": "call", "exit_code": 1}}, engine="codex")

        traces = self.sdk.snapshot()
        self.assertEqual(len(traces), 3)
        self.assertEqual(len({t["session_id"] for t in traces}), 3)
        states = {}
        for i in range(3):
            trace, nodes = self.state(i)
            self.assertEqual(trace["tools"], 1)
            states[trace["engine"]] = nodes[0]["status"]
        self.assertEqual(states, {"codex": "failed", "claude-code": "running", "opencode": "requested"})

    def test_attach_detach_preserve_source_and_observe_before_completion(self):
        bus, original = Bus(), []
        bus.subscribe(original.append)
        active = threading.Event()
        self.sdk.on_change(lambda c: active.set() if c.data.get("name") == "shell" else None)
        detach = self.sdk.attach("codex", bus)
        bus.emit(item("started"))
        self.assertTrue(active.wait(1))
        self.assertEqual(self.state()[1][0]["status"], "running")
        detach()
        detach()
        bus.emit(item("completed", exit_code=0))
        self.sdk.close()
        self.assertEqual(len(original), 2)
        self.assertEqual(len(self.events), 1)

    def test_single_consumer_keeps_content_without_mutating_input(self):
        token = "SYNTHETIC-SECRET"
        source = [dict(item("started", token, command=token), thread_id=token, session_id=token),
                  item("completed", token, exit_code=1, aggregated_output=token)]
        before = copy.deepcopy(source)
        calls = []
        for event in iter(source):
            self.sdk.ingest("codex", event)
            calls.append(event)
        self.sdk.flush()
        self.assertEqual(before, calls)
        self.assertTrue(self.events and all(e.schema_version == "2.0" for e in self.events))
        self.assertEqual(self.state()[1][0]["input"]["command"], token)
        self.assertEqual(self.state()[1][0]["output"]["result"], token)
        self.assertNotIn(token, self.state()[0]["session_id"])

    def test_late_start_and_duplicate_termination(self):
        first = dict(item("started"), timestamp=1700000000000)
        last = dict(item("completed", exit_code=1), timestamp=1700000005000)
        self.feed(last, last, first, first, {"type": "turn.completed"})
        t, nodes = self.state()
        self.assertEqual((len(nodes), t["tools"], t["failures"]), (1, 1, 1))
        self.assertEqual(nodes[0]["status"], "failed")
        self.assertLess(nodes[0]["started_at"], nodes[0]["ended_at"])
        self.assertEqual(t["status"], "succeeded")
        self.assertEqual(len(self.events), 3)

    def test_command_summary_discards_arguments_and_survives_completion(self):
        self.feed(item("started", command="/bin/zsh -lc 'git status --short && pytest SECRET'"),
                  item("completed", exit_code=0), item("started", "unknown", command="SECRET --arg"))
        _, nodes = self.state()
        self.assertEqual(nodes[0]["commands"], {"git status": "查看工作区状态", "pytest": "运行测试"})
        self.assertNotIn("commands", nodes[1])
        self.assertEqual(nodes[1]["target"], "SECRET --arg")

    def test_shell_metadata_from_hooks_and_opencode_parts(self):
        self.feed({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_use_id": "a",
                   "tool_input": {"command": "npm run build --token SECRET"}}, engine="claude-code")
        self.assertEqual(self.state()[1][0]["commands"], {"npm run build": "构建项目"})
        self.feed({"type": "tool_use", "part": {"tool": "bash", "callID": "b",
                   "state": {"input": {"command": "cat SECRET | grep SECRET"}, "status": "completed"}}},
                  {"type": "tool.execute.before", "tool": "bash", "callID": "c",
                   "command_names": ["ls", "SECRET", "git status --token SECRET"]}, engine="opencode")
        self.assertEqual(list(self.state(1)[1][0]["commands"]), ["cat", "grep"])
        self.assertEqual(self.state(1)[1][1]["commands"], {"ls": "列出目录"})
        self.assertEqual(self.state(1)[1][0]["target"], "cat SECRET | grep SECRET")

    def test_curl_mixed_and_missing_evidence(self):
        request = "curl -o /dev/null -w 'http=%{http_code}' https://example.com/SECRET"
        self.feed(item("completed", "a", command=request + "; " + request, exit_code=0,
                       aggregated_output="curl: (28) timeout\nhttp=000\nhttp=200"),
                  item("completed", "b", command="curl https://example.com; echo ok", exit_code=0),
                  item("completed", "c", command=request, exit_code=0, aggregated_output="http=403"),
                  item("completed", "d", command=request + " && " + request, exit_code=0,
                       aggregated_output="http=200"))
        trace, nodes = self.state()
        self.assertEqual(trace["failures"], 2)
        self.assertEqual([[r["status"] for r in x["curl_requests"]] for x in nodes],
                         [["timeout", "succeeded"], ["unknown"], ["failed"], ["unknown", "unknown"]])
        self.assertEqual(nodes[0]["target"], request + "; " + request)

    def test_explicit_retry_independent_repetition_and_tool_failure(self):
        self.feed(item("completed", "a", exit_code=1), dict(item("completed", "b", exit_code=0), retry_of="a"),
                  item("completed", "c", exit_code=0))
        t, nodes = self.state()
        self.assertEqual((t["tools"], t["failures"], t["retries"]), (3, 1, 1))
        self.assertEqual(nodes[1]["retry_of"], nodes[0]["span_id"])

    def test_multiple_threads_scoped_ids_and_late_result(self):
        self.feed({"type": "thread.started", "thread_id": "A"}, {"type": "turn.started"},
                  item("started"), stream="one")
        self.feed({"type": "thread.started", "thread_id": "B"}, {"type": "turn.started"},
                  item("completed", exit_code=0), stream="two")
        self.feed({"type": "turn.started"}, item("completed", exit_code=1), stream="one")
        self.assertEqual(len(self.sdk.snapshot()), 3)
        self.assertEqual(self.state()[0]["failures"], 1)
        self.assertEqual(self.state(1)[0]["failures"], 0)
        self.assertEqual(self.state(2)[0]["tools"], 0)

    def test_usage_order_and_scopes(self):
        self.feed(*[dict(type="thread/tokenUsage/updated", seq=n, tokenUsage={"total": {"inputTokens": n}})
                    for n in [9, 9, 4]], dict(type="turn.completed", usage={"input_tokens": 7, "output_tokens": 0}))
        self.assertEqual(self.state()[0]["usage"], {"session": {"input": 9}, "turn": {"input": 7, "output": 0}})

    def test_unknown_inputs_safe_and_callbacks_isolated(self):
        self.assertFalse(self.sdk.ingest("codex", {}))
        self.sdk.on_event(lambda ev: 1 / 0)
        self.sdk.on_change(lambda change: change.data.clear())
        self.feed({"type": "UNKNOWN_SECRET"}, item("started"))
        self.assertEqual(self.state()[0]["gaps"], ["unknown_event"])
        self.assertEqual(self.sdk.flush()["diagnostics"]["event_failed"], 2)
        self.assertNotIn("UNKNOWN_SECRET", json.dumps([e.to_dict() for e in self.events]))

    def test_no_block_on_slow_listener_and_close(self):
        stalled = threading.Event()
        self.sdk.on_event(lambda ev: stalled.wait(2))
        start = time.monotonic()
        try:
            self.sdk.ingest("codex", item("started"))
            self.assertGreater(self.sdk.close(30)["pending"], 0)
            self.assertLess(time.monotonic() - start, .5)
            self.assertFalse(self.sdk.ingest("codex", item("completed")))
        finally:
            stalled.set()

    def test_retry_export_not_agent(self):
        sent = []
        def exporter(event):
            sent.append(event.event_id)
            if len(sent) == 1:
                raise RuntimeError
        self.sdk.add_exporter(exporter)
        self.feed(item("started"))
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(self.events), 1)

    def test_backpressure(self):
        with TraceSDK("pressure", capacity=1) as sdk:
            end = threading.Event()
            sdk.on_event(lambda ev: end.wait(.5))
            for i in range(80):
                sdk.ingest("codex", item("started", str(i)))
            end.set()
            self.assertTrue(any("overflow" in k for k in sdk.flush()["diagnostics"]))

    def test_output_boundaries_use_only_provider_events(self):
        self.feed({"type": "turn.started"},
                  {"type": "item.started", "item": {"type": "agentMessage", "id": "m"}},
                  {"type": "item.completed", "item": {"type": "agentMessage", "id": "m", "text": "SECRET"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "id": "m2"}})
        trace, nodes = self.state()
        self.assertEqual([s["name"] for s in nodes], ["output", "output"])
        self.assertIsNone(nodes[1]["started_at"])
        self.assertEqual(trace["tools"], 0)
        events = [{"type": "message_start", "message": {"id": "m"}}]
        for i, kind in enumerate(("thinking", "text")):
            events.extend([{"type": "content_block_start", "index": i,
                            "content_block": {"type": kind, "text": "SECRET"}},
                           {"type": "content_block_stop", "index": i}])
        self.feed(*({"type": "stream_event", "event": e} for e in events), engine="claude-code")
        trace, nodes = self.state(1)
        self.assertEqual([s["name"] for s in nodes], ["reasoning", "output"])
        self.assertTrue(all(s["status"] == "finished" for s in nodes))
        self.assertEqual(trace["tools"], 0)
        self.assertNotIn("public_summary", nodes[0])
        self.assertEqual(nodes[1]["public_summary"], "SECRET")

    def test_events_do_not_alias_change_data(self):
        self.sdk.on_event(lambda e: e.attributes.clear())
        self.feed(item("started"), item("completed", exit_code=1))
        self.assertEqual(self.events[-1].attributes["code"], 1)
        self.assertEqual(self.changes[-1].data["exit_code"], 1)
