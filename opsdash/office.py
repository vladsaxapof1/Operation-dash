"""Раздел «Офис»: доска сессий агентов — что работает прямо сейчас, что ждёт вас, что закончилось.

Два источника:
- PULSE в фоне — задания по рабочим местам: секретарь разбирает сообщения, стенографист — встречи и т. д.
  Каждый запуск задания пишется в agent_runs: шаги Claude по ходу («Читает расшифровку…») и итог со ссылкой —
  тот же, что в уведомлении в углу экрана (notices.summary);
- папки, где вы сами работаете с Claude Code или Codex (Настройки → Офис) — доска (board). Сессии Claude Code
  PULSE читает из журналов ~/.claude/projects/<папка>/<сессия>.jsonl, субагенты — <сессия>/subagents/agent-*.jsonl
  и .meta.json рядом; Codex — opsdash.agents.codex_sessions. Только читает: в сами папки ничего не ставит. Формат
  журналов официально не описан — что не разобрали, пропускаем молча; каждый раз дочитываем только дописанное.
  Что сессия ждёт от вас и чем закончился ход, говорит приложение Claude (desktop_sessions); там же она и
  открывается кнопкой «Открыть в Claude», начатая в терминале — «Продолжить в Терминале» (resume). Фоновые
  запуски самого PULSE на доску не попадают — они в «PULSE в фоне».
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import quote, urlencode, urlparse

from opsdash import config, store

# --- офис PULSE: рабочие места --------------------------------------------------------------

DESKS = [
    {"key": "triage", "title": "Секретарь",
     "what": "Разбирает сообщения: кто ждёт ответа, какие прозвучали задачи, как движутся старые; по понедельникам "
             "собирает проекты",
     "jobs": ["triage", "projects", "org", "task-log", "lessons", "decisions"],
     "run": [("triage", "Разобрать сейчас"), ("projects", "Собрать проекты"), ("lessons", "Уроки из «Нет»"),
             ("decisions", "Решения ↔ задачи")],
     "link": ("/chats", "Переписка")},
    {"key": "meetings", "title": "Стенографист", "what": "Разбирает встречи: решения, задачи, текст итогов",
     "jobs": ["process-meeting", "followup"], "run": [], "link": ("/meetings", "Встречи")},
    {"key": "transcribe", "title": "Машинистка", "what": "Расшифровывает записи встреч на этом компьютере, без Claude",
     "jobs": ["transcribe"], "run": [], "link": ("/meetings", "Встречи")},
    {"key": "briefs", "title": "Референт", "what": "Готовит брифы к встречам из календаря",
     "jobs": ["briefs"], "run": [], "link": ("/calendar", "Календарь")},
    {"key": "digests", "title": "Редактор", "what": "Дайджесты утром и вечером, итоги недели, сводка рабочих групп",
     "jobs": ["digest", "weekly", "groups"], "run": [("digest", "Собрать дайджест")], "link": ("/digests", "Дайджесты")},
    {"key": "kb", "title": "Архивариус", "what": "База знаний: решения и уроки недели, сводка «О компании» для Claude",
     "jobs": ["anthology", "company-context"], "run": [("anthology", "Обзор недели"), ("company-context", "«О компании»")],
     "link": ("/kb", "База знаний")},
    {"key": "memory", "title": "Летописец",
     "what": "Память: факты из переписки за день, наполнение из разборов встреч, выжимки страниц знаний",
     "jobs": ["memory-day", "memory-backfill", "memory-leads"], "run": [("memory-day", "Память дня")],
     "link": ("/memory", "Память")},
    {"key": "bot", "title": "Дежурный", "what": "Отвечает на вопросы и голосовые в Telegram-боте",
     "jobs": ["ask", "voice"], "run": [], "link": None},
    {"key": "chat", "title": "Собеседник", "what": "Отвечает в разделе «Спросить PULSE», собирает промты для агентов",
     "jobs": ["chat", "agent-brief"], "run": [], "link": ("/ask", "Спросить PULSE")},
    {"key": "autorun", "title": "Исполнитель",
     "what": "Делает задачи «можно поручить агенту» сам: Claude Code в папке проекта, результат — вам на проверку",
     "jobs": ["autorun-run"], "run": [], "link": ("/settings?tab=office#autorun", "Автозапуск")},
]
TRACKED = {job for desk in DESKS for job in desk["jobs"]}  # сбор не пишем: он раз в 15 минут, хватит таблицы jobs
# рабочее место «Курьер»: сборщики без Claude — (задание, раздел настроек, название)
COURIER = [(f"collect:{src}", src, s["title"]) for src, s in config.SOURCES.items()]
STATES = {
    "working": "работает", "queued": "в очереди", "error": "ошибка", "idle": "свободен", "off": "не подключён",
    "waiting": "ждёт ответа", "blocked": "ждёт разрешения?", "rest": "не активна", "done": "готово",
}
STEPS_KEEP = 200       # шагов одного запуска в базе
RUNS_KEEP_DAYS = 30    # сколько хранить запуски
WEEKDAYS = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"]

_local = threading.local()  # запуск задания, который идёт в этом потоке очереди (jobs._worker)


def start_run(name: str, args: dict | None) -> int | None:
    """Задание началось (jobs.run_job): завести запуск, если это рабочее место офиса."""
    if name not in TRACKED:
        return None
    rid = store.execute("INSERT INTO agent_runs(job, args, started) VALUES(?,?,?)",
                        (name, store.json_col(args or {}), store.utcnow()))
    _local.run, _local.steps = rid, []
    return rid


def add_step(label: str) -> None:
    """Шаг Claude в запуске этого потока; подряд одинаковые не повторяем."""
    rid, steps = getattr(_local, "run", None), getattr(_local, "steps", None)
    if not rid or not label or (steps and steps[-1]["t"] == label):
        return
    steps.append({"t": label, "at": store.utcnow()})
    store.execute("UPDATE agent_runs SET steps=? WHERE id=?", (store.json_col(steps[-STEPS_KEEP:]), rid))


def finish_run(rid: int | None, name: str, args: dict | None, result: str | None, error: str | None) -> None:
    """Задание закончилось: итог по-человечески и куда ведёт. Ошибки учёта не мешают самому заданию."""
    if not rid:
        return
    _local.run = None
    try:
        from opsdash import notices

        s = notices.summary(name, args or {}, result or "", error) or {}
        store.execute("UPDATE agent_runs SET finished=?, status=?, result=?, title=?, text=?, link=? WHERE id=?",
                      (store.utcnow(), "error" if error else "ok", (error or result or "")[:1000],
                       s.get("title"), s.get("text"), s.get("link"), rid))
    except Exception as e:  # noqa: BLE001
        store.log("office", f"итог запуска «{name}» не записан: {e}", "warning")


def step_recorder(on_step=None):
    """Для brain.stream: шаги Claude — в запуск задания, если оно идёт в этом потоке, и дальше — on_step."""
    if not getattr(_local, "run", None):
        return on_step

    def step(tool: str, params: dict) -> None:
        try:
            from opsdash import chat

            add_step(chat.step_label(tool, params))
        except Exception:  # noqa: BLE001 — учёт шагов не должен мешать Claude
            pass
        if on_step:
            on_step(tool, params)

    return step


def interrupted() -> None:
    """PULSE перезапустился: запуски, оставшиеся «в работе», прерваны."""
    store.execute("UPDATE agent_runs SET status='error', finished=?, result='Прервано перезапуском PULSE', "
                  "title='Прервано перезапуском PULSE' WHERE status='running'", (store.utcnow(),))


def prune() -> None:
    since = (datetime.now(timezone.utc) - timedelta(days=RUNS_KEEP_DAYS)).replace(microsecond=0).isoformat()
    store.execute("DELETE FROM agent_runs WHERE started < ?", (since,))


def pulse(settings: dict | None = None) -> list[dict]:
    """Рабочие места офиса PULSE: состояние, что делает сейчас, последний итог, история, когда следующий запуск."""
    from opsdash import jobs, notices

    settings = settings or config.load_settings()
    state = {j["name"]: j for j in store.rows("SELECT * FROM jobs")}
    queued = {key.split("|")[0] for key in jobs.queued()}
    details = {r["name"]: r["detail"] for r in notices.running()}
    out = []
    from opsdash import autorun

    for desk in DESKS:
        names = desk["jobs"]
        runs = [_run(r) for r in store.rows(f"SELECT * FROM agent_runs WHERE job IN ({','.join('?' * len(names))}) "
                                            "ORDER BY id DESC LIMIT 12", names)]
        if desk["key"] == "autorun" and not runs and not autorun.enabled(settings):
            continue  # модуль по желанию: пока выключен и ни разу не работал — места нет
        busy = [n for n in names if (state.get(n) or {}).get("running")]
        current = next((r for r in runs if r["status"] == "running" and r["job"] in busy), None)
        if busy and not current:  # запущено до появления офиса — шагов нет, но видно, что работает
            current = {"job": busy[0], "what": _job_title(busy[0]), "steps": [], "started": state[busy[0]]["last_run"]}
        done = [r for r in runs if r is not current and r["status"] != "running"]
        off = _off(desk["key"], settings)
        if current:
            st = "working"
        elif any(n in queued for n in names):
            st = "queued"
        elif done and done[0]["status"] == "error":
            st = "error"
        else:
            st = "off" if off and not done else "idle"
        if key_archived := (desk["key"] == "kb" and not config.section_on("kb", settings)):
            desk = {**desk, "run": [], "link": ("/settings?tab=archive", "Включить")}  # раздел в архиве — запускать нечего
        out.append({**desk, "state": st, "state_title": STATES[st], "current": current, "archived": key_archived,
                    "detail": details.get(current["job"], "") if current else "", "last": done[0] if done else None,
                    "history": done[:10], "off": off, "next": "" if off else _next(desk["key"], settings)})
    out.append(_courier(settings, state, queued))
    return out


def _job_title(name: str) -> str:
    from opsdash import jobs

    return jobs.TITLES.get(name, name).replace(" (Claude)", "")


def _run(r: dict) -> dict:
    args = store.loads(r["args"], {})
    what = _job_title(r["job"])
    if args.get("meeting_id"):
        m = store.row("SELECT title FROM meetings WHERE id=?", (args["meeting_id"],))
        what += f" «{m['title']}»" if m and m["title"] else ""
    elif args.get("when"):
        what = f"{args['when'].capitalize()} дайджест"
    elif args.get("run_id"):
        t = store.row("SELECT c.title, c.what FROM agent_autoruns a JOIN commitments c ON c.id = a.commitment_id "
                      "WHERE a.id=?", (args["run_id"],))
        if t:
            from opsdash import records

            what = f"Агент: «{records.headline(t)}»"
    started, finished = store.parse_ts(r["started"]), store.parse_ts(r["finished"])
    return {**r, "args": args, "what": what, "steps": store.loads(r["steps"], []),
            "duration": _duration((finished - started).total_seconds()) if started and finished else ""}


def _duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{max(s, 1)} с"
    if s < 3600:
        return f"{s // 60} мин"
    return f"{s // 3600} ч {s % 3600 // 60} мин"


def _off(key: str, settings: dict) -> str:
    """Почему рабочее место не работает (ничего не подключено) — или пусто."""
    if key == "bot" and not settings["telegram_bot"].get("enabled"):
        return "Telegram-бот не подключён"
    if key == "briefs" and not settings["briefs"].get("enabled"):
        return "Брифы выключены"
    if key == "kb" and not config.section_on("kb", settings):
        return "В архиве вместе с разделом «База знаний»"
    if key == "autorun":
        from opsdash import autorun

        if not autorun.enabled(settings):
            return "Автозапуск выключен — Настройки → Офис"
    if key == "triage" and not any(settings[s].get("enabled") for s in ("telegram", "ymessenger", "pachca", "slack", "mail", "gmail", "imap")):
        return "Не подключены ни мессенджеры, ни почта"
    return ""


def _next(key: str, settings: dict) -> str:
    """Когда рабочее место возьмётся за работу в следующий раз — по расписанию из настроек."""
    from opsdash import jobs

    sch = settings["schedule"]
    if key == "triage":
        unread = store.scalar("SELECT COUNT(*) FROM messages WHERE processed=0") or 0
        if not unread:
            return "когда придут новые сообщения"
        if not jobs.in_work_hours(settings):
            return f"в рабочее время — ждут {unread} новых"
        last = store.parse_ts((store.row("SELECT last_run FROM jobs WHERE name='triage'") or {}).get("last_run"))
        at = last + timedelta(minutes=int(sch["triage_minutes"])) if last else None
        if not at or at <= datetime.now(timezone.utc):
            return f"вот-вот — ждут {unread} новых"
        return f"{_when(at, settings)} — ждут {unread} новых"
    if key == "meetings":
        return "после расшифровки каждой записи"
    if key == "transcribe":
        n = store.scalar("SELECT COUNT(*) FROM meetings WHERE status='new'") or 0
        return f"в очереди записей: {n}" if n else "когда появится новая запись"
    if key == "briefs":
        return f"смотрит календарь каждые {sch.get('briefs_minutes') or 60} мин в рабочее время"
    if key == "digests":
        times = [(at, title) for k, title in (("digest_morning", "утренний"), ("digest_evening", "вечерний"))
                 if sch.get(k) and (at := _next_at(sch[k], settings))]
        if times:
            at, title = min(times)
            return f"{title} дайджест — {_when(at, settings)}"
        return "дайджесты выключены в расписании"
    if key == "kb":
        at = sch.get("anthology_weekly") and _next_at(sch["anthology_weekly"], settings, weekday=5)
        return f"обзор недели — {_when(at, settings)}" if at else "по кнопке"
    if key == "bot":
        return "когда напишете боту"
    if key == "chat":
        return "когда спросите"
    if key == "autorun":
        from opsdash import autorun

        o = autorun._settings(settings)
        queue = store.scalar("SELECT COUNT(*) FROM agent_autoruns WHERE status IN ('brief', 'queued')") or 0
        left = max(0, int(o.get("per_day") or 0) - autorun.started_today(settings))
        if not autorun.in_window(settings):
            return f"с {o.get('start')} в рабочие дни" + (f" — в очереди {queue}" if queue else "")
        if not left:
            return "сегодня лимит запусков выбран — завтра"
        return f"в очереди {queue}, сегодня ещё {left}" if queue else f"когда появятся задачи для агента, сегодня ещё {left}"
    return ""


def _next_at(at, settings: dict, weekday: int | None = None) -> datetime | None:
    """Ближайший момент «в ЧЧ:ММ» — в рабочий день или в день недели weekday (1 — понедельник)."""
    try:
        hh, mm = (int(x) for x in config.hhmm(at).split(":"))
    except (ValueError, AttributeError):
        return None
    now = config.now(settings)
    days = (settings["owner"].get("work_hours") or {}).get("days") or [1, 2, 3, 4, 5]
    for i in range(8):
        d = (now + timedelta(days=i)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if d > now and (d.isoweekday() == weekday if weekday else d.isoweekday() in days):
            return d
    return None


def _when(at: datetime, settings: dict) -> str:
    local = at.astimezone(config.tz(settings))
    days = (local.date() - config.now(settings).date()).days
    day = {0: "сегодня", 1: "завтра"}.get(days) or WEEKDAYS[local.weekday()]
    return f"{day} в {local:%H:%M}"


def _courier(settings: dict, state: dict, queued: set) -> dict:
    """«Курьер»: сборщики сообщений, задач и календаря — когда забирали и нет ли ошибок."""
    sources = []
    for name, section, title in COURIER:
        if not settings[section].get("enabled"):
            continue
        j = state.get(name) or {}
        failed = j.get("last_error") and (not j.get("last_ok") or j["last_ok"] < (j.get("last_run") or ""))
        sources.append({"job": name, "title": title, "last": j.get("last_run"), "running": bool(j.get("running")),
                        "error": (j.get("last_error") or "").splitlines()[0][:200] if failed else ""})
    st = ("working" if any(s["running"] for s in sources) else "queued" if any(s["job"] in queued for s in sources)
          else "error" if any(s["error"] for s in sources) else "idle" if sources else "off")
    return {"key": "courier", "title": "Курьер", "what": "Забирает новые сообщения, задачи Kaiten и календарь, без Claude",
            "jobs": [s["job"] for s in sources], "run": [], "link": ("/journal", "Журнал"), "state": st,
            "state_title": STATES[st], "current": None, "detail": "", "last": None, "history": [], "sources": sources,
            "off": "" if sources else "Ничего не подключено",
            "next": f"каждые {settings['schedule']['collect_minutes']} мин" if sources else ""}


# --- офисы в папках: сессии Claude Code ---------------------------------------------------------

ACTIVE = timedelta(minutes=3)      # без новых записей дольше — Claude не работает (закрыли приложение, сбой)
STALE_TOOL = timedelta(minutes=5)  # инструмент без ответа дольше — скорее всего, ждёт разрешения
WAITING = timedelta(hours=2)       # ответил недавно — «ждёт ответа»; раньше — сессия просто не активна
HEAD = 256 * 1024                  # где искать папку сессии, прежде чем читать журнал целиком
SHOWN_STEPS = 40
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SILENT_TOOLS = ("ToolSearch", "TodoWrite", "update_plan", "wrap_up", "mark_chapter")  # служебные — не шаги
# для индекса поручений (opsdash.agents): первый промт целиком, следующие реплики человека, последний ответ
FIRST_PROMPT = 20000
ASKS, ASK_CHARS = 10, 500
ANSWER = 2000
# нужные записи журнала — прежде чем разбирать JSON строки целиком (Claude Code пишет без пробелов, но мало ли)
_WANTED = re.compile(rb'"type": ?"(?:assistant|user|custom-title)"')
_CWD = re.compile(rb'"cwd": ?"')

_files: dict[str, dict] = {}  # путь журнала → {pos, size, mtime, s}: разобранное и докуда дочитано
_cwds: dict[str, str] = {}    # путь журнала → папка сессии
_files_lock = threading.Lock()


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _norm(path: str) -> str:
    """Путь для сравнения: в журналах и в настройках кириллица может быть записана по-разному (NFC / NFD)."""
    return os.path.normcase(unicodedata.normalize("NFC", os.path.abspath(os.path.expanduser(path)))).rstrip(os.sep)


def _below(path: str, root: str) -> list[str]:
    """Папки пути внутри root (путь уже проверен _inside) — как они записаны: _norm на Windows опускает регистр
    букв, а это имена проектов."""
    return list(Path(unicodedata.normalize("NFC", os.path.abspath(os.path.expanduser(path)))).parts[len(Path(_norm(root)).parts):])


def _inside(path: str, root: str) -> bool:
    p, r = _norm(path), _norm(root)
    return p == r or p.startswith(r + os.sep)


def step_label(tool: str, params: dict) -> str:
    """Что делает Claude Code — коротко, для карточки сессии. Пусто — служебный шаг, не показываем."""
    p = params or {}
    if tool.endswith(SILENT_TOOLS):
        return ""
    if tool == "Bash":
        desc = (p.get("description") or "").strip()
        cmd = (p.get("command") or "").strip().split()
        return desc[:140] if desc else f"Выполняет команду {cmd[0]}" if cmd else "Выполняет команду"
    name = Path(p.get("file_path") or p.get("notebook_path") or "").name
    if tool == "Read":
        return f"Читает «{name}»" if name else "Читает файл"
    if tool == "Write":
        return f"Пишет «{name}»" if name else "Пишет файл"
    if tool in WRITE_TOOLS:
        return f"Правит «{name}»" if name else "Правит файл"
    if tool == "Grep":
        return f"Ищет «{str(p.get('pattern') or '')[:60]}»"
    if tool == "Glob":
        return f"Ищет файлы {str(p.get('pattern') or '')[:60]}"
    if tool in ("Agent", "Task"):
        return f"Поручает субагенту: {p.get('description') or 'задачу'}"
    if tool == "Skill":
        return f"Открывает навык «{p.get('skill') or p.get('name') or ''}»"
    if tool == "WebSearch":
        return f"Ищет в интернете: {str(p.get('query') or '')[:80]}"
    if tool == "WebFetch":
        return f"Открывает страницу {urlparse(str(p.get('url') or '')).netloc}"
    if tool in ("SendUserFile", "Artifact"):
        return "Показывает результат" if tool == "SendUserFile" else "Публикует страницу"
    if tool.startswith("mcp__ccd_"):  # служебное приложения Claude: главы, план, сессии
        return ""
    if "browser" in tool.lower() or "chrome" in tool.lower():
        return "Работает в браузере"
    if tool.startswith("mcp__"):
        return "Инструмент: " + tool.rsplit("__", 1)[-1].replace("_", " ").replace("-", " ")
    return tool


def desktop_dir() -> Path:
    """Где приложение Claude хранит свои сессии Claude Code (вкладка Code)."""
    from opsdash import brain

    dirs = [d / "claude-code-sessions" for d in brain.app_dirs()]
    return next((d for d in dirs if d.exists()), dirs[0])


_desktop: dict[str, tuple] = {}  # файл сессии приложения → (mtime, номер журнала Claude Code, сведения о ней)
_DESKTOP_ID = re.compile(r"^local_[A-Za-z0-9-]{1,64}$")  # такие номера приложение принимает в ссылке


def desktop_sessions() -> dict[str, dict]:
    """Сессии приложения Claude: номер журнала Claude Code → {id: local_…, archived, status, needs, seen}.
    Открыть сессию в приложении — ссылка claude://code/continue?session=<id>. status — итог последнего хода, как его
    оценило само приложение (completed — готово, review_ready — на проверку, blocked — нужно действие человека, needs —
    какое); seen — вы открывали сессию после её последнего ответа. Только чтение; что не разобрали — пропускаем."""
    out = {}
    for f in desktop_dir().glob("*/*/local_*.json"):
        key = str(f)
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        c = _desktop.get(key)
        if not c or c[0] != mtime:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            summary = d.get("postTurnSummary") if isinstance(d.get("postTurnSummary"), dict) else {}
            fresh = bool(summary) and (d.get("postTurnSummaryFor") or summary.get("summarizes_uuid")) == d.get("lastAssistantUuid")
            status = str(summary.get("status_category") or "") if fresh else ""  # итог не последнего хода — не верим
            c = _desktop[key] = (mtime, str(d.get("cliSessionId") or ""), {
                "id": str(d.get("sessionId") or ""), "archived": bool(d.get("isArchived")), "status": status,
                "needs": str(summary.get("needs_action") or "")[:300] if status == "blocked" else "",
                "detail": str(summary.get("status_detail") or "")[:300] if fresh else "",  # итог хода одной строкой
                "title": str(d.get("title") or "").strip()[:200], "starred": bool(d.get("isStarred")),
                "seen": (d.get("lastFocusedAt") or 0) >= (d.get("lastActivityAt") or 0) > 0})
        if c[1] and _DESKTOP_ID.match(c[2]["id"]):
            out[c[1]] = c[2]
    return out


def _blank() -> dict:
    return {"cwd": "", "entry": "", "title": "", "prompt": "", "first": None, "last": None, "turn": "", "pending": {},
            "steps": [], "tools": 0, "prompts": 0, "written": [], "touched": Counter(), "model": "", "agents": 0,
            "first_prompt": "", "asks": [], "skills": [], "answer": "", "asked": None}


def _feed(s: dict, raw: bytes, sub: bool) -> None:
    """Одна строка журнала Claude Code → состояние сессии."""
    if not _WANTED.search(raw):
        return  # служебные записи (снимки запросов, файлов) — большие и нам не нужны
    try:
        d = json.loads(raw)
    except ValueError:
        return
    kind = d.get("type")
    if kind == "custom-title":
        s["title"] = (d.get("customTitle") or "").strip() or s["title"]
        return
    if kind not in ("assistant", "user") or (d.get("isSidechain") and not sub):
        return
    at = d.get("timestamp") or s["last"]
    s["first"], s["last"] = s["first"] or at, at
    s["cwd"] = d.get("cwd") or s["cwd"]
    s["entry"] = d.get("entrypoint") or s["entry"]  # claude-desktop, cli; sdk-… — запуск без человека (claude -p)
    message = d.get("message") or {}
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else \
        [b for b in content or [] if isinstance(b, dict)]
    if kind == "user":
        for b in blocks:
            if b.get("type") == "tool_result":
                s["pending"].pop(b.get("tool_use_id"), None)
                s["turn"] = "open"
            elif b.get("type") == "text" and not d.get("isMeta"):
                text = (b.get("text") or "").strip()
                if text.startswith("[Request interrupted"):
                    s["turn"] = "stopped"
                    s["pending"].clear()
                elif text and not text.startswith("<"):  # <command-name>, <system-reminder> — не вопрос человека
                    s["prompts"] += 1
                    s["asked"] = at  # с этого вопроса идёт текущий ход
                    s["prompt"] = s["prompt"] or text[:300]
                    if s["prompts"] == 1:
                        s["first_prompt"] = text[:FIRST_PROMPT]
                    elif len(s["asks"]) < ASKS:  # что человек дописал потом — чего не хватило в постановке
                        s["asks"].append(text[:ASK_CHARS])
                    s["turn"] = "open"
        return
    s["model"] = message.get("model") or s["model"]
    for b in blocks:
        if b.get("type") == "tool_use":
            name, params = b.get("name") or "", b.get("input") or {}
            s["tools"] += 1
            s["pending"][b.get("id")] = at
            s["turn"] = "open"
            s["agents"] += name in ("Agent", "Task")
            skill = str(params.get("skill") or params.get("name") or "") if name == "Skill" else ""
            if skill and skill not in s["skills"]:
                s["skills"].append(skill)
            path = params.get("file_path") or params.get("notebook_path") or ""
            if path:
                s["touched"][path] += 1
                if name in WRITE_TOOLS and path not in s["written"]:
                    s["written"].append(path)
            label = step_label(name, params)
            if label and (not s["steps"] or s["steps"][-1]["t"] != label):
                s["steps"].append({"t": label, "at": at})
                del s["steps"][:-SHOWN_STEPS]
        elif b.get("type") == "text" and (b.get("text") or "").strip():
            s["turn"] = "answered"
            s["answer"] = b["text"].strip()[:ANSWER]
        elif b.get("type") == "thinking":
            s["turn"] = "open"


def _cwd(path: Path) -> str:
    """Папка, в которой шла сессия, — из первых записей журнала (запоминаем)."""
    key = str(path)
    if key in _cwds:
        return _cwds[key]
    try:
        with path.open("rb") as f:
            head = f.read(HEAD)
    except OSError:
        return ""
    for raw in head.splitlines():
        if _CWD.search(raw):
            try:
                cwd = json.loads(raw).get("cwd") or ""
            except ValueError:
                continue
            if cwd:
                _cwds[key] = cwd
                return cwd
    if len(head) == HEAD:  # в начале большого журнала папки нет — больше не ищем; маленький перечитаем, когда допишется
        _cwds[key] = ""
    return ""


def _session(path: Path, sub: bool = False) -> dict | None:
    """Разобранный журнал; читаем только то, что дописано с прошлого раза."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    with _files_lock:
        c = _files.get(key)
        if c and c["size"] == st.st_size and c["mtime"] == st.st_mtime:
            return c["s"]
        if not c or st.st_size < c["pos"]:  # новый журнал или его переписали
            c = {"pos": 0, "s": _blank()}
        try:
            with path.open("rb") as f:
                f.seek(c["pos"])
                data = f.read()
        except OSError:
            return None
        end = data.rfind(b"\n") + 1  # недописанную последнюю строку дочитаем в следующий раз
        for raw in data[:end].splitlines():
            _feed(c["s"], raw, sub)
        c.update(pos=c["pos"] + end, size=st.st_size, mtime=st.st_mtime)
        _files[key] = c
        return c["s"]


def _state(s: dict, now: datetime, sub: bool = False, finished: bool | None = None) -> str:
    last = store.parse_ts(s["last"])
    if not last:
        return "rest"
    age = now - last
    if finished:
        return "done"
    if s["turn"] == "answered":  # ответил; запуск без человека (claude -p) ответа не ждёт — отвечать некому
        return "done" if sub else "waiting" if age < WAITING and not s["entry"].startswith("sdk") else "rest"
    if s["turn"] == "stopped":
        return "rest"
    if s["pending"]:
        oldest = min((t for t in map(store.parse_ts, s["pending"].values()) if t), default=last)
        if now - oldest < STALE_TOOL:
            return "working"
        return "blocked" if age < timedelta(hours=1) else "rest"
    return "working" if age < ACTIVE else "rest"


def _files_view(paths: list[str], root: Path, limit: int = 8) -> list[dict]:
    out = []
    for p in reversed(paths):
        if not _inside(p, str(root)) or not Path(p).exists():
            continue
        out.append({"path": p, "name": Path(p).name, "rel": os.path.relpath(p, root)})
        if len(out) >= limit:
            break
    return out


def _subagents(journal: Path, root: Path, now: datetime) -> list[dict]:
    out = []
    for f in sorted((journal.parent / journal.stem / "subagents").glob("agent-*.jsonl")):
        s = _session(f, sub=True)
        if not s or not s["last"]:
            continue
        try:
            meta = json.loads(f.with_name(f.stem + ".meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        st = _state(s, now, sub=True, finished=meta.get("finished") is True)
        out.append({"id": f.stem.removeprefix("agent-"), "title": meta.get("description") or s["prompt"][:80] or "Субагент",
                    "kind": meta.get("agentType") or "", "state": st, "state_title": STATES[st], "first": s["first"],
                    "last": s["last"], "steps": s["steps"][-5:], "tools": s["tools"], "files": _files_view(s["written"], root, 5)})
    return sorted(out, key=lambda a: a["last"] or "", reverse=True)


def _room(s: dict, root: Path) -> str:
    """Проект (папка первого уровня), в котором работала сессия: по её папке, иначе — по файлам, которые она
    трогала. Пусто — сама папка офиса."""
    if s["cwd"] and _inside(s["cwd"], str(root)) and _below(s["cwd"], str(root)):
        return _below(s["cwd"], str(root))[0]
    rooms = Counter()
    for p, n in s["touched"].items():
        if _inside(p, str(root)):
            parts = _below(p, str(root))
            if len(parts) > 1:
                rooms[parts[0]] += n
    return rooms.most_common(1)[0][0] if rooms else ""


_pulse_dirs: dict[str, bool] = {}


def _pulse_home(path: str) -> bool:
    """Папка — программа PULSE (другая установка или рабочая копия кода): её фоновые запуски Claude — служебные."""
    if path not in _pulse_dirs:
        _pulse_dirs[path] = (Path(path) / "opsdash" / "office.py").is_file()
    return _pulse_dirs[path]


def hidden(settings: dict) -> set[str]:
    """Проекты, которые в «Офисе» (и в опыте для поручений агенту) не показываем."""
    return {unicodedata.normalize("NFC", h.strip()).casefold() for h in settings["office"].get("hide") or [] if h.strip()}


def sessions(root: Path, since: float, hide: set[str] = frozenset(), wanted=None) -> Iterator[tuple[Path, dict, str]]:
    """Сессии Claude Code в папке root (и её проектах), которые менялись после since: (журнал, разбор, проект).
    Пустые, фоновые запуски самого PULSE и скрытые проекты пропускаем. wanted(журнал) — разбирать ли журнал
    (индекс поручений не перечитывает неизменившиеся). Общее у «Офиса» и индекса поручений (opsdash.agents)."""
    now = datetime.now(timezone.utc)
    for journal in (claude_dir() / "projects").glob("*/*.jsonl"):
        try:
            if journal.stat().st_mtime < since:
                continue
        except OSError:
            continue
        cwd = _cwd(journal)
        if not cwd or not _inside(cwd, str(root)) or (wanted and not wanted(journal)):
            continue
        s = _session(journal)
        if not s or not (s["prompts"] or s["tools"]) or (store.parse_ts(s["last"]) or now).timestamp() < since:
            continue  # пустая или давняя: приложение Claude иногда дописывает в старые журналы служебное
        if s["entry"].startswith("sdk") and (_inside(s["cwd"] or cwd, str(config.APP_DIR)) or _pulse_home(s["cwd"] or cwd)):
            continue  # фоновые запуски самого PULSE (разбор сообщений, дайджесты, «Спросить Claude») — они в офисе PULSE
        room = _room(s, root)
        if room == ".claude":
            room = ""  # служебная папка проекта (рабочие копии, навыки) — это сам проект
        if room.casefold() in hide:
            continue
        yield journal, s, room


# --- доска: открытые сессии агентов --------------------------------------------------------------

LANES = {"now": "Работают", "you": "Ждут вас", "done": "Закончили"}
FINISHED = ("completed", "review_ready")  # итог хода по оценке приложения Claude: готово или на проверку
DISMISS_KEEP = timedelta(days=61)  # «Убрать» помним дольше, чем «Офис» вообще показывает сессии (до 60 дней)
_WORKTREE = re.compile(r"[\\/]\.claude[\\/]worktrees[\\/]([^\\/]+)")


def _turn_title(st: str, status: str, needs: str, stopped: bool) -> str:
    """Состояние сессии словами — для строки на доске."""
    if st == "working":
        return "работает"
    if needs:
        return "нужно от вас"
    if st == "blocked":
        return "ждёт разрешения?"
    if st == "waiting":
        return "ответил, ждёт вас"
    if status == "review_ready":
        return "на проверку"
    if status == "completed":
        return "готово"
    return "остановлена" if stopped else "не активна"


def _first_line(text: str, limit: int = 220) -> str:
    """Первая содержательная строка ответа агента — без разметки Markdown."""
    for line in (text or "").splitlines():
        line = re.sub(r"[*_`#>|]+", "", line).strip(" -—•")
        if len(line) > 3:
            return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return ""


def _day(ts: str | None, settings: dict) -> str:
    """День последнего хода для группы «Закончили»: «Сегодня», «Вчера» или ДД.ММ."""
    at = store.parse_ts(ts)
    if not at:
        return ""
    local = at.astimezone(config.tz(settings)).date()
    return {0: "Сегодня", 1: "Вчера"}.get((config.now(settings).date() - local).days) or f"{local:%d.%m}"


def _card(journal: Path, s: dict, root: Path, room: str, mine: dict | None, now: datetime, tasks: dict,
          settings: dict, engine: str = "claude", chatgpt: bool = False) -> dict:
    """Сессия для доски: где идёт, в каком она состоянии, что сказала напоследок и что с ней можно сделать."""
    from opsdash import agents

    sid = agents._sid(journal)
    subs = _subagents(journal, root, now) if engine == "claude" else []
    st = _state(s, now)
    if st != "working" and any(a["state"] == "working" for a in subs):
        st = "working"
    status = (mine or {}).get("status") or ""
    seen = (mine or {}).get("seen", True)
    if st == "waiting" and mine and (seen or status in FINISHED):
        st = "rest"  # приложение знает лучше: всё готово или вы уже открывали сессию после ответа
    needs = (mine or {}).get("needs") or ""
    if st == "working":
        lane = "now"
    elif st in ("waiting", "blocked") or status == "blocked" or (status == "review_ready" and not seen):
        lane = "you"
    else:
        lane = "done"
    wt = _WORKTREE.search(s["cwd"] or "")
    home = root / room if room else root
    if engine == "codex":  # тред Codex открывает приложение ChatGPT; без него — Codex CLI в Терминале
        link = f"codex://threads/{sid.removeprefix('codex-')}" if chatgpt else ""
    else:
        link = f"claude://code/continue?session={mine['id']}" if mine and not mine["archived"] else ""
    title = (mine or {}).get("title") or s["title"] or (s["prompt"].splitlines()[0][:120] if s["prompt"] else "") \
        or "Без названия"
    started = store.parse_ts(s["asked"] or s["first"])
    return {
        "id": sid, "engine": engine, "title": title, "lane": lane, "state": st,
        "state_title": _turn_title(st, status, needs, s["turn"] == "stopped"), "status": status, "seen": seen,
        "starred": bool((mine or {}).get("starred")), "needs": needs,
        "detail": (mine or {}).get("detail") or "", "said": _first_line(s["answer"]),
        "step": s["steps"][-1]["t"] if s["steps"] else "", "steps": s["steps"][-8:],
        "agents": subs, "agents_working": [a for a in subs if a["state"] == "working"],
        "folder": root.name or str(root), "project": room or root.name or str(root), "room": room,
        "key": f"{root.name}/{room}", "home": str(home), "cwd": s["cwd"] or str(home),
        "worktree": wt.group(1) if wt else "",
        "files": _files_view(s["written"], root, 6), "tools": s["tools"], "prompts": s["prompts"],
        "model": (s["model"] or "").replace("claude-", ""), "first": s["first"], "last": s["last"],
        "day": _day(s["last"], settings),
        "since": _duration((now - started).total_seconds()) if st == "working" and started else "",
        "link": link, "resume": not link and bool(s["cwd"]),
        "task": tasks.get(sid), "headless": s["entry"].startswith("sdk") or s["entry"] == "codex-exec",
    }


def _cards(settings: dict) -> tuple[list[dict], int]:
    """Все сессии в папках «Офиса» за последние дни (кроме архива приложения Claude) и сколько их в архиве."""
    from opsdash import agents

    days = int(settings["office"].get("days") or 7)
    now = datetime.now(timezone.utc)
    since = now.timestamp() - days * 86400
    roots = [config.resolve_path(f) for f in settings["office"].get("folders") or []]
    hide = hidden(settings)
    app = desktop_sessions()
    tasks = agents.task_of_sessions()
    chatgpt = agents.chatgpt_app()
    gone = store.get_state("office_dismissed") or {}
    cards, taken, archived = [], set(), 0
    found = [(j, s, room, root, "claude") for root in roots for j, s, room in sessions(root, since, hide)]
    found += [(j, s, room, root, "codex") for j, s, room, root in agents.codex_sessions(roots, since, hide)]
    for journal, s, room, root, engine in found:
        sid = agents._sid(journal)
        if sid in taken:  # папки вложены друг в друга — сессию уже взяли
            continue
        taken.add(sid)
        mine = app.get(journal.stem) if engine == "claude" else None
        if mine and mine["archived"]:
            archived += 1
            continue
        c = _card(journal, s, root, room, mine, now, tasks, settings, engine, chatgpt)
        if c["headless"] and c["lane"] != "now":
            continue  # запуск без человека (claude -p, codex exec): после работы ему ничего не нужно
        c["dismissed"] = c["lane"] == "done" and bool(c["last"]) and gone.get(sid) == c["last"]
        cards.append(c)
    return cards, archived


def _new_links(path: str, chatgpt: bool) -> dict:
    """Ссылки «новая сессия в этой папке»: приложение Claude (вкладка Code) и, если есть, Codex в приложении ChatGPT."""
    return {"claude": "claude://code/new?" + urlencode([("folder", path)], quote_via=quote),
            "codex": "codex://threads/new?" + urlencode([("path", path)], quote_via=quote) if chatgpt else ""}


def board(settings: dict | None = None, project: str = "") -> dict:
    """Доска «Офиса»: сессии Claude Code и Codex в папках из настроек за последние дни — что работает, что ждёт
    вас, что закончилось. Сессии из архива приложения Claude и убранные с доски (пока в них нет нового хода) не
    показываем, только считаем. project — показать один проект (ключ «папка/проект»)."""
    from opsdash import agents

    settings = settings or config.load_settings()
    cards, archived = _cards(settings)
    chatgpt = agents.chatgpt_app()
    projects: dict[str, dict] = {}
    for c in cards:
        p = projects.setdefault(c["key"], {"key": c["key"], "name": c["project"], "folder": c["folder"],
                                           "path": c["home"], "now": 0, "you": 0, "done": 0, "last": "",
                                           "new": _new_links(c["home"], chatgpt)})
        if not c["dismissed"]:
            p[c["lane"]] += 1
        p["last"] = max(p["last"], c["last"] or "")
    project = project if project in projects else ""
    shown = [c for c in cards if not project or c["key"] == project]
    lanes = {lane: [c for c in shown if c["lane"] == lane and not c["dismissed"]] for lane in LANES}
    lanes["now"].sort(key=lambda c: c["last"] or "", reverse=True)
    for lane in ("you", "done"):  # новое, чего вы ещё не открывали, — сверху
        lanes[lane].sort(key=lambda c: (not c["seen"], c["last"] or ""), reverse=True)
    order = sorted(projects.values(), key=lambda p: (p["you"], p["now"], p["last"]), reverse=True)
    roots = [config.resolve_path(f) for f in settings["office"].get("folders") or []]
    folders = [{"name": r.name or str(r), "path": str(r), "exists": r.exists(), "new": _new_links(str(r), chatgpt)}
               for r in roots]
    places = []  # «Новая сессия»: проекты, где работали недавно, потом сами папки «Офиса»
    for p in sorted(projects.values(), key=lambda p: p["last"], reverse=True)[:8] + [f for f in folders if f["exists"]]:
        if all(x["path"] != p["path"] for x in places):
            places.append({"name": p["name"], "path": p["path"], "new": p["new"]})
    return {"lanes": lanes, "titles": LANES, "projects": order, "project": project, "folders": folders, "places": places,
            "days": int(settings["office"].get("days") or 7),
            "counts": {**{lane: len(v) for lane, v in lanes.items()}, "archived": archived,
                       "dismissed": sum(c["dismissed"] for c in shown),
                       "unseen": sum(not c["seen"] for c in lanes["done"]), "all": sum(not c["dismissed"] for c in cards)}}


def find_card(sid: str, settings: dict | None = None) -> dict | None:
    """Сессия доски по номеру — для действий с ней (только из папок «Офиса»)."""
    cards, _ = _cards(settings or config.load_settings())
    return next((c for c in cards if c["id"] == sid), None)


def dismiss(sid: str, settings: dict | None = None) -> dict:
    """«Убрать» закончившую сессию с доски. Вернётся сама, как только в ней появится новый ход: помним, каким был
    последний. В приложении Claude сессия остаётся как была."""
    c = find_card(sid, settings)
    if not c or c["lane"] != "done":
        raise ValueError("Этой сессии уже нет среди закончивших")
    cutoff = (datetime.now(timezone.utc) - DISMISS_KEEP).isoformat()
    gone = {k: v for k, v in (store.get_state("office_dismissed") or {}).items() if (v or "") >= cutoff}
    gone[sid] = c["last"]
    store.set_state("office_dismissed", gone)
    return c


def restore() -> int:
    """Вернуть на доску всё, что убрали. Сколько было убрано."""
    n = len(store.get_state("office_dismissed") or {})
    store.set_state("office_dismissed", {})
    return n


def resume(sid: str, settings: dict | None = None) -> str:
    """«Продолжить в Терминале»: окно Терминала в папке сессии, в нём `claude --resume <сессия>` (Codex —
    `codex resume <тред>`). Для сессий без ссылки в приложение: начатых в терминале. Отправляет вопросы человек."""
    from opsdash import brain, codex

    settings = settings or config.load_settings()
    c = find_card(sid, settings)
    if not c:
        raise ValueError("Такой сессии нет в папках «Офиса»")
    if c["engine"] == "codex":
        exe, args = codex.find(settings), ["resume", sid.removeprefix("codex-")]
    else:
        exe, args = brain.find_claude(settings), ["--resume", sid]
    if not exe:
        raise ValueError(f"не нашла {'Codex CLI' if c['engine'] == 'codex' else 'Claude Code'} на этом компьютере")
    if not Path(c["cwd"]).is_dir():
        raise ValueError(f"папки сессии больше нет: {c['cwd']}")
    _terminal(c["cwd"], [exe, *args])
    return c["title"]


def _terminal(folder: str, cmd: list[str]) -> None:
    """Открыть окно терминала в папке и запустить в нём команду: Mac — файл .command, Windows — PowerShell."""
    script = config.DATA_DIR / "office" / "resume"
    script.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        quoted = lambda x: "'" + str(x).replace("'", "''") + "'"  # noqa: E731
        ps = script.with_suffix(".ps1")
        ps.write_text(f"Set-Location -LiteralPath {quoted(folder)}\n& {' '.join(quoted(x) for x in cmd)}\n",
                      encoding="utf-8-sig")  # Windows PowerShell читает UTF-8 только с BOM
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-File", str(ps)],
                         creationflags=0x00000010)  # CREATE_NEW_CONSOLE
        return
    line = f"cd {shlex.quote(folder)} && {' '.join(shlex.quote(x) for x in cmd)}"
    if sys.platform != "darwin":
        raise ValueError(f"выполните в терминале: {line}")
    command = script.with_suffix(".command")  # .command открывается в Терминале без лишних разрешений
    command.write_text(f"#!/bin/bash\ncd {shlex.quote(folder)} || exit 1\nexec {' '.join(shlex.quote(x) for x in cmd)}\n",
                       encoding="utf-8")
    command.chmod(0o700)
    subprocess.run(["open", str(command)], check=True, timeout=30)


def can_open(path: str, settings: dict | None = None) -> bool:
    """Открывать из офиса можно только то, что лежит в папках офисов."""
    settings = settings or config.load_settings()
    return bool(path) and Path(path).exists() and any(
        _inside(path, str(config.resolve_path(f))) for f in settings["office"].get("folders") or [])
