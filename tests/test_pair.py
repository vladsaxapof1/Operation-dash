"""Напарник, PAIR-1…6: два PULSE в отдельных процессах (свои ops.db и настройки) обмениваются через общую папку
или командный узел. Каждый шаг — отдельный запуск Python с OPSDASH_HOME своего PULSE."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

PRELUDE = """
import json
from opsdash import config, store, records, team, pair, proposals, skills
config.ensure_dirs()
pair.load_extensions()
from opsdash import pair_folders, pair_hold, pair_meetings, pair_rules
def out(x): print("\\n@@" + json.dumps(x, ensure_ascii=False, default=str))
"""


def run(home: Path, code: str):
    env = {**os.environ, "OPSDASH_HOME": str(home), "PYTHONPATH": str(REPO)}
    r = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(code)], env=env, capture_output=True,
                       text=True, timeout=180, cwd=REPO)
    assert r.returncode == 0, r.stderr[-3000:]
    lines = [ln[2:] for ln in r.stdout.splitlines() if ln.startswith("@@")]
    return json.loads(lines[-1]) if lines else None


def setup_pair(tmp: Path, *, folder: str | None = None, node: tuple[str, str, str] | None = None):
    a, b = tmp / "anna", tmp / "oleg"
    for home, me, partner, token in ((a, "Анна", "Олег Петров", node and node[1]),
                                     (b, "Олег Петров", "Анна", node and node[2])):
        home.mkdir()
        run(home, f"""
            config.update_settings("owner", {{"name": "{me.split()[0]}"}})
            team.set_role("{me}", "me"); team.set_role("{partner}", "partner")
            pair.enable(folder={folder!r} or "", node_url={(node and node[0])!r} or "", node_token={token!r} or "")
            config.update_settings("team", {{"meetings_ok": True}})
            out(pair.my_key())
        """)
    return a, b


@pytest.fixture()
def duo(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    a, b = setup_pair(tmp_path, folder=str(folder))
    return a, b, folder


def test_project_tasks_log_items_and_owner_rules(duo):
    a, b, _ = duo
    made = run(a, """
        pid = store.execute("INSERT INTO projects(title, goal, status, created) VALUES('Склад', 'Сервис трекинга', 'active', ?)",
                            (store.utcnow(),))
        pair.share_project(pid)
        cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Алерты из Склада",
                                     title="Алерты", due="2026-12-04", project_id=pid)
        from opsdash import worklog
        worklog.add(cid, "Договорились залить во вторник", source="meeting:x", quote="во вторник залить")
        worklog.add(cid, "Пишет в личке", source="telegram:5", quote="секрет из лички")
        records.add_items(cid, "Алерты; Дайджесты")
        private = records.add_commitment(direction="mine", what="Личное дело")
        out({"cid": cid, "sync": pair.sync(), "private": private})
    """)
    assert made["sync"]["sent"] >= 6
    got = run(b, """
        r = pair.sync()
        c = store.row("SELECT * FROM commitments WHERE source_type='team'")
        log = store.rows("SELECT text, quote, team_author FROM task_log WHERE task_id=? ORDER BY at", (c["id"],))
        items = store.rows("SELECT text, done_at FROM task_items WHERE task_id=?", (c["id"],))
        p = store.row("SELECT * FROM projects WHERE id=?", (c["project_id"],))
        out({"r": r, "c": c, "log": log, "items": items, "project": p,
             "n": store.scalar("SELECT COUNT(*) FROM commitments")})
    """)
    c = got["c"]
    assert got["n"] == 1, "личная задача напарнику не уходит"
    assert (c["direction"], c["whom"], c["title"], c["due"]) == ("mine", "Анна", "Алерты", "2026-12-04"), \
        "у Олега та же запись — его задача для Аннаа"
    assert got["project"]["title"] == "Склад" and got["project"]["shared"] == 1
    quotes = {e["text"]: e["quote"] for e in got["log"]}
    assert quotes["Договорились залить во вторник"] == "во вторник залить"
    assert quotes["Пишет в личке"] is None, "цитата из личного чата не уходит"
    assert {i["text"] for i in got["items"]} == {"Алерты", "Дайджесты"}

    # Олег: отмечает пункт, пишет в ход и закрывает задачу — закрыть может только владелец
    run(b, """
        c = store.row("SELECT * FROM commitments WHERE source_type='team'")
        it = store.row("SELECT id FROM task_items WHERE task_id=? AND text='Алерты'", (c["id"],))
        records.set_item_done(it["id"], True)
        from opsdash import worklog
        worklog.add(c["id"], "Алерты готовы", by="director")
        records.update_commitment(c["id"], status="done")
        r = pair.sync()
        out(store.row("SELECT status FROM commitments WHERE id=?", (c["id"],)))
    """)
    back = run(b, """out(store.row("SELECT status FROM commitments WHERE source_type='team'"))""")
    assert back["status"] == "open", "чужую задачу закрыть нельзя: изменение откатилось"
    owner = run(a, f"""
        pair.sync()
        p = store.row("SELECT * FROM proposals WHERE kind='team.suggest' AND status='pending'")
        cid = {made['cid']}
        items = store.rows("SELECT text, done_at FROM task_items WHERE task_id=?", (cid,))
        log = [e["text"] for e in store.rows("SELECT text FROM task_log WHERE task_id=?", (cid,))]
        out({{"p": p, "items": items, "log": log}})
    """)
    assert owner["p"] and "закрыть" in owner["p"]["title"]
    assert any(i["done_at"] for i in owner["items"] if i["text"] == "Алерты")
    assert "Алерты готовы" in owner["log"]
    run(a, """
        p = store.row("SELECT id FROM proposals WHERE kind='team.suggest' AND status='pending'")
        proposals.approve(p["id"])
        pair.sync()
        out(1)
    """)
    done = run(b, """pair.sync(); out(store.row("SELECT status FROM commitments WHERE source_type='team'"))""")
    assert done["status"] == "done", "владелец согласился — задача закрыта у обоих"


def test_hold_pause_resume_and_concurrent_claims(duo, tmp_path):
    a, b, _ = duo
    cid = run(a, """
        cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Дерево метрик")
        pair.share_task(cid)
        pair.sync()
        out(cid)
    """)
    note = tmp_path / "заметки.md"
    note.write_text("черновик дерева", encoding="utf-8")
    b_id = run(b, f"""
        pair.sync()
        cid = store.scalar("SELECT id FROM commitments WHERE source_type='team'")
        pair_hold.claim(cid)
        pair.sync()
        out(cid)
    """)
    held = run(a, f"""
        pair.sync()
        c = store.row("SELECT held_by FROM commitments WHERE id={cid}")
        try:
            pair_hold.claim({cid}); err = None
        except pair_hold.HoldError as e:
            err = str(e)
        out({{"held_by": c["held_by"], "err": err}})
    """)
    assert held["held_by"] and held["held_by"] != run(a, "out(pair.my_key())")
    assert "держит Олег Петров" in held["err"]
    run(b, f"""
        pair_hold.pause({b_id}, {{"done": "Собрал ветки", "next": "Посчитать веса", "branch": "pulse/{b_id}",
                                   "files": [{str(note)!r}]}})
        pair.sync()
        out(1)
    """)
    res = run(a, f"""
        pair.sync()
        c = store.row("SELECT held_by, paused_at FROM commitments WHERE id={cid}")
        out({{"c": c, "text": pair_hold.resume_text({cid}),
             "log": [e["kind"] for e in store.rows("SELECT kind FROM task_log WHERE task_id={cid}")]}})
    """)
    assert res["c"]["held_by"] is None and res["c"]["paused_at"]
    assert "Сделано: Собрал ветки" in res["text"] and "Дальше: Посчитать веса" in res["text"]
    assert "заметки.md" in res["text"] and f"pulse/{b_id}" in res["text"]
    assert "handoff" in res["log"], "блок «Пауза» есть в ходе задачи у обоих"

    # оба заняли задачу без обмена — после обмена оба PULSE считают держателем одного и того же
    run(a, f"pair_hold.claim({cid}); out(1)")
    run(b, f"pair_hold.claim({b_id}); out(1)")
    for home in (a, b, a, b):
        run(home, "pair.sync(); out(1)")
    ha = run(a, f"out(store.scalar('SELECT held_by FROM commitments WHERE id={cid}'))")
    hb = run(b, f"out(store.scalar('SELECT held_by FROM commitments WHERE id={b_id}'))")
    assert ha == hb == run(a, "out(pair.my_key())"), "задача за более ранней операцией"


def _meeting(home: Path, mid: str, minutes: int, text: str, speaker: str) -> None:
    run(home, f"""
        import json as j
        store.execute("INSERT INTO events(uid, title, start, \\"end\\", attendees) VALUES(?,?,?,?,?)",
                      ("google:ev1@google.com#2026-11-27T18:00:00+03:00", "Олег / Анна",
                       "2026-11-27T18:00:00+03:00", "2026-11-27T19:00:00+03:00", "[]"))
        store.execute("INSERT INTO meetings(id, title, started_at, duration_sec, status, participants, event_uid, "
                      "source_file, created) VALUES(?,?,?,?, 'transcribed', ?, ?, '/rec.mp4', ?)",
                      ("{mid}", "Олег / Анна", "2026-11-27T15:00:00+00:00", {minutes} * 60,
                       j.dumps(["Анна", "Олег Петров"]), "google:ev1@google.com#2026-11-27T18:00:00+03:00",
                       store.utcnow()))
        d = config.MEETINGS_DIR / "{mid}"
        d.mkdir(parents=True)
        (d / "transcript.md").write_text({text!r}, encoding="utf-8")
        (d / "transcript.json").write_text(j.dumps([{{"start": 0, "end": 5, "speaker": "{speaker}", "text": {text!r}}}]))
        (d / "meta.json").write_text(j.dumps({{"id": "{mid}", "source_file": "/secret/path.mp4", "speakers": []}}))
        out(1)
    """)


def test_one_meeting_two_recordings(duo):
    a, b, _ = duo
    talk = " ".join(f"слово{i}" for i in range(400))
    _meeting(a, "2026-11-27_1806_a", 50, talk, "Спикер 1")
    _meeting(b, "2026-11-27_1801_b", 60, talk + " хвост", "Спикер 2")
    first = run(a, """out(pair_meetings.after_transcribe("2026-11-27_1806_a"))""")
    second = run(b, """
        take = pair_meetings.after_transcribe("2026-11-27_1801_b")
        out({"take": take, "m": store.row("SELECT status, team_key, error FROM meetings")})
    """)
    assert first is True and second["take"] is False, "разбирает тот, кто взялся первым"
    assert "Разбирает Анна" in second["m"]["error"]
    run(a, """
        d = config.MEETINGS_DIR / "2026-11-27_1806_a"
        (d / "summary.md").write_text("# Разбор\\nРешили залить Склад во вторник", encoding="utf-8")
        records.update_meeting("2026-11-27_1806_a", status="processed")
        pair_meetings.after_process("2026-11-27_1806_a")
        pair.sync()
        out(1)
    """)
    got = run(b, """
        pair.sync()
        m = store.row("SELECT * FROM meetings")
        d = config.MEETINGS_DIR / m["id"]
        out({"m": m, "summary": (d / "summary.md").read_text(), "files": sorted(p.name for p in d.iterdir()),
             "offer": pair_meetings.rebuild_offer(m["id"])})
    """)
    assert got["m"]["status"] == "processed" and "Склад" in got["summary"]
    vlad = run(a, "out(pair.my_key())")
    assert got["m"]["team_owner"] == vlad, "основная — запись, по которой разобрали: на неё ссылаются метки времени"
    assert {"transcript.md", f"transcript.{run(b, 'out(pair.my_key())')}.md"} <= set(got["files"]), \
        "своя запись Олега — запасная"
    assert got["offer"] and got["offer"]["name"] == "вы", "запись Олега полнее — ему предлагают пересобрать разбор"
    offer = run(a, """
        pair.sync()
        out(pair_meetings.rebuild_offer("2026-11-27_1806_a"))
    """)
    assert offer and offer["name"] == "Олег Петров", "запись Олега покрывает встречу на 17% больше"
    meta = run(a, """out((pair.transport().get_blob("meetings/" + pair_meetings._safe(
        store.scalar("SELECT team_key FROM meetings")) + "/" + pair.my_key() + "/meta.json") or b"").decode())""")
    assert "secret" not in meta, "путь к записи на диске напарнику не уходит"

    # Анна помечает встречу личной — у Олега она перестаёт быть общей
    run(a, """pair_meetings.set_shared("2026-11-27_1806_a", False); pair.sync(); out(1)""")
    gone = run(b, """pair.sync(); out(store.row("SELECT shared FROM meetings"))""")
    assert gone["shared"] == 0


def test_private_meeting_never_leaves(duo):
    a, b, _ = duo
    _meeting(a, "m1", 30, "тайна " * 50, "Спикер 1")
    run(a, """
        store.execute("UPDATE meetings SET private=1")
        records.update_meeting("m1", status="processed")
        (config.MEETINGS_DIR / "m1" / "summary.md").write_text("личное")
        pair_meetings.after_process("m1"); pair.sync(); out(1)
    """)
    assert run(b, "pair.sync(); out(store.scalar('SELECT COUNT(*) FROM meetings'))") == 0


def test_shared_rule_needs_partner_yes(duo):
    a, b, _ = duo
    run(a, """
        rid = skills.add_rule("triage", "Не предлагай карточки на мелочи")
        pair_rules.share(rid)
        pair.sync(); out(rid)
    """)
    got = run(b, """
        pair.sync()
        before = store.scalar("SELECT COUNT(*) FROM skill_rules")
        p = store.row("SELECT * FROM proposals WHERE kind='team.rule' AND status='pending'")
        proposals.approve(p["id"])
        out({"before": before, "rule": store.row("SELECT * FROM skill_rules")})
    """)
    assert got["before"] == 0, "правило напарника не действует без «Да»"
    assert got["rule"]["text"] == "Не предлагай карточки на мелочи" and got["rule"]["enabled"] == 1


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_team_node(tmp_path):
    from opsdash import pair_node

    node = pair_node.Node(tmp_path / "node")
    ta, tb = node.add_user("Анна"), node.add_user("Олег")
    port = _free_port()
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(pair_node.app(node), host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        url = f"http://127.0.0.1:{port}"
        a, b = setup_pair(tmp_path, node=(url, ta, tb))
        run(a, """
            cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Через узел")
            pair.share_task(cid); pair.sync(); out(1)
        """)
        got = run(b, """pair.sync(); out(store.row("SELECT direction, what FROM commitments"))""")
        assert got == {"direction": "mine", "what": "Через узел"}
        # чужой ключ с этим токеном писать не может
        from opsdash.pair_transport import NodeTransport, TransportError

        with pytest.raises(TransportError):
            NodeTransport(url, ta, "chuzhoi").hello({"key": "chuzhoi", "protocol": 1})
        with pytest.raises(TransportError):
            NodeTransport(url, "neverny", "x").peers()
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_first_exchange_links_same_task_and_project(duo):
    a, b, _ = duo
    # у Олега уже есть своя запись той же работы и свой проект с похожим названием
    run(b, """
        pid = store.execute("INSERT INTO projects(title, status, created) VALUES('Отчёт по складу', 'active', ?)",
                            (store.utcnow(),))
        cid = records.add_commitment(direction="mine", whom="Анна", what="Собрать дерево метрик для Склада",
                                     title="Дерево метрик", project_id=pid)
        from opsdash import worklog
        worklog.add(cid, "Ветки МСБ готовы", by="director")
        out(cid)
    """)
    run(a, """
        pid = store.execute("INSERT INTO projects(title, status, created) VALUES('Отчёт по складу: дашборд', 'active', ?)",
                            (store.utcnow(),))
        pair.share_project(pid)
        records.add_commitment(direction="to_me", who="Олег Петров", what="Дерево метрик: схема и светофор",
                               title="Дерево метрик", project_id=pid)
        pair.sync(); out(1)
    """)
    got = run(b, """
        pair.sync()
        out({p["kind"]: p["title"] for p in store.rows("SELECT kind, title FROM proposals WHERE status='pending'")})
    """)
    assert "team.same" in got and "Дерево метрик" in got["team.same"]
    assert "team.same_project" in got
    merged = run(b, """
        for p in store.rows("SELECT id FROM proposals WHERE kind IN ('team.same_project', 'team.same') ORDER BY kind DESC"):
            proposals.approve(p["id"])
        own = store.row("SELECT * FROM commitments WHERE source_type<>'team'")
        shared = store.row("SELECT * FROM commitments WHERE source_type='team'")
        log = [e["text"] for e in store.rows("SELECT text FROM task_log WHERE task_id=?", (shared["id"],))]
        pair.sync()
        out({"dup": own["duplicate_of"] == shared["id"], "log": log,
             "projects": store.scalar("SELECT COUNT(*) FROM projects")})
    """)
    assert merged["dup"] and "Ветки МСБ готовы" in merged["log"], "ход своей задачи перешёл в общую"
    assert merged["projects"] == 1, "свой проект слит с общим"
    back = run(a, """pair.sync(); out([e["text"] for e in store.rows("SELECT text FROM task_log")])""")
    assert "Ветки МСБ готовы" in back, "ход Олега дошёл до Аннаа"


def test_preview_and_meetings_since(duo):
    a, _, _ = duo
    _meeting(a, "old", 30, "старая встреча " * 30, "Спикер 1")
    pv = run(a, """
        store.execute("UPDATE meetings SET started_at='2026-09-01T10:00:00+00:00', status='processed'")
        config.update_settings("team", {"meetings_since": "2026-11-01"})
        pid = store.execute("INSERT INTO projects(title, status, created) VALUES('Склад', 'active', ?)", (store.utcnow(),))
        pair.share_project(pid)
        cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Алерты", project_id=pid)
        from opsdash import worklog
        worklog.add(cid, "Пишет в личке", source="telegram:5", quote="секрет")
        out(pair.preview())
    """)
    assert pv["tasks"] == 1 and pv["quotes_hidden"] == 1 and [p["title"] for p in pv["projects"]] == ["Склад"]
    assert pv["meetings"] == [], "встреча раньше границы по правилу не уходит"
    after = run(a, "pair.sync(); out(pair.preview())")
    assert after["tasks"] == 0 and after["projects"] == [], "после обмена отправлять нечего"


def test_project_folder_marker_passport_and_conflicts(duo, tmp_path):
    a, b, _ = duo
    mine = tmp_path / "anna-disk" / "Компания" / "Склад"
    mine.mkdir(parents=True)
    (mine / "about project.md").write_text("# Склад\n## 2. Текущее состояние\n", encoding="utf-8")
    (mine / "HANDOFF — Склад.md").write_text("handoff", encoding="utf-8")
    cid = run(a, f"""
        pid = store.execute("INSERT INTO projects(title, status, created) VALUES('Склад', 'active', ?)", (store.utcnow(),))
        pair.share_project(pid)
        cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Алерты", project_id=pid)
        pair_folders.link(pid, {str(mine)!r})
        pair.sync(); out(cid)
    """)
    assert (mine / ".pulse-project").is_file()
    # Syncthing принёс папку Олегу — у него она лежит в другом месте
    import shutil
    theirs = tmp_path / "oleg-disk" / "Работа" / "Склад (общий)"
    shutil.copytree(mine, theirs)
    (theirs / "about project.sync-conflict-20261130-120000-ABC.md").write_text("x", encoding="utf-8")
    got = run(b, f"""
        config.update_settings("office", {{"folders": [{str(tmp_path / "oleg-disk")!r}]}})
        pair.sync()  # после обмена PULSE сам ищет папки по меткам в каталогах «Офиса»
        cid = store.scalar("SELECT id FROM commitments WHERE source_type='team'")
        out({{"folder": store.scalar("SELECT folder FROM projects"), "text": pair_hold.resume_text(cid), "link": pair_hold.resume_link(cid)[0],
             "conflicts": pair_folders.conflicts()}})
    """)
    assert got["folder"] == str(theirs)
    assert str(theirs) in got["text"] and "about project.md" in got["text"] and "HANDOFF — Склад.md" in got["text"]
    assert "folder=" in got["link"], "сессия открывается в папке проекта у Олега"
    assert len(got["conflicts"]) == 1 and got["conflicts"][0]["project"] == "Склад"


def test_task_files_in_shared_folder(duo, tmp_path):
    a, b, folder = duo
    work = tmp_path / "anna-disk" / "Компания" / "KPI"
    work.mkdir(parents=True)
    (work / "KPI декабрь.xlsx").write_bytes(b"v1")
    (work / "расчёт").mkdir()
    (work / "расчёт" / "query.sql").write_text("select 1", encoding="utf-8")
    cid = run(a, f"""
        from opsdash import pair_files
        cid = records.add_commitment(direction="mine", whom="Олег Петров", what="KPI пролонгации на декабрь")
        pair.share_task(cid)
        names = pair_files.add_paths(cid, [{str(work / "KPI декабрь.xlsx")!r}, {str(work / "расчёт")!r}])
        pair.sync()
        out({{"cid": cid, "names": names, "files": [f["rel"] for f in pair_files.list_files(store.row("SELECT * FROM commitments WHERE id=?", (cid,)))]}})
    """)
    assert cid["names"] == ["KPI декабрь.xlsx", "расчёт/"]
    assert set(cid["files"]) == {"KPI декабрь.xlsx", "расчёт/query.sql"}
    dirs = list((folder / "Задачи").iterdir())
    assert len(dirs) == 1 and dirs[0].name.startswith("KPI пролонгации"), "папка задачи с понятным именем"
    seen = run(b, """
        from opsdash import pair_files
        pair.sync()
        c = store.row("SELECT * FROM commitments WHERE source_type='team'")
        log = [e["text"] for e in store.rows("SELECT text FROM task_log WHERE task_id=?", (c["id"],))]
        out({"files": [f["rel"] for f in pair_files.list_files(c)], "log": log})
    """)
    assert set(seen["files"]) == {"KPI декабрь.xlsx", "расчёт/query.sql"}, "напарник видит те же файлы"
    assert any(t.startswith("Добавлены файлы: KPI декабрь.xlsx") for t in seen["log"])
    (work / "KPI декабрь.xlsx").write_bytes(b"v2")
    upd = run(a, f"""
        from opsdash import pair_files
        out(pair_files.refresh({cid['cid']}))
    """)
    assert upd == ["KPI декабрь.xlsx"], "залито поверх только изменившееся"
    assert (dirs[0] / "KPI декабрь.xlsx").read_bytes() == b"v2"
    again = run(a, f"from opsdash import pair_files; out(pair_files.refresh({cid['cid']}))")
    assert again == []
