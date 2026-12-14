import asyncio
import fnmatch
import json
import re
from pathlib import Path


class StageError(Exception):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.message = message


async def run(cmd: list[str], cwd: str | Path, stage: str, stdin: str | None = None) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError:
        raise StageError(stage, f"{cmd[0]} 실행 파일을 찾지 못했습니다.")
    out, err = await proc.communicate(stdin.encode("utf-8") if stdin is not None else None)
    if proc.returncode != 0:
        text = (err or out).decode("utf-8", "replace").strip()
        raise StageError(stage, f"`{' '.join(cmd[:3])}` 실패 (코드 {proc.returncode})\n{text}")
    return out.decode("utf-8", "replace")


async def create_worktree(repo: str, base_branch: str, wt: Path, temp_branch: str) -> None:
    wt.parent.mkdir(parents=True, exist_ok=True)
    await run(["git", "fetch", "origin", base_branch], repo, "worktree")
    await run(["git", "worktree", "add", "-b", temp_branch, str(wt), f"origin/{base_branch}"],
              repo, "worktree")


async def stage_all(wt: Path) -> list[str]:
    await run(["git", "add", "-A"], wt, "commit")
    out = await run(["git", "-c", "core.quotepath=false", "diff", "--cached", "--name-only"],
                    wt, "commit")
    return [line for line in out.splitlines() if line]


async def unstage(wt: Path) -> None:
    await run(["git", "reset", "-q"], wt, "commit")


def blocked(paths: list[str], patterns: list[str]) -> list[str]:
    """A pattern ending in '/' blocks a directory prefix; others are fnmatch globs on the path."""
    hits = []
    for path in paths:
        for pat in patterns:
            if (pat.endswith("/") and (path.startswith(pat) or f"/{pat}" in f"/{path}")) \
                    or fnmatch.fnmatch(path, pat):
                hits.append(path)
                break
    return hits


async def commit(wt: Path, subject: str, body: str) -> None:
    message = subject + ("\n\n" + body if body.strip() else "") + "\n"
    await run(["git", "commit", "-F", "-"], wt, "commit", stdin=message)


async def branch_exists(repo: str, branch: str) -> bool:
    try:
        await run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo, "branch")
        return True
    except StageError:
        return False


async def rename_branch(wt: Path, old: str, new: str) -> None:
    await run(["git", "branch", "-m", old, new], wt, "commit")


async def push(wt: Path, branch: str) -> None:
    await run(["git", "push", "-u", "origin", branch], wt, "push")


async def pr_create(wt: Path, base: str, branch: str, title: str, body: str) -> str:
    out = await run(["gh", "pr", "create", "--base", base, "--head", branch,
                     "--title", title, "--body-file", "-"], wt, "pr", stdin=body)
    urls = [line.strip() for line in out.splitlines() if line.strip().startswith("http")]
    if not urls:
        raise StageError("pr", f"PR 주소를 찾지 못했습니다. gh 출력:\n{out.strip()}")
    return urls[-1]


async def pr_status(wt: Path, url: str) -> dict:
    out = await run(["gh", "pr", "view", url, "--json",
                     "url,state,reviewDecision,statusCheckRollup"], wt, "pr")
    data = json.loads(out)
    ok = fail = pending = 0
    for check in data.get("statusCheckRollup") or []:
        conclusion = (check.get("conclusion") or "").upper()
        if conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            ok += 1
        elif conclusion in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
            fail += 1
        else:
            pending += 1
    return {"url": data.get("url", url), "state": data.get("state"),
            "review": data.get("reviewDecision") or "리뷰 없음",
            "checks": {"ok": ok, "fail": fail, "pending": pending}}


HASH_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


async def unknown_hashes(text: str, cwd: str | Path) -> list[str]:
    """Commit-hash-looking tokens in `text` that do not exist in the repo at `cwd`.

    Models can mistype a hash while copying it, so every hash shown to the user is checked.
    Returns an empty list when cwd is not a git repo, since nothing can be verified there.
    """
    candidates = {h for h in HASH_RE.findall(text)
                  if re.search(r"\d", h) and re.search(r"[a-f]", h)}
    if not candidates:
        return []
    try:
        await run(["git", "rev-parse", "--git-dir"], cwd, "hash")
    except StageError:
        return []
    missing = []
    for h in sorted(candidates):
        try:
            await run(["git", "rev-parse", "--verify", "--quiet", f"{h}^{{commit}}"], cwd, "hash")
        except StageError:
            missing.append(h)
    return missing
