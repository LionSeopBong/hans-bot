r"""Apply the newest hub zip over this folder. Run with the hub server stopped.

  .venv\Scripts\python.exe -X utf8 update.py            (searches the drop folders)
  .venv\Scripts\python.exe -X utf8 update.py <zip path>
"""
import json
import shutil
import socket
import sys
import tempfile
import zipfile
from pathlib import Path

HUB = Path(__file__).parent
DROP_DIRS = [Path("D:/STUDIOLAB"), Path.home() / "Downloads", Path.home() / "Desktop"]
SKIP_TOP = {"logs", "board", ".venv", "_backup"}


def current_version() -> str:
    path = HUB / "VERSION"
    return path.read_text(encoding="utf-8").strip() if path.exists() else "0"


def zip_version(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.count("/") == 1 and n.endswith("/VERSION")]
            return z.read(names[0]).decode("utf-8").strip() if names else None
    except (zipfile.BadZipFile, OSError):
        return None


def find_newest() -> tuple[Path, str] | None:
    found = []
    for folder in DROP_DIRS:
        if folder.is_dir():
            for pattern in ("Hans-Bot-*.zip", "hub-*.zip"):
                for path in folder.glob(pattern):
                    version = zip_version(path)
                    if version:
                        found.append((version, path))
    if not found:
        return None
    version, path = max(found)
    return path, version


def merge_missing(new: dict, old: dict) -> list[str]:
    """Add keys that exist only in the new default config; never change existing values."""
    added = []
    for key, value in new.items():
        if key not in old:
            old[key] = value
            added.append(key)
        elif isinstance(value, dict) and isinstance(old[key], dict):
            added += [f"{key}.{k}" for k in merge_missing(value, old[key])]
    return added


def server_running() -> bool:
    config = json.loads((HUB / "hub.config.json").read_text(encoding="utf-8"))
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((config["host"], config["port"])) == 0


def main() -> int:
    if len(sys.argv) > 1:
        zip_path = Path(sys.argv[1])
        version = zip_version(zip_path)
        if version is None:
            print(f"hub 업데이트 zip 이 아닙니다(VERSION 없음): {zip_path}")
            return 1
    else:
        newest = find_newest()
        if newest is None:
            print("업데이트 zip 을 찾지 못했습니다. 찾은 폴더: " + ", ".join(str(d) for d in DROP_DIRS))
            return 1
        zip_path, version = newest

    current = current_version()
    print(f"현재 {current} / zip {version} ({zip_path})")
    if version <= current:
        print("zip 이 현재 버전보다 새롭지 않아 적용하지 않았습니다.")
        return 1
    if server_running():
        print("허브 서버가 실행 중입니다. Ctrl+C 로 끈 뒤 다시 실행하세요.")
        return 1

    with zipfile.ZipFile(zip_path) as z:
        bad = z.testzip()
        if bad:
            print(f"zip 이 손상되었습니다: {bad}")
            return 1
        tmp = Path(tempfile.mkdtemp())
        z.extractall(tmp)
    root = next(p for p in tmp.iterdir() if p.is_dir())

    backup = HUB / "_backup" / current
    changed, kept = [], []
    for src in sorted(root.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(root)
        if rel.parts[0] in SKIP_TOP:
            continue
        dest = HUB / rel
        if rel.as_posix() == "hub.config.json" and dest.exists():
            old = json.loads(dest.read_text(encoding="utf-8"))
            added = merge_missing(json.loads(src.read_text(encoding="utf-8")), old)
            if added:
                backup.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup / rel.name)
                dest.write_text(json.dumps(old, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print("설정에 새 항목 추가: " + ", ".join(added))
            kept.append("hub.config.json (기존 값 유지)")
            continue
        if dest.exists() and dest.read_bytes() == src.read_bytes():
            continue
        if dest.exists():
            (backup / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, backup / rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        changed.append(f"{rel.as_posix()} ({dest.stat().st_size}바이트)")
    shutil.rmtree(tmp, ignore_errors=True)

    print(f"적용 완료: {current} → {version}")
    for line in changed:
        print("  갱신 " + line)
    for line in kept:
        print("  유지 " + line)
    if changed and current != "0":
        print(f"이전 파일은 {backup} 에 보관했습니다.")
    print("서버를 다시 시작하세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
