"""Describe observed actions, keeping them separate from provider summaries."""
from .content import DEFAULTS, excerpt

_ACTIONS = {"shell": "运行", "read": "读取", "search": "搜索", "edit": "修改", "write": "写入",
            "fetch": "访问", "delegate": "委派", "plan": "更新计划"}
_STATES = {"failed": "失败", "cancelled": "已取消", "rejected": "被拒绝", "running": "执行中",
           "requested": "已请求", "waiting": "等待授权", "succeeded": "成功", "finished": "已结束"}


def _describe(node):
    if node["kind"] == "output":
        reply = excerpt(node.get("public_summary"), 108)
        return f"助手回复「{reply}」" if reply else None
    args = node.get("input", {})
    target = node.get("target") or next((args[k] for k in ("command", "pattern", "query", "path", "glob")
                                         if args.get(k)), None)
    if not target or target == "[已脱敏]":
        target = "、".join(node.get("commands", {}))
    action = _ACTIONS.get(node["name"], "调用 " + (node.get("tool_name") or node["name"]))
    label = " ".join(filter(None, [action, excerpt(target, 56), _STATES.get(node["status"])]))
    if node["status"] == "failed":
        if node.get("exit_code") is not None:
            label += f"（退出码 {node['exit_code']}）"
        out = node.get("output", {})
        error = excerpt(node.get("error") or out.get("stderr") or out.get("result") or out.get("stdout"), 80)
        if error:
            label += "，" + error
    return label


def _activity(actions, limit):
    # Keep failures visible even when a model requested many tools in parallel.
    parts = []
    for item in sorted(actions, key=lambda n: n["status"] != "failed"):
        text = _describe(item)
        if text:
            parts.append(text)
        if len(parts) == 3:
            break
    return excerpt("；".join(parts), min(limit, 240))


def _time(node):
    return node.get("started_at") or node.get("requested_at") or node.get("ended_at") or ""


def refresh_step(nodes):
    """Return changed reasoning spans, even when actions arrived out of order."""
    changed = []
    current = None
    actions = []
    for item in [*sorted(nodes, key=_time), None]:
        if item and item["kind"] != "reasoning":
            if current and current.get("ended_at") and _time(item) >= current["ended_at"]:
                actions.append(item)
            continue
        if current:
            native = current.get("public_summary")
            text = None if native else _activity(actions, current.get("reasoning_limit", DEFAULTS["reasoning"]))
            source = "provider" if native else "activity" if text else None
            if (current.get("summary_source"), current.get("activity_summary")) != (source, text):
                current.pop("summary_source", None)
                current.pop("activity_summary", None)
                if source:
                    current["summary_source"] = source
                if text:
                    current["activity_summary"] = text
                changed.append(current)
        current, actions = item, []
    return changed


def step_key(node):
    if node["kind"] in ("reasoning", "tool", "output") and node.get("model_span_id"):
        return node.get("parent_span_id"), node["model_span_id"]
    if node["kind"] == "reasoning":
        return None, node["span_id"]


def index_span(groups, node):
    key = step_key(node)
    if key:
        group = groups.setdefault(key, {})
        group[node["span_id"]] = node
        return group.values()
    return []


def update_summaries(groups, node, previous_step):
    changed = []
    if previous_step and previous_step != step_key(node):
        old = groups[previous_step]
        del old[node["span_id"]]
        if old:
            changed.extend(refresh_step(old.values()))
        else:
            del groups[previous_step]
    changed.extend(refresh_step(index_span(groups, node)))
    return changed
