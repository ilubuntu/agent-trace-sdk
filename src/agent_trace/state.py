"""One deterministic state machine for embedded and durable collection."""
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .native import TERMINAL, digest


def iso(ms):
    if ms is not None and 0 <= ms <= 253402300799999:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return None


@dataclass(frozen=True)
class Event:
    project_id: str
    session_id: str
    trace_id: str
    span_id: str | None
    parent_span_id: str | None
    event_id: str
    type: str
    kind: str
    name: str
    occurred_at: str | None
    observed_at: str
    source: dict
    attributes: dict
    schema_version: str = "1.0"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Change:
    type: str
    data: dict


def stamp(f):
    return iso(f["at"]) or iso(f["observed"])


def node_id(trace, kind, key, attempt=None):
    return "sp_" + digest(trace, kind, key, attempt)


class Reducer:
    def __init__(self, project):
        self.project = project
        self.traces = {}
        self.nodes = {}
        self.active = {}
        self.streams = {}
        self.children = {}
        self.turns = {}
        self.seen = set()
        self.usage_seq = {}
        self.bindings = {}
        self.models = {}
        self.claude_messages = {}

    def _route(self, f):
        engine, op = f["engine"], f["op"]
        stream = engine, f["stream"]
        if f["session"]:
            self.streams[stream] = f["session"]
        sid = self.streams.get(stream, f["stream"])
        session = "s_" + digest(self.project, engine, sid)
        if op == "session":
            if f.get("parent_session"):
                ps = "s_" + digest(self.project, engine, f["parent_session"])
                if ps in self.active:
                    self.children[session] = self.active[ps]
            return session, None
        if op == "notice" and (session not in self.active or
                               self.traces[self.active[session]]["status"] in TERMINAL):
            return session, None
        if session in self.children:
            return session, self.children[session]
        current = self.active.get(session)
        if f["turn"]:
            key = session, f["turn"]
            if key in self.turns:
                return session, self.turns[key]
            tid = "tr_" + digest(session, f["turn"])
            self.turns[key] = tid
        elif op == "begin":
            tid = "tr_" + digest(session, f["eid"] or f["native"] or f["nonce"])
            if tid in self.traces:
                return session, tid
        elif op == "active" and current and self.traces[current]["status"] in TERMINAL:
            tid = "tr_" + digest(session, f["nonce"])
        else:
            tid = current or "tr_" + digest(session, f["nonce"])
        self.active[session] = tid
        return session, tid

    def apply(self, f):
        session, tid = self._route(f)
        if tid is None:
            return None, []
        op, kind, name, status = f["op"], f["kind"], f["name"], f["status"]
        if op == "notice":
            op = "gap"
        root = node_id(tid, "agent", "root")
        native = f["native"]
        parent = root
        if f["parent"]:
            parent = node_id(tid, "tool", f["parent"])
        elif f["agent_id"]:
            parent = node_id(tid, "agent", f["agent_id"])
        if session in self.children:
            child = digest(session, "child")
            if op in {"begin", "end", "active"}:
                op, native, name = "span", child, "subagent"
                status = status or "running"
            elif parent == root:
                parent = node_id(tid, "agent", child)
        # Claude block_stop carries only the index. Pair it with an explicitly
        # opened thinking block in the same message, never with text or tools.
        if op in {"message_start", "thinking_start", "thinking_summary", "block_stop"}:
            key = (tid, parent, f["stream"])
            if op == "message_start":
                self.claude_messages[key] = (native or f["nonce"], {})
                return None, []
            message, blocks = self.claude_messages.get(key, (None, {}))
            index = f["index"]
            if op == "thinking_summary":
                if message == native and blocks:
                    return None, []
                native = digest(native or f["eid"] or f["nonce"], index)
            elif op == "thinking_start":
                if message is None:
                    message = f["nonce"]
                    self.claude_messages[key] = (message, blocks)
                native = blocks[index] = digest(message, index)
            else:
                native = blocks.get(index)
                if not native:
                    return None, []
            op = "span"
        if op == "span" and kind == "model" and not native:
            # Native hooks may only expose the turn, not a request ID. Pair only
            # one outstanding attempt per agent, and explicitly flag ambiguity.
            pending = self.models.setdefault((tid, parent), [])
            if status == "running":
                native = digest(f["nonce"])
                pending.append(native)
            elif len(pending) == 1:
                native = pending.pop()
            else:
                pending.clear()
        unknown = op == "span" and not native
        if unknown:
            native = f["eid"] or f["nonce"]
        span = node_id(tid, kind, native, f["attempt"]) if op == "span" else root
        if op == "span" and f["attempt"] is None and kind == "tool" and not f["turn"] and not unknown:
            # Late results carrying a stable tool ID may belong to an older turn.
            ref = (session, native)
            if status in TERMINAL and ref in self.bindings:
                tid = self.bindings[ref]
                if parent == root:
                    parent = node_id(tid, "agent", "root")
                root = node_id(tid, "agent", "root")
                span = node_id(tid, kind, native)
            self.bindings[ref] = tid

        if op == "span":
            event_type = {"requested": "span.requested", "waiting": "span.updated",
                          "running": "span.started"}.get(status, "span.ended")
        else:
            event_type = {"gap": "capture.gap", "begin": "trace.started", "active": "trace.started",
                          "end": "trace.ended", "usage": "usage.reported"}[op]
        attrs = {k: f[k] for k in ("status", "code", "counts", "mode", "scope", "attempt", "reason",
                                   "commands", "curl_requests", "reasoning_tokens")
                 if f.get(k) is not None}
        if f["retry"]:
            attrs["retry_of"] = node_id(tid, kind, f["retry"])
        elif f["attempt"] is not None and f["attempt"] > 1:
            attrs["retry_of"] = node_id(tid, kind, native, f["attempt"] - 1)
        eid = "ev_" + digest(tid, span, event_type, native, f["eid"], f["seq"], attrs,
                             f["nonce"] if op == "usage" and f.get("mode") == "delta" and not f["eid"] and f["seq"] is None else None)
        if eid in self.seen:
            return None, []
        self.seen.add(eid)
        source = {"engine": f["engine"], "channel": f["channel"], "instance_id": f["stream"],
                  "native_id": native, "seq": f["seq"]}
        ev = Event(self.project, session, tid, span, parent if span != root else None, eid, event_type,
                   kind, name, iso(f["at"]), iso(f["observed"]), source, attrs)
        changes = []
        fresh = tid not in self.traces
        if fresh:
            initial = "unknown" if op == "gap" else "running"
            self.traces[tid] = dict(project_id=self.project, session_id=session, trace_id=tid,
                                    root_span_id=root, engine=f["engine"], status=initial, version=0,
                                    started_at=None, ended_at=None, updated_at=ev.observed_at,
                                    usage={}, gaps=[], tools=0, failures=0, retries=0)
            self.nodes[tid] = {}
        trace = self.traces[tid]
        trace["updated_at"] = ev.observed_at
        trace["version"] += 1

        def gap(reason):
            if reason not in trace["gaps"]:
                trace["gaps"].append(reason)
                changes.append(Change("capture.gap", {"trace_id": tid, "reason": reason}))

        if unknown:
            gap("missing_call_id")
        if trace["status"] == "unknown" and op != "gap":
            trace["status"] = "running"
            fresh = True
        if op == "gap":
            gap(f["reason"])
        if op in ("begin", "active") and not trace["started_at"]:
            trace["started_at"] = stamp(f)
        if op == "end" and trace["status"] not in TERMINAL:
            trace.update(status=status, ended_at=stamp(f))
        if op == "usage":
            key = f["scope"]
            if key == "model":
                key += "." + (native or "unknown")
                if not native:
                    gap("missing_model_id")
            prev = self.usage_seq.get((tid, key))
            seq = f["seq"]
            if prev is None or seq is None or seq > prev or f["mode"] == "delta":
                if seq is not None:
                    self.usage_seq[tid, key] = seq
                counts = trace["usage"].setdefault(key, {})
                for k, v in f["counts"].items():
                    counts[k] = counts.get(k, 0) + v if f["mode"] == "delta" else v
                changes.append(Change("usage.updated", {"trace_id": tid, "scope": key, "counts": counts.copy()}))
        if fresh or op in ("begin", "active", "end"):
            root_node = {k: trace[k] for k in ("status", "started_at", "ended_at", "version", "trace_id")}
            root_node.update(span_id=root, name="agent", kind="agent", parent_span_id=None)
            self.nodes[tid][root] = root_node
            changes.append(Change("span.upsert", root_node.copy()))
        if op == "span":
            nodes = self.nodes[tid]
            if span not in nodes:
                nodes[span] = dict(trace_id=tid, span_id=span, parent_span_id=parent, kind=kind, name=name,
                                   version=0, status="unknown", requested_at=None, started_at=None,
                                   ended_at=None, exit_code=None, retry_of=None)
                if kind == "tool":
                    trace["tools"] += 1
            node = nodes[span]
            before = node["status"]
            node["version"] += 1
            if node["name"] == "tool":
                node["name"] = name
            if "reasoning_tokens" in attrs:
                node["reasoning_tokens"] = attrs["reasoning_tokens"]
            if f.get("commands") and not node.get("commands"):
                node["commands"] = f["commands"]
            if f.get("curl_requests"):
                # Plugin hooks and message parts may deliver the same result in either order.
                previous = node.get("curl_requests", [])
                incoming = f["curl_requests"]
                if len(previous) == len(incoming):
                    incoming = [old if old["status"] in ("timeout", "failed") or new["status"] == "unknown"
                                else new for old, new in zip(previous, incoming)]
                if not previous or len(previous) == len(incoming):
                    node["curl_requests"] = incoming
            if parent != root and parent != span:
                node["parent_span_id"] = parent
            if attrs.get("retry_of") and not node["retry_of"]:
                trace["retries"] += 1
                node["retry_of"] = attrs["retry_of"]
            if status in {"requested", "waiting"}:
                node["requested_at"] = node["requested_at"] or stamp(f)
            if status == "running":
                node["started_at"] = node["started_at"] or stamp(f)
            if status in TERMINAL:
                node["ended_at"] = node["ended_at"] or stamp(f)
            ranks = {"unknown": 0, "requested": 1, "waiting": 2, "running": 3, "finished": 4}
            late_failure = (status == "failed" and before == "succeeded" and f.get("curl_requests"))
            if late_failure or ranks.get(status, 5) > ranks.get(before, 5):
                node["status"] = status
                if status == "failed" and kind == "tool":
                    trace["failures"] += 1
            if f.get("code") is not None:
                node["exit_code"] = f["code"]
            changes.append(Change("span.upsert", node.copy()))
        changes.insert(0, Change("trace.upsert", deepcopy(trace)))
        return ev, changes

    def snapshot(self, trace_id=None):
        if trace_id is not None:
            return deepcopy(dict(trace=self.traces[trace_id], spans=list(self.nodes[trace_id].values())))
        return deepcopy(list(self.traces.values()))
