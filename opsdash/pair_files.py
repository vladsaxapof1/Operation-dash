"""Файлы общей задачи в общей папке обмена (docs/07-совместная-работа.md, раздел «Файлы задачи»).

Одна общая папка на двоих — та же папка обмена, которую уже синхронизирует Syncthing. Файлы задачи лежат в ней
в подпапке `Задачи/<название задачи> [<6 знаков общего номера>]`: человек открывает её в Finder, напарник получает
файлы сам, без новых папок в Syncthing. Добавить файл с тем же именем — значит залить его поверх.

PULSE помнит, откуда взят каждый файл (team_files, только на этом компьютере), поэтому «Обновить из исходников»
одной кнопкой заливает свежие версии. Добавление и обновление пишутся событием в ход задачи — оно уходит напарнику
вместе с ходом. Правки, которые кто-то сделал прямо в общей папке, видны по дате изменения файла.

Работает с общей папкой (transport=folder). С командным узлом файлы задачи передаются вложениями паузы.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import time
from pathlib import Path

from opsdash import pair, store

TASKS_DIR = "Задачи"
MAX_FILE = 500 * 1024 * 1024
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", ".stfolder", ".stversions", ".pulse-project"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".stversions", ".idea"}


class FilesError(Exception):
    pass


def root() -> Path | None:
    """Общая папка обмена, если обмен через папку и она есть на диске."""
    s = pair.settings()
    if s.get("transport") == "node" or not s.get("folder"):
        return None
    p = Path(s["folder"]).expanduser()
    return p if p.is_dir() else None


def _safe(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", title or "Задача").strip(" .")
    return " ".join(name.split())[:60] or "Задача"


_index: dict = {"at": 0.0, "root": None, "dirs": {}}


def _dirs() -> dict[str, Path]:
    """Подпапки задач: 6 знаков общего номера → папка. Кэш на 3 секунды: окно задачи рисуется у каждой карточки."""
    r = root()
    if r is None:
        return {}
    if _index["root"] == str(r) and time.monotonic() - _index["at"] < 3:
        return _index["dirs"]
    dirs = {}
    base = r / TASKS_DIR
    if base.is_dir():
        for d in base.iterdir():
            m = re.search(r"\[([0-9A-Z]{6})\]$", d.name)
            if d.is_dir() and m:
                dirs[m.group(1)] = d
    _index.update(at=time.monotonic(), root=str(r), dirs=dirs)
    return dirs


def task_dir(c: dict, create: bool = False) -> Path | None:
    if not c or not c.get("team_uid"):
        return None
    key = c["team_uid"][-6:]
    d = _dirs().get(key)
    if d or not create:
        return d
    r = root()
    if r is None:
        raise FilesError("Файлы задачи передаются через общую папку обмена: включите обмен через папку "
                         "(Настройки → Совместная работа)")
    from opsdash import records

    d = r / TASKS_DIR / f"{_safe(records.headline(c))} [{key}]"
    d.mkdir(parents=True, exist_ok=True)
    _index["at"] = 0.0
    return d


def _task(cid: int) -> dict:
    c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    if not c:
        raise FilesError(f"Нет задачи [{cid}]")
    if c["id"] not in set(pair.shared_task_ids()):
        raise FilesError("Задача не общая: сначала «Сделать общей», потом добавляйте файлы")
    if not c["team_uid"]:
        pair.publish()  # общий номер появится при публикации
        c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    return c


def _hash(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def list_files(c: dict) -> list[dict]:
    """Файлы задачи в общей папке: имя (с подпапкой), размер, когда изменён, откуда взят, конфликт Syncthing."""
    d = task_dir(c)
    if not d:
        return []
    sources = {r["rel"]: r["source"] for r in store.rows(
        "SELECT rel, source FROM team_files WHERE task_uid=?", (c["team_uid"],))} if c.get("team_uid") else {}
    out = []
    for p in sorted(d.rglob("*")):
        if not p.is_file() or p.name in SKIP_NAMES or any(part in SKIP_DIRS or part.startswith(".")
                                                           for part in p.relative_to(d).parts):
            continue
        rel = str(p.relative_to(d))
        st = p.stat()
        out.append({"rel": rel, "name": p.name, "size": st.st_size, "mtime": st.st_mtime, "path": str(p),
                    "source": sources.get(rel), "conflict": ".sync-conflict-" in p.name})
    return out


def _copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.pulse-tmp")
    shutil.copy2(src, tmp)
    tmp.replace(dest)  # целиком: Syncthing не увидит полфайла


def _remember(task_uid: str, rel: str, source: str | None, sha: str) -> None:
    store.execute("INSERT INTO team_files(task_uid, rel, source, sha, updated) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(task_uid, rel) DO UPDATE SET source=COALESCE(excluded.source, team_files.source), "
                  "sha=excluded.sha, updated=excluded.updated", (task_uid, rel, source, sha, store.utcnow()))


def _walk_source(src: Path):
    """Файлы папки-источника без служебных (.git, node_modules…)."""
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p.is_file() and p.name not in SKIP_NAMES and not any(part in SKIP_DIRS for part in rel.parts):
            yield p, rel


def add_paths(cid: int, paths: list[str], *, log: bool = True) -> list[str]:
    """Залить файлы и папки с диска в папку задачи (поверх одноимённых). Вернуть имена залитого."""
    c = _task(cid)
    d = task_dir(c, create=True)
    done, skipped = [], []
    for raw in paths:
        src = Path(str(raw).strip().strip('"')).expanduser()
        if not raw or not src.exists():
            raise FilesError(f"Нет такого файла или папки: {raw}")
        if src.resolve() == d.resolve() or d.resolve() in src.resolve().parents:
            raise FilesError("Это и есть папка задачи")
        items = [(src, Path(src.name))] if src.is_file() else [(p, Path(src.name) / rel) for p, rel in _walk_source(src)]
        for p, rel in items:
            if p.stat().st_size > MAX_FILE:
                skipped.append(p.name)
                continue
            _copy(p, d / rel)
            _remember(c["team_uid"], str(rel), str(p.resolve()), _hash(p))
        done.append(src.name + ("/" if src.is_dir() else ""))
    if log and done:
        _log(c["id"], "Добавлены файлы", done)
    if skipped:
        raise FilesError("Больше 500 МБ, не скопированы: " + ", ".join(skipped))
    return done


def add_uploads(cid: int, uploads: list[tuple[str, bytes]]) -> list[str]:
    """Файлы, выбранные в окне задачи (браузер не говорит, откуда они), — в папку задачи поверх одноимённых."""
    c = _task(cid)
    d = task_dir(c, create=True)
    done = []
    for name, data in uploads:
        name = Path(name or "").name
        if not name or name in SKIP_NAMES:
            continue
        if len(data) > MAX_FILE:
            raise FilesError(f"{name}: больше 500 МБ")
        tmp = d / f".{name}.pulse-tmp"
        tmp.write_bytes(data)
        tmp.replace(d / name)
        _remember(c["team_uid"], name, None, hashlib.sha1(data).hexdigest())
        done.append(name)
    if done:
        _log(c["id"], "Добавлены файлы", done)
    return done


def refresh(cid: int) -> list[str]:
    """«Обновить из исходников»: файлы, которые изменились там, откуда их взяли, — заново в папку задачи."""
    c = _task(cid)
    d = task_dir(c, create=True)
    updated, gone = [], []
    for r in store.rows("SELECT rel, source, sha FROM team_files WHERE task_uid=? AND source IS NOT NULL",
                        (c["team_uid"],)):
        src = Path(r["source"])
        if not src.is_file():
            gone.append(Path(r["rel"]).name)
            continue
        sha = _hash(src)
        target = d / r["rel"]
        if sha != r["sha"] or not target.exists():
            _copy(src, target)
            _remember(c["team_uid"], r["rel"], r["source"], sha)
            updated.append(r["rel"])
    if updated:
        _log(c["id"], "Обновлены файлы", updated)
    if gone and not updated:
        raise FilesError("Исходников больше нет на месте: " + ", ".join(gone[:5]))
    return updated


def sources_count(c: dict) -> int:
    if not c or not c.get("team_uid"):
        return 0
    return store.scalar("SELECT COUNT(*) FROM team_files WHERE task_uid=? AND source IS NOT NULL",
                        (c["team_uid"],)) or 0


def _log(cid: int, what: str, names: list[str]) -> None:
    from opsdash import worklog

    shown = ", ".join(names[:6]) + (f" и ещё {len(names) - 6}" if len(names) > 6 else "")
    worklog.event(cid, f"{what}: {shown}. Папка задачи в общей папке обмена: {TASKS_DIR}")


# --- подбор файлов по сессиям агентов -----------------------------------------------------------------------------
# Большинство задач делают агенты, а PULSE уже ведёт индекс их сессий (opsdash.agents): какие файлы сессия создала
# и изменила. Кандидаты: файлы сессий, запущенных по этой задаче, затем файлы похожих по смыслу сессий, затем пути,
# упомянутые в ходе задачи. Без ИИ и без лимитов Claude. Человек снимает лишнее и заливает отмеченное.

RESULT_EXT = {".xlsx", ".xls", ".csv", ".html", ".pdf", ".pptx", ".docx", ".md", ".json", ".png", ".svg", ".txt"}
SERVICE_NAMES = {"INDEX.md", "CLAUDE.md", "AGENTS.md"}
OLD_DIRS = {"версии", "архив", "archive", "old", "backup"}  # карта папки и правила агентов — не файлы задачи


def _ts(value: str | None) -> float | None:
    from datetime import datetime

    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _touched(s: dict) -> list[str]:
    """Результаты, которые появились или изменились в папке сессии, пока она шла (их пишут скрипты агента, и в
    журнале сессии их нет): до двух уровней вглубь, ±20 минут вокруг сессии."""
    cwd = Path(s.get("cwd") or "")
    start, end = _ts(s.get("started")), _ts(s.get("last"))
    if not cwd.is_dir() or not start or not end or cwd == Path.home():
        return []
    lo, hi, out = start - 60, end + 20 * 60, []
    for p in list(cwd.glob("*")) + list(cwd.glob("*/*")):
        try:
            if p.is_file() and p.suffix.lower() in RESULT_EXT and lo <= p.stat().st_mtime <= hi:
                out.append(str(p))
        except OSError:
            continue
    return out[:30]


_PATH = re.compile(r"(?:~|/Users|/home|[A-Za-z]:\\)[^\n\r\"«»<>|]*?\.[A-Za-z0-9]{1,5}\b")
SUGGEST_LIMIT = 25


def suggest(cid: int) -> list[dict]:
    """Файлы, похожие на файлы этой задачи: [{path, name, why, on}] — on: отметить сразу (создан или изменён)."""
    from opsdash import agents

    c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    if not c:
        return []
    have = {r["source"] for r in store.rows("SELECT source FROM team_files WHERE task_uid=? AND source IS NOT NULL",
                                            (c.get("team_uid") or "",))}
    d = task_dir(c)
    out: dict[str, dict] = {}
    first = [False]  # кандидат из самой похожей сессии: по нему определяется папка проекта

    def add(path: str, why: str, on: bool) -> None:
        p = Path(str(path)).expanduser()
        key = str(p)
        if key in out or key in have or not p.is_file() or p.name in SKIP_NAMES or p.name in SERVICE_NAMES:
            return
        on = on and p.suffix.lower() in RESULT_EXT  # результат отмечаем сразу, код — по желанию
        if d and (p.resolve() == d.resolve() or d.resolve() in p.resolve().parents):
            return
        if any(part in SKIP_DIRS for part in p.parts) or p.stat().st_size > MAX_FILE:
            return
        out[key] = {"path": key, "name": p.name, "folder": p.parent.name, "why": why, "on": on, "first": first[0]}

    own = [r["session_id"] for r in store.rows("SELECT session_id FROM task_agents WHERE commitment_id=? AND "
                                                "session_id IS NOT NULL ORDER BY id DESC", (c["id"],))]
    for sid in own:
        s = store.row("SELECT * FROM agent_sessions WHERE id=?", (sid,))
        if s:
            when = (s["last"] or "")[8:10] + "." + (s["last"] or "")[5:7]
            for f in _touched(s) + (store.loads(s["files_written"], []) or []):
                add(f, f"агент по задаче, {when}", True)
    text = f"{c.get('title') or ''} {c.get('what') or ''}"
    try:
        similar = agents.similar(text, limit=4, task=c["id"])
    except Exception:  # noqa: BLE001 — индекс сессий пуст или недоступен: подбираем по ходу задачи
        similar = []
    for n, s in enumerate(similar[:3]):
        when = (s.get("last") or "")[8:10] + "." + (s.get("last") or "")[5:7]
        first[0] = n == 0
        for f in _touched(s) + (store.loads(s.get("files_written"), []) or []):
            add(f, f"похожая сессия «{(s.get('title') or '')[:50]}», {when}", n == 0)
    first[0] = False
    # файлы похожих сессий — только из папки проекта, где лежат файлы самой похожей: чужие проекты, которые
    # сессия попутно правила (паспорта, индекс), — шум
    from collections import Counter

    def project_of(path: str) -> str:
        parts = Path(path).parts
        for root in agents_roots():
            rp = Path(root).parts
            if parts[:len(rp)] == rp and len(parts) > len(rp) + 1:
                return str(Path(*parts[:len(rp) + 1]))
        return str(Path(path).parent)

    main = Counter(project_of(v["path"]) for v in out.values() if v["why"].startswith("похожая") and v.get("first"))
    if main:
        home = main.most_common(1)[0][0]
        for k in [k for k, v in out.items() if v["why"].startswith("похожая") and project_of(k) != home]:
            out.pop(k)
        # свежие результаты в корне папки проекта: главную книгу правят и сессии с другими названиями
        import time as _t
        from datetime import datetime

        for f in sorted(Path(home).glob("*"), key=lambda x: -x.stat().st_mtime if x.exists() else 0):
            try:
                if f.is_file() and f.suffix.lower() in RESULT_EXT and _t.time() - f.stat().st_mtime < 21 * 86400:
                    when = datetime.fromtimestamp(f.stat().st_mtime).strftime("%d.%m")
                    add(str(f), f"в папке проекта «{Path(home).name}», изменён {when}", True)
            except OSError:
                continue
    for v in out.values():  # старые версии — в конец и без отметки
        if any(part.lower().lstrip("_") in OLD_DIRS for part in Path(v["path"]).parts):
            v["on"], v["old"] = False, True
    for e in store.rows("SELECT text FROM task_log WHERE task_id=? ORDER BY at DESC LIMIT 40", (c["id"],)):
        for m in _PATH.findall(e["text"] or ""):
            add(m.strip(), "упомянут в ходе задачи", False)
    for sid in own:
        s = store.row("SELECT files_read FROM agent_sessions WHERE id=?", (sid,))
        for f in store.loads((s or {}).get("files_read"), []) or []:
            add(f, "агент по задаче читал", False)
    items = sorted(out.values(), key=lambda v: (bool(v.get("old")), not v["on"]))
    return items[:SUGGEST_LIMIT]


def agents_roots() -> list[str]:
    """Папки «Офиса»: первый уровень внутри них — проекты."""
    from opsdash import config

    return [str(Path(str(f)).expanduser()) for f in (config.load_settings().get("office") or {}).get("folders") or []]


def resolve(cid: int, rel: str) -> Path:
    """Файл задачи по его имени в папке задачи — для «Показать в Finder». Только внутри папки задачи."""
    c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    d = task_dir(c) if c else None
    if not d:
        raise FilesError("У задачи нет файлов в общей папке")
    p = (d / rel).resolve() if rel else d.resolve()
    if p != d.resolve() and d.resolve() not in p.parents:
        raise FilesError("Файл не из папки задачи")
    if not p.exists():
        raise FilesError("Файла нет: возможно, его удалили или он ещё не пришёл от напарника")
    return p
