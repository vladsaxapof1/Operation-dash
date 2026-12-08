"""«Автозапуск агента»: задачи «можно поручить агенту» PULSE отдаёт агенту сам, без кнопки. Модуль по желанию:
выключатель в Настройки → Офис, по умолчанию выключен (как разметка спикеров на видеокарте в 2.0.64).

Ход:
1. Открытая задача директора с пометкой «можно поручить агенту» (commitments.agent_hint), вид которой доверен (trust),
   и понятной папкой «Офиса» (где делали похожие задачи или проект с названием проекта задачи) → PULSE собирает бриф
   тем же заданием agent-brief, что и по кнопке, и ставит поручение в очередь (таблица agent_autoruns).
2. Очередь (задание autorun-run в своей очереди agent, по одному) запускает `claude -p` в папке проекта с брифом.
   Права — списком: --restricted (нет Bash и других команд, нет WebFetch, файлы — только в папке проекта, настройки
   пользователя и проекта не действуют), секреты (.env, secrets/, ключи) не читаются, --permission-mode dontAsk (что не разрешено — отказ без вопроса, сессия не
   зависает), писать — только в подпапку результата «_PULSE агент/<дата> задача <id> …», MCP — только PULSE и ваши
   подключения из Настройки → Подключения, только инструменты чтения (--strict-mcp-config). Файлы брифа вне папки
   проекта PULSE копирует в «исходные» внутри подпапки результата. Лимиты (Настройки): запусков в день, тайм-аут,
   окно времени.
3. Готово → сессия — в индекс agent_sessions, в ход задачи — что сделано и какие файлы появились, задача «на проверке»
   (уходит из плана дня: opsdash.day._blocked), уведомление в углу, предложение «Принять» (agent.accept, только
   с «Да» директора) и строка в утреннем дайджесте с кнопками «Принять» / «Доработать». «Доработать» открывает ту же
   сессию в приложении Claude (claude://resume?session=…), дальше её ведёт человек; PULSE следит за ней, как за
   поручением по кнопке (opsdash.agents.check), и предложит закрыть задачу, когда она будет готова.
4. Доверие по видам задач (KINDS). Сам — только виды, где агенту хватало 1–2 реплик человека (agent_sessions.n_prompts
   у сессий из брифа, которые запускал человек). Остальным PULSE предлагает «Запускать такие сам?» (autorun.trust,
   как «Доверить?» в opsdash.autonomy): «Да» — вид в «сам», «Нет» — не спрашивать SNOOZE_DAYS дней. Пока модуль
   выключен и выключатель никто не трогал, PULSE предлагает включить его на видах, где агенту хватало 1–2 реплик.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from opsdash import config, store

# виды задач: ключ, название, по каким словам (заголовок, суть, пометка «можно поручить агенту»). Порядок важен:
# «документация к дашборду» — документ, «выгрузка из дашборда» — выгрузка
KINDS = [
    ("doc", "Черновик или документ", r"черновик|документ|\bдок[аиу]\b|описани|тексты?\b|письм|регламент|записк|"
                                     r"инструкц|постановк|правк[иа] (из|в) |сценари[йяюи] (бот|диалог)"),
    ("query", "Выгрузка или SQL", r"\bsql\b|выгруз|выборк|запрос|\bdwh\b|clickhouse|airflow|\bdag\b"),
    ("deck", "Презентация", r"презентац|слайд|\bmbr\b"),
    ("dashboard", "Дашборд", r"дашборд|\bборд|datalens"),
    ("calc", "Расчёт или модель", r"пересч|посчит|расч[её]т|модел|сценари|экстрапол|формул|прогноз|сетк|\bmau\b|\brr\b"),
    ("check", "Сверка или анализ", r"свер|провер|ревью|расхожд|аналити|анализ"),
    ("table", "Таблица или свод", r"таблиц|свод|\bлист\b|excel|xlsx|перечень|список"),
    ("code", "Скрипт или автоматизация", r"скрипт|\bmcp\b|сервер|автоматиз|настро|\bбот"),
    ("other", "Другое", r""),
]
KIND_TITLES = {k: t for k, t, _ in KINDS}
_KIND_RE = [(k, re.compile(rx, re.IGNORECASE)) for k, _, rx in KINDS if rx]

QUICK = 2             # «хватило 1–2 реплик»: столько реплик человека в сессии из брифа, не больше
TRUST_MIN = 3         # сам — если таких сессий не меньше трёх и это хотя бы половина сессий вида
SNOOZE_DAYS = 30      # «Нет» на «Запускать такие сам?» — не спрашивать
OUT_ROOT = "_PULSE агент"  # подпапка результатов в папке проекта; «_» — «Офис» не считает её проектом
INPUTS = "исходные"   # копии файлов брифа, которые лежат вне папки проекта
COPY_MAX = 50 * 1024 * 1024
COPY_FILES = 20
BRIEF_TIMEOUT = 40    # минут: бриф всё ещё «собирается» дольше — сборка сорвалась
KEEP_FAILED_DAYS = 3  # неудачный запуск виден в окне задачи столько дней
STEPS_KEEP = 40
ACTIVE = ("brief", "queued", "running")
MODES = {"auto": "Сам", "ask": "Спросить", "off": "Не запускать"}  # режимы видов задач
STATUS_TITLES = {"brief": "собирает бриф", "queued": "в очереди", "running": "работает", "review": "на проверке",
                 "accepted": "принято", "declined": "не принято", "refine": "дорабатывается в Claude",
                 "failed": "не получилось", "stopped": "остановлен"}
# секреты в папке проекта агент не читает: Read, Grep и Glob получают отказ (проверено на claude 2.1.325, 08.12.2026)
SECRETS = ["Read(**/.env)", "Read(**/.env.*)", "Read(**/secrets/**)", "Read(**/*.pem)", "Read(**/*.key)",
           "Read(**/id_rsa*)", "Read(**/id_ed25519*)"]
# отложить работу на потом, следить за процессами, писать людям и в облако — в запуске без человека не нужно: процесс
# ждал бы пробуждения до тайм-аута (ScheduleWakeup замечен в проверке на копии 08.12.2026)
LATER = ["ScheduleWakeup", "CronCreate", "CronDelete", "RemoteTrigger", "Monitor", "PushNotification", "SendMessage"]
_GLOB = re.compile(r"[*?\[\]{}()!\\:\"'<>|#]")  # в имени подпапки — без знаков, которые ломают правило прав Edit(…)

_procs: dict[int, subprocess.Popen] = {}
_stopped: set[int] = set()
_lock = threading.Lock()


def _settings(settings: dict | None = None) -> dict:
    s = settings or config.load_settings()
    return {**config.DEFAULTS["autorun"], **(s.get("autorun") or {})}


def enabled(settings: dict | None = None) -> bool:
    return bool(_settings(settings).get("enabled"))


def busy() -> bool:
    """Есть ли поручения в работе: бриф собирается, ждёт очереди или агент работает (в том числе отданные вручную,
    когда модуль выключен) — тогда очередь проверяется чаще."""
    return bool(store.row("SELECT 1 FROM agent_autoruns WHERE status IN ('brief', 'queued', 'running') LIMIT 1"))


# --- виды задач и доверие ----------------------------------------------------------------------------------------

def kind_of(c: dict) -> str:
    text = " ".join(str(c.get(k) or "") for k in ("title", "what", "agent_hint"))
    return next((k for k, rx in _KIND_RE if rx.search(text)), "other")


def history() -> dict[str, dict]:
    """По видам задач: сессии агента из брифа, которые запускал человек (не автозапуск), и сколько из них обошлись
    1–2 репликами человека. {вид: {sessions, quick, replies: [...]}}"""
    rows = store.rows(
        "SELECT s.n_prompts, c.title, c.what, c.agent_hint FROM task_agents a "
        "JOIN agent_sessions s ON s.id = a.session_id JOIN commitments c ON c.id = a.commitment_id "
        "WHERE a.launched_at IS NOT NULL AND s.n_prompts >= 1 "
        "AND a.session_id NOT IN (SELECT session_id FROM agent_autoruns WHERE session_id IS NOT NULL)")
    out: dict[str, dict] = {}
    for r in rows:
        h = out.setdefault(kind_of(r), {"sessions": 0, "quick": 0, "replies": []})
        h["sessions"] += 1
        h["quick"] += r["n_prompts"] <= QUICK
        h["replies"].append(r["n_prompts"])
    return out


def _pl(n: int, one: str, few: str, many: str) -> str:
    k = abs(n) % 100
    if 11 <= k <= 14:
        return many
    return one if k % 10 == 1 else few if 2 <= k % 10 <= 4 else many


def trust(settings: dict | None = None) -> dict[str, dict]:
    """По каждому виду: mode — auto (запускать сам) | ask (спросить «Запускать такие сам?») | off (не запускать),
    set — так решил директор (иначе по истории), eligible — по истории агенту хватало 1–2 реплик, line — строка
    для настроек."""
    o = _settings(settings)
    chosen = o.get("kinds") or {}
    hist = history()
    out = {}
    for key, title, _ in KINDS:
        h = hist.get(key, {"sessions": 0, "quick": 0, "replies": []})
        eligible = h["quick"] >= TRUST_MIN and h["quick"] * 2 >= h["sessions"]
        default = "auto" if eligible else "ask"
        mode = chosen.get(key) if chosen.get(key) in MODES else default
        if h["sessions"]:
            line = (f"1–2 реплик хватило в {h['quick']} из {h['sessions']} "
                    f"{_pl(h['sessions'], 'сессии', 'сессий', 'сессий')} из брифа")
        else:
            line = "Из брифа таких задач агенту ещё не поручали"
        out[key] = {"key": key, "title": title, "mode": mode, "default": default, "set": key in chosen, "eligible": eligible,
                    "sessions": h["sessions"], "quick": h["quick"], "line": line}
    return out


def set_kinds(kinds: dict[str, str]) -> None:
    """Режимы видов целиком (Настройки → Офис): auto | ask | off; вида нет — по истории. update_settings слил бы
    словари — убранный вид остался бы, поэтому пишем раздел сами."""
    clean = {k: v for k, v in kinds.items() if k in KIND_TITLES and v in MODES}
    with config._lock:
        s = config.load_settings()
        s.setdefault("autorun", {})["kinds"] = clean
        config.save_settings(s)


def trust_kind(kind: str) -> dict:
    """«Да» на «Запускать такие сам?»: вид — в «сам», модуль — включён."""
    if kind not in KIND_TITLES:
        raise ValueError(f"нет такого вида задач: {kind}")
    kinds = dict(_settings().get("kinds") or {})
    kinds[kind] = "auto"
    set_kinds(kinds)
    if not enabled():
        config.update_settings("autorun", {"enabled": True})
        store.set_state("autorun_switched", config.now().date().isoformat())
    return {"kind": kind, "title": KIND_TITLES[kind]}


# --- что отдать агенту ------------------------------------------------------------------------------------------

def folder_for(c: dict, settings: dict | None = None) -> tuple[str, str]:
    """Папка «Офиса», где агенту работать, и почему она: папка уже собранного поручения, где делали похожие задачи,
    проект с названием проекта задачи. Пусто — папка неясна, сам PULSE такую задачу не отдаёт."""
    import unicodedata

    from opsdash import agents

    settings = settings or config.load_settings()
    b = agents.for_task(c["id"])
    if b and b.get("folder") and agents.allowed_folder(b["folder"], settings):
        return b["folder"], "папка поручения"
    for s in agents.similar(agents.task_text(c), limit=5, settings=settings, task=c["id"]):
        if s["home"] and agents.allowed_folder(s["home"], settings):
            return s["home"], f"там делали «{s['title']}»"
    title = ((c.get("project") or {}).get("title") or "").casefold()
    if title:
        for f in agents.folders(settings):
            name = unicodedata.normalize("NFC", Path(f["path"]).name).casefold()
            if not f["label"].endswith("вся папка") and len(name) >= 3 and (name in title or title in name):
                return f["path"], f"проект «{c['project']['title']}»"
    return "", ""


def candidates(settings: dict | None = None) -> list[dict]:
    """Открытые задачи директора «можно поручить агенту», которые агенту ещё не отдавали: ни сам PULSE, ни директор
    (поручение не открывали в Claude), не ждут другого и не заняты напарником. {c, kind, folder, why}."""
    from opsdash import day, records

    settings = settings or config.load_settings()
    rows = store.rows(
        "SELECT id FROM commitments WHERE direction='mine' AND status='open' AND archived_at IS NULL "
        "AND agent_hint IS NOT NULL AND TRIM(agent_hint) != '' AND COALESCE(held_by, '') = '' "
        "AND id NOT IN (SELECT commitment_id FROM agent_autoruns) "
        "AND id NOT IN (SELECT commitment_id FROM task_agents WHERE launched_at IS NOT NULL) "
        "ORDER BY COALESCE(due, '9999'), id")
    blocked = day._blocked(agents=False)
    out = []
    for r in rows:
        if r["id"] in blocked:
            continue
        c = records.get_commitment(r["id"])
        if not c:
            continue
        folder, why = folder_for(c, settings)
        out.append({"c": c, "kind": kind_of(c), "folder": folder, "why": why})
    return out


# --- состояние ---------------------------------------------------------------------------------------------------

def _row(rid: int) -> dict | None:
    return store.row("SELECT * FROM agent_autoruns WHERE id=?", (rid,))


def _set(rid: int, **fields) -> None:
    if fields:
        store.execute(f"UPDATE agent_autoruns SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), rid))
    _cache.clear()


def _today_bounds(settings: dict | None = None) -> str:
    """Начало сегодняшнего дня (по часовому поясу директора) в UTC — для лимита запусков в день."""
    now = config.now(settings)
    return store.to_utc_iso(now.replace(hour=0, minute=0, second=0, microsecond=0))


def started_today(settings: dict | None = None) -> int:
    return store.scalar("SELECT COUNT(*) FROM agent_autoruns WHERE started >= ?", (_today_bounds(settings),)) or 0


def in_window(settings: dict | None = None, at: datetime | None = None) -> bool:
    settings = settings or config.load_settings()
    o = _settings(settings)
    at = at or config.now(settings)
    if o.get("workdays") and at.isoweekday() not in ((settings["owner"].get("work_hours") or {}).get("days")
                                                     or [1, 2, 3, 4, 5]):
        return False
    t = at.strftime("%H:%M")
    start, end = config.hhmm(o.get("start"), "00:00"), config.hhmm(o.get("end"), "23:59")
    return start <= t < end if start <= end else (t >= start or t < end)


def blocked() -> dict[int, dict]:
    """Для плана дня (opsdash.day._blocked): задачи, которые сейчас у агента или на проверке, — в план не идут."""
    out = {}
    for r in store.rows("SELECT commitment_id, status FROM agent_autoruns WHERE status IN "
                        "('brief', 'queued', 'running', 'review') ORDER BY id"):
        why = "на проверке: результат агента" if r["status"] == "review" else \
            "агент работает" if r["status"] == "running" else "в очереди у агента"
        out[r["commitment_id"]] = {"why": why, "who": None if r["status"] == "review" else "агент",
                                   "what": why, "theirs": r["status"] != "review"}
    return out


_cache: dict = {}  # задача → последний автозапуск: окно задачи и метки на карточках спрашивают часто


def _latest() -> dict[int, dict]:
    if _cache.get("at", 0) > time.time() - 5:
        return _cache["data"]
    since = (datetime.now(timezone.utc) - timedelta(days=KEEP_FAILED_DAYS)).replace(microsecond=0).isoformat()
    data = {}
    for r in store.rows("SELECT * FROM agent_autoruns WHERE id IN (SELECT MAX(id) FROM agent_autoruns "
                        "GROUP BY commitment_id)"):
        if r["status"] in (*ACTIVE, "review") or (r["status"] in ("failed", "stopped")
                                                  and (r["finished"] or r["created"] or "") >= since):
            data[r["commitment_id"]] = r
    _cache.update(at=time.time(), data=data)
    return data


def current(cid: int) -> dict | None:
    """Автозапуск задачи для окна задачи и метки на карточке: идёт, на проверке или недавно не получился."""
    r = _latest().get(cid)
    return decorate(r) if r else None


def decorate(r: dict) -> dict:
    r = dict(r)
    files = [p for p in store.loads(r.get("files"), []) if Path(p).is_file()]
    r["file_list"] = [{"path": p, "name": Path(p).name} for p in files]
    r["folder_name"] = Path(r.get("folder") or "").name
    r["title"] = STATUS_TITLES.get(r["status"], r["status"])
    r["kind_title"] = KIND_TITLES.get(r.get("kind") or "", "")
    r["said"] = _lead(r.get("summary") or "")
    r["steps"] = store.loads(r.get("steps"), [])
    r["resume"] = resume_link(r)
    r["state"] = {"brief": "working", "queued": "working", "running": "working", "review": "waiting"}.get(r["status"], "")
    return r


def _first_line(text: str, limit: int = 240) -> str:
    from opsdash import office

    return office._first_line(text, limit)


def _lead(text: str, limit: int = 240) -> str:
    """Главное из итога агента: первая строка не-заголовок, без «Главное:» в начале."""
    body = "\n".join(line for line in (text or "").splitlines() if not line.lstrip().startswith("#"))
    line = re.sub(r"^(Главное|Итог|Коротко|Результат)\s*[:—-]\s*", "", _first_line(body, limit), flags=re.IGNORECASE)
    line = line[:1].upper() + line[1:]
    return line[:-1] if line.endswith(".") and not line.endswith("..") else line


def resume_link(r: dict) -> str:
    """Открыть сессию агента в приложении Claude: приложение заберёт её к себе (сессия запуска claude -p)."""
    sid = r.get("session_id") or ""
    return f"claude://resume?session={sid}" if re.fullmatch(r"[0-9a-f-]{36}", sid) else ""


def review_items() -> list[dict]:
    rows = store.rows("SELECT a.*, c.title AS c_title, c.what AS c_what FROM agent_autoruns a "
                      "JOIN commitments c ON c.id = a.commitment_id WHERE a.status='review' AND c.status='open' "
                      "ORDER BY a.finished")
    from opsdash import records

    out = []
    for r in rows:
        d = decorate(r)
        d["headline"] = records.headline({"title": r["c_title"], "what": r["c_what"]})
        out.append(d)
    return out


def status(settings: dict | None = None) -> dict:
    """Сводка для настроек и ./ops autorun: включён ли, окно, лимит, очередь, что на проверке, виды."""
    settings = settings or config.load_settings()
    o = _settings(settings)
    counts = {r["status"]: r["n"] for r in store.rows("SELECT status, COUNT(*) AS n FROM agent_autoruns GROUP BY status")}
    return {"enabled": bool(o.get("enabled")), "settings": o, "in_window": in_window(settings),
            "today": started_today(settings), "per_day": int(o.get("per_day") or 0), "counts": counts,
            "kinds": trust(settings), "review": review_items(),
            "running": store.row("SELECT * FROM agent_autoruns WHERE status='running' ORDER BY id DESC LIMIT 1"),
            "queue": store.rows("SELECT * FROM agent_autoruns WHERE status IN ('brief', 'queued') ORDER BY id")}


# --- очередь -----------------------------------------------------------------------------------------------------

def enqueue(c: dict, folder: str, *, kind: str | None = None, manual: bool = False) -> int:
    """Отдать задачу агенту: бриф (готовый, если он уже собран для этой папки и ещё не открывался, иначе — собрать
    заданием agent-brief) и место в очереди."""
    from opsdash import agents, worklog

    if not agents.allowed_folder(folder) or not folder:
        raise ValueError("папка — только из Настройки → Офис")
    active = store.row(f"SELECT id FROM agent_autoruns WHERE commitment_id=? AND status IN "
                       f"({','.join('?' * len(ACTIVE))}, 'review')", (c["id"], *ACTIVE))
    if active:
        raise ValueError("задача уже у агента")
    now = store.utcnow()
    b = agents.for_task(c["id"])
    status, bid = "brief", None
    if b and b["status"] == "ready" and b["prompt"] and b["folder"] == folder and not b["launched_at"]:
        status, bid = "queued", b["id"]
    elif b and b["status"] == "running":
        bid = b["id"]
    rid = store.execute("INSERT INTO agent_autoruns(commitment_id, brief_id, kind, folder, status, manual, created) "
                        "VALUES(?,?,?,?,?,?,?)", (c["id"], bid, kind or kind_of(c), folder, status, int(manual), now))
    if bid is None:
        try:
            bid = agents.start(c["id"], folder, "claude")
        except ValueError as e:
            _set(rid, status="failed", error=str(e), finished=now)
            raise
        _set(rid, brief_id=bid)
    who = "Отдали задачу агенту по вашей просьбе" if manual else "PULSE отдаёт задачу агенту сам"
    worklog.event(c["id"], f"{who} ({Path(folder).name}): "
                           + ("бриф готов, задача в очереди" if status == "queued" else "собирает бриф"))
    _cache.clear()
    return rid


def start(cid: int, folder: str = "") -> int:
    """Отдать задачу агенту сейчас, по просьбе директора (./ops autorun start, кнопка в окне задачи): без проверки
    вида, но в той же очереди, с теми же правами и лимитом времени."""
    from opsdash import records

    c = records.get_commitment(cid)
    if not c or c["status"] != "open":
        raise ValueError("нет такой открытой задачи")
    folder = folder or folder_for(c)[0]
    if not folder:
        raise ValueError("неясно, в какой папке работать — выберите папку в поручении")
    return enqueue(c, folder, manual=True)


def _sync(settings: dict) -> None:
    """Бриф собран → в очередь, сорвался → «не получилось»; задачу закрыли или отменили — запуск больше не нужен."""
    from opsdash import agents, proposals

    now = datetime.now(timezone.utc)
    for r in store.rows("SELECT * FROM agent_autoruns WHERE status='brief'"):
        b = agents.get(r["brief_id"]) if r["brief_id"] else None
        if not b:
            _set(r["id"], status="failed", error="Бриф пропал", finished=store.utcnow())
        elif b["status"] == "ready" and b["prompt"]:
            _set(r["id"], status="queued")
        elif b["status"] == "failed":
            _set(r["id"], status="failed", error=f"Бриф не собрался: {b['error'] or ''}".strip(), finished=store.utcnow())
        elif b["status"] == "running" and (store.parse_ts(b["updated"]) or now) < now - timedelta(minutes=BRIEF_TIMEOUT):
            _set(r["id"], status="failed", error="Бриф собирался слишком долго", finished=store.utcnow())
    for r in store.rows("SELECT a.id, a.status, a.proposal_id, c.status AS task FROM agent_autoruns a "
                        "JOIN commitments c ON c.id = a.commitment_id "
                        "WHERE a.status IN ('brief', 'queued', 'review') AND c.status != 'open'"):
        if r["status"] == "review" and r["task"] == "done":
            _set(r["id"], status="accepted", decided=store.utcnow())
        else:
            _set(r["id"], status="stopped", finished=store.utcnow(), error="Задачу закрыли")
        if r["proposal_id"]:
            proposals.reject(r["proposal_id"], note="задачу закрыли")


def _launch_next(settings: dict) -> int:
    """Следующий из очереди — в работу, если никто не работает, сейчас окно и дневной лимит не выбран."""
    from opsdash import jobs

    if store.row("SELECT 1 FROM agent_autoruns WHERE status='running'") or any(
            k.startswith("autorun-run") for k in jobs.queued()):
        return 0
    o = _settings(settings)
    nxt = store.row("SELECT * FROM agent_autoruns WHERE status='queued' ORDER BY manual DESC, id LIMIT 1")
    if not nxt:
        return 0
    if not nxt["manual"] and (not in_window(settings) or started_today(settings) >= int(o.get("per_day") or 0)):
        return 0
    return int(jobs.submit("autorun-run", "agent", {"run_id": nxt["id"]}))


def tick(settings: dict | None = None) -> str:
    """Задание «autorun» (раз в пару минут): дочитать брифы, отдать агенту новые задачи доверенных видов, запустить
    следующего из очереди, спросить «Запускать такие сам?»."""
    settings = settings or config.load_settings()
    o = _settings(settings)
    _sync(settings)
    made = 0
    cands = candidates(settings)
    if o.get("enabled") and in_window(settings):
        kinds = trust(settings)
        pending = store.scalar("SELECT COUNT(*) FROM agent_autoruns WHERE status IN ('brief', 'queued') AND manual=0") or 0
        room = int(o.get("per_day") or 0) - started_today(settings) - pending  # брифов — не больше, чем успеем сегодня
        for x in cands:
            if room <= 0:
                break
            if kinds[x["kind"]]["mode"] != "auto" or not x["folder"]:
                continue
            try:
                enqueue(x["c"], x["folder"], kind=x["kind"])
            except ValueError as e:
                store.log("autorun", f"задача [{x['c']['id']}] агенту не отдана: {e}", "warning")
                continue
            made += 1
            room -= 1
    launched = _launch_next(settings) if o.get("enabled") or store.row(
        "SELECT 1 FROM agent_autoruns WHERE status='queued' AND manual=1") else 0
    offered = offer(cands, settings)
    parts = [f"отдано агенту: {made}" if made else "", "запущен агент" if launched else "",
             f"спрошено «Запускать такие сам?»: {offered}" if offered else ""]
    return ", ".join(p for p in parts if p) or "нового нет"


# --- запуск ------------------------------------------------------------------------------------------------------

def _slug(text: str) -> str:
    text = _GLOB.sub(" ", text or "")
    return re.sub(r"\s+", " ", text).strip()[:50].rstrip(" .") or "задача"


def out_dir(folder: str, c: dict, when: date | None = None) -> Path:
    """Подпапка результата: <папка проекта>/_PULSE агент/<дата> задача <id> <заголовок>; занята — с номером."""
    from opsdash import records

    when = when or config.now().date()
    base = Path(folder) / OUT_ROOT / f"{when.isoformat()} задача {c['id']} {_slug(records.headline(c))}"
    path, n = base, 2
    while path.exists():
        path = base.with_name(f"{base.name} {n}")
        n += 1
    return path


def _rule(path: Path) -> str:
    """Путь для правила прав Claude Code: «//» — от корня диска; Windows — //c/Users/…"""
    posix = path.as_posix()
    if re.match(r"^[A-Za-z]:/", posix):
        posix = "/" + posix[0].lower() + posix[2:]
    return "/" + posix


def _inside(path: str, root: str) -> bool:
    from opsdash import office

    return office._inside(path, root)


def copy_inputs(b: dict, folder: str, out: Path) -> list[tuple[str, str]]:
    """Файлы брифа (раздел «Файлы», отмеченные), которые лежат вне папки проекта, — копией в «исходные»: агенту
    читать можно только папку проекта. (исходный путь, копия)."""
    from opsdash import agents

    out_inputs = out / INPUTS
    copies = []
    for f in b.get("files") or []:
        src = Path(os.path.expanduser(f["path"]))
        if not f.get("on", True) or not src.is_file() or _inside(str(src), folder) or not agents._useful(str(src)):
            continue
        if len(copies) >= COPY_FILES:
            break
        try:
            if src.stat().st_size > COPY_MAX:
                continue
            out_inputs.mkdir(parents=True, exist_ok=True)
            dst = out_inputs / src.name
            n = 2
            while dst.exists():
                dst = out_inputs / f"{src.stem} {n}{src.suffix}"
                n += 1
            shutil.copy2(src, dst)
        except OSError:
            continue
        copies.append((str(src), str(dst)))
    return copies


def prompt(brief: str, folder: str, out: Path, copies: list[tuple[str, str]]) -> str:
    lines = [brief.strip(), "", "---", "",
             "## Как работать в этом запуске",
             "PULSE запустил тебя сам: человека рядом нет, отвечать на вопросы некому, результат он посмотрит потом.",
             f"- Папка проекта: {folder} — читать можно всё в ней.",
             f"- Результат — только в папку {out} (она уже создана): все файлы пиши туда. Остальное в папке проекта "
             "не меняй — запись в другие места не пройдёт."]
    if copies:
        lines.append(f"- Файлы брифа вне папки проекта скопированы в {out / INPUTS} — читай копии:")
        lines += [f"  - {src} → {dst}" for src, dst in copies]
    lines += ["- Команд терминала, интернета и записи во внешние системы (Kaiten, мессенджеры, почта, git, "
              "Google-таблицы) здесь нет — не пытайся. PULSE доступен только на чтение: recall, page, task, meeting, "
              "decisions; remember и task_note не сработают — что выяснил, напиши в итог.",
              "- Чего-то не хватает или неясно — не жди ответа: сделай, что можно, и запиши вопросы.",
              f"- В конце запиши {out / 'ИТОГ.md'}: что сделано, какие файлы и что в них, что проверить человеку, "
              "открытые вопросы. И ответь тем же коротко, в 3–6 строк: первая — главный результат."]
    return "\n".join(lines)


def _mcp(settings: dict) -> tuple[list[Path], list[str]]:
    """MCP для агента: PULSE (только чтение) и ваши подключения из Настройки → Подключения (инструменты чтения,
    которые вы разрешили помощнику). Больше ничего: --strict-mcp-config."""
    from opsdash import mcp_server

    spec = mcp_server.spec()
    spec["env"] = {**spec.get("env", {}), "OPSDASH_HOME": str(config.ROOT)}
    path = config.DATA_DIR / "autorun" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {mcp_server.NAME: spec}}, ensure_ascii=False, indent=2), encoding="utf-8")
    paths = [path]
    allowed = [f"mcp__{mcp_server.NAME}__{n}" for n, t in mcp_server.TOOLS.items() if (t[3] if len(t) > 3 else True)]
    try:
        from opsdash import mcp

        extra = mcp.claude_config(settings)
        if extra:
            paths.append(extra)
            allowed += mcp.allowed_tools(settings)
    except Exception as e:  # noqa: BLE001 — без ваших подключений агент всё равно работает
        store.log("autorun", f"подключения MCP агенту не переданы: {e}", "warning")
    return paths, allowed


def command(claude: str, settings: dict, out: Path) -> list[str]:
    """claude -p с правами списком: читать — папку проекта (cwd) без секретов (.env, secrets/, ключи), писать — только
    подпапку результата, без Bash и интернета; всё, что не разрешено, отклоняется без вопроса."""
    from opsdash import mcp_server

    o = _settings(settings)
    paths, allowed = _mcp(settings)
    writes = [n for n, t in mcp_server.TOOLS.items() if len(t) > 3 and not t[3]]
    cmd = [claude, "-p", "--output-format", "stream-json", "--verbose",
           "--restricted", "--permission-mode", "dontAsk", "--strict-mcp-config", "--mcp-config", *map(str, paths),
           "--allowedTools", f"Edit({_rule(out)}/**)", *allowed,
           "--disallowedTools", "Bash", "WebFetch", "WebSearch", *SECRETS, *LATER, *[f"mcp__{mcp_server.NAME}__{n}" for n in writes]]
    if o.get("model"):
        cmd += ["--model", str(o["model"])]
    return cmd


def _timeout(o: dict) -> int:
    """Тайм-аут запуска в секундах (Настройки → Офис → Автозапуск агента)."""
    return 60 * max(1, int(o.get("timeout_minutes") or 30))


def _env(settings: dict) -> dict:
    """Окружение агента: как у Claude PULSE, но без пометок фонового задания PULSE — агент не PULSE."""
    from opsdash import brain

    env = brain._env(settings)
    for k in ("OPSDASH_AGENT", "OPSDASH_JOB", "OPSDASH_MODEL", "OPSDASH_SKILL_VER"):
        env.pop(k, None)
    return env


def _step(rid: int, steps: list, label: str) -> None:
    from opsdash import office

    if not label or (steps and steps[-1]["t"] == label):
        return
    steps.append({"t": label, "at": store.utcnow()})
    del steps[:-STEPS_KEEP]
    office.add_step(label)  # и в «Офис → PULSE в фоне», если запуск идёт заданием
    _set(rid, steps=store.json_col(steps))


def _made(out: Path) -> list[str]:
    """Что появилось в подпапке результата (без копий исходных файлов): ИТОГ.md — первым."""
    try:
        files = [p for p in out.rglob("*") if p.is_file() and INPUTS not in p.relative_to(out).parts
                 and not p.name.startswith(".")]
    except OSError:
        return []
    files.sort(key=lambda p: (p.name != "ИТОГ.md", str(p)))
    return [str(p) for p in files]


def run(rid: int) -> str:
    """Задание «autorun-run»: агент делает задачу по брифу. Итог — «на проверке» (или «не получилось»)."""
    from opsdash import agents, brain, office, records

    r = _row(rid)
    if not r or r["status"] != "queued":
        return "уже не в очереди"
    settings = config.load_settings()
    o = _settings(settings)
    c = records.get_commitment(r["commitment_id"])
    if not c or c["status"] != "open":
        _set(rid, status="stopped", error="Задачу закрыли", finished=store.utcnow())
        return "задачу закрыли"
    b = agents.get(r["brief_id"]) if r["brief_id"] else None
    folder = r["folder"] or ""

    def fail(why: str) -> str:
        _set(rid, status="failed", error=why[:1500], finished=store.utcnow())
        _notify_fail(c, why)
        return f"не получилось: {why}"

    if not b or not b["prompt"]:
        return fail("Нет брифа")
    if not Path(folder).is_dir():
        return fail(f"Папки проекта нет: {folder}")
    claude = brain.find_claude(settings)
    if not claude:
        return fail("Не найден Claude Code — Настройки → Подключения → Claude")
    out = out_dir(folder, c)
    try:
        out.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        return fail(f"Не получилось создать папку результата: {e}")
    copies = copy_inputs(b, folder, out)
    text = prompt(b["prompt"], folder, out, copies)
    cmd = command(claude, settings, out)
    timeout = _timeout(o)
    _set(rid, status="running", started=store.utcnow(), out_dir=str(out), attempts=(r["attempts"] or 0) + 1,
         error=None, steps="[]", files="[]")
    kwargs = {"creationflags": 0x08000000} if os.name == "nt" else {}
    store.log("autorun", f"агент взял задачу [{c['id']}] «{records.headline(c)}» в папке {folder}")
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=folder,
                                env=_env(settings), text=True, encoding="utf-8", errors="replace", **kwargs)
    except OSError as e:
        return fail(f"Claude Code не запустился: {e}")
    with _lock:
        _procs[rid] = proc
    _set(rid, pid=proc.pid)
    errors: list[str] = []
    reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
    reader.start()
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, kill)
    timer.start()
    data, sid, steps = None, None, []
    try:
        proc.stdin.write(text)
        proc.stdin.close()
        for line in proc.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            kind = d.get("type")
            sid = d.get("session_id") or sid
            if sid and not r["session_id"]:
                r["session_id"] = sid
                _set(rid, session_id=sid)
            if kind == "assistant":
                for block in (d.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        _step(rid, steps, office.step_label(block.get("name") or "", block.get("input") or {}))
            elif kind == "result":
                data = d
        proc.wait()
        reader.join(5)
    finally:
        timer.cancel()
        with _lock:
            _procs.pop(rid, None)
            stopped = rid in _stopped or (_row(rid) or {}).get("status") == "stopped"  # стоп из другого процесса
            _stopped.discard(rid)
    files = _made(out)
    # итог — из ИТОГ.md: последняя реплика агента бывает не о результате («ждать больше нечего…», проверка на копии)
    summary = str((data or {}).get("result") or "").strip()
    if (out / "ИТОГ.md").is_file():
        summary = (out / "ИТОГ.md").read_text(encoding="utf-8", errors="replace")[:4000].strip() or summary
    _set(rid, pid=None, files=store.json_col(files), summary=summary[:4000] or None)
    _index(sid, folder, settings)
    if stopped:
        _set(rid, status="stopped", finished=store.utcnow(), error="Остановили")
        return "остановлено"
    if timed_out.is_set():
        if not files:
            return fail(f"Агент не уложился в {max(1, timeout // 60)} мин и ничего не сохранил")
        note = f"Агент не уложился в {max(1, timeout // 60)} мин — что успел, в папке результата"
        return to_review(rid, note=note)
    if data is None or data.get("is_error") or proc.returncode != 0:
        why = str((data or {}).get("result") or (data or {}).get("subtype") or "".join(errors).strip()[-600:]
                  or f"код {proc.returncode}")
        if "not logged in" in why.lower():
            why = "не выполнен вход в Claude — Настройки → Подключения → Claude"
        if not files:
            return fail(f"Claude: {why}")
        return to_review(rid, note=f"Агент закончил с ошибкой ({why[:200]}) — что успел, в папке результата")
    if not files:
        return fail("Агент закончил, но в папке результата ничего нет" + (f": {_lead(summary)}" if summary else ""))
    return to_review(rid)


def _index(sid: str | None, folder: str, settings: dict) -> None:
    """Сессия агента — сразу в индекс «Офиса» (agent_sessions): из неё её откроют в приложении Claude."""
    from opsdash import agents, office

    if not sid:
        return
    try:
        journal = next((office.claude_dir() / "projects").glob(f"*/{sid}.jsonl"), None)
        if not journal:
            return
        roots = [config.resolve_path(f) for f in settings["office"].get("folders") or []]
        root = next((p for p in roots if _inside(folder, str(p))), Path(folder))
        s = office._session(journal)
        if not s:
            return
        st = journal.stat()
        agents._save(journal, s, root, office._room(s, root), None, (st.st_size, st.st_mtime))
    except Exception as e:  # noqa: BLE001 — без индекса результат всё равно на проверке
        store.log("autorun", f"сессия агента не попала в индекс: {e}", "warning")


def to_review(rid: int, note: str = "") -> str:
    """Результат — директору на проверку: ход задачи, «Принять» (предложение), уведомление в углу."""
    from opsdash import notices, proposals, records, worklog

    r = _row(rid)
    c = records.get_commitment(r["commitment_id"])
    files = store.loads(r["files"], [])
    names = [Path(p).name for p in files]
    said = _lead(r["summary"] or "", 300)
    # «Сейчас» на карточке: что сделано и пара файлов; полный список и папка — в блоке агента
    text = (f"Агент сделал сам: {said or 'результат в папке'}" + (f" ({note})" if note else "")
            + f". Файлы: {', '.join(names[:3])}" + (f" и ещё {len(names) - 3}" if len(names) > 3 else ""))
    src = f"agent:{r['session_id']}" if r["session_id"] else None
    try:
        worklog.add(c["id"], text, kind="update", source=src, by="pulse")
    except ValueError as e:
        store.log("autorun", f"ход задачи [{c['id']}] не записан: {e}", "warning")
    pid = None
    try:
        p = proposals.propose_agent_accept(
            commitment_id=c["id"], run_id=rid, source_ref=src,
            label=f"Принять работу агента: «{records.headline(c)}»",
            reason=(said or "Агент закончил работу") + (f" ({note})" if note else "")
                   + f". Файлы: {', '.join(names[:6])}" + f". Папка: {r['out_dir']}")
        pid = p["id"]
    except proposals.ProposalError as e:
        store.log("autorun", f"«Принять» по задаче [{c['id']}] не предложено: {e}", "warning")
    _set(rid, status="review", finished=store.utcnow(), proposal_id=pid, error=note or None)
    notices.add("autorun", f"Агент сделал: «{records.headline(c)}»",
                f"На проверке · {', '.join(names[:3])}" + (f" и ещё {len(names) - 3}" if len(names) > 3 else ""),
                f"/commitments?task={c['id']}", "ok")
    return f"на проверке: {len(files)} {_pl(len(files), 'файл', 'файла', 'файлов')}"


def _notify_fail(c: dict, why: str) -> None:
    from opsdash import notices, records, worklog

    worklog.event(c["id"], f"Агент не справился сам: {why[:300]}")
    notices.add("autorun", f"Агент не справился: «{records.headline(c)}»", why[:300], f"/commitments?task={c['id']}",
                "bad")


# --- решения директора -------------------------------------------------------------------------------------------

def on_accept(rid: int) -> dict:
    """«Да» на «Принять работу агента»: задача закрыта, запуск — «принято»."""
    from opsdash import records

    r = _row(rid)
    if not r:
        raise ValueError("Запуска агента уже нет")
    c = store.row("SELECT status FROM commitments WHERE id=?", (r["commitment_id"],))
    if c and c["status"] == "open":
        names = ", ".join(Path(p).name for p in store.loads(r["files"], [])[:6])
        records.update_commitment(r["commitment_id"], status="done",
                                  note=f"Принята работа агента" + (f": {names}" if names else "")
                                       + (f" — {r['out_dir']}" if r["out_dir"] else ""))
    _set(rid, status="accepted", decided=store.utcnow())
    return {"commitment_id": r["commitment_id"], "run_id": rid}


def on_decline(p: dict) -> None:
    """«Нет» на «Принять работу агента»: задача остаётся открытой и возвращается в план дня."""
    from opsdash import worklog

    rid = (p.get("payload") or {}).get("run_id")
    r = _row(rid) if rid else None
    if r and r["status"] == "review":
        _set(rid, status="declined", decided=store.utcnow())
        worklog.event(r["commitment_id"], "Работу агента не приняли — задача снова у вас")


def accept(rid: int) -> dict:
    """«Принять» в окне задачи или в дайджесте: «Да» на предложение (или сразу закрыть, если его нет)."""
    from opsdash import proposals

    r = _row(rid)
    if not r or r["status"] != "review":
        raise ValueError("Этот результат агента уже не на проверке")
    if r["proposal_id"] and (proposals.get(r["proposal_id"]) or {}).get("status") == "pending":
        p = proposals.approve(r["proposal_id"])
        if p["status"] == "failed":
            raise ValueError(proposals.result_text(p))
        return p
    return on_accept(rid)


def refine(rid: int, open_app: bool = True) -> str:
    """«Доработать»: открыть ту же сессию в приложении Claude — дальше её ведёт человек. PULSE следит за ней, как за
    поручением по кнопке: готова — предложит закрыть задачу."""
    from opsdash import agents, proposals, worklog

    r = _row(rid)
    if not r or r["status"] not in ("review", "failed", "stopped", "declined", "refine"):
        raise ValueError("Этот запуск агента нельзя доработать")
    url = resume_link(r)
    if not url:
        raise ValueError("Сессии агента нет — запустите задачу заново")
    if open_app:
        agents.open_url(url)
    if r["status"] != "refine":
        if r["proposal_id"]:
            proposals.reject(r["proposal_id"], note="отправили дорабатывать")
        _set(rid, status="refine", decided=store.utcnow())
        if r["brief_id"]:  # за сессией дальше следит «Поручить агенту» (agents.watching / check)
            store.execute("UPDATE task_agents SET session_id=?, launched_at=?, state='linked' WHERE id=?",
                          (r["session_id"], store.utcnow(), r["brief_id"]))
            agents._marks.clear()
        worklog.event(r["commitment_id"], "Отправили дорабатывать: сессия агента открыта в приложении Claude")
    return url


def open_session(rid: int, open_app: bool = True) -> str:
    """«Открыть сессию»: посмотреть, как агент работал, — та же сессия в приложении Claude, задача остаётся, где была
    («на проверке» — с «Принять»). Уже открытую сессию приложение не берёт второй раз, а показывает (проверено 08.12.2026).
    Пока агент работает, сессию держит его процесс — открыть нельзя."""
    from opsdash import agents

    r = _row(rid)
    if not r or r["status"] in ACTIVE:
        raise ValueError("Агент ещё работает — сессию можно открыть, когда он закончит")
    url = resume_link(r)
    if not url:
        raise ValueError("Сессии агента нет")
    if open_app:
        agents.open_url(url)
    return url


def stop(rid: int) -> str:
    """Остановить: идёт — прервать агента, в очереди или собирает бриф — убрать из очереди."""
    from opsdash import agents

    r = _row(rid)
    if not r or r["status"] not in ACTIVE:
        raise ValueError("Агент по этой задаче уже не работает")
    if r["status"] == "running":
        with _lock:
            proc = _procs.get(rid)
            if proc is not None:
                _stopped.add(rid)
        if proc is not None:
            proc.terminate()
            return "останавливаю"
        if r["pid"] and _is_agent(r["pid"]):  # агента запустил PULSE в другом процессе (стоп из ./ops autorun stop)
            try:
                os.kill(r["pid"], signal.SIGTERM)
            except OSError:
                pass
    if r["status"] == "brief" and r["brief_id"]:
        agents.stop(r["brief_id"])
    _set(rid, status="stopped", finished=store.utcnow(), error="Остановили")
    return "остановлено"


def interrupted() -> None:
    """PULSE перезапустился: запуск, который шёл, прерван. Агента, который ещё работает без PULSE, останавливаем;
    первый раз — снова в очередь (подпапка результата будет новой), второй — «не получилось»."""
    for r in store.rows("SELECT * FROM agent_autoruns WHERE status='running'"):
        if r["pid"] and _is_agent(r["pid"]):
            try:
                os.kill(r["pid"], signal.SIGTERM)
            except OSError:
                pass
        if (r["attempts"] or 0) < 2:
            _set(r["id"], status="queued", pid=None, error="Прервано перезапуском PULSE — запущу снова")
        else:
            _set(r["id"], status="failed", pid=None, finished=store.utcnow(), error="Прервано перезапуском PULSE")


def _is_agent(pid: int) -> bool:
    """Процесс с этим номером — наш агент (claude -p --restricted), а не чужой, получивший тот же номер."""
    if os.name == "nt":
        return False
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "claude" in cmd and "--restricted" in cmd


# --- «Запускать такие сам?» --------------------------------------------------------------------------------------

def offer(cands: list[dict], settings: dict | None = None, *, notify: bool = True) -> int:
    """Предложения «Запускать такие сам?» — по одному на вид, когда есть конкретная задача этого вида с понятной
    папкой. Модуль включён — для видов «спросить»; выключен и выключатель никто не трогал — для видов, где агенту
    хватало 1–2 реплик («Да» включит модуль). После «Нет» — не спрашивать SNOOZE_DAYS дней."""
    from opsdash import proposals

    settings = settings or config.load_settings()
    on = enabled(settings)
    kinds = trust(settings)
    since = (datetime.now(timezone.utc) - timedelta(days=SNOOZE_DAYS)).replace(microsecond=0).isoformat()
    pending, snoozed = {}, set()
    for p in store.rows("SELECT id, status, payload, result FROM proposals WHERE kind='autorun.trust' "
                        "AND (status='pending' OR (status='rejected' AND decided_at >= ?))", (since,)):
        kind = store.loads(p["payload"], {}).get("kind")
        res = store.loads(p["result"], None)
        if p["status"] == "pending":
            pending[kind] = p["id"]
        elif not (isinstance(res, dict) and res.get("note")):
            snoozed.add(kind)
    asking = (lambda k: kinds[k]["mode"] == "ask") if on else \
        (lambda k: kinds[k]["mode"] == "auto" and store.get_state("autorun_switched") is None)
    made = 0
    for key, info in kinds.items():
        tasks = [x for x in cands if x["kind"] == key and x["folder"]]
        if key in pending:
            if not asking(key) or not tasks:
                proposals.reject(pending[key], note="уже не нужно")
            continue
        if not tasks or not asking(key) or key in snoozed:
            continue
        p = proposals.propose_autorun_trust(kind=key, reason=_offer_reason(info, tasks, on), enable=not on)
        made += 1
        store.log("autorun", f"спрошено «Запускать такие сам?»: {info['title']}")
        if notify:
            _notify_offer(p, info, tasks)
    return made


def _offer_reason(info: dict, tasks: list[dict], on: bool) -> str:
    from opsdash import records

    first = records.headline(tasks[0]["c"])
    more = f" и ещё {len(tasks) - 1}" if len(tasks) > 1 else ""
    if info["sessions"]:
        hist = (f"По таким задачам агенту хватало 1–2 ваших реплик в {info['quick']} из {info['sessions']} "
                f"{_pl(info['sessions'], 'сессии', 'сессий', 'сессий')}")
    else:
        hist = "Таких задач агенту из брифа ещё не поручали"
    return f"{hist}. Сейчас ждёт: «{first}»{more} ({tasks[0]['folder']})"


def _notify_offer(p: dict, info: dict, tasks: list[dict]) -> None:
    from opsdash import bot

    try:
        if not bot.owner_chat(config.load_settings()) or not config.get_secret("TELEGRAM_BOT_TOKEN"):
            return
        e = bot.e
        text = (f"<b>Запускать агента самому: {e(info['title'].lower())}?</b>\n{e(p['reason'] or '')}.\n"
                "PULSE соберёт бриф и запустит агента в папке проекта: писать он будет только в подпапку "
                f"«{OUT_ROOT}», без команд и записи наружу. Результат придёт вам на проверку.")
        bot.notify(text, buttons=[[{"text": "✅ Запускать сам", "callback_data": f"p:a:{p['id']}"},
                                   {"text": "✖ Пока нет", "callback_data": f"p:r:{p['id']}"}]])
    except Exception as ex:  # noqa: BLE001 — предложение и так на Сводке
        store.log("autorun", f"«Запускать такие сам?» в бот не ушло: {ex}", "warning")


# --- утренний дайджест ------------------------------------------------------------------------------------------

def digest_block(limit: int = 5) -> tuple[str, list]:
    """Строки «Агент сделал сам — на проверке» и кнопки «Принять» / «Доработать» к утреннему дайджесту."""
    from opsdash import bot

    items = review_items()
    if not items:
        return "", []
    e = bot.e
    lines = [f"<b>🤖 Агент сделал сам — на проверке</b> ({len(items)})"]
    buttons = []
    for r in items[:limit]:
        names = ", ".join(f["name"] for f in r["file_list"][:3])
        lines.append(f"• «{e(r['headline'])}» — {e(r['said'] or 'результат в папке')}" + (f" · {e(names)}" if names else ""))
        short = r["headline"] if len(r["headline"]) <= 24 else r["headline"][:23] + "…"
        buttons.append([{"text": f"✅ Принять «{short}»", "callback_data": f"ag:a:{r['id']}"},
                        {"text": "✏️ Доработать", "callback_data": f"ag:f:{r['id']}"}])
    if len(items) > limit:
        lines.append(f"…и ещё {len(items) - limit} — в задачах")
    return "\n".join(lines), buttons
