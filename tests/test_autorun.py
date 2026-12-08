"""«Автозапуск агента»: виды задач и доверие, очередь, запуск claude -p с правами списком (поддельный claude),
результат на проверке, «Принять» / «Доработать», «Запускать такие сам?», дайджест, настройки и окно задачи."""

import json
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from opsdash import agents, autorun, bot, cli, config, day, jobs, notices, office, proposals, records, store, worklog

SID = "0f6c1a52-3b7e-4c1d-9a55-6d8e2b9c4f10"


@pytest.fixture
def work(tmp_path, monkeypatch, settings_with):
    """Папка «Офиса» с проектами, журналы Claude Code — в отдельной папке, автозапуск в любое время дня."""
    root = tmp_path / "Работа"
    for project in ("Отчёты", "Финмодель"):
        (root / project).mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(office, "desktop_dir", lambda: tmp_path / "no-app")
    settings_with(office={"folders": [str(root)], "days": 7},
                  autorun={"start": "00:00", "end": "23:59", "workdays": False, "per_day": 3})
    autorun._cache.clear()
    agents._marks.clear()
    return root


@pytest.fixture
def submitted(monkeypatch):
    out = []
    monkeypatch.setattr(jobs, "submit", lambda name, kind="light", args=None, again=False: out.append((name, kind, args)) or True)
    return out


def _task(title, hint="выгрузка в CSV", what=None):
    cid = records.add_commitment(direction="mine", what=what or title, title=title)
    store.execute("UPDATE commitments SET agent_hint=? WHERE id=?", (hint, cid))
    return cid


def _history(root, title, replies):
    """Прошлые поручения из брифа, которые запускал человек: сколько реплик понадобилось агенту в каждом."""
    for i, n in enumerate(replies):
        cid = records.add_commitment(direction="mine", what=f"{title} {i}", title=f"{title} {i}")
        store.execute("UPDATE commitments SET status='done' WHERE id=?", (cid,))
        sid = f"h-{title}-{i}"
        store.execute("INSERT INTO agent_sessions(id, folder, room, cwd, title, n_prompts) VALUES(?,?,?,?,?,?)",
                      (sid, str(root), "Отчёты", str(root / "Отчёты"), title, n))
        store.execute("INSERT INTO task_agents(commitment_id, folder, status, session_id, launched_at) "
                      "VALUES(?,?, 'ready', ?, ?)", (cid, str(root / "Отчёты"), sid, store.utcnow()))


def _last_log(cid):
    return store.row("SELECT text FROM task_log WHERE task_id=? ORDER BY id DESC LIMIT 1", (cid,))["text"]


def _brief(cid, folder, prompt="# Задача: Выгрузка\n\nСобери SQL-выгрузку по клиентам."):
    bid = store.execute("INSERT INTO task_agents(commitment_id, folder, status) VALUES(?,?, 'running')", (cid, str(folder)))
    return agents.save(bid, prompt)


def _fake_claude(tmp_path, body: str) -> str:
    """Поддельный claude: запоминает аргументы и промт, пишет файлы в подпапку результата из правила Edit(…),
    отвечает потоком stream-json, как claude -p --output-format stream-json --verbose."""
    path = tmp_path / "fake-claude"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''
        import json, sys, time
        from pathlib import Path
        args = sys.argv[1:]
        prompt = sys.stdin.read()
        Path(__file__).with_suffix(".args.json").write_text(json.dumps({"args": args, "prompt": prompt}, ensure_ascii=False), encoding="utf-8")
        rule = next(a for a in args if a.startswith("Edit("))
        out = Path(rule[len("Edit(/"):-len("/**)")])
        def say(d):
            print(json.dumps(d, ensure_ascii=False), flush=True)
        say({"type": "system", "subtype": "init", "session_id": "%s"})
    ''' % SID) + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


DONE = '''
    say({"type": "assistant", "session_id": "%s", "message": {"content": [{"type": "tool_use", "name": "Write", "input": {"file_path": str(out / "запрос.sql")}}]}})
    (out / "запрос.sql").write_text("select 1", encoding="utf-8")
    (out / "ИТОГ.md").write_text("# ИТОГ — задача\\n\\n**Главное: готов SQL-запрос выгрузки по клиентам.**\\n\\nПроверьте фильтр", encoding="utf-8")
    say({"type": "result", "subtype": "success", "is_error": False, "result": "Ждать больше нечего, всё сдано", "session_id": "%s"})
''' % (SID, SID)


def _queued(root, tmp_path, monkeypatch, body=DONE, title="SQL-выгрузка по клиентам"):
    """Задача с готовым брифом в очереди агента и поддельный claude."""
    from opsdash import brain

    cid = _task(title)
    _brief(cid, root / "Отчёты")
    rid = autorun.start(cid)
    monkeypatch.setattr(brain, "find_claude", lambda settings=None: _fake_claude(tmp_path, body))
    return cid, rid


# --- виды задач и доверие ---------------------------------------------------------------------------------------

def test_kinds_and_trust_by_replies(work):
    assert autorun.kind_of({"title": "SQL-выгрузка по клиентам"}) == "query"
    assert autorun.kind_of({"title": "Документация к дашборду"}) == "doc"
    assert autorun.kind_of({"title": "Презентация MBR за ноябрь"}) == "deck"
    assert autorun.kind_of({"title": "Купить подарок"}) == "other"
    _history(work, "Выгрузка SQL", [1, 2, 1, 5])  # 1–2 реплики в 3 из 4 — можно самому
    _history(work, "Регламент", [4, 5, 1])
    t = autorun.trust()
    assert t["query"]["mode"] == "auto" and t["query"]["eligible"] and t["query"]["quick"] == 3
    assert t["query"]["line"] == "1–2 реплик хватило в 3 из 4 сессий из брифа"
    assert t["doc"]["mode"] == "ask" and not t["doc"]["eligible"]
    assert t["deck"]["mode"] == "ask" and t["deck"]["line"] == "Из брифа таких задач агенту ещё не поручали"
    autorun.set_kinds({"query": "off", "doc": "auto", "bad": "auto", "deck": "never"})
    t = autorun.trust()
    assert (t["query"]["mode"], t["doc"]["mode"], t["deck"]["mode"]) == ("off", "auto", "ask")
    assert t["query"]["set"] and not t["deck"]["set"]


def test_candidates_need_folder_and_skip_launched_or_waiting(work):
    with_brief = _task("SQL-выгрузка по клиентам")
    _brief(with_brief, work / "Отчёты")
    no_folder = _task("Выгрузка по партнёрам")
    launched = _task("Выгрузка по регионам")
    _brief(launched, work / "Отчёты")
    store.execute("UPDATE task_agents SET launched_at=? WHERE commitment_id=?", (store.utcnow(), launched))
    waiting = _task("Выгрузка по агентам")
    worklog.add(waiting, "Спросили у Олега, какие поля нужны", kind="ask", by="director")
    cands = {x["c"]["id"]: x for x in autorun.candidates()}
    assert set(cands) == {with_brief, no_folder}
    assert cands[with_brief]["folder"] == str(work / "Отчёты") and cands[with_brief]["why"] == "папка поручения"
    assert cands[with_brief]["kind"] == "query" and cands[no_folder]["folder"] == ""


# --- очередь ----------------------------------------------------------------------------------------------------

def test_tick_builds_brief_queues_and_launches_within_limits(work, submitted, settings_with):
    _history(work, "Выгрузка SQL", [1, 1, 2])
    cid = _task("SQL-выгрузка по клиентам")
    store.execute("INSERT INTO task_agents(commitment_id, folder, status, prompt) VALUES(?,?, 'new', NULL)",
                  (cid, str(work / "Отчёты")))  # папка уже выбрана в поручении, промт не собран
    assert autorun.tick() == "спрошено «Запускать такие сам?»: 1"  # модуль выключен: сам не отдаёт, только спрашивает
    assert submitted == [] and autorun.current(cid) is None
    settings_with(autorun={"enabled": True})
    assert autorun.tick().startswith("отдано агенту: 1")
    assert submitted == [("agent-brief", "chat", {"brief_id": agents.for_task(cid)["id"]})]
    r = autorun.current(cid)
    assert r["status"] == "brief" and r["title"] == "собирает бриф" and cid in day._blocked()
    assert "в очереди у агента" == day._blocked()[cid]["why"] and cid not in day._blocked(agents=False)
    agents.save(agents.for_task(cid)["id"], "# Задача: Выгрузка\n\nСобери SQL.")
    submitted.clear()
    assert autorun.tick() == "запущен агент"
    assert submitted == [("autorun-run", "agent", {"run_id": r["id"]})]
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (r["id"],))["status"] == "queued"

    # дневной лимит выбран — следующую задачу не отдаёт; вне окна — тоже
    store.execute("UPDATE agent_autoruns SET status='review', started=? WHERE id=?", (store.utcnow(), r["id"]))
    settings_with(autorun={"per_day": 1})
    _task("Выгрузка по партнёрам")
    _brief(store.scalar("SELECT MAX(id) FROM commitments"), work / "Отчёты")
    submitted.clear()
    assert autorun.tick() == "нового нет" and submitted == []
    settings_with(autorun={"per_day": 5, "start": "00:00", "end": "00:01"})
    assert autorun.tick() == "нового нет"


def test_enqueue_reuses_ready_brief_and_refuses_second_run(work, submitted):
    cid = _task("SQL-выгрузка по клиентам")
    b = _brief(cid, work / "Отчёты")
    rid = autorun.start(cid)
    assert store.row("SELECT * FROM agent_autoruns WHERE id=?", (rid,))["brief_id"] == b["id"]
    assert submitted == []  # бриф уже готов — не собирает заново
    with pytest.raises(ValueError, match="уже у агента"):
        autorun.start(cid)
    with pytest.raises(ValueError, match="папк"):
        autorun.enqueue(records.get_commitment(cid), "/чужая/папка")
    assert _last_log(cid).startswith("Отдали задачу агенту по вашей просьбе (Отчёты): бриф готов")


# --- запуск -----------------------------------------------------------------------------------------------------

def test_command_gives_rights_as_a_list(work, tmp_path):
    out = work / "Отчёты" / "_PULSE агент" / "2026-12-08 задача 1 Выгрузка"
    cmd = autorun.command("/bin/claude", config.load_settings(), out)
    joined = " ".join(cmd)
    assert cmd[:2] == ["/bin/claude", "-p"] and "--restricted" in cmd and "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert f"Edit(/{out.as_posix()}/**)" in cmd  # писать — только в подпапку результата
    dis = cmd[cmd.index("--disallowedTools") + 1:]
    assert {"Bash", "WebFetch", "WebSearch", "mcp__pulse__remember", "mcp__pulse__task_note"} <= set(dis)
    assert {"Read(**/.env)", "Read(**/secrets/**)"} <= set(dis)  # секреты в папке проекта не читает
    assert "ScheduleWakeup" in dis  # «отложить на потом» в запуске без человека держал бы процесс до тайм-аута
    allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
    assert "mcp__pulse__recall" in allowed and "mcp__pulse__remember" not in allowed
    mcp = json.loads(Path(cmd[cmd.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["pulse"]["env"]["OPSDASH_HOME"] == str(config.ROOT)
    assert "--model" not in joined
    assert autorun._rule(Path("C:/Users/Анна/Проекты")) == "//c/Users/Анна/Проекты"


def test_run_puts_result_on_review(work, tmp_path, monkeypatch, client):
    cid, rid = _queued(work, tmp_path, monkeypatch)
    outside = tmp_path / "Выгрузка CRM.csv"  # файл брифа вне папки проекта — агенту копией
    outside.write_text("a;b\n", encoding="utf-8")
    store.execute("UPDATE task_agents SET files=?, prompt=prompt || ? WHERE commitment_id=?",
                  (json.dumps([{"path": str(outside), "why": "данные"}], ensure_ascii=False), f"\n- {outside} — данные", cid))
    monkeypatch.setattr(agents, "_useful", lambda path: True)  # временная папка теста — не «временный файл»
    assert jobs.REGISTRY["autorun-run"](run_id=rid) == "на проверке: 2 файла"
    r = autorun.current(cid)
    out = Path(r["out_dir"])
    assert r["status"] == "review" and r["state"] == "waiting" and r["session_id"] == SID
    assert out.parent == work / "Отчёты" / "_PULSE агент" and out.name.endswith(f"задача {cid} SQL-выгрузка по клиентам")
    assert [f["name"] for f in r["file_list"]] == ["ИТОГ.md", "запрос.sql"]  # копии исходных — не результат
    assert (out / "исходные" / "Выгрузка CRM.csv").is_file()
    assert r["said"] == "Готов SQL-запрос выгрузки по клиентам" and r["resume"] == f"claude://resume?session={SID}"
    sent = json.loads((tmp_path / "fake-claude.args.json").read_text(encoding="utf-8"))
    assert "--restricted" in sent["args"] and "Собери SQL-выгрузку по клиентам" in sent["prompt"]
    assert f"Результат — только в папку {out}" in sent["prompt"] and str(out / "исходные" / "Выгрузка CRM.csv") in sent["prompt"]

    # ход задачи, «Принять», уведомление, план дня
    entry = store.row("SELECT * FROM task_log WHERE task_id=? AND kind='update'", (cid,))
    assert entry["text"] == "Агент сделал сам: Готов SQL-запрос выгрузки по клиентам. Файлы: ИТОГ.md, запрос.sql"
    assert entry["source_type"] == "agent" and entry["source_ref"] == SID and entry["author"] == "pulse"
    p = proposals.get(r["proposal_id"])
    assert p["kind"] == "agent.accept" and p["status"] == "pending" and p["batch"] == "autorun"
    assert ("Сессия агента", f"claude://resume?session={SID}") in proposals.links(p)
    n = store.row("SELECT * FROM notices WHERE kind='autorun' ORDER BY id DESC LIMIT 1")
    assert n["title"] == "Агент сделал: «SQL-выгрузка по клиентам»" and n["link"] == f"/commitments?task={cid}"
    assert day._blocked()[cid]["why"] == "на проверке: результат агента"
    assert notices.summary("autorun-run", {"run_id": rid}, "на проверке: 2 файла", None)["title"] == "Агент сделал задачу"

    # окно задачи и метка на карточке
    page = client.get(f"/commitments?task={cid}").text
    assert "Агент сделал сам, проверьте" in page and f"/autorun/{rid}/accept" in page and "запрос.sql" in page
    assert f"/autorun/{rid}/open" in page and "Открыть сессию" in page and f"/autorun/{rid}/refine" in page
    assert 'class="agent-chip waiting"' in page and "проверить" in page

    # «Открыть сессию» в окне задачи: приложение Claude, задача остаётся на проверке
    opened = []
    monkeypatch.setattr(agents, "open_url", opened.append)
    client.post(f"/autorun/{rid}/open", headers={"referer": f"http://localhost:8765/commitments?task={cid}"})
    assert opened == [f"claude://resume?session={SID}"]
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid,))["status"] == "review"

    # «Принять» в окне задачи: задача закрыта, предложение принято
    client.post(f"/autorun/{rid}/accept", headers={"referer": f"http://localhost:8765/commitments?task={cid}"})
    assert records.get_commitment(cid)["status"] == "done" and proposals.get(p["id"])["status"] == "done"
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid,))["status"] == "accepted"
    autorun._cache.clear()
    assert autorun.current(cid) is None


def test_decline_returns_task_and_refine_opens_session(work, tmp_path, monkeypatch):
    cid, rid = _queued(work, tmp_path, monkeypatch)
    autorun.run(rid)
    pid = store.row("SELECT proposal_id FROM agent_autoruns WHERE id=?", (rid,))["proposal_id"]
    proposals.reject(pid)  # «Нет»: задача снова у директора
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid,))["status"] == "declined"
    assert cid not in day._blocked() and records.get_commitment(cid)["status"] == "open"
    assert _last_log(cid) == "Работу агента не приняли — задача снова у вас"

    other, rid2 = _queued(work, tmp_path, monkeypatch, title="Выгрузка по партнёрам")
    with pytest.raises(ValueError):  # пока агент в очереди или работает, сессию держит его процесс
        autorun.open_session(rid2, open_app=False)
    autorun.run(rid2)
    opened = []
    monkeypatch.setattr(agents, "open_url", opened.append)
    # «Открыть сессию»: только посмотреть — задача на проверке, «Принять» ждёт
    assert autorun.open_session(rid2) == f"claude://resume?session={SID}" and opened == [f"claude://resume?session={SID}"]
    r = store.row("SELECT * FROM agent_autoruns WHERE id=?", (rid2,))
    assert r["status"] == "review" and proposals.get(r["proposal_id"])["status"] == "pending"
    opened.clear()
    assert autorun.refine(rid2) == f"claude://resume?session={SID}" and opened == [f"claude://resume?session={SID}"]
    r = store.row("SELECT * FROM agent_autoruns WHERE id=?", (rid2,))
    assert r["status"] == "refine" and proposals.get(r["proposal_id"])["status"] == "rejected"
    b = agents.for_task(other)  # дальше за сессией следит «Поручить агенту»
    assert b["session_id"] == SID and b["launched_at"] and agents.watching()
    with pytest.raises(ValueError):
        autorun.accept(rid2)


def test_failure_timeout_stop_and_restart(work, tmp_path, monkeypatch):
    fail_body = '''
        say({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "Not logged in", "session_id": "%s"})
        sys.exit(1)
    ''' % SID
    cid, rid = _queued(work, tmp_path, monkeypatch, body=fail_body)
    assert autorun.run(rid) == "не получилось: Claude: не выполнен вход в Claude — Настройки → Подключения → Claude"
    r = autorun.current(cid)
    assert r["status"] == "failed" and r["state"] == "" and not r["file_list"]
    assert _last_log(cid).startswith("Агент не справился сам")
    assert cid not in day._blocked()  # не получилось — задача снова в плане

    # не уложился: что успел — на проверку с пометкой
    slow = '''
        (out / "черновик.md").write_text("начало", encoding="utf-8")
        time.sleep(30)
    '''
    other, rid2 = _queued(work, tmp_path, monkeypatch, body=slow, title="Выгрузка по партнёрам")
    monkeypatch.setattr(autorun, "_timeout", lambda o: 1)
    assert autorun.run(rid2) == "на проверке: 1 файл"
    r = store.row("SELECT * FROM agent_autoruns WHERE id=?", (rid2,))
    assert r["status"] == "review" and r["error"] == "Агент не уложился в 1 мин — что успел, в папке результата"

    # остановить из очереди; PULSE перезапустился посреди работы — снова в очередь, второй раз — «не получилось»
    third, rid3 = _queued(work, tmp_path, monkeypatch, title="Выгрузка по регионам")
    assert autorun.stop(rid3) == "остановлено"
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid3,))["status"] == "stopped"
    store.execute("UPDATE agent_autoruns SET status='running', attempts=1 WHERE id=?", (rid3,))
    autorun.interrupted()
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid3,))["status"] == "queued"
    store.execute("UPDATE agent_autoruns SET status='running', attempts=2 WHERE id=?", (rid3,))
    autorun.interrupted()
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid3,))["status"] == "failed"


def test_closed_task_stops_queue(work, submitted):
    cid = _task("SQL-выгрузка по клиентам")
    _brief(cid, work / "Отчёты")
    rid = autorun.start(cid)
    records.update_commitment(cid, status="cancelled")
    autorun.tick()
    assert store.row("SELECT status FROM agent_autoruns WHERE id=?", (rid,))["status"] == "stopped"
    assert autorun.run(rid) == "уже не в очереди"


# --- «Запускать такие сам?» -------------------------------------------------------------------------------------

def test_offer_switches_module_on_and_snoozes_after_no(work, submitted):
    _history(work, "Выгрузка SQL", [1, 2, 1])
    cid = _task("SQL-выгрузка по клиентам")
    _brief(cid, work / "Отчёты")
    assert autorun.tick() == "спрошено «Запускать такие сам?»: 1"
    p = proposals.list_proposals("pending")[0]
    assert p["kind"] == "autorun.trust" and p["payload"]["kind"] == "query" and p["payload"]["enable"]
    assert "хватало 1–2 ваших реплик в 3 из 3" in p["reason"] and "SQL-выгрузка по клиентам" in p["reason"]
    assert autorun.tick() == "нового нет"  # второй раз не спрашивает
    proposals.approve(p["id"])
    s = config.load_settings()["autorun"]
    assert s["enabled"] and s["kinds"] == {"query": "auto"} and store.get_state("autorun_switched")

    # модуль включён: вид «спросить» — спрашивает; «Нет» — не спрашивать 30 дней
    doc = _task("Регламент приёмки", hint="черновик регламента")
    _brief(doc, work / "Отчёты")
    autorun.offer(autorun.candidates(), notify=False)
    q = next(x for x in proposals.list_proposals("pending") if x["kind"] == "autorun.trust")
    assert q["payload"]["kind"] == "doc" and not q["payload"]["enable"]
    proposals.reject(q["id"])
    assert autorun.offer(autorun.candidates(), notify=False) == 0


# --- дайджест, бот, CLI, Офис, настройки ------------------------------------------------------------------------

@pytest.fixture
def client():
    from opsdash.web.app import app

    return TestClient(app, base_url="http://localhost:8765")


def test_digest_block_bot_buttons_and_cli(work, tmp_path, monkeypatch, capsys):
    cid, rid = _queued(work, tmp_path, monkeypatch)
    autorun.run(rid)
    text, buttons = autorun.digest_block()
    assert text.startswith("<b>🤖 Агент сделал сам — на проверке</b> (1)") and "«SQL-выгрузка по клиентам»" in text
    assert buttons == [[{"text": "✅ Принять «SQL-выгрузка по клиентам»", "callback_data": f"ag:a:{rid}"},
                        {"text": "✏️ Доработать", "callback_data": f"ag:f:{rid}"}]]

    # утренний дайджест: блок и кнопки PULSE добавляет сам
    from opsdash import digests

    monkeypatch.setattr(digests, "daily_kind", lambda settings=None: "morning")
    cli.main(["notify", "--kind", "digest", "<b>Доброе утро</b>"])
    o = store.row("SELECT * FROM outbox ORDER BY id DESC LIMIT 1")
    assert "Агент сделал сам" in o["text"] and f"ag:a:{rid}" in o["buttons"]
    assert "Агент сделал сам" in store.row("SELECT text FROM digests ORDER BY id DESC LIMIT 1")["text"]

    # кнопка в боте
    class B:
        answered, sent = [], []

        def answer_callback(self, cid_, text=""):
            self.answered.append(text)

        def send(self, chat, text, **kw):
            self.sent.append(text)

    b = B()
    bot.handle_callback(b, {"id": "cb", "data": f"ag:a:{rid}"}, "555")
    assert b.answered == ["✅ Работа агента принята, задача закрыта"] and records.get_commitment(cid)["status"] == "done"
    bot.handle_callback(b, {"id": "cb", "data": f"ag:f:{rid}"}, "555")
    assert b.answered[-1].startswith("Не получилось")

    capsys.readouterr()
    cli.main(["autorun", "status"])
    got = capsys.readouterr().out
    assert got.startswith("Автозапуск: выключен") and "Выгрузка или SQL" in got


def test_jobs_office_and_quiet_brief_notice(work, submitted, settings_with):
    assert "autorun" in jobs.REGISTRY and jobs.TITLES["autorun-run"] == "Агент делает задачу (Claude Code)"
    assert not any(d["key"] == "autorun" for d in office.pulse())  # выключен и не работал — места нет
    jobs.tick()
    assert ("autorun", "light", None) in submitted
    settings_with(autorun={"enabled": True})
    desk = next(d for d in office.pulse() if d["key"] == "autorun")
    assert desk["title"] == "Исполнитель" and desk["next"].startswith("когда появятся задачи для агента")

    cid = _task("SQL-выгрузка по клиентам")
    store.execute("INSERT INTO task_agents(commitment_id, folder, status) VALUES(?,?, 'new')", (cid, str(work / "Отчёты")))
    autorun.start(cid)
    bid = agents.for_task(cid)["id"]
    notices.from_job("agent-brief", {"brief_id": bid}, "промт готов", None)
    assert not store.row("SELECT 1 FROM notices WHERE kind='agent-brief'")  # бриф для автозапуска — без уведомления


def test_settings_save_and_pages(work, client, settings_with):
    _history(work, "Выгрузка SQL", [1, 2, 1])
    page = client.get("/settings?tab=office").text
    assert "Автозапуск агента" in page and 'name="kind_query"' in page
    client.post("/settings/autorun", data={"enabled": "1", "per_day": "50", "timeout_minutes": "20", "start": "10:00",
                                           "end": "19:00", "workdays": "1", "model": "sonnet",
                                           "kind_query": "auto", "kind_doc": "ask", "kind_deck": "off"})
    s = config.load_settings()["autorun"]
    assert s["enabled"] and s["per_day"] == 20 and s["timeout_minutes"] == 20 and s["start"] == "10:00"
    assert s["model"] == "sonnet" and s["kinds"] == {"deck": "off"}  # как по опыту — не записываем
    assert store.get_state("autorun_switched")
    settings_with(web={"design": "v3"})
    page = client.get("/settings?tab=office").text
    assert 'id="autorun"' in page and "sy-seg2 three" in page and 'action="/autorun/start"' not in page
    cid = _task("SQL-выгрузка по клиентам")
    page = client.get(f"/commitments?task={cid}").text
    assert "Пусть сделает сам" in page and 'action="/autorun/start"' in page  # модуль включён — кнопка в окне задачи
