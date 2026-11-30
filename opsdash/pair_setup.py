"""Мастер настройки совместной работы (docs/07-совместная-работа.md): анкета по шагам для обоих напарников.

Две роли. Первый («Я начинаю») называет себя и напарника, выбирает папку обмена, отмечает общее, включает обмен и
получает код приглашения. Второй («Меня пригласили») вставляет код: имена, ключ первого и граница встреч
подставляются сами, PULSE проверяет, что в выбранной папке уже лежит обмен первого, включает обмен и показывает,
что пришло и что похоже на свои задачи.

Сервер не нужен: общую папку синхронизирует Syncthing напрямую между двумя компьютерами. Обмен идёт, когда оба
включены; что накопилось, догонит само. Код приглашения не секрет: в нём имена, ключ PULSE, имя папки и граница
встреч, без токенов и путей на диске.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from opsdash import config, pair, store

PREFIX = "PULSE-PAIR-1:"

STEPS = {
    "a": [("role", "Кто начинает"), ("people", "Вы и напарник"), ("folder", "Папка обмена"), ("share", "Что общее"),
          ("meetings", "Встречи"), ("start", "Проверка и запуск"), ("invite", "Код для напарника"),
          ("folders", "Папки проектов"), ("done", "Готово")],
    "b": [("role", "Кто начинает"), ("code", "Код приглашения"), ("people", "Вы и напарник"),
          ("folder", "Папка обмена"), ("meetings", "Встречи"), ("start", "Запуск"), ("same", "Одинаковые задачи"),
          ("share", "Ваше общее"), ("folders", "Папки проектов"), ("done", "Готово")],
}

WHAT = {
    "role": "Один из вас начинает и получает код приглашения, второй вставляет этот код у себя. Начинает тот, у кого "
            "больше общих задач и встреч.",
    "people": "От этих имён PULSE считает, какая задача ваша, а какая напарника. Если в «Людях» есть тёзки, напишите "
              "имя полностью.",
    "folder": "Через эту папку два PULSE обмениваются изменениями. Её синхронизирует Syncthing, бесплатная программа, "
              "напрямую между вашими компьютерами: сервер не нужен.",
    "share": "Общий проект виден напарнику целиком: задачи, ход, пункты. Задачи вне общих проектов уходят, только если "
             "отметить их здесь или кнопкой «Сделать общей» в окне задачи.",
    "meetings": "Расшифровка и разбор встречи уходят напарнику, если он был на встрече или она по общему проекту.",
    "start": "Последний взгляд на то, что уйдёт, и включение обмена. Дальше PULSE обменивается раз в минуту сам.",
    "invite": "Отправьте код напарнику любым способом. В нём имена, ключ вашего PULSE и граница встреч, паролей и "
              "путей на диске нет.",
    "code": "Вставьте код от напарника: имена и настройки встреч подставятся сами.",
    "same": "У вас уже есть свои записи той же работы. Свяжите их с пришедшими от напарника, чтобы не было дублей.",
    "folders": "Файлы проекта (паспорт, HANDOFF, исходники) синхронизирует Syncthing, каждую папку проекта отдельно. "
               "Свяжите общий проект с его папкой у себя, чтобы агент находил паспорт и файлы.",
    "done": "Совместная работа настроена.",
}


# --- состояние мастера ----------------------------------------------------------------------------------------------

def state() -> dict:
    st = config.load_settings()["team"].get("setup") or {}
    return {"role": st.get("role") or "", "done": list(st.get("done") or []), "invite": st.get("invite") or {},
            "finished": bool(st.get("finished"))}


def save(st: dict) -> None:
    config.update_settings("team", {"setup": st})


def mark(step: str) -> None:
    st = state()
    if step not in st["done"]:
        st["done"].append(step)
    save(st)


def steps(st: dict | None = None) -> list[dict]:
    st = st or state()
    role = st["role"] or "a"
    out = []
    for n, (sid, title) in enumerate(STEPS[role], 1):
        out.append({"id": sid, "title": title, "n": n, "what": WHAT[sid],
                    "status": "done" if sid in st["done"] else "todo"})
    return out


def ids(role: str) -> list[str]:
    return [s for s, _ in STEPS[role or "a"]]


def next_id(role: str, step: str) -> str:
    seq = ids(role)
    return seq[min(seq.index(step) + 1, len(seq) - 1)] if step in seq else seq[0]


def prev_id(role: str, step: str) -> str:
    seq = ids(role)
    return seq[max(seq.index(step) - 1, 0)] if step in seq else seq[0]


def current(st: dict | None = None) -> str:
    st = st or state()
    if not st["role"]:
        return "role"
    return next((s for s in ids(st["role"]) if s not in st["done"]), "done")


def set_role(role: str) -> None:
    if role not in STEPS:
        raise ValueError("Выберите: начинаете вы или вас пригласили")
    st = state()
    st.update(role=role, done=["role"], finished=False)
    save(st)


# --- код приглашения ------------------------------------------------------------------------------------------------

def invite_code() -> str:
    """Код для напарника: кто пригласил, кого, ключ PULSE, имя папки обмена, встречи."""
    s = pair.settings()
    me = store.row("SELECT name FROM people WHERE team_role='me'") or {}
    partner = pair.partner() or {}
    data = {"from": me.get("name") or "", "key": s.get("key") or "", "to": partner.get("name") or "",
            "folder": Path(s.get("folder") or "").name, "since": s.get("meetings_since") or "",
            "meetings": bool(s.get("meetings_ok"))}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def read_invite(code: str) -> dict:
    code = "".join((code or "").split())
    if not code.startswith(PREFIX):
        raise ValueError("Это не код приглашения PULSE: он начинается с " + PREFIX)
    body = code[len(PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError("Код повреждён: скопируйте его целиком ещё раз") from e
    if not data.get("key") or not data.get("from"):
        raise ValueError("В коде нет ключа или имени напарника: попросите прислать код заново")
    if data["key"] == pair.my_key():
        raise ValueError("Это ваш собственный код: вставьте код от напарника")
    return data


def apply_invite(code: str) -> dict:
    data = read_invite(code)
    st = state()
    st["invite"] = data
    save(st)
    if data.get("since"):
        config.update_settings("team", {"meetings_since": data["since"]})
    return data


# --- папка обмена ---------------------------------------------------------------------------------------------------

def check_folder(path: str, expect_key: str = "") -> dict:
    """Годится ли папка для обмена: есть, можно писать, её видит Syncthing; у второго — в ней уже обмен первого."""
    folder = Path(path or "").expanduser()
    out = {"path": str(folder), "ok": False, "exists": folder.is_dir(), "writable": False, "syncthing": False,
           "peer": None, "problems": []}
    if not path or not folder.is_dir():
        out["problems"].append("Такой папки нет. Создайте её или выберите ту, которой Syncthing делится с напарником")
        return out
    out["writable"] = os.access(folder, os.W_OK)
    if not out["writable"]:
        out["problems"].append("В эту папку нельзя писать")
    out["syncthing"] = (folder / ".stfolder").exists()
    if not out["syncthing"]:
        out["problems"].append("Syncthing за этой папкой, похоже, не следит: в ней нет его служебной папки .stfolder. "
                               "Добавьте папку в Syncthing и поделитесь ею с напарником")
    try:
        if (folder / "data" / "ops.db").exists() or (folder / "ops.db").exists():
            out["problems"].append("В папке лежит база PULSE: выберите отдельную пустую папку для обмена")
            out["writable"] = False
    except OSError:
        pass
    if expect_key:
        prof = folder / "ops" / expect_key / "profile.json"
        if prof.is_file():
            try:
                out["peer"] = json.loads(prof.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                out["peer"] = {}
        else:
            out["problems"].append("Обмена напарника в этой папке пока нет. Проверьте в Syncthing, что папка "
                                   "принята и синхронизирована, или подождите минуту")
    out["ok"] = out["exists"] and out["writable"] and (not expect_key or out["peer"] is not None)
    return out


# --- что общее ------------------------------------------------------------------------------------------------------

def share_candidates() -> dict:
    """Проекты (общие сверху) и открытые задачи с напарником вне общих проектов."""
    projects = store.rows("SELECT id, title, shared, (SELECT COUNT(*) FROM commitments c WHERE c.project_id=p.id "
                          "AND c.status='open') AS open_n FROM projects p WHERE status<>'done' AND "
                          "COALESCE(added_by, '')<>'team' ORDER BY shared DESC, open_n DESC, "
                          "updated DESC LIMIT 40")
    p = pair.partner()
    tasks = []
    if p:
        tasks = store.rows(
            "SELECT c.id, c.title, c.what, c.direction, c.due, c.shared_at FROM commitments c "
            "LEFT JOIN projects pr ON pr.id=c.project_id WHERE c.status='open' AND c.archived_at IS NULL "
            "AND c.duplicate_of IS NULL AND (c.doer_id=? OR c.for_id=?) AND (c.team_owner IS NULL OR c.team_owner=?) "
            "AND COALESCE(pr.shared, 0)=0 ORDER BY c.shared_at IS NULL, c.due IS NULL, c.due LIMIT 60",
            (p["id"], p["id"], pair.my_key()))
    return {"projects": projects, "tasks": tasks}


def apply_share(project_ids: list[int], task_ids: list[int]) -> dict:
    """Отметить общими выбранные проекты и задачи; снятые галочки — перестать делиться."""
    cand = share_candidates()
    want_p, want_t = set(project_ids), set(task_ids)
    n_p = n_t = 0
    for pr in cand["projects"]:
        on = pr["id"] in want_p
        if bool(pr["shared"]) != on:
            pair.share_project(pr["id"], on)
        n_p += on
    for c in cand["tasks"]:
        on = c["id"] in want_t
        if bool(c["shared_at"]) != on:
            pair.share_task(c["id"], on)
        n_t += on
    return {"projects": n_p, "tasks": n_t}


def arrived() -> dict:
    """Что пришло от напарника: проекты, задачи, предложения «это та же задача»."""
    me = pair.my_key()
    same = store.rows("SELECT * FROM proposals WHERE kind IN ('team.same', 'team.same_project') AND status='pending' "
                      "ORDER BY id")
    for s in same:
        s["payload"] = store.loads(s["payload"], {})
    return {
        "projects": store.rows("SELECT id, title FROM projects WHERE added_by='team'"),
        "tasks": store.scalar("SELECT COUNT(*) FROM commitments WHERE team_owner IS NOT NULL AND team_owner<>?",
                              (me,)) or 0,
        "meetings": store.scalar("SELECT COUNT(*) FROM meetings WHERE team_owner IS NOT NULL AND team_owner<>?",
                                 (me,)) or 0,
        "same": same,
    }


def shared_projects() -> list[dict]:
    from opsdash import pair_folders

    pair_folders.discover()
    return store.rows("SELECT id, title, folder FROM projects WHERE shared=1 ORDER BY title")
