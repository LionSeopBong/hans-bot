import json
import os
from pathlib import Path

TASK_DIR = Path(__file__).parent / "board" / "tasks"
FINISHED = {"done", "failed", "cancelled"}


def save_task(rec: dict) -> None:
    """Only the server writes task records; sessions never touch this folder."""
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    path = TASK_DIR / f"{rec['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def unfinished_tasks() -> list[dict]:
    if not TASK_DIR.exists():
        return []
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(TASK_DIR.glob("*.json"))]
    return [r for r in recs if r.get("status") not in FINISHED]
