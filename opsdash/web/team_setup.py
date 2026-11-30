"""Мастер настройки совместной работы в админке: /team/setup (логика — opsdash.pair_setup)."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse

from opsdash import config, pair, pair_setup, store, team


def _go(step: str, msg: str = "", err: str = "", path: str = "") -> RedirectResponse:
    """Мастер — окно поверх Настройки → Совместная работа: каждый шаг открывает её с окном на нужном шаге."""
    q = f"&wizard={step}" + (f"&path={quote(path)}" if path else "") + (f"&msg={quote(msg)}" if msg else "") \
        + (f"&err={quote(err)}" if err else "")
    return RedirectResponse("/settings?tab=team" + q, status_code=303)


def context(request: Request) -> dict:
    """Данные окна мастера для шаблона v3/_team_setup.html (страница настроек кладёт их в wz)."""
    st = pair_setup.state()
    role = st["role"] or "a"
    step = request.query_params.get("wizard", "")
    step = step if step in pair_setup.ids(role) else pair_setup.current(st)
    if not st["role"]:
        step = "role"
    chapters = pair_setup.steps(st)
    ch = next(c for c in chapters if c["id"] == step)
    s = pair.settings()
    roles = team.status()
    wz = {"chapters": chapters, "ch": ch, "role": role, "st": st, "team_s": s, "me": roles["me"],
          "partner": roles["partner"], "invite": st["invite"], "owner_name": config.load_settings()["owner"]["name"],
          "check": None, "path": "", "cand": None, "preview": None, "status": None, "code": "", "arrived": None,
          "projects": []}
    if step == "folder":
        path = request.query_params.get("path") or s.get("folder") or ""
        wz["check"] = pair_setup.check_folder(path, (st["invite"] or {}).get("key", "") if role == "b" else "") \
            if path else None
        wz["path"] = path
    if step == "share":
        wz["cand"] = pair_setup.share_candidates()
    if step in ("start", "invite", "done"):
        wz["status"] = pair.status()
    if step == "start":
        wz["preview"] = pair.preview()
    if step == "invite":
        wz["code"] = pair_setup.invite_code() if s.get("key") else ""
    if step in ("same", "start") and role == "b":
        wz["arrived"] = pair_setup.arrived()
    if step == "folders":
        wz["projects"] = pair_setup.shared_projects()
    if step == "done":
        wz["projects"] = store.rows("SELECT id, title, folder FROM projects WHERE shared=1 ORDER BY title")
    return wz


def register(app: FastAPI, render, back) -> None:
    pair.load_extensions()

    @app.get("/team/setup")
    def team_setup(request: Request, step: str = ""):
        """Старый адрес мастера и ссылки «Мастер настройки» — окно поверх настроек."""
        return _go(step or pair_setup.current())

    @app.post("/team/setup/role")
    def setup_role(role: str = Form("")):
        try:
            pair_setup.set_role(role)
        except ValueError as e:
            return _go("role", err=str(e))
        return _go("code" if role == "b" else "people")

    @app.post("/team/setup/code")
    def setup_code(code: str = Form("")):
        try:
            data = pair_setup.apply_invite(code)
        except ValueError as e:
            return _go("code", err=str(e))
        pair_setup.mark("code")
        return _go("people", msg=f"Код принят: {data['from']}")

    @app.post("/team/setup/people")
    def setup_people(me: str = Form(""), partner: str = Form("")):
        try:
            if not me.strip() or not partner.strip():
                raise ValueError("Напишите оба имени")
            team.set_role(me, "me")
            team.set_role(partner, "partner")
        except ValueError as e:
            return _go("people", err=str(e))
        pair_setup.mark("people")
        return _go("folder")

    @app.post("/team/setup/folder")
    def setup_folder(path: str = Form(""), action: str = Form("check")):
        st = pair_setup.state()
        expect = (st["invite"] or {}).get("key", "") if st["role"] == "b" else ""
        chk = pair_setup.check_folder(path, expect)
        if action == "check" or not chk["ok"]:
            return _go("folder", path=path)
        config.update_settings("team", {"transport": "folder", "folder": str(chk["path"])})
        pair_setup.mark("folder")
        return _go(pair_setup.next_id(st["role"], "folder"))

    @app.post("/team/setup/share")
    async def setup_share(request: Request):
        form = await request.form()
        projects = [int(x) for x in form.getlist("project") if str(x).isdigit()]
        tasks = [int(x) for x in form.getlist("task") if str(x).isdigit()]
        st = pair_setup.state()
        try:
            r = pair_setup.apply_share(projects, tasks)
        except pair.PairError as e:
            return _go("share", err=str(e))
        pair_setup.mark("share")
        if st["role"] == "b" and pair.enabled():
            try:
                pair.sync()
            except Exception as e:  # noqa: BLE001
                return _go(pair_setup.next_id("b", "share"), err=f"Отмечено, но обмен не удался: {e}")
        return _go(pair_setup.next_id(st["role"], "share"),
                   msg=f"Общих проектов: {r['projects']}, отдельных задач: {r['tasks']}")

    @app.post("/team/setup/meetings")
    def setup_meetings(ok: str = Form(""), since: str = Form("")):
        config.update_settings("team", {"meetings_ok": bool(ok), "meetings_rule": True, "meetings_since": since.strip()})
        pair_setup.mark("meetings")
        return _go(pair_setup.next_id(pair_setup.state()["role"], "meetings"))

    @app.post("/team/setup/start")
    def setup_start():
        st = pair_setup.state()
        s = pair.settings()
        try:
            pair.enable(folder=s.get("folder") or "")  # граница встреч из шага «Встречи» остаётся как выбрана
            r = pair.sync()
        except Exception as e:  # noqa: BLE001 — папка недоступна: сказать как есть
            return _go("start", err=f"Обмен не включился: {e}")
        pair_setup.mark("start")
        msg = f"Обмен включён: отправлено {r.get('sent', 0)}, получено {r.get('applied', 0)}"
        return _go(pair_setup.next_id(st["role"], "start"), msg=msg)

    @app.post("/team/setup/sync")
    def setup_sync(step: str = Form("invite")):
        try:
            r = pair.sync()
        except Exception as e:  # noqa: BLE001
            return _go(step, err=f"Обмен не удался: {e}")
        return _go(step, msg=r.get("skipped") or f"Обмен сделан: отправлено {r['sent']}, получено {r['applied']}")

    @app.post("/team/setup/folders")
    def setup_folders(pid: int = Form(...), path: str = Form("")):
        from opsdash import pair_folders

        try:
            pair_folders.link(pid, path)
        except pair_folders.FolderError as e:
            return _go("folders", err=str(e))
        return _go("folders", msg="Папка связана")

    @app.post("/team/setup/go")
    def setup_go(step: str = Form(...), action: str = Form("next")):
        st = pair_setup.state()
        if action == "back":
            return _go(pair_setup.prev_id(st["role"], step))
        pair_setup.mark(step)
        return _go(pair_setup.next_id(st["role"], step))

    @app.post("/team/setup/finish")
    def setup_finish():
        st = pair_setup.state()
        st["finished"] = True
        if "done" not in st["done"]:
            st["done"].append("done")
        pair_setup.save(st)
        return RedirectResponse("/settings?tab=team&msg=" + quote("Совместная работа настроена"), status_code=303)

    @app.post("/team/setup/reset")
    def setup_reset():
        pair_setup.save({"role": "", "done": [], "invite": {}, "finished": False})
        return _go("role")
