"""TaskManager tests. Claude is never launched: run_task (or its Claude/git parts) is faked."""
import asyncio

import pytest

import board
import git_ops
import pipeline
from task_manager import TaskManager


@pytest.fixture(autouse=True)
def tmp_board(tmp_path, monkeypatch):
    monkeypatch.setattr(board, "TASK_DIR", tmp_path / "tasks")


def make_cfg(tmp_path, **extra):
    return {"repos": {"r": {"path": str(tmp_path / "repo"), "baseBranch": "main"}},
            "worktreeRoot": str(tmp_path / "wt"), "taskBudgetUsd": 1, "neverCommit": [],
            "permissions": {"push": False}, **extra}


def fake_runner(gates: dict, started: list):
    """A run_task stand-in that waits until the test releases it (or the handle is cancelled)."""
    async def run_task(cfg, repo_name, prompt, emit, handle, task_id=None):
        started.append(task_id)
        await emit({"type": "task_start", "id": task_id, "repo": repo_name, "task_id": task_id})
        gate = gates.setdefault(task_id, asyncio.Event())
        while not gate.is_set() and not handle.cancelled:
            await asyncio.sleep(0.01)
        ok = not handle.cancelled
        await emit({"type": "task_end", "ok": ok, "note": "", "task_id": task_id})
    return run_task


async def settle():
    for _ in range(10):
        await asyncio.sleep(0.01)


def test_over_limit_waits_then_starts(tmp_path, monkeypatch):
    gates, started, events = {}, [], []
    monkeypatch.setattr(pipeline, "run_task", fake_runner(gates, started))

    async def main():
        mgr = TaskManager(make_cfg(tmp_path, maxParallel=2))

        async def sub(m):
            events.append(m)
        mgr.subscribe(sub)

        ids = [await mgr.start_task("r", f"p{i}") for i in range(3)]
        assert len(set(ids)) == 3  # same-second starts still get distinct ids
        await settle()
        assert started == ids[:2]
        assert [a["status"] for a in mgr.list_active()] == ["running", "running", "queued"]
        assert any(e["type"] == "task_queued" and e["task_id"] == ids[2] for e in events)

        gates[ids[0]].set()
        await settle()
        assert started == ids  # the queued one started once a slot opened
        assert [a["task_id"] for a in mgr.list_active()] == ids[1:]

        for i in ids[1:]:
            gates[i].set()
        await settle()
        assert mgr.list_active() == []

    asyncio.run(main())


def test_default_limit_is_three(tmp_path):
    assert TaskManager(make_cfg(tmp_path)).max_parallel == 3


def test_cancel_running_and_queued(tmp_path, monkeypatch):
    gates, started, events = {}, [], []
    monkeypatch.setattr(pipeline, "run_task", fake_runner(gates, started))

    async def main():
        mgr = TaskManager(make_cfg(tmp_path, maxParallel=1))

        async def sub(m):
            events.append(m)
        mgr.subscribe(sub)

        a = await mgr.start_task("r", "a")
        b = await mgr.start_task("r", "b")
        await settle()
        assert started == [a]

        assert await mgr.cancel(b)  # queued: removed without ever starting
        ends = [e for e in events if e["type"] == "task_end"]
        assert ends == [{"type": "task_end", "ok": False, "note": "대기 중에 취소했습니다.", "task_id": b}]

        assert await mgr.cancel(a)  # running: handle.cancel() stops it
        await settle()
        assert started == [a]
        assert mgr.list_active() == []
        assert {"type": "task_end", "ok": False, "note": "", "task_id": a} in events
        assert not await mgr.cancel("nope")

    asyncio.run(main())


def test_real_run_task_tags_every_event(tmp_path, monkeypatch):
    """Runs the real pipeline.run_task with Claude and git faked; every event must carry task_id."""
    class FakeRun:
        def __init__(self, cwd, args):
            pass

        async def run(self, prompt, session_id, emit):
            await emit({"type": "text", "text": "working"})
            await emit({"type": "tool", "name": "Edit"})
            return {"is_error": False, "result": "", "cost_usd": 0.0,
                    "structured": {"type": "chore", "slug": "x", "commit_subject": "s", "commit_body": "b",
                                   "pr_title": "t", "pr_body": "b", "summary": "nothing"}}

        def cancel(self):
            pass

    async def fake_worktree(*a, **k):
        return None

    async def no_changes(*a, **k):
        return []

    monkeypatch.setattr(pipeline, "ClaudeRun", FakeRun)
    monkeypatch.setattr(git_ops, "create_worktree", fake_worktree)
    monkeypatch.setattr(git_ops, "stage_all", no_changes)

    events = []

    async def main():
        mgr = TaskManager(make_cfg(tmp_path))

        async def sub(m):
            events.append(m)
        mgr.subscribe(sub)
        tid = await mgr.start_task("r", "do it")
        await settle()
        return tid

    tid = asyncio.run(main())
    kinds = [e["type"] for e in events]
    assert kinds[0] == "task_start" and kinds[-1] == "task_end"
    assert {"stage", "task_text", "task_tool"} <= set(kinds)
    assert all(e.get("task_id") == tid for e in events)
    assert (board.TASK_DIR / f"{tid}.json").exists()
