"""Versioned, portable snapshots. No queue entries, credentials or project paths."""
import json
from datetime import datetime


def _duration(item):
    if not item.get("started_at") or not item.get("ended_at"):
        return None
    start, end = (datetime.fromisoformat(item[k].replace("Z", "+00:00")) for k in ("started_at", "ended_at"))
    return round((end - start).total_seconds() * 1000) if end >= start else None


def _span(node):
    fields = ("span_id", "parent_span_id", "kind", "name", "status", "requested_at", "started_at",
              "ended_at", "exit_code", "retry_of", "attempt", "step_id", "permission_at", "timing_source",
              "incomplete", "commands", "curl_requests", "token_usage", "reasoning_tokens",
              "tool_name", "target", "public_summary", "error")
    result = {k: node[k] for k in fields if k in node}
    result["duration_ms"] = _duration(node)
    return result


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
        turns.append(dict(turn, duration_ms=_duration(trace), spans=spans))
    turns.sort(key=lambda t: t.get("started_at") or "")
    return dict(schema_version="1.0", scope=scope, engine=trace["engine"],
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
            rows = db.execute("SELECT data FROM spans WHERE tid=? ORDER BY rowid", (trace["trace_id"],))
            snapshots.append(dict(trace=trace, spans=[json.loads(r[0]) for r in rows]))
        return document(scope, snapshots)
    finally:
        db.rollback()
