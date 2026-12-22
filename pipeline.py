import json
import re
import time
from pathlib import Path

import board
import git_ops
from claude_runner import ClaudeRun, skills_dir
from git_ops import StageError

ROOT = Path(__file__).parent
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
TYPES = ["feat", "fix", "chore", "refactor", "docs", "test", "perf", "style", "ci"]
SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": TYPES},
        "slug": {"type": "string", "description": "영문 소문자 kebab-case, 40자 이하"},
        "commit_subject": {"type": "string"},
        "commit_body": {"type": "string"},
        "pr_title": {"type": "string"},
        "pr_body": {"type": "string"},
        "title": {"type": "string", "description": "작업 한 줄 제목 (보드 카드에 보임)"},
        "summary": {"type": "string", "description": "무엇을 했고, 무엇을 알게 됐고, 남은 것. 10줄 이내. 다음 작업이 읽는다"},
    },
    "required": ["type", "slug", "commit_subject", "commit_body", "pr_title", "pr_body", "title", "summary"],
}


class Cancelled(Exception):
    pass


class TaskHandle:
    def __init__(self):
        self.cancelled = False
        self.run: ClaudeRun | None = None

    def cancel(self):
        self.cancelled = True
        if self.run is not None:
            self.run.cancel()


def rule_path(folder: str) -> str:
    """Folder -> permission-rule path. Absolute paths use `//`, Windows `D:\\x` becomes `//d/x`."""
    p = folder.replace("\\", "/").rstrip("/")
    m = re.match(r"^([A-Za-z]):(/.*)?$", p)
    if m:
        return f"//{m.group(1).lower()}{m.group(2) or ''}"
    if p.startswith("/") and not p.startswith("//"):
        return "/" + p
    return p


def implement_args(cfg: dict, repo: dict) -> list[str]:
    tools = ["Read", "Grep", "Glob", "Edit", "Write"]
    allowed = list(tools)
    if repo.get("bashAllow"):
        tools.append("Bash")
        allowed += [f"Bash({pattern})" for pattern in repo["bashAllow"]]
    args = ["--restricted", "--permission-mode", "dontAsk",
            "--tools", ",".join(tools), "--allowedTools", ",".join(allowed),
            "--strict-mcp-config", "--disable-slash-commands",
            "--max-budget-usd", str(cfg["taskBudgetUsd"]),
            "--append-system-prompt-file", str(skills_dir(cfg) / "implement.md"),
            "--json-schema", json.dumps(SCHEMA)]
    # Task documents (e.g. 작업 문서) are readable to the session but never writable.
    read_only = cfg.get("readOnlyDirs") or []
    denied = []
    for folder in read_only:
        args += ["--add-dir", folder]
        rp = rule_path(folder)
        denied += [f"Edit({rp}/**)", f"Write({rp}/**)"]
    if denied:
        args += ["--disallowedTools", ",".join(denied)]
    return args


def validate(result: dict) -> None:
    for key in SCHEMA["required"]:
        if not isinstance(result.get(key), str) or not result[key].strip():
            raise StageError("implement", f"구현 세션 결과에 `{key}` 값이 비어 있습니다.")
    if result["type"] not in TYPES:
        raise StageError("implement", f"허용되지 않은 type: {result['type']}")
    if not SLUG_RE.match(result["slug"]) or len(result["slug"]) > 40:
        raise StageError("implement", f"브랜치 slug 형식이 올바르지 않습니다: {result['slug']}")


async def run_task(cfg: dict, repo_name: str, prompt: str, emit, handle: TaskHandle,
                   task_id: str | None = None) -> None:
    repo = cfg["repos"][repo_name]
    task_id = task_id or time.strftime("%Y%m%d-%H%M%S")
    raw_emit = emit

    async def emit(msg: dict):
        # Several tasks share one event stream, so every event says which task it belongs to.
        await raw_emit({**msg, "task_id": task_id})

    rec ={"id": task_id, "repo": repo_name, "prompt": prompt, "status": "running",
           "stages": {}, "worktree": None, "branch": None, "pr": None}
    board.save_task(rec)

    async def st(name: str, status: str, detail: str = ""):
        rec["stages"][name] = status
        board.save_task(rec)
        await emit({"type": "stage", "stage": name, "status": status, "detail": detail})

    def check_cancel():
        if handle.cancelled:
            raise Cancelled()

    current = "worktree"
    try:
        await emit({"type": "task_start", "id": task_id, "repo": repo_name})

        # 1. worktree
        await st("worktree", "running")
        wt = Path(cfg["worktreeRoot"]) / repo_name / task_id
        temp_branch = f"hub/{task_id}"
        await git_ops.create_worktree(repo["path"], repo["baseBranch"], wt, temp_branch)
        rec["worktree"], rec["branch"] = str(wt), temp_branch
        await st("worktree", "done", str(wt))
        check_cancel()

        # 2. implement
        current = "implement"
        await st("implement", "running")
        errors: list[str] = []

        async def forward(msg: dict):
            if msg["type"] in ("text", "tool"):
                await emit({**msg, "type": "task_" + msg["type"]})
            elif msg["type"] == "error":
                errors.append(msg["message"])

        handle.run = ClaudeRun(str(wt), implement_args(cfg, repo))
        done = await handle.run.run(prompt, None, forward)
        check_cancel()
        if errors:
            raise StageError("implement", "\n".join(errors))
        if done is None or done["is_error"] or not isinstance(done.get("structured"), dict):
            raise StageError("implement", "구현 세션이 구조화된 결과 없이 끝났습니다.\n" + (done or {}).get("result", ""))
        result = done["structured"]
        validate(result)
        rec["cost_usd"] = done.get("cost_usd")
        rec["title"] = result["title"]
        rec["summary"] = result["summary"]
        await st("implement", "done", result["summary"])

        # 3. commit
        current = "commit"
        await st("commit", "running")
        paths = await git_ops.stage_all(wt)
        if not paths:
            for name in ("commit", "push", "pr"):
                await st(name, "skipped", "변경이 없어 건너뛰었습니다." if name == "commit" else "")
            rec["status"] = "done"
            board.save_task(rec)
            await emit({"type": "task_end", "ok": True, "note": "변경이 없어 종료했습니다.\n" + result["summary"]})
            return
        bad = git_ops.blocked(paths, cfg["neverCommit"])
        if bad:
            await git_ops.unstage(wt)
            raise StageError("commit", "커밋 금지 경로가 변경되어 중단했습니다:\n" + "\n".join(bad))
        await git_ops.commit(wt, result["commit_subject"], result["commit_body"])
        branch = f"{result['type']}/{result['slug']}"
        if await git_ops.branch_exists(repo["path"], branch):
            branch += f"-{task_id[-6:]}"
        await git_ops.rename_branch(wt, temp_branch, branch)
        rec["branch"] = branch
        await st("commit", "done", f"{branch} ({len(paths)}개 파일)")
        check_cancel()

        # 4. push
        current = "push"
        if not cfg["permissions"]["push"]:
            await st("push", "skipped", "permissions.push 가 꺼져 있어 push 하지 않았습니다.")
            await st("pr", "skipped", "push 하지 않아 PR 을 만들지 않았습니다.")
            rec["status"] = "done"
            board.save_task(rec)
            await emit({"type": "task_end", "ok": True, "note": f"커밋까지 완료: 브랜치 {branch}, 폴더 {wt}"})
            return
        await st("push", "running")
        await git_ops.push(wt, branch)
        await st("push", "done", branch)
        check_cancel()

        # 5. PR
        current = "pr"
        await st("pr", "running")
        url = await git_ops.pr_create(wt, repo["baseBranch"], branch, result["pr_title"], result["pr_body"])
        rec["pr"] = url
        board.save_task(rec)
        status = await git_ops.pr_status(wt, url)
        await st("pr", "done", url)
        rec["status"] = "done"
        board.save_task(rec)
        await emit({"type": "pr", **status})
        await emit({"type": "task_end", "ok": True, "note": ""})

    except Cancelled:
        rec["status"] = "cancelled"
        board.save_task(rec)
        await st(current, "cancelled")
        await emit({"type": "task_end", "ok": False, "note": "중단했습니다."})
    except StageError as e:
        rec["status"] = "failed"
        board.save_task(rec)
        await st(e.stage, "failed", e.message)
        await emit({"type": "task_end", "ok": False, "note": f"{e.stage} 단계에서 멈췄습니다. 작업 폴더는 남겨 두었습니다."})
    except Exception as e:
        rec["status"] = "failed"
        board.save_task(rec)
        await st(current, "failed", f"서버 오류: {e!r}")
        await emit({"type": "task_end", "ok": False, "note": "서버 오류"})
        raise
