"""Напарник в админке (docs/07-совместная-работа.md): кнопки в окне задачи и на встрече, блок «От
напарника» на Сводке, полоса на «Офисе», Настройки → Совместная работа. Данные для шаблонов — функциями team_*,
которые макросы зовут сами (они не видят переменных страницы)."""

from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse

from opsdash import config, pair, store


def _on() -> bool:
    try:
        return pair.enabled()
    except Exception:  # noqa: BLE001
        return False


def _initial(name: str) -> str:
    parts = [p for p in (name or "").split() if p]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


def team_filter(value: str) -> set[int] | None:
    """Фильтр доски: partner — задачи напарника (ведёт он или он исполнитель), shared — все общие. Иначе None."""
    if value not in ("partner", "shared") or not _on():
        return None
    ids = set(pair.shared_task_ids())
    if value == "shared":
        return ids
    p = pair.partner()
    if not p:
        return set()
    return {r["id"] for r in store.rows(
        "SELECT id FROM commitments WHERE (team_owner=? AND team_owner IS NOT NULL) OR doer_id=? OR for_id=?",
        (p.get("team_key") or "", p["id"], p["id"]))}


def team_counts() -> dict | None:
    """Числа на быстрых фильтрах доски: открытые задачи напарника и общие."""
    if not _on():
        return None
    p = team_partner()
    if not p:
        return None
    open_ids = {r["id"] for r in store.rows("SELECT id FROM commitments WHERE status='open' AND archived_at IS NULL")}
    return {"partner": len(team_filter("partner") & open_ids), "shared": len(team_filter("shared") & open_ids),
            "name": p["short"]}


def team_of(c: dict) -> dict | None:
    """Общая задача: чья, кто держит, последняя пауза. Не общая или обмен выключен — None."""
    if not _on() or not c:
        return None
    me = pair.my_key()
    shared = bool(c.get("shared_at") or c.get("team_owner") or (c.get("project") or {}).get("shared")
                  or store.scalar("SELECT shared FROM projects WHERE id=?", (c.get("project_id"),)))
    if not shared:
        return {"shared": False}
    owner = c.get("team_owner") or me
    holder = c.get("held_by")
    out = {"shared": True, "owner_me": owner == me, "owner": pair.peer_name(owner) if owner != me else "вы",
           "holder": holder, "holder_me": holder == me, "holder_name": pair.peer_name(holder) if holder else "",
           "since": store.local(c["held_since"], "%d.%m %H:%M") if c.get("held_since") else "",
           "paused": store.local(c["paused_at"], "%d.%m %H:%M") if c.get("paused_at") else "",
           "partner_task": owner != me, "initial": _initial(pair.peer_name(owner)) if owner != me else ""}
    from opsdash import pair_files

    if pair_files.root() is not None:  # файлы задачи в общей папке обмена
        from datetime import datetime

        files = pair_files.list_files(c)
        for f in files:
            f["when"] = datetime.fromtimestamp(f["mtime"]).strftime("%d.%m %H:%M")
            f["size_h"] = (f"{f['size'] / 1048576:.1f} МБ" if f["size"] >= 1048576 else
                           f"{max(1, round(f['size'] / 1024))} КБ")
        out["files"] = files
        out["files_last"] = datetime.fromtimestamp(max(f["mtime"] for f in files)).strftime("%d.%m %H:%M") \
            if files else ""
        out["files_dir"] = bool(pair_files.task_dir(c))
        out["files_sources"] = pair_files.sources_count(c)
        out["files_on"] = True
    if c.get("paused_at") and c.get("team_uid"):
        from opsdash import pair_hold

        st = pair_hold.replay(c["team_uid"])
        h = st.get("handoff") or {}
        out["handoff"] = [(label, h[k]) for k, label in pair_hold.HANDOFF_FIELDS if h.get(k)]
        out["handoff_by"] = pair.peer_name(st.get("handoff_by")) if st.get("handoff_by") else ""
        out["branch"] = h.get("branch") or ""
        out["files"] = [f for f in h.get("files") or [] if f.get("blob")]
    return out


def team_partner() -> dict | None:
    if not _on():
        return None
    p = pair.partner()
    return p and {"name": p["name"], "short": p["name"].split()[0], "initial": _initial(p["name"])}  # short — без падежа


def team_meeting(m: dict) -> dict | None:
    """Общая встреча в карточке: метка, записи обоих, предложение пересобрать разбор."""
    if not _on() or not m:
        return None
    from opsdash import pair_meetings

    row = store.row("SELECT * FROM meetings WHERE id=?", (m["id"],)) or m
    shared = pair_meetings.is_shared(row)
    me = pair.my_key()
    copies = pair_meetings.copies(row["team_key"]) if row.get("team_key") else []
    primary = row.get("team_owner") or me
    mins = [{"name": c["name"], "author": c["author"], "min": round((c["score"].get("duration") or 0) / 60),
             "primary": c["author"] == primary, "mine": c["author"] == me} for c in copies]
    from_partner = bool(row.get("team_owner") and row["team_owner"] != me and not row.get("source_file"))
    return {"shared": shared, "private": bool(row.get("private")), "mode": row.get("shared"),
            "from_partner": from_partner, "copies": mins if len(mins) > 1 else [],
            "rebuild": pair_meetings.rebuild_offer(row["id"]) if row.get("team_key") else None,
            "key": row.get("team_key")}


def team_inbox() -> dict | None:
    """Сводка, блок «От напарника»: задачи на паузе, просьбы о паузе, его предложения, новые общие встречи."""
    p = team_partner()
    if not p:
        return None
    me = pair.my_key()
    paused = store.rows("SELECT * FROM commitments WHERE paused_at IS NOT NULL AND held_by IS NULL AND status='open' "
                        "ORDER BY paused_at DESC LIMIT 6")
    paused = [c for c in paused if c["team_uid"] and _paused_by_other(c["team_uid"], me)]
    asks = store.rows("SELECT n.* FROM notices n WHERE n.kind='team' AND n.dismissed_at IS NULL AND n.title LIKE "
                      "'%просит паузу' ORDER BY n.id DESC LIMIT 4")
    meetings = store.rows("SELECT id, title, started_at FROM meetings WHERE team_owner IS NOT NULL AND team_owner<>? "
                          "AND source_file IS NULL AND started_at >= datetime('now', '-3 days') ORDER BY started_at "
                          "DESC LIMIT 4", (me,))
    new_tasks = store.scalar("SELECT COUNT(*) FROM commitments WHERE source_type='team' AND seen_at IS NULL "
                             "AND status='open'") or 0
    if not (paused or asks or meetings or new_tasks):  # предложения напарника — в ленте «Нужно от вас»
        return {"partner": p, "empty": True}
    return {"partner": p, "paused": paused, "asks": asks, "meetings": meetings,
            "new_tasks": new_tasks, "empty": False}


def _paused_by_other(uid: str, me: str) -> bool:
    from opsdash import pair_hold

    return (pair_hold.replay(uid).get("handoff_by") or me) != me


def team_office() -> dict | None:
    """«Офис»: агенты напарника по общим задачам — работают и на паузе."""
    p = team_partner()
    if not p:
        return None
    key = (pair.partner() or {}).get("team_key")
    if not key:
        return {"partner": p, "working": [], "paused": []}
    working = store.rows("SELECT * FROM commitments WHERE held_by=? AND status='open' ORDER BY held_since DESC", (key,))
    paused = [c for c in store.rows("SELECT * FROM commitments WHERE paused_at IS NOT NULL AND held_by IS NULL AND "
                                    "status='open' ORDER BY paused_at DESC LIMIT 10")
              if c["team_uid"] and _paused_by_other(c["team_uid"], pair.my_key())]
    return {"partner": p, "working": working, "paused": paused}


def team_settings() -> dict:
    """Настройки → Совместная работа: кто «Я» и напарник, обмен, что уходит и что нет."""
    from opsdash import team

    s = config.load_settings()["team"]
    st = pair.status()
    roles = team.status()
    return {"s": s, "status": st, "me": roles["me"], "partner": roles["partner"],
            "token": bool(config.get_secret("TEAM_NODE_TOKEN")),
            "projects": store.rows("SELECT id, title, shared, folder FROM projects WHERE status<>'done' ORDER BY "
                                   "shared DESC, updated DESC LIMIT 30"),
            "preview": _preview(), "conflicts": _conflicts()}


def _preview() -> dict | None:
    try:
        return pair.preview()
    except Exception:  # noqa: BLE001 — предпросмотр не должен ронять страницу настроек
        return None


def _conflicts() -> list[dict]:
    try:
        from opsdash import pair_folders

        return pair_folders.conflicts(limit=10)
    except Exception:  # noqa: BLE001
        return []


def register(app: FastAPI, render, templates, back) -> None:
    from opsdash import pair_hold, pair_meetings, pair_rules, records

    pair.load_extensions()
    templates.env.globals.update(team_of=team_of, team_partner=team_partner, team_meeting=team_meeting,
                                 team_inbox=team_inbox, team_office=team_office,
                                 team_settings=team_settings)

    def act(request: Request, fn, ok: str):
        try:
            fn()
        except (ValueError, pair.PairError, pair_hold.HoldError) as e:
            return back(request, err=str(e))
        except Exception as e:  # noqa: BLE001 — нет связи с папкой или узлом: сказать как есть
            return back(request, err=f"Не получилось: {e}")
        return back(request, ok)

    @app.post("/team/claim/{cid}")
    def team_claim(request: Request, cid: int):
        return act(request, lambda: pair_hold.claim(cid), "Задача у вас: напарник увидит это через минуту")

    @app.post("/team/release/{cid}")
    def team_release(request: Request, cid: int):
        return act(request, lambda: pair_hold.release(cid), "Задача свободна")

    @app.post("/team/ask-pause/{cid}")
    def team_ask_pause(request: Request, cid: int):
        return act(request, lambda: pair_hold.ask_pause(cid), "Попросили поставить задачу на паузу")

    @app.post("/team/pause/{cid}")
    def team_pause(request: Request, cid: int, done: str = Form(""), next: str = Form(""),
                   stopped_at: str = Form(""), questions: str = Form(""), branch: str = Form("")):
        h = {"done": done, "next": next, "stopped_at": stopped_at, "questions": questions, "branch": branch}
        return act(request, lambda: pair_hold.pause(cid, h), "Задача на паузе: напарник может продолжить")

    @app.post("/team/resume/{cid}")
    def team_resume(request: Request, cid: int):
        from opsdash import agents

        def go():
            folder = config.load_settings()["office"].get("agent_folder") or ""
            url, _ = pair_hold.resume_link(cid, folder)
            agents.open_url(url)
        return act(request, go, "Открыл Claude Code с промтом подхвата: отправьте его в новой сессии")

    @app.post("/team/share/task/{cid}")
    def team_share_task(request: Request, cid: int, on: int = Form(1)):
        return act(request, lambda: pair.share_task(cid, bool(on)),
                   "Задача общая: напарник увидит её через минуту" if on else "Задачей больше не делимся")

    @app.post("/team/share/project/{pid}")
    def team_share_project(request: Request, pid: int, on: int = Form(1)):
        return act(request, lambda: pair.share_project(pid, bool(on)),
                   "Проект общий: его задачи увидит напарник" if on else "Проект больше не общий")

    @app.post("/team/share/rule/{rid}")
    def team_share_rule(request: Request, rid: int, on: int = Form(1)):
        return act(request, lambda: pair_rules.share(rid, bool(on)),
                   "Правило общее: напарник включит его после «Да»" if on else "Правило личное")

    @app.post("/team/suggest/{cid}")
    def team_suggest(request: Request, cid: int, status: str = Form(""), due: str = Form("")):
        """«Предложить …»: закрыть или сдвинуть срок задачи напарника — решение за ним."""
        def go():
            fields = {}
            if status in ("done", "cancelled", "open"):
                fields["status"] = status
            if due:
                fields["due"] = due
            pair.suggest(cid, fields)
        return act(request, go, "Предложение уйдёт владельцу задачи при следующем обмене")

    @app.post("/team/files/{cid}/upload")
    async def team_files_upload(request: Request, cid: int):
        from opsdash import pair_files

        form = await request.form()
        uploads = [(f.filename, await f.read()) for f in form.getlist("files") if getattr(f, "filename", "")]
        try:
            names = pair_files.add_uploads(cid, uploads)
        except pair_files.FilesError as e:
            return back(request, to=f"/commitments?task={cid}", err=str(e))
        return back(request, f"В папку задачи: {', '.join(names)}" if names else "", err="" if names else "Файлы не выбраны", to=f"/commitments?task={cid}")

    @app.get("/team/files/{cid}/suggest", response_class=HTMLResponse)
    def team_files_suggest(cid: int):
        """«Подобрать файлы»: кандидаты из сессий агентов и хода задачи — галочками (подгружается при раскрытии)."""
        from markupsafe import escape

        from opsdash import pair_files

        items = pair_files.suggest(cid)
        if not items:
            return HTMLResponse('<p class="muted small">PULSE не нашёл файлов по этой задаче в сессиях агентов. '
                                'Добавьте путь ниже или выберите файлы кнопкой «Добавить файлы».</p>')
        rows = "".join(
            f'<label class="team-pick{" old" if i.get("old") else ""}"><input type="checkbox" name="pick" '
            f'value="{escape(i["path"])}"{" checked" if i["on"] else ""}><span class="grow" title="{escape(i["path"])}">'
            f'{escape(i["name"])} <span class="muted">· {escape(i["folder"])}</span></span>'
            f'<span class="muted small">{escape(i["why"])}</span></label>' for i in items)
        return HTMLResponse(f'<div class="team-picks">{rows}</div>')

    @app.post("/team/files/{cid}/path")
    async def team_files_path(request: Request, cid: int):
        from opsdash import pair_files

        form = await request.form()
        path = str(form.get("path") or "")
        paths = [str(p) for p in form.getlist("pick")] + [p for p in path.splitlines() if p.strip()]
        if not paths:
            return back(request, to=f"/commitments?task={cid}", err="Отметьте файлы или впишите путь")
        try:
            names = pair_files.add_paths(cid, paths)
        except pair_files.FilesError as e:
            return back(request, to=f"/commitments?task={cid}", err=str(e))
        return back(request, to=f"/commitments?task={cid}", msg=f"В папку задачи: {', '.join(names)}. PULSE запомнил исходники: «Обновить из исходников» "
                             "зальёт свежие версии")

    @app.post("/team/files/{cid}/refresh")
    def team_files_refresh(request: Request, cid: int):
        from opsdash import pair_files

        try:
            names = pair_files.refresh(cid)
        except pair_files.FilesError as e:
            return back(request, to=f"/commitments?task={cid}", err=str(e))
        return back(request, to=f"/commitments?task={cid}", msg=f"Обновлены: {', '.join(names)}" if names else "Исходники не менялись: в папке задачи "
                                                                             "уже последние версии")

    @app.post("/team/files/{cid}/reveal")
    def team_files_reveal(request: Request, cid: int, rel: str = Form("")):
        from opsdash import filepaths, pair_files

        try:
            filepaths.reveal(pair_files.resolve(cid, rel))
        except pair_files.FilesError as e:
            return back(request, to=f"/commitments?task={cid}", err=str(e))
        return back(request, to=f"/commitments?task={cid}", msg="Открыто в Finder")

    @app.post("/team/meeting/{mid}/shared")
    def team_meeting_shared(request: Request, mid: str, value: str = Form("auto")):
        v = {"yes": True, "no": False}.get(value)
        return act(request, lambda: pair_meetings.set_shared(mid, v),
                   {True: "Встреча общая", False: "Встреча не уходит напарнику", None: "Встреча — по правилу"}[v])

    @app.post("/team/meeting/{mid}/rebuild")
    def team_meeting_rebuild(request: Request, mid: str):
        def go():
            offer = pair_meetings.rebuild_offer(mid)
            if not offer:
                raise ValueError("Запись напарника не полнее той, по которой разобрали")
            pair_meetings.rebuild(mid, offer["author"])
        return act(request, go, "Разбор пересобирается по более полной записи")

    @app.post("/team/meeting/{mid}/link")
    def team_meeting_link(request: Request, mid: str, key: str = Form(...)):
        return act(request, lambda: pair_meetings.link(mid, key), "Встреча связана с записью напарника")

    @app.post("/team/meeting/{mid}/transcript")
    def team_meeting_transcript(request: Request, mid: str, author: str = Form(...)):
        return act(request, lambda: pair_meetings.switch_transcript(mid, author), "Основная расшифровка выбрана")

    @app.post("/team/project/{pid}/folder")
    def team_project_folder(request: Request, pid: int, path: str = Form("")):
        from opsdash import pair_folders

        def go():
            try:
                pair_folders.link(pid, path)
            except pair_folders.FolderError as e:
                raise ValueError(str(e)) from e
        return act(request, go, "Папка связана: напарник найдёт её у себя по метке")

    @app.post("/team/sync")
    def team_sync(request: Request):
        return act(request, pair.sync, "Обмен с напарником сделан")

    @app.post("/settings/team")
    def settings_team(request: Request, mode: str = Form("folder"), folder: str = Form(""), node_url: str = Form(""),
                      node_token: str = Form(""), partner: str = Form(""), me: str = Form(""),
                      meetings_rule: str = Form(""), meetings_ok: str = Form(""), enabled: str = Form(""),
                      meetings_since: str = Form("")):
        from opsdash import team

        def go():
            if me.strip():
                team.set_role(me, "me")
            if partner.strip():
                team.set_role(partner, "partner")
            config.update_settings("team", {"meetings_rule": bool(meetings_rule), "meetings_ok": bool(meetings_ok),
                                            "meetings_since": meetings_since.strip()})
            if enabled:
                pair.enable(folder=folder if mode == "folder" else "", node_url=node_url if mode == "node" else "",
                            node_token=node_token)
            else:
                pair.disable()
        return act(request, go, "Совместная работа сохранена")
