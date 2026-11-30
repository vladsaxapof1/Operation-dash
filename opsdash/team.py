"""Напарник (PAIR-0, docs/07-совместная-работа.md): «Я» и напарник в «Людях», абсолютные роли задачи.

У задачи PULSE направление (`direction`) считается от владельца: mine — делаю я, to_me — мне должны, other — между
коллегами. Для общей задачи этого мало: у владельца она «мне должны», а у напарника та же запись — «моя». Поэтому
у задачи есть ещё абсолютные роли: кто делает (`doer_id`) и для кого (`for_id`) — ссылки на «Людей». Пока задачи
локальные, роли выводятся из direction и имён `who` / `whom`; direction_of делает обратное — из ролей и «Я».

Имя сопоставляется с человеком строго: точное имя или псевдоним одного человека, либо все слова имени есть в имени
ровно одного человека. Неоднозначное («Олег», когда в «Людях» два Олега) роли не даёт: лучше пусто, чем чужой.
"""

from __future__ import annotations

import json
import sqlite3

from opsdash import store

ROLES = {"me": "я", "partner": "напарник"}


def _norm(text: str | None) -> str:
    return " ".join((text or "").lower().replace("ё", "е").lstrip("@").split())


def _people(conn: sqlite3.Connection | None = None) -> list[dict]:
    sql = "SELECT id, name, aliases, team_role FROM people"
    rows = [dict(r) for r in conn.execute(sql).fetchall()] if conn is not None else store.rows(sql)
    for p in rows:
        try:
            p["aliases"] = json.loads(p.get("aliases") or "[]") or []
        except (TypeError, ValueError):
            p["aliases"] = []
    return rows


def matches(name: str | None, people: list[dict]) -> set[int]:
    """Кто из «Людей» подходит к имени: точное имя или псевдоним; если таких нет — все слова имени есть в имени."""
    q = _norm(name)
    if not q:
        return set()
    exact = {p["id"] for p in people if q == _norm(p["name"]) or q in {_norm(a) for a in p["aliases"]}}
    if exact:
        return exact
    words = set(q.split())
    return {p["id"] for p in people if words <= set(_norm(p["name"]).split())}


def resolve(name: str | None, people: list[dict]) -> int | None:
    """Человек по имени из задачи: id или None, если не нашёлся или подходят несколько."""
    hits = matches(name, people)
    return hits.pop() if len(hits) == 1 else None


def me_id(people: list[dict] | None = None) -> int | None:
    for p in people if people is not None else _people():
        if p.get("team_role") == "me":
            return p["id"]
    return None


def roles(direction: str, who: str | None, whom: str | None, me: int | None,
          people: list[dict]) -> tuple[int | None, int | None]:
    """(кто делает, для кого) для локальной задачи."""
    if direction == "mine":
        return me, resolve(whom, people)
    if direction == "to_me":
        return resolve(who, people), me
    return resolve(who, people), resolve(whom, people)


def direction_of(doer_id: int | None, for_id: int | None, me: int | None) -> str:
    """Направление задачи со стороны того, кто здесь «Я»: делаю я — mine, для меня — to_me, иначе — other."""
    if me is not None and doer_id == me:
        return "mine"
    if me is not None and for_id == me:
        return "to_me"
    return "other"


def fill(conn: sqlite3.Connection | None = None, ids: list[int] | None = None) -> int:
    """Пересчитать роли задач (всех или ids) по «Людям» и «Я». Возвращает, у скольких задач они изменились."""
    from opsdash import config

    people = _people(conn)
    me = me_id(people)
    # роли задачи напарника пришли от него по ключам PULSE: их не пересчитываем по именам
    mine = config.load_settings()["team"].get("key") or ""
    sql = "SELECT id, direction, who, whom, doer_id, for_id FROM commitments WHERE (team_owner IS NULL OR team_owner=?)"
    params: list = [mine]
    if ids:
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        params += list(ids)
    rows = conn.execute(sql, params).fetchall() if conn is not None else store.rows(sql, params)
    changed = []
    for r in rows:
        r = dict(r)
        doer, for_ = roles(r["direction"], r["who"], r["whom"], me, people)
        if (doer, for_) != (r["doer_id"], r["for_id"]):
            changed.append((doer, for_, r["id"]))
    if changed:
        sql = "UPDATE commitments SET doer_id=?, for_id=? WHERE id=?"
        if conn is not None:
            conn.executemany(sql, changed)
        else:
            with store.db() as c:
                c.executemany(sql, changed)
    return len(changed)


def sync(cid: int) -> None:
    """Роли одной задачи — после того как у неё поменялись direction, who или whom."""
    fill(ids=[cid])


def set_role(name: str, role: str | None) -> dict:
    """Отметить человека «Я» или напарником (role=None — снять отметку). «Я» и напарник — по одному: отметка
    с прежнего снимается. Человека, которого нет в «Людях», добавляем. Роли задач пересчитываются."""
    from opsdash import records  # records импортирует team: здесь, а не наверху

    if role is not None and role not in ROLES:
        raise ValueError(f"Роль — одна из: {', '.join(ROLES)}")
    name = (name or "").strip()
    if not name:
        raise ValueError("Укажите имя")
    hits = matches(name, _people())
    if len(hits) > 1:  # «Олег», когда Олегов двое: не угадываем
        raise ValueError(f"«{name}» подходит к нескольким людям в «Людях»: укажите полное имя")
    if not hits and role is None:
        raise ValueError(f"В «Людях» нет «{name}»")
    pid = hits.pop() if hits else records.upsert_person(name)
    if role:
        store.execute("UPDATE people SET team_role=NULL WHERE team_role=? AND id<>?", (role, pid))
    store.execute("UPDATE people SET team_role=?, updated=? WHERE id=?", (role, store.utcnow(), pid))
    changed = fill()
    person = store.row("SELECT id, name, team_role FROM people WHERE id=?", (pid,)) or {}
    return {**person, "tasks_changed": changed}


def role_line(c: dict, people: list[dict] | None = None) -> str | None:
    """«Роли: делает Олег Петров · для вас» — для окна задачи. Пока «Я» не отмечен, строки нет: без него роли
    у задач директора пустые, и строка только запутала бы."""
    people = _people() if people is None else people
    me = me_id(people)
    if me is None:
        return None
    names = {p["id"]: p["name"] for p in people}

    def label(pid: int | None, fallback: str | None) -> str:
        if pid == me:
            return "вы"
        return names.get(pid) or (f"{fallback} (нет в «Людях»)" if fallback else "не указано")

    doer_name = None if c.get("direction") == "mine" else c.get("who")
    for_name = None if c.get("direction") == "to_me" else c.get("whom")
    return f"Роли: делает {label(c.get('doer_id'), doer_name)} · для {label(c.get('for_id'), for_name)}"


def status() -> dict:
    """Кто «Я», кто напарник и сколько задач с известными ролями."""
    people = _people()
    me = me_id(people)
    partner = next((p for p in people if p.get("team_role") == "partner"), None)
    counts = store.row(
        "SELECT COUNT(*) AS total, SUM(doer_id IS NOT NULL AND for_id IS NOT NULL) AS both_roles, "
        "SUM(doer_id IS NULL AND for_id IS NULL) AS no_roles FROM commitments") or {}
    with_partner = partner and store.scalar(
        "SELECT COUNT(*) FROM commitments WHERE status='open' AND (doer_id=? OR for_id=?)",
        (partner["id"], partner["id"]))
    return {
        "me": next(({"id": p["id"], "name": p["name"]} for p in people if p["id"] == me), None),
        "partner": partner and {"id": partner["id"], "name": partner["name"]},
        "tasks": counts.get("total") or 0,
        "tasks_both_roles": counts.get("both_roles") or 0,
        "tasks_no_roles": counts.get("no_roles") or 0,
        "open_with_partner": with_partner or 0,
    }
