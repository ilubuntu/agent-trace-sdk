from unittest import TestCase

from agent_trace import TraceSDK
from agent_trace.analysis import tool_context


def thought(rid="r", start=1, **fields):
    return dict(type="reasoning", part=dict(id=rid, messageID="m", time=dict(start=start, end=start+1),
                                            text="HIDDEN", **fields))


def command(cid, start, cmd, message="m", **fields):
    state = dict(status="completed", input={"command": cmd}, time=dict(start=start, end=start+1), **fields)
    return dict(type="tool_use", part=dict(type="tool", tool="bash", messageID=message, callID=cid, state=state))


def collect(sdk, *events):
    for event in events:
        assert sdk.ingest("opencode", event)
    assert sdk.flush() == {"pending": 0, "diagnostics": {}}
    return sdk.export(trace_id=sdk.snapshot()[0]["trace_id"])


def thoughts(data):
    return [s for s in data["turns"][0]["spans"] if s["kind"] == "reasoning"]


class SummaryTests(TestCase):
    def test_live_failure_then_late_provider_summary(self):
        with TraceSDK("demo") as sdk:
            changes = []
            sdk.on_change(lambda change: changes.append(change.data))
            data = collect(sdk, dict(type="step_start", part={"messageID": "m"}), thought(),
                           command("c", 3, "npm test", exit=127, stderr="command not found"),
                           dict(type="text", part=dict(id="o", messageID="m", text="检查依赖",
                                                      time=dict(start=5, end=6))))
            reason, = thoughts(data)
            self.assertEqual(reason["summary_source"], "activity")
            self.assertNotIn("public_summary", reason)
            self.assertIn("npm test 失败（退出码 127），command not found", reason["activity_summary"])
            self.assertIn("助手回复「检查依赖」", reason["activity_summary"])
            tool = next(s for s in data["turns"][0]["spans"] if s["kind"] == "tool")
            self.assertIn(reason, tool_context(data, tool["span_id"])["context"]["model_events"])
            native, = thoughts(collect(sdk, thought(summary="确认测试环境")))
            self.assertEqual(native["summary_source"], "provider")
            self.assertEqual(native["public_summary"], "确认测试环境")
            self.assertNotIn("activity_summary", native)
            updates = [s for s in changes if s.get("kind") == "reasoning"]
            self.assertIn(reason["activity_summary"], [s.get("activity_summary") for s in updates])
            self.assertEqual(updates[-1]["summary_source"], "provider")
            self.assertGreater(updates[-1]["version"], updates[0]["version"])
            self.assertNotIn("HIDDEN", str(changes))

    def test_scope_and_out_of_order_segments(self):
        with TraceSDK("demo") as sdk:
            first, = thoughts(collect(sdk, thought(), command("wrong", 3, "wrong", message="other"),
                                      command("unknown", 4, "unknown", message=None),
                                      dict(command("child", 5, "child"), parent_tool_use_id="sub")))
            self.assertNotIn("summary_source", first)
            first, second = thoughts(collect(sdk, command("last", 10, "second"), command("early", 6, "first"),
                                             thought("r2", 8)))
            self.assertEqual(first["activity_summary"], "运行 first 成功")
            self.assertEqual(second["activity_summary"], "运行 second 成功")

    def test_bounded_activity_prioritizes_failure(self):
        with TraceSDK("demo", content_limits={"reasoning": 16}) as sdk:
            reason, = thoughts(collect(sdk, thought(), *(command(str(i), i+3, "ok") for i in range(3)),
                                       command("bad", 6, "make", exit=2, stderr="error")))
            self.assertTrue(reason["activity_summary"].startswith("运行 make 失败"))
            self.assertEqual(len(reason["activity_summary"]), 16)
            self.assertNotIn("reasoning_limit", reason)
