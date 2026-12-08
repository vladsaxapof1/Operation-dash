"""Настройки (config/settings.yaml) и секреты (secrets/.env).

Настройки — то, что можно показывать и менять в админке. Секреты (пароли,
токены, сессия Telegram) лежат отдельно и никогда не выводятся целиком.
"""

from __future__ import annotations

import copy
import functools
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


def root_dir() -> Path:
    env = os.environ.get("OPSDASH_HOME")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


ROOT = root_dir()  # данные и настройки
APP_DIR = Path(__file__).resolve().parent.parent  # программа: CLAUDE.md, навыки, документация
CONFIG_DIR = ROOT / "config"
SECRETS_DIR = ROOT / "secrets"
DATA_DIR = ROOT / "data"
SETTINGS_FILE = CONFIG_DIR / "settings.yaml"
SECRETS_FILE = SECRETS_DIR / ".env"
DB_FILE = DATA_DIR / "ops.db"
MEETINGS_DIR = DATA_DIR / "meetings"
RECORDINGS_DIR = DATA_DIR / "recordings"
MODELS_DIR = DATA_DIR / "models"
LOGS_DIR = DATA_DIR / "logs"

DEFAULTS: dict = {
    "owner": {
        "name": "",
        "timezone": "Europe/Moscow",
        "work_hours": {"start": "09:00", "end": "20:00", "days": [1, 2, 3, 4, 5]},
    },
    "web": {"port": 8765, "theme": "system", "design": "v3"},  # theme: system / light / dark; design: v3 / classic
    # web.motion (анимации нового дизайна): normal / fast / off; нет ключа — как в системе («уменьшить движение»)
    # архивные разделы (PULSE 2.0): нет в меню, страницы не открываются, их задания не запускаются; данные в data/
    # остаются. Включить — Настройки → Архивные разделы. archived_at — когда выключили кнопкой (пусто — с версии 2.0)
    "sections": {"docs": "archived", "kb": "archived", "archived_at": {}},
    # откуда брать новые версии PULSE (opsdash.updates); закрытый репозиторий — с токеном GITHUB_TOKEN в secrets
    "updates": {"repo": "vladsaxapof1/Operation-dash", "branch": "claude/pult-v1", "auto_check": True},
    "claude": {
        "path": "",
        "model_meetings": "opus",
        "model_triage": "sonnet",
        "model_digest": "sonnet",
        "model_ask": "sonnet",
        "model_briefs": "sonnet",
        "chat_effort": "",  # «Спросить Claude»: сколько думать перед ответом (Настройки → Подключения → Claude), пусто — как решит Claude
        "timeout_minutes": 30,
    },
    # кто работает в PULSE: claude — Claude Code, chatgpt — Codex из приложения ChatGPT (opsdash.codex).
    # Одновременно — только один: переключили посреди задания — новый ждёт, пока прежний его закончит (brain.turn)
    "ai": {"engine": "claude"},
    # голосовой режим «Спросить» (opsdash.tts): голос Silero, темп и высота; model — модель Claude для новых голосовых чатов
    "voice_mode": {"voice": "eugene", "rate": "medium", "pitch": "medium", "model": "sonnet"},
    "chatgpt": {
        "path": "",
        "model": "",  # пусто — модель, которую Codex выбирает сам для аккаунта ChatGPT
    },
    "schedule": {
        "collect_minutes": 15,
        "triage_minutes": 120,
        "triage_batch": 50,  # или сразу, когда накопится столько новых сообщений (0 — только по таймеру)
        "kaiten_minutes": 30,
        "calendar_minutes": 30,
        "docs_minutes": 30,  # индекс рабочих документов
        "anthology_weekly": "16:00",  # по пятницам Claude предлагает решения, уроки и удачи недели
        "context_weekly": "08:00",  # по понедельникам Claude обновляет раздел «О компании» сводки контекста
        "lessons_weekly": "15:30",
        "decisions_weekly": "09:00",  # по понедельникам Claude собирает цепочки решений по темам  # по пятницам Claude ищет повторы в ваших «Нет» и предлагает правила навыкам
        "projects_weekly": "08:30",  # по понедельникам Claude собирает задачи в проекты, связи «ждёт», дубли
        "style_weekly": "17:00",  # по пятницам Claude обновляет карточку вашего стиля ответов (opsdash.style)
        "digest_morning": "09:00",
        "digest_evening": "18:30",
        "stale_check": "10:00",
        "weekly_day": 5,  # итоги недели: день (1 — понедельник … 7 — воскресенье) и время
        "weekly_time": "18:00",
        "groups_digest": "19:00",  # сводка рабочих групп Telegram за день; пусто — не делать
        "briefs_minutes": 60,  # как часто проверять, к каким встречам нужен бриф
    },
    "briefs": {
        "enabled": True,
        "hours_ahead": 36,  # готовить бриф к встречам на ближайшие N часов
        # такие встречи не разбираем: это не встречи, а занятое время
        "ignore": ["тайм-аут", "обед", "фокус", "личное", "дорога", "не беспокоить"],
    },
    # «Реальность дня» (opsdash.day, Настройки → День): сколько времени на задачи есть между встречами
    "day": {
        # события, которые ставишь себе сам для работы: не занятость, а лучшее окно для задач (если нет других участников)
        "focus_titles": ["тайм-аут", "фокус", "focus", "работа с задачами"],
        "buffer_after_min": 10,  # после встречи с участниками — на хвосты
        "buffer_before_min": 10,  # перед встречей с готовым брифом — прочитать его
        "min_window_min": 25,  # окно короче — не рабочее: видно серым, в ёмкость не входит
        "lunch": "",  # «13:00-14:00»; пусто — без обеда
        "reply_min": 5,  # минут на каждый «нужен ответ»
        "tight_pct": 85,  # задач больше — «Плотно»
        "overload_pct": 110,  # больше — «Перегруз»
    },
    # задачи без движения (opsdash.quiet, Настройки → День): сколько рабочих дней без хода — и задача отмечается;
    # 0 — не отмечать
    "tasks": {
        "quiet_mine": 5,   # ваши задачи
        "quiet_to_me": 3,  # что вам должны
    },
    # карточка поверх всех окон за N минут до встречи: «Открыть Zoom», потом «Включите запись» (opsdash.meeting_alert,
    # Настройки → Подключения → Записи встреч); пока только macOS
    "meeting_alert": {"enabled": True, "minutes": 2},
    "reminders": {
        # напоминание коллеге по задаче «мне должны»: {имя}, {задача}, {срок}
        "template": "{имя}, привет! Напоминаю про «{задача}» ({срок}). Как продвигается?",
    },
    "recordings": {
        "folders": ["data/recordings"],
        "whisper_model": "large-v3-turbo",
        "engine": "auto",  # auto: MLX на Apple Silicon, иначе faster-whisper
        "device": "cpu",
        "language": "ru",
        "diarization": True,
        "diarization_threshold": 0.9,
        "auto_process": True,
        "hf_endpoint": "",
    },
    "telegram": {
        "enabled": False,
        "api_id": "",
        "phone": "",
        "include_all_private": False,
        "backfill_days": 5,  # первый разбор — за 5 дней (решение 06.11.2026)
    },
    "telegram_bot": {
        "enabled": False,
        "owner_chat_id": "",
        "quiet_hours": {"start": "21:00", "end": "08:30"},
    },
    "ymessenger": {"enabled": False, "my_login": ""},
    # персональный токен — в secrets (PACHCA_TOKEN); read_new_chats — чат, в который директора добавили после выбора
    # чатов (новый проектный канал), PULSE начинает читать сам и говорит об этом (решение 11.11.2026)
    "pachca": {"enabled": False, "read_new_chats": True},
    # Slack (opsdash.sources.slack): токен своего приложения — в secrets (SLACK_TOKEN); личные сообщения читаем все,
    # каналы — отмеченные
    "slack": {"enabled": False},
    # свои подключения через MCP (opsdash.mcp): {id: {preset, title, enabled, transport, command, args, url, values,
    # read_off, writes}}; ключи — в secrets (MCP_<ID>__<ИМЯ>)
    "mcp": {"servers": {}},
    "mail": {
        "enabled": False,
        "email": "",
        "host": "imap.yandex.ru",
        "folders": ["INBOX"],
        "include_sent": True,
        "backfill_days": 5,  # первый разбор — за 5 дней (решение 06.11.2026)
        "ignore_senders": ["noreply", "no-reply", "mailer-daemon", "notifications"],
    },
    "google_calendar": {"enabled": False},  # только чтение; секретные адреса iCal — в secrets (GOOGLE_CALENDAR_ICAL)
    "gmail": {  # второй ящик; «не обращать внимания» — общий список из mail
        "enabled": False,
        "email": "",
        "host": "imap.gmail.com",
        "folders": ["INBOX"],
        "include_sent": True,
        "primary_only": True,
        "backfill_days": 5,  # первый разбор — за 5 дней (решение 06.11.2026)
    },
    "imap": {  # «другой сервер» (MORE-2): любая почта по IMAP — Fastmail, iCloud, Zoho, корпоративная; пароль — IMAP_PASSWORD
        "enabled": False,
        "email": "",
        "login": "",  # если вход не по адресу почты
        "host": "",
        "port": 993,
        "folders": ["INBOX"],
        "include_sent": True,
        "backfill_days": 5,  # первый разбор — за 5 дней (решение 06.11.2026)
    },
    "caldav": {  # «другой сервер»: любой календарь по CalDAV — только чтение; пароль — CALDAV_OTHER_PASSWORD
        "enabled": False,
        "url": "",
        "login": "",
        "calendars": [],
    },
    "ics_calendar": {"enabled": False},  # календарь по ссылке .ics (Outlook, iCloud…) — только чтение; ссылки — ICS_CALENDAR_URLS
    "calendar": {
        "enabled": False,
        "login": "",
        "url": "https://caldav.yandex.ru",
        "calendars": [],
        "write_calendar": "",
        "days_back": 2,
        "days_ahead": 14,
    },
    "kaiten": {
        "enabled": False,
        "domain": "",
        "spaces": [],
        "exclude_boards": [],
        "stale_days": 3,
        "stale_states": [2],
        "stale_basis": "moved",
        "targets": [],
        "default_target": "",
        "nudge_text": "@{username}, карточка без движения {days} дн. Как продвигается? Есть ли блокеры?",
    },
    "knowledge": {
        "folders": [],
        # папки, которые не индексируем: служебные, код, черновики сборок
        "exclude": ["node_modules", "venv", "__pycache__", "_staging", "site", "dist", "build"],
    },
    # раздел «Офис»: папки, где вы сами работаете с Claude Code, — их сессии видно рядом с заданиями PULSE
    "office": {
        "folders": [],
        "hide": [],  # проекты (папки первого уровня), которые в офисе не показываем
        "days": 7,  # за сколько дней показывать сессии
        "agent_folder": "",  # «Поручить агенту»: папка по умолчанию, если похожих задач ещё не делали
    },
    # «Автозапуск агента» (opsdash.autorun, Настройки → Офис): задачи «можно поручить агенту» PULSE сам отдаёт агенту
    # (claude -p в папке проекта, писать — только в подпапку результата). Модуль по желанию, по умолчанию выключен.
    # kinds — вид задачи → auto (запускать сам) | off (не запускать); нет вида — по истории: сам, если агенту хватало
    # 1–2 реплик, иначе PULSE спросит «Запускать такие сам?»
    "autorun": {
        "enabled": False,
        "per_day": 3,           # запусков в день
        "timeout_minutes": 30,  # на один запуск
        "start": "09:00",       # окно времени, когда запускать
        "end": "20:00",
        "workdays": True,       # только в рабочие дни (Настройки → Основное)
        "model": "",            # модель Claude; пусто — как в Claude Code по умолчанию
        "kinds": {},
    },
    # напарник (opsdash.pair, docs/07-совместная-работа.md): общий контекст с одним коллегой. transport — folder
    # (общая папка, Syncthing) или node (командный узел, адрес и токен TEAM_NODE_TOKEN в secrets). key — ключ этого
    # PULSE в журнале операций: создаётся при включении. meetings_rule — встреча общая, если напарник в участниках
    # или встреча по общему проекту; meetings_ok — человек подтвердил, что расшифровки можно отдавать напарнику
    # meetings_since — встречи раньше этой даты (YYYY-MM-DD) по правилу не уходят: при включении — 30 дней назад
    "team": {"enabled": False, "transport": "folder", "folder": "", "node_url": "", "key": "",
             "meetings_rule": True, "meetings_ok": False, "meetings_since": ""},
    "autonomy": {
        "kaiten_create_for_me": "confirm",
        "kaiten_create_for_others": "confirm",
        "kaiten_comment": "confirm",
        "kaiten_update": "confirm",
        "calendar": "confirm",
        "task_done": "confirm",  # закрывать задачи PULSE, которые по встречам и переписке выглядят выполненными
        "attention_done": "confirm",  # убирать «нужен ответ», когда по её сообщению видно, что она ответила
        "task_meeting": "confirm",  # связывать задачу со встречей календаря, которая ей посвящена
        "task_wait": "confirm",  # отмечать, что задача ждёт другую задачу или событие (когда это не прозвучало прямо)
        "task_merge": "confirm",  # объединять задачи-дубли
        "task_log": "confirm",  # дописывать в ход задачи переписку, которая относится к ней только по теме
        "project_create": "confirm",  # собирать задачи в новый проект
        "people_org": "confirm",  # структура: кто кому подчиняется (opsdash.org) — только после «Да»
        "memory_agents": "confirm",  # «Память»: факты, которые прислали агенты (remember) — в память сразу или после «Да»
        "memory_merge": "confirm",  # объединять страницы памяти-дубли
    },
    # «Память» (opsdash.memory, Настройки → Память): факты, страницы знаний, карта
    "memory": {
        "enabled": True,
        "day": True,  # «Память дня»: вечером в рабочие дни факты из переписки за день (навык memory)
        "day_time": "18:00",  # до вечернего дайджеста — он скажет «узнал за день»
        "max_facts_meeting": 15,  # не больше фактов из одной встречи
        "max_facts_day": 40,  # и из переписки за день
        "embeddings": True,  # поиск и связи по смыслу, если модель скачана (opsdash.embed)
    },
    "notifications": {
        "meeting_processed": True,
        "urgent_immediately": True,
        "stale_pings": True,
        "max_stale_in_ping": 10,
        "groups_digest": False,  # присылать сводку групп в Telegram (в разделе «Дайджесты» она есть всегда)
    },
}

SECRET_KEYS = {
    "TELEGRAM_API_HASH": "Telegram: api_hash",
    "TELEGRAM_SESSION": "Telegram: сессия аккаунта",
    "TELEGRAM_BOT_TOKEN": "Telegram-бот: токен",
    "YM_BOT_TOKEN": "Яндекс Мессенджер: токен бота",
    "PACHCA_TOKEN": "Пачка: персональный токен",
    "MAIL_APP_PASSWORD": "Яндекс Почта: пароль приложения",
    "GMAIL_APP_PASSWORD": "Gmail: пароль приложения",
    "CALDAV_APP_PASSWORD": "Яндекс Календарь: пароль приложения",
    "GOOGLE_CALENDAR_ICAL": "Google Календарь: секретные адреса iCal",
    "KAITEN_TOKEN": "Kaiten: API-токен",
    "IMAP_PASSWORD": "Почта по IMAP: пароль",
    "CALDAV_OTHER_PASSWORD": "Календарь по CalDAV: пароль",
    "ICS_CALENDAR_URLS": "Календарь по ссылке: адреса .ics",
}

# Источники, которые PULSE собирает по расписанию. Ключ — раздел настроек и задание collect:<ключ>; every — какой
# интервал из «Расписания»; kind: messages (письма и сообщения), calendar (встречи), tasks (Kaiten).
# Сборщик и проверка — opsdash.sources.collector / checker. Новый источник — строка здесь и запись в connectors.yaml
SOURCES = {
    "telegram": {"title": "Telegram", "every": "collect_minutes", "kind": "messages"},
    "ymessenger": {"title": "Я.Мессенджер", "every": "collect_minutes", "kind": "messages"},
    "pachca": {"title": "Пачка", "every": "collect_minutes", "kind": "messages"},
    "slack": {"title": "Slack", "every": "collect_minutes", "kind": "messages"},
    "mail": {"title": "Почта", "every": "collect_minutes", "kind": "messages"},
    "gmail": {"title": "Gmail", "every": "collect_minutes", "kind": "messages"},
    "imap": {"title": "Почта по IMAP", "every": "collect_minutes", "kind": "messages"},
    "calendar": {"title": "Календарь", "every": "calendar_minutes", "kind": "calendar"},
    "google_calendar": {"title": "Google Календарь", "every": "calendar_minutes", "kind": "calendar"},
    "caldav": {"title": "Календарь CalDAV", "every": "calendar_minutes", "kind": "calendar"},
    "ics_calendar": {"title": "Календарь по ссылке", "every": "calendar_minutes", "kind": "calendar"},
    "kaiten": {"title": "Kaiten", "every": "kaiten_minutes", "kind": "tasks"},
}


def source_minutes(key: str, settings: dict) -> int:
    """Как часто собирать источник — из «Расписания»."""
    return int(settings["schedule"][SOURCES[key]["every"]])


def sources_of(kind: str) -> tuple[str, ...]:
    return tuple(k for k, s in SOURCES.items() if s["kind"] == kind)


def any_enabled(settings: dict, kind: str | None = None) -> bool:
    """Подключён ли хоть один источник (или хоть один календарь — kind="calendar")."""
    return any(settings[k].get("enabled") for k, s in SOURCES.items() if kind is None or s["kind"] == kind)

_lock = threading.RLock()


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


_cache: dict = {"key": None, "value": None}


def load_settings() -> dict:
    """Настройки с подстановкой значений по умолчанию. Файл перечитывается, только если изменился."""
    return copy.deepcopy(_settings_shared())


def _settings_shared() -> dict:
    """Те же настройки без копии — только читать (часовой пояс на каждой строке выдачи не должен копировать всё)."""
    with _lock:
        try:
            st = SETTINGS_FILE.stat()
            key = (str(SETTINGS_FILE), st.st_mtime_ns, st.st_size)
        except OSError:
            key = (str(SETTINGS_FILE), None, None)
        if _cache["key"] != key:
            user = {}
            if key[1] is not None:
                user = yaml.safe_load(SETTINGS_FILE.read_text(encoding="utf-8")) or {}
            _cache["key"], _cache["value"] = key, deep_merge(DEFAULTS, user)
        return _cache["value"]


def _replace(tmp: Path, target: Path) -> None:
    """os.replace с повторами: на Windows файл бывает ненадолго занят (антивирус, другой процесс)."""
    for attempt in range(20):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)


def save_settings(settings: dict) -> None:
    with _lock:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        header = (
            "# Настройки PULSE. Удобнее менять в админке: http://localhost:8765/settings\n"
            "# Пароли и токены здесь не хранятся — они в secrets/.env\n"
        )
        body = yaml.safe_dump(settings, allow_unicode=True, sort_keys=False, width=120)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(header + body, encoding="utf-8")
        _replace(tmp, SETTINGS_FILE)
        _cache["key"] = None


SECTIONS = {  # архивные разделы: название, что это, какие фоновые задания им принадлежат
    "docs": {"title": "Документы", "jobs": ["docs-index", "company-context"],
             "what": "Поиск по вашим презентациям, таблицам и документам; из них же Claude раз в неделю обновлял "
                     "раздел «О компании» в своей сводке контекста"},
    "kb": {"title": "База знаний", "jobs": ["anthology"],
           "what": "Решения, уроки и удачи — Claude по пятницам предлагал записи недели"},
}


def section_on(name: str, settings: dict | None = None) -> bool:
    """Раздел включён (не в архиве). Архивные — Документы и База знаний — по умолчанию в архиве."""
    return (settings or load_settings())["sections"].get(name) != "archived"


def archived_jobs(settings: dict | None = None) -> set[str]:
    """Фоновые задания архивных разделов — планировщик их не запускает, «Журнал» и «Офис» не показывают."""
    settings = settings or load_settings()
    return {job for name, sec in SECTIONS.items() if not section_on(name, settings) for job in sec["jobs"]}


def update_settings(section: str, values: dict) -> dict:
    with _lock:
        settings = load_settings()
        settings[section] = deep_merge(settings.get(section, {}), values)
        save_settings(settings)
        return settings


# --- секреты ---------------------------------------------------------------

def load_secrets() -> dict[str, str]:
    with _lock:
        out: dict[str, str] = {}
        if not SECRETS_FILE.exists():
            return out
        for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
        return out


def get_secret(key: str) -> str:
    return os.environ.get(key) or load_secrets().get(key, "")


def set_secret(key: str, value: str | None) -> None:
    with _lock:
        SECRETS_DIR.mkdir(parents=True, exist_ok=True)
        secrets = load_secrets()
        if value:
            secrets[key] = value.replace("\n", "").replace("\r", "")
        else:
            secrets.pop(key, None)
        lines = ["# Секреты PULSE. Не пересылайте этот файл и не кладите в облако."]
        lines += [f"{k}={v}" for k, v in secrets.items()]
        tmp = SECRETS_FILE.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _replace(tmp, SECRETS_FILE)


def mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return value[:3] + "••••" + value[-3:]


# --- время -----------------------------------------------------------------

def tz(settings: dict | None = None) -> ZoneInfo:
    name = (settings or _settings_shared())["owner"].get("timezone") or "Europe/Moscow"
    return _zone(name)


@functools.lru_cache(maxsize=16)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return ZoneInfo("Europe/Moscow")


def now(settings: dict | None = None) -> datetime:
    return datetime.now(tz(settings))


def hhmm(value, default: str = "") -> str:
    """Время из настроек → 'ЧЧ:ММ'. YAML превращает 18:30 без кавычек в число минут (1110)."""
    if value is None or value == "":
        return default
    if isinstance(value, int):
        return f"{value // 60:02d}:{value % 60:02d}"
    text = str(value).strip()
    if len(text) == 4 and text[1] == ":":
        text = "0" + text
    return text


def resolve_path(p: str) -> Path:
    """Путь из настроек: относительный — от корня проекта."""
    path = Path(os.path.expandvars(os.path.expanduser(p)))
    return path if path.is_absolute() else (ROOT / path)


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, SECRETS_DIR, DATA_DIR, MEETINGS_DIR, RECORDINGS_DIR, MODELS_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
