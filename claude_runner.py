import asyncio
import json
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

LOG_DIR = Path(__file__).parent / "logs"

Emit = Callable[[dict], Awaitable[None]]


class ClaudeNotFound(Exception):
    pass


# Read-only git. Each entry is matched as a whole command; compound commands and
# output-writing flags are not allowed. Branch/remote/stash use exact forms because
# their other forms delete or modify.
GIT_READ = ["git log:*", "git show:*", "git diff:*", "git status:*", "git blame:*",
            "git shortlog:*", "git rev-list:*", "git rev-parse:*", "git ls-files:*",
            "git describe:*", "git merge-base:*", "git worktree list", "git stash list",
            "git remote -v", "git branch", "git branch -a", "git branch -r",
            "git branch -vv", "git branch --show-current"]
GIT_DENY = ["git * --output*"]
DEFAULT_SKILLS = Path(__file__).parent / "skills"


def skills_dir(cfg: dict) -> Path:
    """Role prompts live in the rules folder Hans edits (cfg["skillsDir"]); the repo copy is the default."""
    d = cfg.get("skillsDir")
    return Path(d) if d and Path(d).is_dir() else DEFAULT_SKILLS


def chat_args(cfg: dict) -> list[str]:
    """Inspect mode: read files anywhere under the registered roots plus read-only git."""
    allowed = ["Read", "Grep", "Glob"] + [f"Bash({p})" for p in GIT_READ]
    denied = [f"Read({p})" for p in cfg["denyRead"]] + [f"Bash({p})" for p in GIT_DENY]
    # Inspect answers are reading and summarizing, so a lighter model is enough and costs
    # about half. A resumed conversation keeps the same model so the prompt cache stays warm.
    args = ["--model", cfg.get("inspectModel", "sonnet"),
            "--permission-mode", "dontAsk",
            "--tools", "Read,Grep,Glob,Bash",
            "--allowedTools", ",".join(allowed),
            "--max-budget-usd", str(cfg["inspectBudgetUsd"]),
            "--append-system-prompt-file", str(skills_dir(cfg) / "inspect.md"),
            "--strict-mcp-config", "--disable-slash-commands"]
    if denied:
        args += ["--disallowedTools", ",".join(denied)]
    for root in cfg["roots"]:
        args += ["--add-dir", root]
    return args


class ClaudeRun:
    """One Claude Code turn: `claude -p` with the prompt on stdin, stream-json out."""

    def __init__(self, cwd: str, args: list[str]):
        self.cwd = cwd
        self.args = args
        self.proc: asyncio.subprocess.Process | None = None
        self.cancelled = False

    def _command(self, session_id: str | None) -> list[str]:
        exe = shutil.which("claude")
        if exe is None:
            raise ClaudeNotFound("claude 실행 파일을 PATH에서 찾지 못했습니다.")
        cmd = [exe, "-p", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", *self.args]
        if session_id:
            cmd += ["--resume", session_id]
        if exe.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd", "/c"] + cmd
        return cmd

    async def run(self, prompt: str, session_id: str | None, emit: Emit) -> dict | None:
        """Streams events through emit and returns the final `done` event, if any."""
        LOG_DIR.mkdir(exist_ok=True)
        log_path = LOG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.jsonl"
        stderr_tail: list[str] = []

        self.proc = await asyncio.create_subprocess_exec(
            *self._command(session_id),
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self.proc.stdin.write(prompt.encode("utf-8"))
        await self.proc.stdin.drain()
        self.proc.stdin.close()

        async def read_stderr():
            async for raw in self.proc.stderr:
                stderr_tail.append(raw.decode("utf-8", "replace").rstrip())
                del stderr_tail[:-20]

        stderr_task = asyncio.create_task(read_stderr())
        done: dict | None = None
        with log_path.open("w", encoding="utf-8") as log:
            async for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                log.write(line + "\n")
                log.flush()
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    await emit({"type": "error", "message": f"해석할 수 없는 출력: {line[:200]}"})
                    continue
                out = self._translate(event)
                if out is not None:
                    if out["type"] == "done":
                        done = out
                    await emit(out)

        code = await self.proc.wait()
        await stderr_task
        if self.cancelled:
            await emit({"type": "cancelled"})
        elif code != 0 or done is None:
            tail = "\n".join(stderr_tail) or "(stderr 없음)"
            await emit({"type": "error",
                        "message": f"Claude Code 가 코드 {code} 로 끝났습니다.\n{tail}"})
        return done

    @staticmethod
    def _translate(event: dict) -> dict | None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return {"type": "session", "session_id": event.get("session_id")}
        if kind == "stream_event":
            inner = event.get("event", {})
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta", {})
                if delta.get("type") == "text_delta":
                    return {"type": "text", "text": delta.get("text", "")}
            if inner.get("type") == "content_block_start":
                block = inner.get("content_block", {})
                if block.get("type") == "tool_use":
                    return {"type": "tool", "name": block.get("name", "?")}
            return None
        if kind == "result":
            return {"type": "done",
                    "session_id": event.get("session_id"),
                    "is_error": bool(event.get("is_error")),
                    "result": event.get("result", ""),
                    "structured": event.get("structured_output"),
                    "cost_usd": event.get("total_cost_usd")}
        return None

    def cancel(self) -> None:
        if self.proc is None or self.proc.returncode is not None:
            return
        self.cancelled = True
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                           capture_output=True, check=False)
        else:
            self.proc.terminate()
