"""Bounded curl metadata. The original command and response never enter the queue."""
import hashlib
import re
from urllib.parse import urlsplit


# Keep only known public service names in clear text. Never retain credentials,
# private hostnames, path segments, proxy URLs, queries, or individual IPs.
PUBLIC_HOSTS = (
    "github.com", "api.github.com", "raw.githubusercontent.com", "gitlab.com",
    "pypi.org", "registry.npmjs.org", "docs.python.org", "example.com",
    "openai.com", "api.openai.com", "developers.openai.com", "learn.chatgpt.com",
    "api.anthropic.com", "code.claude.com", "opencode.ai", "models.dev",
)
SIGNAL = (r"(?:^|\s)(?:curl: \(([1-9][0-9]{0,2})\)|"
          r"(?:http|http_code|status|response_code)[=:]\s*([0-5][0-9]{2})|"
          r"(?:exit|curl_exit|exit_code)[=:]\s*([0-9]{1,3}))(?=\s|$)")


def target(url):
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if not host or "$" in host:
        return None
    return host if host in PUBLIC_HOSTS else "#" + hashlib.sha256(host.encode()).hexdigest()[:8]


def curl_call(words):
    call = {"route": "default"}
    args = iter(words[1:])
    for word in args:
        if word in ("-H", "--header", "-d", "--data", "--data-raw", "-u", "--user", "-o", "--output"):
            next(args, None)
        elif word in ("--proxy", "-x"):
            call["route"] = "proxy" if next(args, "") else "direct"
        elif word == "--noproxy":
            call["route"] = "direct" if next(args, "") == "*" else "default"
        elif word in ("-m", "--max-time"):
            value = next(args, "")
            if re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,3})?", value):
                call["timeout_s"] = float(value)
        elif word in ("-w", "--write-out"):
            call["write_http"] = bool(re.search(r"%\{(?:http_code|response_code)\}", next(args, "")))
        elif word.startswith(("https://", "http://")):
            call["target"] = target(word)
    return call


def signals(output):
    if not isinstance(output, str):
        return []
    return [[int(x) if x else None for x in m.groups()]
            for m in re.finditer(SIGNAL, output[-16384:], re.I)][:64]


def summarize(calls, observations, *, last_exit=False, single=False, shell_code=None):
    """Only attribute evidence when the sequence of results is unambiguous."""
    if not isinstance(calls, list) or not 0 < len(calls) <= 16:
        return None
    rows = []
    for call in calls:
        if not isinstance(call, dict):
            return None
        route = call.get("route")
        row = {"route": route if route in ("direct", "proxy") else "default"}
        host = call.get("target")
        if isinstance(host, str) and (host in PUBLIC_HOSTS or re.fullmatch("#[0-9a-f]{8}", host)):
            row["target"] = host
        timeout = call.get("timeout_s")
        if type(timeout) in (int, float) and 0 < timeout < 100000:
            row["timeout_s"] = timeout
        rows.append(row)

    http, errors, exits = [], [], []
    if isinstance(observations, list):
        for values in observations[:64]:
            if not isinstance(values, list) or len(values) != 3:
                continue
            error, response, exit_code = values
            if type(error) is int and 0 < error < 256:
                errors.append(error)
            if type(response) is int and (response == 0 or 100 <= response < 600):
                http.append(response)
            if type(exit_code) is int and 0 <= exit_code < 256:
                exits.append(exit_code)
    if len(http) == len(rows) and all(x.get("write_http") is True for x in calls):
        for row, code in zip(rows, http):
            row["http"] = code
    missing = [row for row in rows if row.get("http") == 0]
    if len(rows) == 1 and single and type(shell_code) is int:
        rows[0]["exit_code"] = shell_code
    elif len(errors) == 1 and len(rows) == 1:
        rows[0]["exit_code"] = errors[0]
    elif missing and len(missing) == len(errors):
        for row, error in zip(missing, errors):
            row["exit_code"] = error
    if last_exit and len(exits) == 1:
        rows[-1].setdefault("exit_code", exits[0])
    for row in rows:
        http_code, code = row.get("http"), row.get("exit_code")
        if code == 28:
            row["status"] = "timeout"
        elif code or http_code == 0 or (http_code and http_code >= 400):
            row["status"] = "failed"
        elif http_code and 200 <= http_code < 300:
            row["status"] = "succeeded"
        else:
            row["status"] = "unknown"
    return rows
