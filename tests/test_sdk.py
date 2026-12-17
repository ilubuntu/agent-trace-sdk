import copy
import json
import threading
import time
import unittest

from agent_trace import TraceSDK


class Bus:
    def __init__(self):
        self.listeners = []

    def subscribe(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    def emit(self, event):
        for callback in self.listeners[:]:
            callback(event)


def item(stage, call="x", **extra):
    return {"type": "item." + stage, "item": {"type": "command_execution", "id": call, **extra}}


class SDKTests(unittest.TestCase):
    def setUp(self):
        self.sdk = TraceSDK("test")
        self.addCleanup(self.sdk.close)
        self.events = []
        self.changes = []
        self.sdk.on_event(self.events.append)
        self.sdk.on_change(self.changes.append)

    def feed(self, *events, engine="codex", stream="default"):
        for event in events:
            self.assertTrue(self.sdk.ingest(engine, event, stream=stream))
        report = self.sdk.flush()
        self.assertEqual(report["pending"], 0)
        self.assertNotIn("decode_failed", report["diagnostics"])

    def state(self, index=0):
        tid = self.sdk.snapshot()[index]["trace_id"]
        s = self.sdk.snapshot(tid)
        return s["trace"], [x for x in s["spans"] if x["parent_span_id"]]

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

    def test_single_consumer_does_not_mutate_or_capture_content(self):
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
        self.assertNotIn(token, repr((self.events, self.changes, self.state())))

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
        self.assertNotIn("SECRET", repr((self.events, self.changes, self.state())))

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
        self.assertNotIn("SECRET", repr((self.events, self.changes, self.state(1))))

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
        self.assertNotIn("SECRET", repr((nodes, self.events)))

    def test_requested_denied_and_result_only(self):
        self.feed({"hook_event_name": "PreToolUse", "tool_use_id": "t", "tool_name": "Bash"},
                  {"hook_event_name": "PermissionRequest", "tool_use_id": "t"},
                  {"hook_event_name": "PermissionDenied", "tool_use_id": "t"},
                  {"hook_event_name": "PostToolUseFailure", "tool_use_id": "t2"},
                  engine="claude-code")
        _, nodes = self.state()
        self.assertEqual([n["status"] for n in nodes], ["rejected", "failed"])
        self.assertTrue(all(n["started_at"] is None for n in nodes))
        self.assertIsNone(nodes[1]["requested_at"])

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

    def test_hook_subagents_are_parallel(self):
        for n in ("one", "two"):
            self.feed(dict(hook_event_name="SubagentStart", agent_id=n),
                      dict(hook_event_name="PreToolUse", tool_use_id=n, agent_id=n),
                      dict(hook_event_name="SubagentStop", agent_id=n), engine="claude-code")
        t, nodes = self.state()
        self.assertEqual(t["tools"], 2)
        self.assertEqual([nodes[i]["span_id"] for i in (0, 2)], [nodes[i]["parent_span_id"] for i in (1, 3)])

    def test_claude_blocks_and_usage(self):
        self.feed({"type": "system", "subtype": "init"},
                  {"type": "assistant", "message": {"id": "mid", "content": [
                      {"type": "tool_use", "id": "a", "name": "Bash", "input": {"cmd": "SENSITIVE"}}]}},
                  {"type": "tool_progress", "tool_name": "Bash", "tool_use_id": "a"},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                                                            "is_error": True}]}},
                  {"type": "result", "subtype": "success", "usage": {"input_tokens": 20}}, engine="claude-code")
        t, nodes = self.state()
        self.assertEqual(t["usage"]["turn"], {"input": 20})
        self.assertEqual((len(nodes), nodes[0]["name"], t["failures"]), (1, "shell", 1))
        self.assertNotIn("SENSITIVE", repr(self.events))

    def test_usage_order_and_scopes(self):
        self.feed(*[dict(type="thread/tokenUsage/updated", seq=n, tokenUsage={"total": {"inputTokens": n}})
                    for n in [9, 9, 4]], dict(type="turn.completed", usage={"input_tokens": 7, "output_tokens": 0}))
        self.assertEqual(self.state()[0]["usage"], {"session": {"input": 9}, "turn": {"input": 7, "output": 0}})

    def test_opencode_nested_session_and_tool(self):
        self.feed({"type": "step_start", "sessionID": "s"},
                  {"type": "session.created", "properties": {"info": {"id": "child", "parentID": "s"}}},
                  {"type": "step_start", "sessionID": "child"},
                  {"type": "tool_use", "sessionID": "child", "part": {
                      "tool": "bash", "callID": "call", "state": {"status": "completed", "metadata": {"exit": 0},
                      "time": {"start": 1700000000000, "end": 1700000005000}}}},
                  {"type": "session.idle", "sessionID": "child"}, engine="opencode")
        t, nodes = self.state()
        self.assertEqual(len(self.sdk.snapshot()), 1)
        self.assertEqual(nodes[1]["parent_span_id"], nodes[0]["span_id"])
        self.assertEqual((t["status"], nodes[1]["exit_code"]), ("running", 0))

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

    def test_codex_startup_warning_is_not_a_turn(self):
        self.feed({"type": "thread.started", "thread_id": "s"},
                  {"type": "item.completed", "item": {"type": "error", "message": "metadata warning"}},
                  {"type": "turn.started"}, {"type": "turn.completed", "usage": {"output_tokens": 4}})
        self.assertEqual(len(self.sdk.snapshot()), 1)
        self.assertEqual(self.state()[0]["status"], "succeeded")

    def test_codex_reasoning_timing_and_end_only(self):
        self.feed({"type": "turn.started"},
                  {"type": "item.started", "item": {"id": "a", "type": "reasoning"}},
                  {"type": "item.completed", "item": {"id": "a", "type": "reasoning", "text": "SECRET"}},
                  {"type": "item.completed", "item": {"id": "b", "type": "reasoning"}})
        trace, nodes = self.state()
        self.assertEqual([n["name"] for n in nodes], ["reasoning", "reasoning"])
        self.assertTrue(nodes[0]["started_at"] and nodes[0]["ended_at"])
        self.assertIsNone(nodes[1]["started_at"])
        self.assertEqual(trace["tools"], 0)
        self.assertNotIn("SECRET", str(self.events))

    def test_claude_thinking_blocks_are_not_duplicated_by_assistant_messages(self):
        block = {"type": "thinking", "thinking": "SECRET"}
        events = [
            {"type": "message_start", "message": {"id": "m1"}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_stop", "index": 1},
        ]
        self.feed({"type": "system", "subtype": "init"},
                  *({"type": "stream_event", "event": e} for e in events),
                  *({"type": "assistant", "message": {"id": mid, "content": [block]}}
                    for mid in ("m1", "m2")), engine="claude-code")
        trace, nodes = self.state()
        self.assertEqual([n["status"] for n in nodes], ["finished", "finished"])
        self.assertTrue(nodes[0]["started_at"])
        self.assertIsNone(nodes[1]["started_at"])
        self.assertEqual(trace["tools"], 0)
        self.assertNotIn("SECRET", str(self.events))

    def test_codex_model_attempts_are_distinct(self):
        for outcome in ("failed", "completed"):
            self.feed({"hook_event_name": "PreModelRequest", "turn_id": "t"},
                      {"hook_event_name": "PostModelRequest", "turn_id": "t", "status": outcome,
                       "token_usage": {"input_tokens": 3, "output_tokens": 1}})
        t, nodes = self.state()
        self.assertEqual([s["status"] for s in nodes], ["failed", "succeeded"])
        self.assertEqual(len(t["usage"]), 2)
        self.assertEqual(t["retries"], 0)

    def test_events_do_not_alias_change_data(self):
        self.sdk.on_event(lambda e: e.attributes.clear())
        self.feed(item("started"), item("completed", exit_code=1))
        self.assertEqual(self.events[-1].attributes["code"], 1)
        self.assertEqual(self.changes[-1].data["exit_code"], 1)
