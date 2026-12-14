import asyncio
import json
import logging
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

import audit
import checks
from claude_runner import ClaudeNotFound, ClaudeRun, chat_args
import git_ops
from pipeline import TaskHandle, run_task

ROOT = Path(__file__).parent
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if (ROOT / "VERSION").exists() else "0"
CFG = json.loads((ROOT / "hub.config.json").read_text(encoding="utf-8"))
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
ALLOWED_ORIGINS = {f"http://127.0.0.1:{CFG['port']}", f"http://localhost:{CFG['port']}"}

log = logging.getLogger("hub")
check_task: asyncio.Task | None = None
targets: list[dict] = []


def start_checks() -> None:
    global check_task
    check_task = asyncio.create_task(checks.run_checks(CFG))


async def refresh_targets() -> None:
    global targets
    targets = await asyncio.to_thread(checks.discover_targets, CFG)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    start_checks()
    await refresh_targets()
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    # Browsers do not apply same-origin rules to WebSockets, so check it here.
    if ws.headers.get("origin") not in ALLOWED_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()

    cancel_current = None  # cancels whichever chat or task started last
    task: asyncio.Task | None = None

    async def emit(msg: dict):
        # The browser may close mid-run; that is expected, so log it instead of raising.
        try:
            await ws.send_json(msg)
        except (WebSocketDisconnect, RuntimeError):
            log.info("client gone, dropped %s", msg.get("type"))

    async def send_checks():
        await emit({"type": "checks", "items": await asyncio.shield(check_task)})

    async def do_chat(prompt: str, session_id: str | None, cwd: str):
        nonlocal cancel_current
        run = ClaudeRun(cwd, chat_args(CFG))
        cancel_current = run.cancel
        try:
            done = await run.run(prompt, session_id, emit)
            if done is not None and not done["is_error"]:
                missing = await git_ops.unknown_hashes(done["result"], cwd)
                if missing:
                    await emit({"type": "warn", "message":
                                "응답에 이 저장소에서 확인되지 않는 커밋 해시가 있습니다. 잘못 옮겨 적었을 수 있으니 "
                                "사용하기 전에 확인하세요: " + ", ".join(missing)})
        except ClaudeNotFound as e:
            await emit({"type": "error", "message": str(e)})
        except Exception as e:  # reported to the UI and re-raised into the task log
            await emit({"type": "error", "message": f"서버 오류: {e!r}"})
            raise

    async def do_task(repo: str, prompt: str):
        nonlocal cancel_current
        handle = TaskHandle()
        cancel_current = handle.cancel
        try:
            await run_task(CFG, repo, prompt, emit, handle)
        except ClaudeNotFound as e:
            await emit({"type": "error", "message": str(e)})

    await emit({"type": "hello", "repos": list(CFG["repos"]), "push": CFG["permissions"]["push"],
                "targets": targets, "version": VERSION})
    asyncio.create_task(send_checks())

    try:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            busy = task is not None and not task.done()
            if kind == "send":
                if busy:
                    await emit({"type": "error", "message": "이미 실행 중입니다."})
                    continue
                prompt = (msg.get("text") or "").strip()
                sid = msg.get("session_id")
                if not prompt:
                    continue
                if sid is not None and not UUID_RE.match(sid):
                    await emit({"type": "error", "message": "세션 ID 형식이 올바르지 않습니다."})
                    continue
                cwd = msg.get("cwd")
                if cwd not in {t["path"] for t in targets}:
                    await emit({"type": "error", "message": "등록되지 않은 조사 폴더입니다."})
                    continue
                task = asyncio.create_task(do_chat(prompt, sid, cwd))
            elif kind == "task":
                if busy:
                    await emit({"type": "error", "message": "이미 실행 중입니다."})
                    continue
                prompt = (msg.get("text") or "").strip()
                repo = msg.get("repo")
                if not prompt:
                    continue
                if repo not in CFG["repos"]:
                    await emit({"type": "error", "message": f"등록되지 않은 저장소입니다: {repo}"})
                    continue
                task = asyncio.create_task(do_task(repo, prompt))
            elif kind == "cancel":
                if busy and cancel_current is not None:
                    cancel_current()
            elif kind == "audit":
                await emit({"type": "audit", **await asyncio.to_thread(audit.build_report)})
            elif kind == "recheck":
                await refresh_targets()
                await emit({"type": "targets", "targets": targets})
                start_checks()
                asyncio.create_task(send_checks())
    except WebSocketDisconnect:
        pass
    finally:
        if cancel_current is not None:
            cancel_current()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    print(f"hub version {VERSION}")
    uvicorn.run(app, host=CFG["host"], port=CFG["port"])
