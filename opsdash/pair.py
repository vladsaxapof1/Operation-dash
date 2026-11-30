"""Напарник: общий контекст двух PULSE через журнал операций (PAIR-1, PAIR-2; docs/07-совместная-работа.md).

Каждый PULSE хранит своё в своей ops.db. Общие объекты (проекты с пометкой «общий», их задачи и задачи, которыми
поделились кнопкой, ход, пункты, «ждёт»; дальше — держание, пауза, встречи, правила) уходят напарнику операциями:
номер операции (ULID), объект, общий номер объекта, изменённые поля, автор.

Как изменения становятся операциями. PULSE не ловит каждую запись в базу: раз в минуту (задание team-sync) он
собирает текущее общее состояние каждого объекта и сравнивает с последним, которое уже ушло или пришло (team_state).
Изменились поля — уходит операция только с ними. Так любой путь изменения (окно задачи, ./ops, навыки Claude)
попадает к напарнику без правок по всему коду.

Как применяются чужие операции. По порядку номеров; поле меняется, только если операция новее той, что его
поставила (последняя правка побеждает). Статус и срок общей задачи меняет только её владелец: его правку
применяем, чужую — нет. Если здесь изменили статус или срок чужой задачи, изменение откатывается и уходит
владельцу предложением («Да / Нет» в его очереди). Операция, которой не хватает объекта (ход задачи, которая ещё
не пришла), ждёт и применяется в следующий раз.

Что не уходит никогда — решает код, а не навык: переписка, почта, черновики, личные встречи, цитаты из личных
чатов в ходе (вместо цитаты — ничего), источник хода — только тип.
"""

from __future__ import annotations

import json
import re
import secrets as _secrets

from opsdash import __version__, config, store, team

PROTOCOL = 1
PRIVATE_SOURCES = {"telegram", "ymessenger", "pachca", "slack", "mail"}  # цитаты отсюда напарнику не уходят
TASK_GUARDED = ("status", "due", "closed_at")  # меняет только владелец задачи


class PairError(Exception):
    pass


# --- настройки и ключи ---------------------------------------------------------------------------------------------

def settings() -> dict:
    return config.load_settings()["team"]


def my_key() -> str:
    return settings().get("key") or ""


def enabled() -> bool:
    s = settings()
    return bool(s.get("enabled") and s.get("key")) and not store._query_only


def transport(s: dict | None = None):
    from opsdash import pair_transport as pt

    s = s or settings()
    if s.get("transport") == "node":
        return pt.NodeTransport(s.get("node_url") or "", config.get_secret("TEAM_NODE_TOKEN"), s["key"])
    return pt.FolderTransport(s.get("folder") or "", s["key"])


def _slug(name: str) -> str:
    table = str.maketrans("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", "abvgdeejziiklmnoprstufhccss_y_eua")
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower().translate(table)).strip("-")
    return (s or "pulse")[:20]


def enable(*, folder: str = "", node_url: str = "", node_token: str = "") -> dict:
    """Включить совместную работу. Нужен «Я» в «Людях» (./ops team me). Ключ этого PULSE создаётся один раз."""
    me = store.row("SELECT id, name FROM people WHERE team_role='me'")
    if not me:
        raise PairError("Сначала отметьте себя: ./ops team me --name «ваше имя»")
    s = settings()
    key = s.get("key") or f"{_slug(me['name'])}-{_secrets.token_hex(3)}"
    values = {"enabled": True, "key": key}
    if not s.get("meetings_since"):  # первый обмен: встречи за последние 30 дней, раньше — только кнопкой на встрече
        from datetime import date, timedelta

        values["meetings_since"] = (date.today() - timedelta(days=30)).isoformat()
    if node_url:
        values.update(transport="node", node_url=node_url.strip())
        if node_token:
            config.set_secret("TEAM_NODE_TOKEN", node_token.strip())
    elif folder:
        values.update(transport="folder", folder=folder.strip())
    config.update_settings("team", values)
    store.execute("UPDATE people SET team_key=NULL WHERE team_key=? AND id<>?", (key, me["id"]))
    store.execute("UPDATE people SET team_key=? WHERE id=?", (key, me["id"]))
    transport().hello(profile())  # проверка: папка или узел доступны
    return {"key": key, **settings()}


def disable() -> None:
    config.update_settings("team", {"enabled": False})


def profile() -> dict:
    me = store.row("SELECT name FROM people WHERE team_role='me'") or {}
    return {"key": my_key(), "name": me.get("name") or "", "version": __version__, "protocol": PROTOCOL}


# --- люди в операциях ----------------------------------------------------------------------------------------------

def _keys() -> tuple[dict[int, str], dict[str, int]]:
    rows = store.rows("SELECT id, team_key FROM people WHERE team_key IS NOT NULL AND team_key<>''")
    return {r["id"]: r["team_key"] for r in rows}, {r["team_key"]: r["id"] for r in rows}


def partner() -> dict | None:
    return store.row("SELECT id, name, team_key FROM people WHERE team_role='partner'")


def peer_name(key: str | None) -> str:
    if not key:
        return ""
    if key == my_key():
        return "вы"
    p = store.row("SELECT name FROM people WHERE team_key=?", (key,))
    if p:
        return p["name"]
    peer = store.row("SELECT name FROM team_peers WHERE key=?", (key,))
    return (peer or {}).get("name") or "напарник"


# --- что общее -----------------------------------------------------------------------------------------------------

def shared_task_ids() -> list[int]:
    """Общие задачи: поделились кнопкой, лежат в общем проекте или пришли от напарника."""
    return [r["id"] for r in store.rows(
        "SELECT c.id FROM commitments c LEFT JOIN projects p ON p.id=c.project_id "
        "WHERE c.shared_at IS NOT NULL OR p.shared=1 OR (c.team_owner IS NOT NULL AND c.team_owner<>?) "
        "ORDER BY c.id", (my_key(),))]


def share_project(pid: int, on: bool = True) -> dict:
    p = store.row("SELECT * FROM projects WHERE id=?", (pid,))
    if not p:
        raise PairError(f"Нет проекта [{pid}]")
    store.execute("UPDATE projects SET shared=?, team_uid=COALESCE(team_uid, ?), updated=? WHERE id=?",
                  (1 if on else 0, store.new_uid(p.get("created")), store.utcnow(), pid))
    return store.row("SELECT * FROM projects WHERE id=?", (pid,))


def share_task(cid: int, on: bool = True) -> None:
    c = store.row("SELECT id, team_owner FROM commitments WHERE id=?", (cid,))
    if not c:
        raise PairError(f"Нет задачи [{cid}]")
    if not on and c["team_owner"] and c["team_owner"] != my_key():
        raise PairError("Это задача напарника: перестать ею делиться может только он")
    store.execute("UPDATE commitments SET shared_at=? WHERE id=?", (store.utcnow() if on else None, cid))


# --- состояние и операции ------------------------------------------------------------------------------------------

def _state(obj: str, uid: str) -> dict | None:
    r = store.row("SELECT * FROM team_state WHERE obj=? AND uid=?", (obj, uid))
    if r:
        r["data"] = store.loads(r["data"], {}) or {}
        r["versions"] = store.loads(r["versions"], {}) or {}
    return r


def _save_state(obj: str, uid: str, data: dict, versions: dict, owner: str | None) -> None:
    store.execute(
        "INSERT INTO team_state(obj, uid, data, versions, owner) VALUES(?,?,?,?,?) "
        "ON CONFLICT(obj, uid) DO UPDATE SET data=excluded.data, versions=excluded.versions, "
        "owner=COALESCE(team_state.owner, excluded.owner)",
        (obj, uid, store.json_col(data), store.json_col(versions), owner))


def emit(obj: str, uid: str | None, data: dict, *, update_state: bool = True) -> str:
    """Своя операция: в журнал к отправке и (для объектов с состоянием) в team_state."""
    op = store.new_uid()
    store.execute("INSERT INTO team_ops(op, obj, uid, author, at, data, mine, state, created) "
                  "VALUES(?,?,?,?,?,?,1,'pending',?)",
                  (op, obj, uid, my_key(), store.utcnow(), store.json_col(data), store.utcnow()))
    if update_state and uid:
        st = _state(obj, uid) or {"data": {}, "versions": {}, "owner": my_key()}
        st["data"].update(data)
        st["versions"].update({f: op for f in data})
        _save_state(obj, uid, st["data"], st["versions"], st.get("owner") or my_key())
    return op


# --- задачи и проекты: состояние ---------------------------------------------------------------------------------

def _ref(person_id: int | None, raw: str | None, keys: dict[int, str]) -> dict | None:
    if person_id and person_id in keys:
        return {"key": keys[person_id]}
    raw = (raw or "").strip()
    return {"name": raw} if raw else None


def _uid_of(table: str, local_id: int | None) -> str | None:
    if not local_id:
        return None
    return store.scalar(f"SELECT team_uid FROM {table} WHERE id=?", (local_id,))


def task_payload(c: dict, keys: dict[int, str]) -> dict:
    project = store.row("SELECT team_uid, shared FROM projects WHERE id=?", (c["project_id"],)) \
        if c.get("project_id") else None
    parent = store.row("SELECT team_uid, shared_at, team_owner, project_id FROM commitments WHERE id=?",
                       (c["parent_id"],)) if c.get("parent_id") else None
    parent_shared = parent and (parent["shared_at"] or parent["team_owner"] or store.scalar(
        "SELECT shared FROM projects WHERE id=?", (parent["project_id"],)))
    return {
        "title": c.get("title"), "what": c.get("what"), "due": c.get("due"), "status": c.get("status"),
        "doer": _ref(c.get("doer_id"), c.get("who") if c.get("direction") != "mine" else None, keys),
        "for": _ref(c.get("for_id"), c.get("whom") if c.get("direction") != "to_me" else None, keys),
        "project": project["team_uid"] if project and project["shared"] else None,
        "parent": parent["team_uid"] if parent_shared else None,
        "kaiten_card_id": c.get("kaiten_card_id"), "created": c.get("created"), "closed_at": c.get("closed_at"),
    }


def project_payload(p: dict) -> dict:
    return {"title": p["title"], "goal": p.get("goal"), "owner": p.get("owner"), "due": p.get("due"),
            "status": p.get("status"), "shared": bool(p.get("shared")), "created": p.get("created")}


def _log_payload(e: dict, task_uid: str) -> dict:
    private = (e.get("source_type") or "") in PRIVATE_SOURCES
    return {"task": task_uid, "at": e["at"], "kind": e.get("kind"), "text": e["text"],
            "source_type": e.get("source_type"), "quote": None if private else e.get("quote"),
            "by": e.get("author"), "author": e.get("team_author") or my_key()}


def _item_payload(i: dict, task_uid: str) -> dict:
    return {"task": task_uid, "text": i["text"], "done_at": i.get("done_at"), "sort": i.get("sort") or 0}


def _wait_payload(w: dict, task_uid: str, waits_uid: str | None) -> dict:
    return {"task": task_uid, "waits_for": waits_uid, "event": w.get("event"), "until": w.get("until"),
            "done_at": w.get("done_at"), "note": w.get("note")}


# --- публикация своих изменений ------------------------------------------------------------------------------------

def _changed(obj: str, uid: str, payload: dict) -> tuple[dict | None, dict]:
    st = _state(obj, uid)
    if st is None:
        return None, payload
    return st, {f: v for f, v in payload.items() if st["data"].get(f) != v}


def publish() -> int:
    """Собрать общее состояние и отправить в журнал то, что изменилось. Возвращает число операций."""
    from opsdash import worklog

    me = my_key()
    keys, _ = _keys()
    n = 0
    shared_projects = store.rows("SELECT * FROM projects WHERE shared=1 OR team_uid IN "
                                 "(SELECT uid FROM team_state WHERE obj='project')")
    for p in shared_projects:
        if not p["team_uid"]:
            continue
        st, diff = _changed("project", p["team_uid"], project_payload(p))
        if diff:
            emit("project", p["team_uid"], diff)
            n += 1
    for cid in shared_task_ids():
        c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
        if not c["team_uid"]:
            store.execute("UPDATE commitments SET team_uid=? WHERE id=?", (store.new_uid(c["created"]), cid))
            c["team_uid"] = store.scalar("SELECT team_uid FROM commitments WHERE id=?", (cid,))
        if not c["team_owner"]:
            store.execute("UPDATE commitments SET team_owner=? WHERE id=?", (me, cid))
            c["team_owner"] = me
        st, diff = _changed("task", c["team_uid"], task_payload(c, keys))
        if st and (st.get("owner") or c["team_owner"]) != me:
            guarded = {f: diff.pop(f) for f in TASK_GUARDED if f in diff}
            if guarded:  # чужая задача: статус и срок — только предложением владельцу, здесь — как было
                store.execute("UPDATE commitments SET status=?, due=?, closed_at=? WHERE id=?",
                              (st["data"].get("status") or "open", st["data"].get("due"),
                               st["data"].get("closed_at"), cid))
                wanted = {f: v for f, v in guarded.items() if f != "closed_at"}
                if wanted:
                    emit("suggest", c["team_uid"], {"changes": wanted, "to": st.get("owner") or c["team_owner"]},
                         update_state=False)
                    worklog.event(cid, "Предложение владельцу задачи: " + _change_text(wanted))
                    n += 1
        if diff:
            emit("task", c["team_uid"], diff)
            n += 1
        n += _publish_children(c)
    return n


def suggest(cid: int, changes: dict) -> None:
    """Предложить владельцу общей задачи закрыть её или сдвинуть срок (кнопка в окне задачи напарника)."""
    from opsdash import worklog

    c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
    if not c or not c.get("team_uid"):
        raise PairError("задача не общая")
    owner = c.get("team_owner") or my_key()
    if owner == my_key():
        raise PairError("это ваша задача: меняйте её сами")
    changes = {k: v for k, v in (changes or {}).items() if k in ("status", "due")}
    if not changes:
        raise PairError("выберите, что предложить")
    emit("suggest", c["team_uid"], {"changes": changes, "to": owner}, update_state=False)
    worklog.event(cid, "Предложение владельцу задачи: " + _change_text(changes))


def _whom(key: str) -> str:
    name = peer_name(key)
    return "владельцу" if name in ("", "напарник") else name


def _change_text(ch: dict) -> str:
    parts = []
    if "status" in ch:
        parts.append({"done": "закрыть", "cancelled": "отменить", "open": "открыть снова"}.get(ch["status"],
                                                                                           ch["status"]))
    if "due" in ch:
        d = ch["due"]
        parts.append(f"срок {d[8:10]}.{d[5:7]}" if d else "убрать срок")
    return ", ".join(parts)


def _publish_children(c: dict) -> int:
    me, n, uid = my_key(), 0, c["team_uid"]
    for e in store.rows("SELECT * FROM task_log WHERE task_id=? ORDER BY at, id", (c["id"],)):
        if not e["team_uid"]:
            e["team_uid"] = store.new_uid(e.get("created") or e["at"])
            e["team_author"] = e.get("team_author") or me
            store.execute("UPDATE task_log SET team_uid=?, team_author=? WHERE id=?",
                          (e["team_uid"], e["team_author"], e["id"]))
        st, diff = _changed("log", e["team_uid"], _log_payload(e, uid))
        if diff and (st is None or e["team_author"] == me):  # чужую запись хода правит только её автор
            emit("log", e["team_uid"], diff)
            n += 1
    for i in store.rows("SELECT * FROM task_items WHERE task_id=?", (c["id"],)):
        if not i["team_uid"]:
            i["team_uid"] = store.new_uid(i.get("created"))
            store.execute("UPDATE task_items SET team_uid=? WHERE id=?", (i["team_uid"], i["id"]))
        st, diff = _changed("item", i["team_uid"], _item_payload(i, uid))
        if diff:
            emit("item", i["team_uid"], diff)
            n += 1
    for w in store.rows("SELECT * FROM task_links WHERE task_id=?", (c["id"],)):
        waits_uid = None
        if w["waits_for"]:
            if w["waits_for"] not in set(shared_task_ids()):
                continue  # ждёт личную задачу: у напарника её нет
            waits_uid = _uid_of("commitments", w["waits_for"])
        if not w["team_uid"]:
            w["team_uid"] = store.new_uid(w.get("created"))
            store.execute("UPDATE task_links SET team_uid=? WHERE id=?", (w["team_uid"], w["id"]))
        st, diff = _changed("wait", w["team_uid"], _wait_payload(w, uid, waits_uid))
        if diff:
            emit("wait", w["team_uid"], diff)
            n += 1
    # удалённое здесь: пункты и «ждёт» — у всех, запись хода — только своя
    for obj, table in (("item", "task_items"), ("wait", "task_links"), ("log", "task_log")):
        for s in store.rows(f"SELECT uid, data FROM team_state WHERE obj=? AND data LIKE ?", (obj, f'%"{uid}"%')):
            data = store.loads(s["data"], {}) or {}
            if data.get("task") != uid or data.get("removed"):
                continue
            if not store.scalar(f"SELECT 1 FROM {table} WHERE team_uid=?", (s["uid"],)):
                if obj == "log" and data.get("author") not in (None, me):
                    continue
                emit(obj, s["uid"], {"removed": True})
                n += 1
    return n


# --- применение чужих операций -------------------------------------------------------------------------------------

APPLIERS: dict = {}


def _person(ref: dict | None, by_key: dict[str, int]) -> tuple[int | None, str | None]:
    if not ref:
        return None, None
    if ref.get("key"):
        pid = by_key.get(ref["key"])
        name = store.scalar("SELECT name FROM people WHERE id=?", (pid,)) if pid else None
        return pid, name or peer_name(ref["key"])
    return team.resolve(ref.get("name"), team._people()), ref.get("name")


def _local_id(table: str, uid: str | None) -> int | None:
    if not uid:
        return None
    return store.scalar(f"SELECT id FROM {table} WHERE team_uid=?", (uid,))


def _fresh(op: dict, st: dict | None) -> dict:
    """Поля операции, которые новее уже стоящих."""
    versions = (st or {}).get("versions") or {}
    return {f: v for f, v in (op.get("data") or {}).items() if op["op"] > versions.get(f, "")}


def _commit_state(op: dict, st: dict | None, fields: dict) -> None:
    data = dict((st or {}).get("data") or {})
    versions = dict((st or {}).get("versions") or {})
    data.update(fields)
    versions.update({f: op["op"] for f in fields})
    _save_state(op["obj"], op["uid"], data, versions, (st or {}).get("owner") or op["author"])


def _apply_project(op: dict, st: dict | None) -> str:
    fields = _fresh(op, st)
    pid = _local_id("projects", op["uid"])
    if pid is None:
        d = {**(st or {}).get("data", {}), **fields}
        pid = store.execute(
            "INSERT INTO projects(title, goal, owner, due, status, added_by, created, updated, team_uid, shared) "
            "VALUES(?,?,?,?,?,'team',?,?,?,1)",
            (d.get("title") or "Проект напарника", d.get("goal"), d.get("owner") or peer_name(op["author"]),
             d.get("due"), d.get("status") or "active", d.get("created") or store.utcnow(), store.utcnow(), op["uid"]))
        _same_project(pid)
    else:
        cols = {k: fields[k] for k in ("title", "goal", "owner", "due", "status") if k in fields}
        if "shared" in fields:
            cols["shared"] = 1 if fields["shared"] else 0
        if cols:
            store.execute(f"UPDATE projects SET {', '.join(f'{k}=?' for k in cols)}, updated=? WHERE id=?",
                          [*cols.values(), store.utcnow(), pid])
    _commit_state(op, st, fields)
    return "applied"


def _apply_task(op: dict, st: dict | None) -> str:
    fields = _fresh(op, st)
    owner = (st or {}).get("owner") or op["author"]
    rejected = []
    if st and op["author"] != owner:
        rejected = [f for f in TASK_GUARDED if f in fields]
        for f in rejected:
            fields.pop(f)
    d = {**((st or {}).get("data") or {}), **fields}
    for ref_field, table in (("project", "projects"), ("parent", "commitments")):
        if d.get(ref_field) and not _local_id(table, d[ref_field]):
            return "waiting"
    _, by_key = _keys()
    doer_id, doer_name = _person(d.get("doer"), by_key)
    for_id, for_name = _person(d.get("for"), by_key)
    me = team.me_id()
    direction = team.direction_of(doer_id, for_id, me)
    who = doer_name if direction != "mine" else None
    whom = for_name if direction != "to_me" else None
    project_id = _local_id("projects", d.get("project"))
    parent_id = _local_id("commitments", d.get("parent"))
    cid = _local_id("commitments", op["uid"])
    now = store.utcnow()
    values = {"title": d.get("title"), "what": d.get("what") or d.get("title") or "?", "due": d.get("due"),
              "status": d.get("status") or "open", "direction": direction, "who": who, "whom": whom,
              "doer_id": doer_id, "for_id": for_id, "project_id": project_id, "parent_id": parent_id,
              "kaiten_card_id": d.get("kaiten_card_id"), "closed_at": d.get("closed_at")}
    if cid is None:
        cols = {**values, "source_type": "team", "source_ref": op["author"], "team_uid": op["uid"],
                "team_owner": owner, "created": d.get("created") or now, "updated": now}
        new_id = store.execute(f"INSERT INTO commitments({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                               list(cols.values()))
        _same_task(new_id)
    else:
        store.execute(f"UPDATE commitments SET {', '.join(f'{k}=?' for k in values)}, updated=?, "
                      "team_owner=COALESCE(team_owner, ?) WHERE id=?", [*values.values(), now, owner, cid])
    _commit_state(op, st, fields)
    if rejected:  # остальное применили; статус и срок без владельца не меняются
        store.log("team-sync", f"задача {op['uid']}: {', '.join(rejected)} меняет только владелец — пропущено")
    return "applied"


# --- первая встреча двух PULSE: та же задача, тот же проект ----------------------------------------------------------
# У каждого уже есть свои записи общей работы: задача «мне должны: Олег, отчёт по складу» у Олега записана как его
# «Отчёт по складу для Анны». Пришедшая задача сравнивается со своими, которыми ещё не делились: те же роли
# (кто делает и для кого) или та же карточка Kaiten, и похожие слова. Похожую предлагаем связать — «Да» объединяет
# свою с пришедшей: её ход, пункты и связи переходят в общую задачу и уходят напарнику.

SAME_TASK = 0.4     # доля общих слов, с которой предлагаем «это та же задача»
SAME_PROJECT = 0.5


def _local_only_sql() -> str:
    return ("c.team_owner IS NULL AND c.shared_at IS NULL AND c.duplicate_of IS NULL AND c.archived_at IS NULL "
            "AND (c.project_id IS NULL OR c.project_id NOT IN (SELECT id FROM projects WHERE shared=1))")


def same_candidates(cid: int, limit: int = 3) -> list[dict]:
    from opsdash import records

    c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
    if not c or c["status"] != "open":
        return []
    words = records._stems(f"{c['title'] or ''} {c['what'] or ''}")
    out = []
    for x in store.rows(f"SELECT c.* FROM commitments c WHERE c.status='open' AND c.id<>? AND {_local_only_sql()}",
                        (cid,)):
        same_card = bool(c["kaiten_card_id"] and x["kaiten_card_id"] == c["kaiten_card_id"])
        same_roles = (c["doer_id"], c["for_id"]) == (x["doer_id"], x["for_id"]) and (c["doer_id"] or c["for_id"])
        if not (same_card or same_roles):
            continue
        other = records._stems(f"{x['title'] or ''} {x['what'] or ''}")
        score = 1.0 if same_card else (len(words & other) / min(len(words), len(other)) if words and other else 0)
        if score >= SAME_TASK:
            out.append({**x, "similarity": round(score, 2)})
    return sorted(out, key=lambda x: -x["similarity"])[:limit]


def _same_task(cid: int) -> None:
    from opsdash import proposals, records

    for x in same_candidates(cid, limit=1):
        c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
        # на одну свою задачу — одно предложение: с самой похожей из пришедших
        old = [p for p in store.rows("SELECT id, payload FROM proposals WHERE kind='team.same' AND status='pending'")
               if (store.loads(p["payload"], {}) or {}).get("commitment_id") == x["id"]]
        if old and max((store.loads(p["payload"], {}) or {}).get("similarity", 0) for p in old) >= x["similarity"]:
            continue
        for p in old:
            proposals.reject(p["id"], note="нашлась более похожая задача напарника")
        proposals.propose_team_same(local_id=x["id"], remote_id=cid, similarity=x["similarity"],
                                    title=f"Похоже, это одна задача: ваша «{records.headline(x)}» и «{records.headline(c)}» "
                                          f"от напарника")


def _same_project(pid: int) -> None:
    from opsdash import proposals, records

    p = store.row("SELECT * FROM projects WHERE id=?", (pid,))
    words = records._stems(p["title"])
    best = None
    for x in store.rows("SELECT * FROM projects WHERE id<>? AND team_uid IS NULL AND status<>'done'", (pid,)):
        other = records._stems(x["title"])
        score = len(words & other) / min(len(words), len(other)) if words and other else 0
        if score >= SAME_PROJECT and (best is None or score > best[1]):
            best = (x, score)
    if best:
        proposals.propose_team_same_project(local_id=best[0]["id"], remote_id=pid,
                                            title=f"Похоже, это один проект: ваш «{best[0]['title']}» и «{p['title']}» "
                                                  "от напарника")


def merge_same_project(local_id: int, remote_id: int) -> int:
    """«Да» на «это один проект»: свои задачи — в общий проект напарника, свой проект удаляется (задачи остаются)."""
    from opsdash import projects, records

    tasks = [r["id"] for r in store.rows("SELECT id FROM commitments WHERE project_id=?", (local_id,))]
    for tid in tasks:
        records.set_project(tid, remote_id, by="director")
    projects.delete(local_id)
    return len(tasks)


def _apply_child(op: dict, st: dict | None, table: str) -> str:
    fields = _fresh(op, st)
    d = {**((st or {}).get("data") or {}), **fields}
    local = _local_id(table, op["uid"])
    if d.get("removed"):
        if local:
            store.execute(f"DELETE FROM {table} WHERE id=?", (local,))
        _commit_state(op, st, fields)
        return "applied"
    task_id = _local_id("commitments", d.get("task"))
    if task_id is None:
        return "waiting"
    if table == "task_log":
        row = {"task_id": task_id, "at": d.get("at") or store.utcnow(), "kind": d.get("kind") or "update",
               "text": d.get("text") or "", "source_type": d.get("source_type"), "quote": d.get("quote"),
               "author": d.get("by") if d.get("by") in ("director", "claude", "pulse") else "director",
               "team_author": d.get("author") or op["author"]}
    elif table == "task_items":
        row = {"task_id": task_id, "text": d.get("text") or "", "done_at": d.get("done_at"),
               "sort": d.get("sort") or 0, "added_by": "team"}
    else:
        waits = _local_id("commitments", d.get("waits_for")) if d.get("waits_for") else None
        if d.get("waits_for") and waits is None:
            return "waiting"
        row = {"task_id": task_id, "waits_for": waits, "event": d.get("event"), "until": d.get("until"),
               "done_at": d.get("done_at"), "note": d.get("note"), "added_by": "team"}
    if local is None:
        row.update(team_uid=op["uid"], created=store.utcnow())
        store.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES({', '.join('?' * len(row))})",
                      list(row.values()))
    else:
        store.execute(f"UPDATE {table} SET {', '.join(f'{k}=?' for k in row)} WHERE id=?", [*row.values(), local])
    _commit_state(op, st, fields)
    return "applied"


def _apply_suggest(op: dict, st: dict | None) -> str:
    """Напарник предлагает закрыть задачу или сдвинуть срок. Владельцу — предложение в очередь «Да / Нет»."""
    from opsdash import proposals

    d = op.get("data") or {}
    if d.get("to") != my_key():
        return "applied"  # предложение другому участнику
    cid = _local_id("commitments", op["uid"])
    if cid is None:
        return "waiting"
    c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
    from opsdash import records

    title = f"{peer_name(op['author'])} предлагает: {_change_text(d.get('changes') or {})} — «{records.headline(c)}»"
    proposals.propose_team_suggest(commitment_id=cid, changes=d.get("changes") or {}, title=title,
                                   author=op["author"])
    return "applied"


APPLIERS.update({
    "project": _apply_project,
    "task": _apply_task,
    "log": lambda op, st: _apply_child(op, st, "task_log"),
    "item": lambda op, st: _apply_child(op, st, "task_items"),
    "wait": lambda op, st: _apply_child(op, st, "task_links"),
    "suggest": _apply_suggest,
})
STATELESS = {"suggest"}  # операции-события: состояния объекта у них нет


def load_extensions() -> None:
    """Держание, встречи и правила регистрируют свои операции при импорте."""
    from opsdash import pair_folders, pair_hold, pair_meetings, pair_rules  # noqa: F401


def apply(op: dict) -> str:
    """Применить одну чужую операцию. Повтор той же операции ничего не меняет."""
    load_extensions()
    if not op.get("op") or not op.get("obj") or not op.get("author"):
        return "rejected"
    have = store.row("SELECT state FROM team_ops WHERE op=?", (op["op"],))
    if have and have["state"] in ("applied", "rejected", "sent", "pending"):
        return have["state"]
    fn = APPLIERS.get(op["obj"])
    if fn is None:
        state, note = "waiting", "объект новой версии PULSE — применится после обновления"
    else:
        st = None if op["obj"] in STATELESS else _state(op["obj"], op.get("uid") or "")
        try:
            state, note = fn(op, st), None
        except Exception as e:  # noqa: BLE001 — одна плохая операция не останавливает остальные
            state, note = "waiting", f"ошибка: {e}"[:500]
            store.log("team-sync", f"операция {op['op']} ({op['obj']}) не применилась: {e}", "warning")
    store.execute(
        "INSERT INTO team_ops(op, obj, uid, author, at, data, mine, state, note, created) VALUES(?,?,?,?,?,?,0,?,?,?) "
        "ON CONFLICT(op) DO UPDATE SET state=excluded.state, note=excluded.note",
        (op["op"], op["obj"], op.get("uid"), op["author"], op.get("at"), store.json_col(op.get("data") or {}),
         state, note, store.utcnow()))
    return state


def _retry_waiting() -> int:
    n = 0
    for r in store.rows("SELECT * FROM team_ops WHERE mine=0 AND state='waiting' ORDER BY op"):
        op = {**r, "data": store.loads(r["data"], {})}
        store.execute("DELETE FROM team_ops WHERE op=?", (r["op"],))
        if apply(op) == "applied":
            n += 1
    return n


# --- обмен ---------------------------------------------------------------------------------------------------------

HOOKS: dict[str, list] = {"before_publish": [], "after_pull": []}  # встречи, держание: свои шаги обмена


def _link_peer(key: str, prof: dict) -> None:
    """Профиль напарника: запомнить и связать с человеком «напарник» в «Людях» (или завести его)."""
    store.execute("INSERT INTO team_peers(key, name, version, last_seen) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE "
                  "SET name=COALESCE(excluded.name, team_peers.name), version=excluded.version, "
                  "last_seen=excluded.last_seen", (key, prof.get("name"), prof.get("version"), store.utcnow()))
    if store.row("SELECT 1 FROM people WHERE team_key=?", (key,)):
        return
    p = partner()
    if p and not p["team_key"]:
        store.execute("UPDATE people SET team_key=? WHERE id=?", (key, p["id"]))
    elif not p and prof.get("name"):
        team.set_role(prof["name"], "partner")
        store.execute("UPDATE people SET team_key=? WHERE team_role='partner'", (key,))


def sync() -> dict:
    """Один обмен: опубликовать своё, отправить, забрать чужое, применить."""
    if not enabled():
        return {"skipped": "совместная работа выключена"}
    load_extensions()
    from opsdash import memory

    memory.absorb_inbox()  # claim / pause от агентов через MCP — до публикации, чтобы ушли этим же обменом
    t = transport()
    me_prof = profile()
    sent_prof = store.scalar("SELECT value FROM state WHERE key='team_profile'")
    if sent_prof != json.dumps(me_prof, sort_keys=True):
        t.hello(me_prof)
        store.execute("INSERT INTO state(key, value) VALUES('team_profile', ?) ON CONFLICT(key) DO UPDATE "
                      "SET value=excluded.value", (json.dumps(me_prof, sort_keys=True),))
    for hook in HOOKS["before_publish"]:
        hook()
    published = publish()
    pending = store.rows("SELECT * FROM team_ops WHERE mine=1 AND state='pending' ORDER BY op")
    t.push([{"op": r["op"], "obj": r["obj"], "uid": r["uid"], "author": r["author"], "at": r["at"],
             "data": store.loads(r["data"], {}), "v": PROTOCOL} for r in pending])
    if pending:
        store.execute(f"UPDATE team_ops SET state='sent' WHERE op IN ({','.join('?' * len(pending))})",
                      [r["op"] for r in pending])
    applied = waiting = 0
    for key, prof in t.peers().items():
        _link_peer(key, prof)
        cursor = store.loads(store.scalar("SELECT cursor FROM team_peers WHERE key=?", (key,)), {}) or {}
        ops, cursor = t.pull(key, cursor)
        for op in sorted(ops, key=lambda o: o.get("op") or ""):
            if op.get("author") != key:
                continue  # в чужой папке — только операции её хозяина
            state = apply(op)
            applied += state == "applied"
            waiting += state == "waiting"
        store.execute("UPDATE team_peers SET cursor=?, last_seen=? WHERE key=?",
                      (store.json_col(cursor), store.utcnow(), key))
    applied += _retry_waiting()
    for hook in HOOKS["after_pull"]:
        hook()
    # применённое уже в team_state: следующая публикация не отправит его обратно
    store.execute("INSERT INTO state(key, value) VALUES('team_last_sync', ?) ON CONFLICT(key) DO UPDATE "
                  "SET value=excluded.value", (store.utcnow(),))
    return {"sent": len(pending), "published": published, "applied": applied,
            "waiting": store.scalar("SELECT COUNT(*) FROM team_ops WHERE mine=0 AND state='waiting'") or 0}


def preview() -> dict:
    """Что уйдёт напарнику при следующем обмене — без отправки: проекты, задачи, ход (сколько цитат скрыто), пункты,
    встречи с датами, правила. Для первого обмена — посмотреть до включения."""
    from opsdash import pair_meetings

    load_extensions()
    me = my_key()
    sent = {(r["obj"], r["uid"]) for r in store.rows("SELECT obj, uid FROM team_state")}
    all_projects = store.rows("SELECT id, title, team_uid FROM projects WHERE shared=1 ORDER BY title")
    projects = [p for p in all_projects if ("project", p["team_uid"]) not in sent]
    tasks = [store.row("SELECT id, title, what, team_uid, team_owner FROM commitments WHERE id=?", (cid,))
             for cid in shared_task_ids()]
    tasks = [c for c in tasks if not c["team_owner"] or c["team_owner"] == me]
    new_tasks = [c for c in tasks if ("task", c["team_uid"]) not in sent]
    ids = [c["id"] for c in tasks] or [0]
    marks = ",".join("?" * len(ids))
    log = store.rows(f"SELECT source_type, quote, team_uid FROM task_log WHERE task_id IN ({marks})", ids)
    log = [e for e in log if not e["team_uid"] or ("log", e["team_uid"]) not in sent]
    hidden = sum(1 for e in log if e["quote"] and (e["source_type"] or "") in PRIVATE_SOURCES)
    items = store.scalar(f"SELECT COUNT(*) FROM task_items WHERE task_id IN ({marks}) AND team_uid IS NULL", ids) or 0
    meetings, meetings_total = [], 0
    for m in store.rows("SELECT * FROM meetings WHERE status IN ('transcribed', 'processing', 'processed') "
                        "ORDER BY started_at DESC LIMIT 200"):
        if not pair_meetings.is_shared(m):
            continue
        meetings_total += 1
        key = m.get("team_key") or pair_meetings.key_for(m)
        if key and store.scalar("SELECT 1 FROM team_ops WHERE obj='meeting_copy' AND uid=? AND author=?", (key, me)):
            continue
        meetings.append({"id": m["id"], "title": m["title"], "started_at": m["started_at"]})
    rules = store.rows("SELECT id, skill, text FROM skill_rules WHERE scope='shared' AND (team_author IS NULL OR "
                       "team_author=?) AND (team_uid IS NULL OR team_uid NOT IN (SELECT uid FROM team_state "
                       "WHERE obj='rule'))", (me,))
    # projects, tasks, log, meetings — ещё не отправленное; all_projects, tasks_total, meetings_total — всё общее,
    # включая уже лежащее в папке обмена (напарник получит его, когда подключится)
    return {"all_projects": all_projects, "tasks_total": len(tasks), "meetings_total": meetings_total,
            "projects": projects, "tasks": len(new_tasks), "task_titles": [c["title"] or c["what"] for c in new_tasks][:12],
            "log": len(log), "quotes_hidden": hidden, "items_n": items, "meetings": meetings, "rules": rules,
            "meetings_since": settings().get("meetings_since") or ""}


def status() -> dict:
    s = settings()
    p = partner()
    peer = store.row("SELECT * FROM team_peers WHERE key=?", (p["team_key"],)) if p and p.get("team_key") else None
    return {
        "enabled": bool(s.get("enabled")), "transport": s.get("transport"), "folder": s.get("folder"),
        "node_url": s.get("node_url"), "key": s.get("key"),
        "partner": p and {"name": p["name"], "key": p.get("team_key"), "version": (peer or {}).get("version"),
                          "last_seen": (peer or {}).get("last_seen")},
        "last_sync": store.scalar("SELECT value FROM state WHERE key='team_last_sync'"),
        "not_sent": store.scalar("SELECT COUNT(*) FROM team_ops WHERE mine=1 AND state='pending'") or 0,
        "waiting": store.scalar("SELECT COUNT(*) FROM team_ops WHERE mine=0 AND state='waiting'") or 0,
        "shared_projects": store.scalar("SELECT COUNT(*) FROM projects WHERE shared=1") or 0,
        "shared_tasks": len(shared_task_ids()),
    }
