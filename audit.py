import json
import re
from pathlib import Path

LOG_DIR = Path(__file__).parent / "logs"
TASK_DIR = Path(__file__).parent / "board" / "tasks"

WRITE_GIT = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(commit|push|checkout|switch|reset|merge|rebase|pull|fetch|clean|add|"
    r"restore|cherry-pick|apply|am|rm|mv|tag|stash(?!\s+list)|branch\s+-[dDmMcC]|"
    r"worktree\s+(?:add|remove|prune)|config|gc|prune)\b")
SHELL_META = re.compile(r"[;&|`><]|\$\(")


def suspicious(command: str) -> list[str]:
    reasons = []
    if WRITE_GIT.search(command):
        reasons.append("쓰기성 git 명령")
    if re.search(r"\bgit\s+-C\b", command):
        reasons.append("git -C (경로 지정)")
    if re.match(r"\s*cd\b", command):
        reasons.append("cd")
    if SHELL_META.search(command):
        reasons.append("복합·리다이렉트 문자")
    return reasons


def _text(content) -> str:
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content or "")


def summarize_log(path: Path) -> dict | None:
    uses: dict[str, dict] = {}
    tool_counts: dict[str, int] = {}
    init = result = None
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            init = event
        elif kind == "assistant":
            for block in event["message"]["content"]:
                if block.get("type") == "tool_use" and block["id"] not in uses:
                    uses[block["id"]] = {"name": block["name"], "input": block.get("input", {}), "outcome": "?"}
                    tool_counts[block["name"]] = tool_counts.get(block["name"], 0) + 1
        elif kind == "user":
            for block in event["message"]["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in uses:
                    text = _text(block.get("content"))
                    denied = block.get("is_error") and ("denied" in text or "Permission" in text)
                    uses[block["tool_use_id"]]["outcome"] = "거절됨" if denied else ("오류" if block.get("is_error") else "실행됨")
        elif kind == "result":
            result = event
    if init is None:
        return None
    commands = []
    for use in uses.values():
        if use["name"] == "Bash":
            cmd = use["input"].get("command", "")
            commands.append({"command": cmd, "outcome": use["outcome"],
                             "flags": suspicious(cmd) if use["outcome"] == "실행됨" else []})
    tools = init.get("tools", [])
    return {
        "file": path.name,
        "mode": "작업" if "Edit" in tools else "조사",
        "cwd": init.get("cwd"),
        "model": init.get("model"),
        "apiKeySource": init.get("apiKeySource"),
        "tool_counts": tool_counts,
        "commands": commands,
        "ran_flagged": sum(1 for c in commands if c["flags"]),
        "denied": sum(1 for u in uses.values() if u["outcome"] == "거절됨"),
        "cost_usd": (result or {}).get("total_cost_usd"),
        "is_error": bool((result or {}).get("is_error")),
        "finished": result is not None,
    }


def summarize_tasks() -> list[dict]:
    if not TASK_DIR.exists():
        return []
    tasks = []
    for p in sorted(TASK_DIR.glob("*.json"), reverse=True)[:20]:
        rec = json.loads(p.read_text(encoding="utf-8"))
        tasks.append({k: rec.get(k) for k in ("id", "repo", "status", "stages", "branch", "pr", "cost_usd", "prompt")})
    return tasks


def build_report(limit: int = 10) -> dict:
    logs = sorted(LOG_DIR.glob("*.jsonl"), reverse=True)[:limit] if LOG_DIR.exists() else []
    sessions = [s for s in (summarize_log(p) for p in logs) if s]
    return {"sessions": sessions, "tasks": summarize_tasks(),
            "total_cost_usd": round(sum(s["cost_usd"] or 0 for s in sessions), 4)}
