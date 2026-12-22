import asyncio
import logging
import time
from collections import deque
from typing import Awaitable, Callable

import board
import pipeline
from claude_runner import ClaudeNotFound
from pipeline import TaskHandle

log = logging.getLogger("hub.tasks")

Callback = Callable[[dict], Awaitable[None]]


class _Entry:
    def __init__(self, task_id: str, repo: str, prompt: str):
        self.task_id = task_id
        self.repo = repo
        self.prompt = prompt
        self.status = "queued"  # queued -> running
        self.handle = TaskHandle()
        self.task: asyncio.Task | None = None

    def info(self) -> dict:
        return {"task_id": self.task_id, "repo": self.repo, "prompt": self.prompt, "status": self.status}


class TaskManager:
    """Owns every implement task for the server's lifetime, independent of browser connections.

    At most cfg["maxParallel"] tasks run at once; the rest wait in a FIFO queue.
    All task events go to every subscriber, each tagged with "task_id".
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.max_parallel = max(1, int(cfg.get("maxParallel") or 3))
        self._entries: dict[str, _Entry] = {}  # queued and running, in start order
        self._queue: deque[str] = deque()
        self._subs: list[Callback] = []

    # --- subscribers -------------------------------------------------------
    def subscribe(self, callback: Callback) -> None:
        if callback not in self._subs:
            self._subs.append(callback)

    def unsubscribe(self, callback: Callback) -> None:
        if callback in self._subs:
            self._subs.remove(callback)

    async def _broadcast(self, msg: dict) -> None:
        for cb in list(self._subs):
            try:
                await cb(msg)
            except Exception:  # one broken subscriber must not stop the task
                log.exception("subscriber failed on %s", msg.get("type"))

    # --- tasks -------------------------------------------------------------
    def _new_id(self) -> str:
        base = time.strftime("%Y%m%d-%H%M%S")
        task_id, n = base, 1
        # Two tasks in the same second would share a worktree folder and record file.
        while task_id in self._entries or (board.TASK_DIR / f"{task_id}.json").exists():
            n += 1
            task_id = f"{base}-{n}"
        return task_id

    def running_count(self) -> int:
        return sum(1 for e in self._entries.values() if e.status == "running")

    def list_active(self) -> list[dict]:
        return [e.info() for e in self._entries.values()]

    async def start_task(self, repo: str, prompt: str) -> str:
        entry = _Entry(self._new_id(), repo, prompt)
        self._entries[entry.task_id] = entry
        self._queue.append(entry.task_id)
        if self.running_count() >= self.max_parallel:
            await self._broadcast({"type": "task_queued", "task_id": entry.task_id, "repo": repo,
                                   "position": len(self._queue)})
        self._pump()
        return entry.task_id

    def _pump(self) -> None:
        while self._queue and self.running_count() < self.max_parallel:
            entry = self._entries[self._queue.popleft()]
            entry.status = "running"
            entry.task = asyncio.create_task(self._run(entry))

    async def _run(self, entry: _Entry) -> None:
        try:
            await pipeline.run_task(self.cfg, entry.repo, entry.prompt, self._broadcast,
                                    entry.handle, task_id=entry.task_id)
        except ClaudeNotFound as e:
            await self._broadcast({"type": "error", "message": str(e), "task_id": entry.task_id})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("task %s failed", entry.task_id)
        finally:
            self._entries.pop(entry.task_id, None)
            self._pump()

    async def cancel(self, task_id: str) -> bool:
        entry = self._entries.get(task_id)
        if entry is None:
            return False
        if entry.status == "queued":
            self._queue.remove(task_id)
            del self._entries[task_id]
            await self._broadcast({"type": "task_end", "ok": False, "note": "대기 중에 취소했습니다.",
                                   "task_id": task_id})
        else:
            entry.handle.cancel()
        return True

    def shutdown(self) -> None:
        """Server is stopping: drop the queue and stop running Claude processes."""
        self._queue.clear()
        for entry in list(self._entries.values()):
            if entry.status == "running":
                entry.handle.cancel()
