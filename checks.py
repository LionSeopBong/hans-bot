import os
import shutil
from pathlib import Path

import board
import git_ops
from git_ops import StageError


def item(name: str, level: str, detail: str) -> dict:
    return {"name": name, "level": level, "detail": detail}


async def _version(cmd: list[str], label: str) -> dict:
    try:
        out = await git_ops.run(cmd, ".", label)
    except StageError as e:
        return item(label, "fail", e.message)
    return item(label, "ok", out.strip().splitlines()[0])


async def run_checks(cfg: dict) -> list[dict]:
    """Read-only startup checks. Reports problems; never fixes anything."""
    results: list[dict] = []

    exe = shutil.which("claude")
    if exe is None:
        results.append(item("claude", "fail", "PATH 에서 찾지 못했습니다."))
    else:
        r = await _version(["claude", "--version"], "claude")
        if r["level"] == "ok" and exe.lower().endswith((".cmd", ".bat")):
            r = item("claude", "warn", f"{r['detail']} (.cmd 실행 파일이라 작업 실행의 JSON 인자 전달이 실패할 수 있습니다)")
        results.append(r)
    results.append(await _version(["git", "--version"], "git"))
    results.append(await _version(["gh", "--version"], "gh"))
    try:
        await git_ops.run(["gh", "auth", "status"], ".", "gh-auth")
        results.append(item("gh 로그인", "ok", "로그인되어 있습니다."))
    except StageError as e:
        results.append(item("gh 로그인", "fail", e.message))

    results.append(item("push", "ok" if cfg["permissions"]["push"] else "warn",
                        "켜짐: 작업 완료 시 push 하고 PR 을 만듭니다." if cfg["permissions"]["push"]
                        else "꺼짐: 작업은 커밋까지만 합니다."))

    for name, repo in cfg["repos"].items():
        label = f"저장소 {name}"
        path = Path(repo["path"])
        if not path.is_dir():
            results.append(item(label, "fail", f"폴더가 없습니다: {path}"))
            continue
        try:
            await git_ops.run(["git", "rev-parse", "--is-inside-work-tree"], path, label)
            await git_ops.run(["git", "rev-parse", "--verify", "--quiet",
                               f"refs/remotes/origin/{repo['baseBranch']}"], path, label)
            dirty = (await git_ops.run(["git", "status", "--porcelain"], path, label)).strip()
        except StageError as e:
            results.append(item(label, "fail", e.message))
            continue
        results.append(item(label, "warn" if dirty else "ok",
                            "작업 폴더에 커밋되지 않은 변경이 있습니다." if dirty else f"정상 (기준 {repo['baseBranch']})"))

    for root in cfg["roots"]:
        results.append(item(f"조사 폴더 {root}", "ok" if Path(root).is_dir() else "fail",
                            "접근할 수 있습니다." if Path(root).is_dir() else "폴더가 없습니다."))

    left = board.unfinished_tasks()
    if left:
        results.append(item("미완료 작업", "warn",
                            ", ".join(f"{t['id']}({t['repo']})" for t in left)))
    else:
        results.append(item("미완료 작업", "ok", "없음"))
    return results


SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".git", "bin", "obj"}


def discover_targets(cfg: dict, max_depth: int = 4) -> list[dict]:
    """Registered roots plus every git repo or worktree found under them."""
    skip_root = os.path.normcase(os.path.abspath(cfg["worktreeRoot"]))
    found: dict[str, str] = {}
    for root in cfg["roots"]:
        root_abs = os.path.abspath(root)
        found[root_abs] = os.path.basename(root_abs) or root_abs
        base_depth = root_abs.rstrip("\\/").count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root_abs):
            if os.path.normcase(dirpath) == skip_root:
                dirnames[:] = []
                continue
            if dirpath != root_abs and (".git" in dirnames or ".git" in filenames):
                found[dirpath] = os.path.relpath(dirpath, root_abs)
                dirnames[:] = []
                continue
            if dirpath.rstrip("\\/").count(os.sep) - base_depth >= max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
    return [{"label": label, "path": path} for path, label in sorted(found.items())][:200]
