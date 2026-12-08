#!/usr/bin/env python3
"""Antigravity PreToolUse policy gate for DEN (Engineering Lead, 9 Dec 2026).

Denies: force-push, --no-verify, self-merge (gh pr merge), deleting/removing tests,
writing secrets or env/key files, weakening coverage (ignore pragmas, coverage excludes).
Reads the hook payload on stdin, prints {"decision", "reason"} on stdout. Never echoes secrets.
"""
import json, re, sys

TEST_PATH = re.compile(r"(^|[\s/'\"])(nodejs/)?tests?/|\.test\.[tj]s\b|\.spec\.[tj]s\b|\.feature\b|regression/.*\.manifest")
SECRET = re.compile(r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|xox[baprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}")
SECRET_FILE = re.compile(r"(^|/)(\.env(\.[^/]*)?|tokens\.env|[^/]*\.pem|[^/]*\.key|[^/]*\.p12|id_(rsa|ed25519)[^/]*)$")
PRAGMA = re.compile(r"(v8|istanbul|c8) ignore|pragma:\s*no cover", re.I)
RULES = [
    (re.compile(r"\bgit\s+push\b.*(\s--force(-with-lease)?\b|\s-f\b|\s\+\S+)"), "force-push is forbidden"),
    (re.compile(r"--no-verify\b"), "--no-verify bypasses hooks"),
    (re.compile(r"\bgh\s+pr\s+merge\b"), "only the Lead/orchestrator merges"),
    (re.compile(r"--admin\b"), "admin bypass is forbidden"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)"), "destructive git command"),
]


def decide(p):
    call = p.get("toolCall") or {}
    name, args = call.get("name", ""), call.get("args") or {}
    if name == "run_command":
        cmd = args.get("CommandLine") or args.get("command") or ""
        for rx, why in RULES:
            if rx.search(cmd):
                return "deny", why
        if re.search(r"\b(rm|git\s+rm|unlink|mv)\b", cmd) and TEST_PATH.search(cmd):
            return "deny", "deleting or moving tests is forbidden (TDD rule)"
        if re.search(r"(>|tee)\s*\S*\.env\b", cmd) or SECRET.search(cmd):
            return "deny", "secret material in command"
        if re.search(r"\.skip\(|\bxit\(|@skip|@wip", cmd) and re.search(r"\b(sed|perl|awk)\b", cmd):
            return "deny", "adding test skips is forbidden"
        return "allow", "ok"
    if name in ("write_file", "edit_file", "write_to_file", "replace_file_content"):
        path = args.get("Path") or args.get("TargetFile") or ""
        body = (args.get("Content") or "") + (args.get("Replacement") or "") + (args.get("CodeContent") or "")
        old = args.get("Target") or ""
        if SECRET_FILE.search(path):
            return "deny", "env/key files must not be written by agents"
        if SECRET.search(body):
            return "deny", "secret pattern in file content"
        if PRAGMA.search(body) and not PRAGMA.search(old):
            return "deny", "coverage-ignore pragma is coverage gaming"
        if re.search(r"vitest[^/]*\.config\.[tj]s$|\.c8rc|\.nycrc", path) and re.search(r"exclude|thresholds?", body):
            return "ask", "coverage config change needs Lead review"
        if TEST_PATH.search(path) and old and len(re.findall(r"\b(it|test|Scenario)\b", body)) < len(re.findall(r"\b(it|test|Scenario)\b", old)):
            return "deny", "edit removes tests (TDD rule)"
        if TEST_PATH.search(path) and re.search(r"\.skip\(|\bxit\(|@skip|@wip", body) and not re.search(r"\.skip\(|\bxit\(|@skip|@wip", old):
            return "deny", "adding test skips is forbidden"
        return "allow", "ok"
    return "allow", "ok"


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        d, r = decide(payload)
    except Exception as e:  # fail closed
        d, r = "deny", f"policy gate error: {type(e).__name__}"
    print(json.dumps({"decision": d, "reason": r}))
