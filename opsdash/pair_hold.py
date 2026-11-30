"""Напарник, PAIR-3: кто держит общую задачу, пауза с блоком «Пауза» и подхват (docs/07-совместная-работа.md).

Держание — операции hold над общим номером задачи: claim (занять), pause (пауза с блоком «Пауза»), release
(отпустить), ask_pause (попросить держателя поставить паузу). Кто держит задачу, каждый PULSE считает сам,
проигрывая все операции задачи по порядку номеров: claim срабатывает, только если задача свободна или уже у этого
же человека. Поэтому два почти одновременных claim оба PULSE разрешат одинаково: задача остаётся за более ранней
операцией. Если свой claim проиграл, придёт уведомление.

Блок «Пауза» пишется и в ход задачи (запись kind=handoff уходит напарнику как обычная запись хода), и в операцию
pause — целиком, для промта «Продолжить у себя». Файлы вне git копируются в хранилище обмена: files/<задача>/.
Сырой журнал сессии Claude Code не передаётся: он тяжёлый, привязан к путям на диске и в нём бывают секреты.
"""

from __future__ import annotations

from pathlib import Path

from opsdash import config, pair, store, worklog

HANDOFF_FIELDS = (("goal", "Цель"), ("done", "Сделано"), ("stopped_at", "Остановились на"), ("next", "Дальше"),
                  ("decisions", "Решения по ходу"), ("questions", "Вопросы"))
MAX_FILE = 50 * 1024 * 1024  # файл больше — не копируем: пусть лежит в git или в общей папке проекта


class HoldError(Exception):
    pass


def _task(cid: int) -> dict:
    c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    if not c:
        raise HoldError(f"нет задачи [{cid}]")
    if not pair.enabled():
        raise HoldError("совместная работа выключена (Настройки → Совместная работа)")
    if c["id"] not in set(pair.shared_task_ids()):
        raise HoldError(f"задача [{cid}] не общая: поделитесь ею или добавьте в общий проект")
    if not c["team_uid"]:
        pair.publish()  # общий номер и владелец появятся при публикации
        c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    return c


def _ops(uid: str) -> list[dict]:
    rows = store.rows("SELECT op, author, at, data, state FROM team_ops WHERE obj='hold' AND uid=? "
                      "AND state NOT IN ('rejected', 'waiting') ORDER BY op", (uid,))
    for r in rows:
        r["data"] = store.loads(r["data"], {}) or {}
    return rows


def replay(uid: str) -> dict:
    """Кто держит задачу по всем операциям держания: {holder, since, paused_at, handoff, handoff_by, lost}.
    lost — свои claim, которые не сработали (задачу уже держали)."""
    holder = since = paused = handoff = handoff_by = None
    lost = []
    for r in _ops(uid):
        act, who = r["data"].get("action"), r["author"]
        if act == "claim":
            if holder in (None, who):
                holder, since, paused = who, holder == who and since or r["at"], None
            else:
                lost.append(r)
        elif act == "pause" and holder in (None, who):
            holder, since, paused, handoff, handoff_by = None, None, r["at"], r["data"].get("handoff"), who
        elif act == "release" and holder in (None, who):
            holder, since, paused = None, None, None
    return {"holder": holder, "since": since, "paused_at": paused, "handoff": handoff, "handoff_by": handoff_by,
            "lost": lost}


def refresh(uid: str) -> dict:
    """Пересчитать держание задачи и записать в commitments; сообщить, если свой claim проиграл."""
    st = replay(uid)
    cid = store.scalar("SELECT id FROM commitments WHERE team_uid=?", (uid,))
    if cid:
        store.execute("UPDATE commitments SET held_by=?, held_since=?, paused_at=? WHERE id=?",
                      (st["holder"], st["since"], st["paused_at"], cid))
        me = pair.my_key()
        for r in st["lost"]:
            if r["author"] == me and not store.row("SELECT 1 FROM state WHERE key=?", (f"hold_lost:{r['op']}",)):
                store.execute("INSERT INTO state(key, value) VALUES(?, '1')", (f"hold_lost:{r['op']}",))
                from opsdash import notices, records

                c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
                notices.add("team", f"Задачу держит {pair.peer_name(st['holder'])}",
                            f"«{records.headline(c)}»: напарник занял её раньше вашего агента. Остановите сессию "
                            "или попросите паузу.", f"/commitments?task={cid}", "warn")
    return st


def claim(cid: int) -> dict:
    c = _task(cid)
    st = replay(c["team_uid"])
    me = pair.my_key()
    if st["holder"] and st["holder"] != me:
        raise HoldError(f"задачу держит {pair.peer_name(st['holder'])} с {_hm(st['since'])}: попросите паузу")
    if c["status"] != "open":
        raise HoldError(f"задача [{cid}] закрыта")
    if st["holder"] != me:
        pair.emit("hold", c["team_uid"], {"action": "claim"}, update_state=False)
    return refresh(c["team_uid"])


def release(cid: int) -> dict:
    c = _task(cid)
    st = replay(c["team_uid"])
    if st["holder"] and st["holder"] != pair.my_key():
        raise HoldError(f"задачу держит {pair.peer_name(st['holder'])}: отпустить её может только он")
    pair.emit("hold", c["team_uid"], {"action": "release"}, update_state=False)
    return refresh(c["team_uid"])


def ask_pause(cid: int) -> dict:
    c = _task(cid)
    st = replay(c["team_uid"])
    if not st["holder"] or st["holder"] == pair.my_key():
        raise HoldError("задачу никто другой не держит")
    pair.emit("hold", c["team_uid"], {"action": "ask_pause"}, update_state=False)
    worklog.event(c["id"], f"Просьба о паузе: задачу держит {pair.peer_name(st['holder'])}")
    return st


def _hm(at: str | None) -> str:
    if not at:
        return "?"
    try:
        return store.parse_ts(at).astimezone(config.tz()).strftime("%d.%m %H:%M")
    except Exception:  # noqa: BLE001
        return at[:16]


def handoff_text(h: dict, who: str, at: str | None) -> str:
    lines = [f"Пауза: {_hm(at)}, {who}"]
    for key, label in HANDOFF_FIELDS:
        if h.get(key):
            lines.append(f"{label}: {h[key]}")
    files = [f.get("name") for f in h.get("files") or []]
    if h.get("branch") or files:
        lines.append("Файлы: " + ", ".join(([f"ветка {h['branch']}"] if h.get("branch") else []) + files))
    if h.get("session"):
        lines.append(f"Сессия: {h['session']} (журнал остаётся у автора)")
    return "\n".join(lines)


def _put_files(uid: str, paths: list[str]) -> list[dict]:
    """Файлы паузы: при обмене через общую папку — в папку задачи (напарник получит их там же через Syncthing),
    при узле — в хранилище обмена."""
    from opsdash import pair_files

    if pair_files.root() is not None and paths:
        cid = store.scalar("SELECT id FROM commitments WHERE team_uid=?", (uid,))
        try:
            names = pair_files.add_paths(cid, [p for p in paths if Path(p).expanduser().exists()], log=False)
        except pair_files.FilesError as e:
            raise HoldError(str(e)) from e
        missing = [{"name": Path(p).name, "error": "нет такого файла"} for p in paths if not Path(p).expanduser().exists()]
        return [{"name": n, "task_dir": True} for n in names] + missing
    out = []
    t = pair.transport()
    for raw in paths or []:
        p = Path(raw).expanduser()
        if not p.is_file():
            out.append({"name": p.name, "error": "нет такого файла"})
            continue
        if p.stat().st_size > MAX_FILE:
            out.append({"name": p.name, "error": "больше 50 МБ — не копируем"})
            continue
        rel = f"files/{uid}/{p.name}"
        t.put_blob(rel, p.read_bytes())
        out.append({"name": p.name, "blob": rel, "size": p.stat().st_size})
    return out


def pause(cid: int, handoff: dict) -> dict:
    """Поставить задачу на паузу: блок «Пауза» — в ход и в операцию, файлы — в хранилище обмена, держание снято."""
    c = _task(cid)
    st = replay(c["team_uid"])
    me = pair.my_key()
    if st["holder"] and st["holder"] != me:
        raise HoldError(f"задачу держит {pair.peer_name(st['holder'])}: паузу ставит он")
    h = {k: " ".join(str(handoff.get(k) or "").split()) for k, _ in HANDOFF_FIELDS}
    h = {k: v for k, v in h.items() if v}
    if not h.get("next") and not h.get("done"):
        raise HoldError("в блоке «Пауза» нужны хотя бы «Сделано» и «Дальше»")
    for k in ("branch", "session"):
        if handoff.get(k):
            h[k] = str(handoff[k]).strip()
    h["files"] = _put_files(c["team_uid"], handoff.get("files") or [])
    at = store.utcnow()
    worklog.add(c["id"], handoff_text(h, _my_name(), at), kind="handoff",
                by="director")
    pair.emit("hold", c["team_uid"], {"action": "pause", "handoff": h}, update_state=False)
    return refresh(c["team_uid"])


def _my_name() -> str:
    return store.scalar("SELECT name FROM people WHERE team_role='me'") or "я"


def _get_files(uid: str, files: list[dict]) -> list[Path]:
    from opsdash import pair_files

    if any(f.get("task_dir") for f in files or []):
        c = store.row("SELECT * FROM commitments WHERE team_uid=?", (uid,))
        d = pair_files.task_dir(c) if c else None
        if d:
            return [d / f["name"].rstrip("/") for f in files if f.get("task_dir")]
    out = []
    dest = config.DATA_DIR / "team-files" / uid
    t = None
    for f in files or []:
        if not f.get("blob"):
            continue
        target = dest / Path(f["name"]).name
        if not target.exists():
            t = t or pair.transport()
            data = t.get_blob(f["blob"])
            if data is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        out.append(target)
    return out


def resume_text(cid: int) -> str:
    """Промт «Продолжить у себя»: задача, последний блок «Пауза», ход, файлы и как работать с держанием."""
    from opsdash import records

    c = store.row("SELECT * FROM commitments WHERE id=?", (int(cid),))
    if not c:
        raise HoldError(f"нет задачи [{cid}]")
    st = replay(c["team_uid"]) if c.get("team_uid") else {}
    h = st.get("handoff") or {}
    who = pair.peer_name(st.get("handoff_by")) if st.get("handoff_by") else ""
    lines = [f"# Продолжить задачу: {records.headline(c)}", "",
             f"Задача PULSE [{c['id']}], общая с напарником. {records.route(c)}." + (
                 f" Срок {c['due'][8:10]}.{c['due'][5:7]}." if c.get("due") else ""),
             "", "## Что нужно получить", c.get("what") or records.headline(c)]
    if h:
        lines += ["", f"## Пауза от {who}, {_hm(st.get('paused_at'))}"]
        lines += [f"- {label}: {h[k]}" for k, label in HANDOFF_FIELDS if h.get(k)]
    files = _get_files(c["team_uid"], h.get("files") or []) if h else []
    if h.get("branch") or files:
        lines += ["", "## Файлы"]
        if h.get("branch"):
            lines.append(f"- Ветка git: {h['branch']} — `git fetch` и `git switch {h['branch']}` в папке проекта")
        lines += [f"- {p}" for p in files]
    from opsdash import pair_folders

    folder = pair_folders.folder_of(c.get("project_id"))
    pp = pair_folders.passport(folder)
    lines += ["", "## Папка проекта"]
    if pp:
        lines.append(f"У тебя она здесь: {pp['folder']}. Пути в блоке «Пауза» и в паспорте — от неё.")
        if pp["passport"]:
            lines.append(f"Сначала прочитай `{pair_folders.PASSPORT}`: §2 «Текущее состояние» и последние записи §11 "
                         "«Журнал сессий», потом блок «Пауза» выше.")
        if pp["handoffs"]:
            lines.append("HANDOFF-файлы в папке: " + ", ".join(f"`{n}`" for n in pp["handoffs"]) + ".")
    elif c.get("project_id"):
        lines.append(f"Папка проекта на этом компьютере не найдена. Спроси пользователя, где она, и попроси связать: "
                     f"`./ops team folder --project {c['project_id']} --path <папка>` в папке PULSE.")
    else:
        lines.append("Задача вне общего проекта: папку спроси у пользователя.")
    log = [e for e in store.rows("SELECT at, kind, text, team_author FROM task_log WHERE task_id=? AND kind<>'handoff' "
                                 "ORDER BY at DESC, id DESC LIMIT 8", (c["id"],))]
    if log:
        lines += ["", "## Ход задачи (свежее сверху)"]
        lines += [f"- {e['at'][8:10]}.{e['at'][5:7]}: {e['text']}" for e in log]
    lines += ["", "## Как работать",
              f"1. Займи задачу: инструмент PULSE `claim` с id {c['id']} (или `./ops team claim {c['id']}` в папке "
              "PULSE). Если ответ «задачу держит …» — остановись и скажи пользователю.",
              "2. Пути в блоке «Пауза» — от корня проекта: у напарника они другие.",
              f"3. Остановился, не закончив: обнови паспорт проекта (§2 и строка в §11), потом `pause` с id {c['id']}: "
              "что сделано, на чём остановился, что дальше, решения, вопросы, ветка, файлы вне папки проекта. "
              "Код — в ветку и `git push`.",
              f"4. Закончил: обнови паспорт (§2 и §11), `release` с id {c['id']} и `task_note` с результатом."]
    return "\n".join(lines)


def resume_link(cid: int, folder: str = "") -> tuple[str, Path]:
    """Ссылка «новая сессия Claude Code» с промтом подхвата; полный текст — в файле data/agent-briefs/."""
    from urllib.parse import quote, urlencode

    from opsdash import agents

    text = resume_text(cid)
    path = config.DATA_DIR / "agent-briefs" / f"resume-{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    q = text if len(text) <= agents.LINK_PROMPT else (
        f"Продолжи задачу PULSE [{cid}]. Полный текст подхвата — в файле {path}: прочитай его целиком и действуй по нему.")
    from opsdash import pair_folders

    c = store.row("SELECT project_id FROM commitments WHERE id=?", (int(cid),)) or {}
    own = pair_folders.folder_of(c.get("project_id"))
    folder = str(own) if own else folder  # сессия — в папке проекта у себя, если она связана
    params = [("q", q)] + ([("folder", folder)] if folder else [])
    return "claude://code/new?" + urlencode(params, quote_via=quote), path


def _apply_hold(op: dict, st: dict | None) -> str:
    if not store.scalar("SELECT 1 FROM commitments WHERE team_uid=?", (op["uid"],)):
        return "waiting"
    d = op.get("data") or {}
    # запись в team_ops делает pair.apply после возврата: держание пересчитаем после неё (after_pull)
    if d.get("action") == "ask_pause":
        cur = replay(op["uid"])
        if cur["holder"] == pair.my_key():
            from opsdash import bot, notices, records

            cid = store.scalar("SELECT id FROM commitments WHERE team_uid=?", (op["uid"],))
            c = store.row("SELECT * FROM commitments WHERE id=?", (cid,))
            name = pair.peer_name(op["author"])
            notices.add("team", f"{name} просит паузу", f"«{records.headline(c)}»: поставьте задачу на паузу, "
                        "чтобы напарник продолжил.", f"/commitments?task={cid}", "warn")
            bot.notify(f"⏸ <b>{bot.e(name)}</b> просит поставить на паузу «{bot.e(records.headline(c))}»")
    _dirty.add(op["uid"])
    return "applied"


_dirty: set[str] = set()


def _after_pull() -> None:
    for uid in list(_dirty):
        refresh(uid)
        _dirty.discard(uid)
    # задачу закрыли — держание снимается само
    for r in store.rows("SELECT team_uid FROM commitments WHERE held_by IS NOT NULL AND status<>'open'"):
        store.execute("UPDATE commitments SET held_by=NULL, held_since=NULL WHERE team_uid=?", (r["team_uid"],))


def _inbox(rec: dict) -> str:
    """Строка приёмника от MCP-сервера (он базу не пишет): claim / pause / release агента."""
    from opsdash import notices

    try:
        act, cid = rec.get("action"), int(rec.get("id") or 0)
        if act == "claim":
            claim(cid)
        elif act == "release":
            release(cid)
        elif act == "pause":
            pause(cid, rec.get("handoff") or {})
        elif act == "ask_pause":
            ask_pause(cid)
    except HoldError as e:
        notices.add("team", "Агент не смог отметить задачу", f"[{rec.get('id')}] {rec.get('action')}: {e}",
                    f"/commitments?task={rec.get('id')}", "warn")
    return "team_hold"


def _register_inbox() -> None:
    from opsdash import memory

    memory.HANDLERS["team_hold"] = _inbox


_register_inbox()
pair.APPLIERS["hold"] = _apply_hold
pair.STATELESS.add("hold")
pair.HOOKS["after_pull"].append(_after_pull)
