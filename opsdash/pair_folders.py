"""Напарник: папка общего проекта на диске у каждого (docs/07-совместная-работа.md).

Харнес живёт в файлах: паспорт `about project.md`, HANDOFF-файлы, исходники, выгрузки. Общую папку проекта
синхронизирует Syncthing, а лежит она у каждого там, где ему удобно: папки проектов не переносят, на их путях держатся
память агентов и скрипты. Чтобы PULSE знал, где папка общего проекта у своего владельца, в ней лежит метка
`.pulse-project` с общим номером проекта. Метку кладёт тот, кто связал проект с папкой; Syncthing приносит её
напарнику, и его PULSE сам находит папку в каталогах «Офиса» (projects.folder — путь на этом компьютере, напарнику не
уходит).

Здесь же — конфликтные копии Syncthing (`*.sync-conflict-*`): если двое правили один файл одновременно, вторая версия
лежит рядом. PULSE показывает их уведомлением, сливает человек.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from opsdash import config, pair, store

MARKER = ".pulse-project"
SKIP = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".stversions", ".claude"}
MAX_DEPTH = 3
SCAN_MINUTES = 10
PASSPORT = "about project.md"


class FolderError(Exception):
    pass


def link(pid: int, path: str) -> Path:
    """Связать общий проект с папкой на этом компьютере: метка в папке, путь — в проекте."""
    p = store.row("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        raise FolderError(f"нет проекта [{pid}]")
    if not p["team_uid"] or not p["shared"]:
        raise FolderError("сначала сделайте проект общим")
    folder = Path(path).expanduser().resolve()
    if not folder.is_dir():
        raise FolderError(f"нет папки {folder}")
    marker = folder / MARKER
    if marker.exists():
        try:
            other = json.loads(marker.read_text(encoding="utf-8")).get("uid")
        except (OSError, ValueError):
            other = None
        if other and other != p["team_uid"]:
            raise FolderError("в этой папке метка другого проекта")
    marker.write_text(json.dumps({"uid": p["team_uid"], "title": p["title"],
                                  "about": "метка PULSE: эта папка — общий проект напарников, не удалять"},
                                 ensure_ascii=False, indent=1), encoding="utf-8")
    store.execute("UPDATE projects SET folder=? WHERE id=?", (str(folder), pid))
    return folder


def folder_of(pid: int | None) -> Path | None:
    if not pid:
        return None
    f = store.scalar("SELECT folder FROM projects WHERE id=?", (pid,))
    return Path(f) if f and Path(f).is_dir() else None


def _roots() -> list[Path]:
    s = config.load_settings()
    out = []
    for raw in (s.get("office") or {}).get("folders") or []:
        p = Path(str(raw)).expanduser()
        if p.is_dir():
            out.append(p)
    return out


def _walk(root: Path, depth: int = MAX_DEPTH):
    """Папки до depth уровней вглубь, без служебных."""
    stack = [(root, 0)]
    while stack:
        d, lvl = stack.pop()
        yield d
        if lvl >= depth:
            continue
        try:
            subs = [e for e in os.scandir(d) if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for e in subs:
            if e.name in SKIP or e.name.startswith("."):
                continue
            stack.append((Path(e.path), lvl + 1))


def discover(roots: list[Path] | None = None) -> int:
    """Найти папки общих проектов по меткам. Возвращает, у скольких проектов папка нашлась."""
    want = {r["team_uid"]: r for r in store.rows("SELECT id, team_uid, folder FROM projects WHERE shared=1 AND "
                                                  "team_uid IS NOT NULL")
            if not r["folder"] or not Path(r["folder"]).is_dir()}
    if not want:
        return 0
    found = 0
    for root in roots if roots is not None else _roots():
        for d in _walk(root):
            m = d / MARKER
            if not m.is_file():
                continue
            try:
                uid = json.loads(m.read_text(encoding="utf-8")).get("uid")
            except (OSError, ValueError):
                continue
            if uid in want:
                store.execute("UPDATE projects SET folder=? WHERE id=?", (str(d), want.pop(uid)["id"]))
                found += 1
            if not want:
                return found
    return found


def conflicts(limit: int = 50) -> list[dict]:
    """Конфликтные копии Syncthing в папках общих проектов: [{project, path}]."""
    out = []
    for p in store.rows("SELECT id, title, folder FROM projects WHERE shared=1 AND folder IS NOT NULL"):
        root = Path(p["folder"])
        if not root.is_dir():
            continue
        for d in _walk(root, depth=6):
            try:
                names = [e.name for e in os.scandir(d) if e.is_file()]
            except OSError:
                continue
            for n in names:
                if ".sync-conflict-" in n:
                    out.append({"project": p["title"], "project_id": p["id"], "path": str(d / n)})
                    if len(out) >= limit:
                        return out
    return out


def passport(folder: Path | None) -> dict:
    """Паспорт и HANDOFF-файлы в папке проекта — для промта подхвата."""
    if not folder:
        return {}
    handoffs = sorted(n for n in os.listdir(folder) if "handoff" in n.lower() and n.lower().endswith(".md"))
    return {"folder": str(folder), "passport": (folder / PASSPORT).is_file(), "handoffs": handoffs[:5]}


def _after_pull() -> None:
    """Раз в 10 минут: найти папки по меткам и показать новые конфликтные копии."""
    last = store.scalar("SELECT value FROM state WHERE key='team_folders_scan'")
    now = datetime.now(timezone.utc)
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(minutes=SCAN_MINUTES):
                return
        except ValueError:
            pass
    store.execute("INSERT INTO state(key, value) VALUES('team_folders_scan', ?) ON CONFLICT(key) DO UPDATE "
                  "SET value=excluded.value", (now.replace(microsecond=0).isoformat(),))
    discover()
    from opsdash import notices

    for c in conflicts():
        key = "sync_conflict:" + c["path"]
        if store.row("SELECT 1 FROM state WHERE key=?", (key,)):
            continue
        store.execute("INSERT INTO state(key, value) VALUES(?, '1')", (key,))
        notices.add("team", "Файл правили одновременно", f"«{c['project']}»: {Path(c['path']).name}. Syncthing "
                    "сохранил вторую версию рядом — сравните и оставьте одну.", f"/projects/{c['project_id']}", "warn")


pair.HOOKS["after_pull"].append(_after_pull)
