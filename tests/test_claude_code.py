import json
from contextlib import closing

from agent_trace.install import configure, doctor
from agent_trace.storage import Receiver, connect, snapshot, updates

from tests.cases import ProjectCase, SDKCase, wait_until


class ClaudeCodeSDKTests(SDKCase):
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
                      {"type": "tool_use", "id": "a", "name": "Bash", "input": {"cmd": "make --password SENSITIVE"}}]}},
                  {"type": "tool_progress", "tool_name": "Bash", "tool_use_id": "a"},
                  {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                                                            "is_error": True}]}},
                  {"type": "result", "subtype": "success", "usage": {"input_tokens": 20}}, engine="claude-code")
        t, nodes = self.state()
        self.assertEqual(t["usage"]["turn"], {"input": 20})
        self.assertEqual(([n["name"] for n in nodes], t["failures"]), (["shell", "model_step"], 1))
        self.assertEqual(nodes[0]["input"]["command"], "make --password SENSITIVE")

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
        self.assertEqual(sum(n["kind"] == "model" for n in nodes), 2)
        nodes = [n for n in nodes if n["kind"] == "reasoning"]
        self.assertEqual([n["status"] for n in nodes], ["finished", "finished"])
        self.assertTrue(nodes[0]["started_at"])
        self.assertIsNone(nodes[1]["started_at"])
        self.assertEqual(trace["tools"], 0)
        self.assertNotIn("SECRET", str(self.events))


class ClaudeCodeProjectTests(ProjectCase):
    def test_cold_queue_recovery_cursor_replay_and_privacy(self):
        configure(self.project, "claude-code")
        secret = "synth-private-123"
        evt = dict(tool_use_id=secret, tool_name="Bash", session_id=secret, tool_input={"command": "make --password demo"},
                   tool_response={"exit_code": 1, "text": secret})
        for kind in ("UserPromptSubmit", "PreToolUse"):
            r = self.hook(dict(evt, hook_event_name=kind))
            self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.assertEqual(doctor(self.project, "claude-code")["host"], "events_observed")
        with Receiver(self.path), closing(connect(self.path)) as db:
            t = wait_until(lambda: next((x for x in snapshot(db)["traces"] if x["tools"]), None))
            state = snapshot(db, t["trace_id"])
            self.assertEqual(state["spans"][-1]["status"], "requested")
            self.assertEqual(state["spans"][-1]["target"], "make --password demo")
        self.hook(dict(evt, hook_event_name="PostToolUseFailure"))
        with Receiver(self.path), closing(connect(self.path)) as db:
            def changed():
                return [x for x in updates(db, state["cursor"]) if x[1] == "span.upsert"]
            after = wait_until(changed)
            self.assertEqual(json.loads(after[0][2])["status"], "failed")
            self.assertEqual(len(snapshot(db)["traces"]), 1)
            self.assertEqual(snapshot(db)["traces"][0]["tools"], 1)
        for f in self.path.iterdir():
            if f.is_file():
                self.assertNotIn(secret.encode(), f.read_bytes())
