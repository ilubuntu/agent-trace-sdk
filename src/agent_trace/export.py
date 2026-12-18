"""Versioned snapshots of normalized fields, independent of UI filtering."""
import json
from datetime import datetime

from .state import SCHEMA_VERSION
from .storage import load_spans


def _duration(item):
    if not item.get("started_at") or not item.get("ended_at"):
        return None
    start, end = (datetime.fromisoformat(item[k].replace("Z", "+00:00")) for k in ("started_at", "ended_at"))
    return round((end - start).total_seconds() * 1000) if end >= start else None


def _span(node):
    fields = ("span_id", "parent_span_id", "kind", "name", "status", "requested_at", "started_at",
              "ended_at", "exit_code", "retry_of", "attempt", "step_id", "permission_at", "timing_source",
              "incomplete", "commands", "curl_requests", "token_usage", "reasoning_tokens",
              "tool_name", "target", "public_summary", "summary_source", "activity_summary", "error",
              "input", "output", "model_info", "error_type", "retry_reason", "changes",
              "model_span_id", "link_source")
    result = {k: node[k] for k in fields if k in node}
    result["duration_ms"] = _duration(node)
    return result


def _enrich(turn, trace):
    for key in ("task", "final_answer", "environment"):
        if key in trace:
            turn[key] = trace[key]
    spans = turn["spans"]
    models = {s["span_id"]: s for s in spans if s["kind"] == "model"}
    steps = {sid: {"model_span_id": sid, "tool_span_ids": [], "reasoning_span_ids": [],
                   "output_span_ids": [], "input_context": {}} for sid in models}
    files, recent = [], {}
    tools = [s for s in spans if s["kind"] == "tool"]
    for s in spans:
        sid, parent = s["span_id"], s.get("parent_span_id")
        if sid in models:
            # These are observable references, not a reconstruction of the provider prompt.
            steps[sid]["input_context"] = {"task_available": "task" in turn,
                                           "previous_tool_span_ids": recent.get(parent, [])[-2:]}
        if s["kind"] == "tool":
            recent.setdefault(parent, []).append(sid)
            files.extend(dict(change, tool_span_id=sid, source="reported") for change in s.get("changes", []))
            if (not s.get("changes") and s["name"] in ("edit", "write") and s["status"] == "succeeded"
                    and s.get("input", {}).get("path")):
                files.append(dict(path=s["input"]["path"], action=s["name"], source="tool_target", tool_span_id=sid))
        mid = s.get("model_span_id")
        if mid not in models or models[mid].get("parent_span_id") != parent:
            s.pop("model_span_id", None)
            s.pop("link_source", None)
            continue
        kind = s["kind"]
        if kind in ("tool", "reasoning", "output"):
            steps[mid][kind + "_span_ids"].append(sid)
        elif kind == "model_wait":
            steps[mid]["wait_span_id"] = sid
    turn["model_steps"] = list(steps.values())
    turn["file_changes"] = files
    turn["coverage"] = dict(models=len(models), models_with_usage=sum("token_usage" in m for m in models.values()),
                            linked_tools=sum("model_span_id" in t for t in tools),
                            tools_with_output=sum("output" in t for t in tools))
    if trace["engine"] == "opencode" and "final_answer" not in turn:
        final = [s["public_summary"] for s in spans if s["kind"] == "output" and s.get("public_summary")
                 and s.get("parent_span_id") == trace.get("root_span_id")
                 and models.get(s.get("model_span_id"), {}).get("model_info", {}).get("finish_reason") == "stop"]
        if final:
            turn["final_answer"] = final[-1]


def document(scope, snapshots):
    if not snapshots:
        raise LookupError("no matching trace or session")
    turns = []
    for snapshot in snapshots:
        trace = snapshot["trace"]
        turn = {k: trace[k] for k in ("trace_id", "status", "started_at", "ended_at", "usage",
                                      "tools", "failures", "retries", "gaps", "end_reason", "error") if k in trace}
        spans = [_span(n) for n in snapshot["spans"]]
        spans.sort(key=lambda n: n.get("started_at") or n.get("requested_at") or n.get("ended_at") or "")
        turn.update(duration_ms=_duration(trace), spans=spans)
        _enrich(turn, trace)
        turns.append(turn)
    turns.sort(key=lambda t: t.get("started_at") or "")
    return dict(schema_version=SCHEMA_VERSION, scope=scope, engine=trace["engine"],
                session_id=trace["session_id"], turns=turns)


def read_export(db, scope, key):
    """Read all retained turns in a single transaction, independent of UI paging."""
    if scope not in ("trace", "session") or not isinstance(key, str) or not key:
        raise ValueError("invalid export scope or id")
    predicate = "tid=?" if scope == "trace" else "json_extract(data,'$.session_id')=?"
    db.execute("BEGIN")
    try:
        snapshots = []
        for data, in db.execute("SELECT data FROM traces WHERE " + predicate + " ORDER BY rowid", (key,)):
            trace = json.loads(data)
            snapshots.append(dict(trace=trace, spans=load_spans(db, trace["trace_id"])))
        return document(scope, snapshots)
    finally:
        db.rollback()
