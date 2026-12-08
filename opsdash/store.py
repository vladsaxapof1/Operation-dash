"""Хранилище: один файл SQLite (data/ops.db).

Здесь живут сырые сообщения, зеркало Kaiten и календаря, а также то, что
создаёт Claude: обещания, «нужен ответ», предложения на подтверждение.
Разборы встреч лежат рядом файлами Markdown (data/meetings/...).
Все отметки времени хранятся в UTC в формате ISO.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager, nullcontext, suppress
from functools import lru_cache
from datetime import datetime, timezone
from typing import Any, Iterable

from opsdash import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (           -- рабочие документы из папок knowledge.folders (opsdash.docs)
    path TEXT PRIMARY KEY,
    folder TEXT,                     -- папка из настроек
    rel TEXT,                        -- путь внутри неё
    ext TEXT, title TEXT,
    size INTEGER, mtime REAL,
    status TEXT,                     -- indexed | error
    error TEXT, parts INTEGER, chars INTEGER,
    indexed_at TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    path UNINDEXED, part UNINDEXED, title, body,  -- part: «слайд 3», «лист «План»», «стр. 2»
    tokenize='unicode61 remove_diacritics 2', prefix='3 4'
);

CREATE TABLE IF NOT EXISTS memory_chunks (    -- «Вспомнить»: фрагменты сырого текста для поиска (opsdash.recall)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- msg — окно переписки | meet — окно расшифровки | sum — раздел разбора встречи
    src TEXT NOT NULL,               -- msg: <источник>:<chat_id>; meet, sum: id встречи
    title TEXT,                      -- чат или встреча
    ts TEXT,                         -- UTC: первое сообщение окна или начало встречи
    pos TEXT,                        -- [id первого сообщения] | [чч:мм:сс] | раздел разбора
    text TEXT NOT NULL,
    msg_ids TEXT,                    -- JSON: сообщения окна
    hash TEXT                        -- неизменный фрагмент при переиндексации остаётся (и его вектор тоже)
);
CREATE INDEX IF NOT EXISTS ix_memory_chunks_src ON memory_chunks(src, kind);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(   -- rowid = memory_chunks.id; текст — без регистра и «ё»
    body, title, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS chunk_entities (   -- о ком или о чём фрагмент: по словарю псевдонимов (opsdash.memory)
    chunk_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    PRIMARY KEY (chunk_id, entity_id)
);
CREATE INDEX IF NOT EXISTS ix_chunk_entities_entity ON chunk_entities(entity_id);
CREATE TABLE IF NOT EXISTS recall_log (       -- журнал «Вспомнить»: кто спросил, что, сколько нашлось и каким способом
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    who TEXT,                        -- навык (chat, ask, triage…), mcp, cli
    query TEXT, about TEXT, kinds TEXT,
    found TEXT,                      -- JSON {вид: сколько}
    mode TEXT,                       -- слова | слова + смысл
    ms REAL
);

CREATE TABLE IF NOT EXISTS entities (         -- о ком или о чём факты: человек, компания, проект… (opsdash.memory)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,                       -- person | company | product | project | metric | system | team | other
    name TEXT NOT NULL,
    aliases TEXT DEFAULT '[]',       -- JSON: «Ромашка», «ООО „Ромашка“», «РМШ» — словарь для связи с текстом
    person_id INTEGER,               -- people.id, если это человек из справочника
    project_id INTEGER,              -- projects.id, если это проект PULSE
    merged_into INTEGER,             -- дубль: влит в эту сущность
    created TEXT, updated TEXT
);
CREATE TABLE IF NOT EXISTS facts (            -- факты: одно утверждение с датой, источником и цитатой (opsdash.memory)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- metric | state | role | trait | event | how
    text TEXT NOT NULL,
    key TEXT,                        -- имя признака у цифр и состояний: тот же ключ у той же сущности сменяет прежний
    happened TEXT,                   -- YYYY-MM-DD: на какую дату верно
    source_type TEXT, source_ref TEXT, quote TEXT,
    status TEXT DEFAULT 'active',    -- active | replaced | outdated | wrong | proposed (ждёт «Да»)
    replaces_id INTEGER,             -- что сменил («было»)
    replaced_by INTEGER,             -- чем сменён
    because_id INTEGER,              -- причина — другой факт, когда это сказано прямо
    author TEXT,                     -- claude | director («от вас») | agent
    agent_session TEXT,              -- сессия агента, приславшая факт
    reason TEXT,                     -- «Неверно»: почему — уходит в уроки навыку
    hash TEXT,                       -- повтор того же факта из того же источника — обновление, а не дубль
    created TEXT, updated TEXT, decided_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_facts_status ON facts(status, happened);
CREATE INDEX IF NOT EXISTS ix_facts_source ON facts(source_type, source_ref);
CREATE INDEX IF NOT EXISTS ix_facts_hash ON facts(hash);
CREATE TABLE IF NOT EXISTS fact_entities (
    fact_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    PRIMARY KEY (fact_id, entity_id)
);
CREATE INDEX IF NOT EXISTS ix_fact_entities_entity ON fact_entities(entity_id);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(   -- rowid = facts.id; about — имена сущностей
    text, key, about, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS fact_links (       -- связи фактов для карты: entity | temporal | semantic | causal
    a INTEGER NOT NULL, b INTEGER NOT NULL,  -- a < b
    kind TEXT NOT NULL,
    weight REAL,
    PRIMARY KEY (a, b, kind)
);
CREATE INDEX IF NOT EXISTS ix_fact_links_b ON fact_links(b);
CREATE TABLE IF NOT EXISTS memory_vectors (   -- векторы e5-small (384 × float32): f:<id факта> | c:<hash фрагмента>
    key TEXT PRIMARY KEY,
    vec BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (            -- выжимка страницы знаний от Claude: когда и по скольким фактам написана
    entity_id INTEGER PRIMARY KEY,
    lead TEXT,
    lead_at TEXT,
    lead_facts INTEGER
);

CREATE TABLE IF NOT EXISTS anthology (      -- решения, уроки, удачи (opsdash.anthology)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- decision | lesson | win
    title TEXT NOT NULL,             -- суть одной строкой
    details TEXT,                    -- почему, контекст, цифры
    happened TEXT,                   -- YYYY-MM-DD: когда решили / случилось
    project TEXT,                    -- тема или направление: «ОРК», «Автоворонка»
    people TEXT DEFAULT '[]',        -- JSON: кто участвовал
    source_type TEXT,                -- meeting | document | telegram | ymessenger | pachca | slack | mail | kaiten | manual
    source_ref TEXT,
    quote TEXT,
    status TEXT DEFAULT 'accepted',  -- accepted | proposed (предложено Claude) | outdated | rejected
    note TEXT,
    author TEXT,                     -- claude | director | notes (импорт заметок)
    created TEXT, updated TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS anthology_fts USING fts5(
    title, details, project, tokenize='unicode61 remove_diacritics 2', prefix='3 4'
);

CREATE TABLE IF NOT EXISTS chats (
    source TEXT NOT NULL,            -- telegram | ymessenger | pachca | slack | mail
    chat_id TEXT NOT NULL,
    title TEXT,
    kind TEXT,                       -- private | group | channel | mail
    enabled INTEGER DEFAULT 0,       -- читать этот чат
    last_ts TEXT,
    username TEXT,                   -- @имя в Telegram: различать тёзок в списке чатов
    PRIMARY KEY (source, chat_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    chat_title TEXT,
    topic TEXT,                      -- тема в группе Telegram с темами
    msg_id TEXT NOT NULL,
    sender_id TEXT,
    sender_name TEXT,
    is_outgoing INTEGER DEFAULT 0,
    text TEXT,
    ts TEXT NOT NULL,
    reply_to TEXT,
    link TEXT,
    processed INTEGER DEFAULT 0,
    UNIQUE (source, chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS ix_messages_processed ON messages(processed, ts);
CREATE INDEX IF NOT EXISTS ix_messages_chat ON messages(source, chat_id, ts);

CREATE TABLE IF NOT EXISTS events (
    uid TEXT PRIMARY KEY,
    calendar TEXT,
    title TEXT,
    start TEXT,
    "end" TEXT,
    all_day INTEGER DEFAULT 0,
    location TEXT,
    description TEXT,
    organizer TEXT,
    attendees TEXT,                  -- JSON [{email, name, status}]
    url TEXT,
    synced_at TEXT,
    transp TEXT                      -- TRANSPARENT — «свободен»: время не занято (opsdash.day)
);

CREATE TABLE IF NOT EXISTS kaiten_cards (
    id INTEGER PRIMARY KEY,
    space_id INTEGER, space_title TEXT,
    board_id INTEGER, board_title TEXT,
    column_id INTEGER, column_title TEXT,
    lane_id INTEGER, lane_title TEXT,
    title TEXT, description TEXT,
    state INTEGER, condition INTEGER,
    due_date TEXT,
    responsible_id INTEGER, responsible_name TEXT,
    owner_id INTEGER, owner_name TEXT,
    members TEXT,                    -- JSON [{id, name, username, type}]
    created TEXT, updated TEXT,
    last_moved_at TEXT, column_changed_at TEXT,
    url TEXT,
    synced_at TEXT,
    blockers TEXT                    -- JSON [{id, blocker_card_id, blocker_card_title, reason}]: что блокирует карточку
);

CREATE TABLE IF NOT EXISTS kaiten_boards (
    id INTEGER PRIMARY KEY,
    space_id INTEGER,
    title TEXT,
    columns TEXT,                    -- JSON [{id, title, type, sort_order}]
    lanes TEXT                       -- JSON [{id, title, sort_order}]
);

CREATE TABLE IF NOT EXISTS kaiten_users (
    id INTEGER PRIMARY KEY,
    full_name TEXT,
    username TEXT,
    email TEXT
);

CREATE TABLE IF NOT EXISTS kaiten_snooze (
    card_id INTEGER PRIMARY KEY,
    until TEXT,
    last_pinged TEXT
);

CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT,
    aliases TEXT DEFAULT '[]',       -- JSON: другие написания имени
    telegram TEXT,
    ymessenger TEXT,
    email TEXT,
    kaiten_user_id INTEGER,
    notes TEXT,
    updated TEXT
);

CREATE TABLE IF NOT EXISTS commitments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL,         -- mine (обещала я) | to_me (обещали мне) | other (между коллегами)
    who TEXT,                        -- кто должен сделать
    whom TEXT,                       -- кому
    what TEXT NOT NULL,              -- суть: что именно сделать, подробно
    title TEXT,                      -- короткий заголовок для карточки (2–6 слов); пусто — сокращаем what
    due TEXT,                        -- YYYY-MM-DD
    status TEXT DEFAULT 'open',      -- open | done | cancelled
    source_type TEXT,                -- meeting | telegram | ymessenger | pachca | slack | mail | manual
    source_ref TEXT,
    quote TEXT,
    kaiten_card_id INTEGER,
    note TEXT,
    parent_id INTEGER,               -- часть какой задачи: директор передала работу дальше (Пётр → мне, для Тимура)
    seen_at TEXT,                    -- когда директор увидела задачу; пусто — «новая» (добавил Claude)
    reminded_at TEXT,                -- когда напомнили исполнителю: «Отправить» в Telegram или «Уже напомнили»
    remind_paused_until TEXT,        -- «Не напоминать 3 дня»: с этой даты (YYYY-MM-DD) строка «Напомнить» вернётся
    remind_off_due TEXT,             -- «Больше не напоминать»: по этому сроку не напоминать; перенесли срок — снова
    in_work_at TEXT,                 -- директор отметила «В работе»: карточка сверху колонки, зелёная
    estimate_min INTEGER,            -- сколько займёт у директора, мин (opsdash.day); пусто — считаем 30
    estimate_by TEXT,                -- кто оценил: claude | user (оценку директора Claude не меняет)
    due_hint TEXT,                   -- срок под угрозой с самого начала: реальнее эта дата (opsdash.day.check_due)
    due_hint_why TEXT,               -- почему: сколько окон до срока и сколько задач
    archived_at TEXT,                -- убрана в архив: не видна на доске, в списках и дайджестах
    duplicate_of INTEGER,            -- дубль какой задачи: закрыта при объединении (records.merge_commitments)
    project_id INTEGER,              -- в каком проекте (opsdash.projects); подзадачи получают проект основной
    no_due_at TEXT,                  -- директор решила оставить без срока («Уточнить срок» на Сводке) — не спрашивать
    created TEXT, updated TEXT, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS projects (         -- проекты: задачи, объединённые одним результатом (opsdash.projects)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    goal TEXT,                       -- что считаем результатом
    owner TEXT,                      -- кто ведёт; пусто — директор
    due TEXT,                        -- YYYY-MM-DD
    status TEXT DEFAULT 'active',    -- active | paused | done
    kaiten_card_id INTEGER,          -- карточка проекта в Kaiten, если есть
    added_by TEXT,                   -- director | claude
    created TEXT, updated TEXT, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS task_links (       -- «ждёт»: задачу нельзя закончить, пока не сделано другое (records)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,        -- какая задача ждёт
    waits_for INTEGER,               -- какую задачу; пусто — ждёт событие
    event TEXT,                      -- событие: «встреча Олега с собственником», «остатки от бухгалтерии»
    until TEXT,                      -- когда событие ожидается, YYYY-MM-DD
    done_at TEXT,                    -- событие случилось (отметили вручную или Claude)
    note TEXT,                       -- почему ждёт, откуда известно
    source_ref TEXT,
    added_by TEXT,                   -- director | claude
    created TEXT
);
CREATE INDEX IF NOT EXISTS ix_task_links_task ON task_links(task_id);
CREATE TABLE IF NOT EXISTS task_items (       -- пункты внутри задачи: разделы, этапы, части — прогресс по частям
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    done_at TEXT,
    note TEXT,                       -- откуда известно, что пункт готов
    sort INTEGER DEFAULT 0,
    added_by TEXT,                   -- director | claude
    created TEXT
);
CREATE INDEX IF NOT EXISTS ix_task_items_task ON task_items(task_id);
CREATE INDEX IF NOT EXISTS ix_task_links_for ON task_links(waits_for);
CREATE TABLE IF NOT EXISTS task_log (         -- ход задачи: комментарии, апдейты из переписки и встреч, события (worklog)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    at TEXT NOT NULL,                -- когда это случилось (UTC): время сообщения, встречи, записи
    kind TEXT DEFAULT 'update',      -- note — комментарий директора | update — что произошло | ask — спросили, ждём
                                     -- ответа | event — событие PULSE (срок, статус, «ждёт», Kaiten)
    text TEXT NOT NULL,
    source_type TEXT,                -- telegram | ymessenger | pachca | slack | mail | meeting | kaiten | manual
    source_ref TEXT,
    quote TEXT,
    author TEXT,                     -- director | claude | pulse
    created TEXT
);
CREATE INDEX IF NOT EXISTS ix_task_log_task ON task_log(task_id, at);
CREATE TABLE IF NOT EXISTS day_plan (         -- план дня: какие задачи в какие окна (opsdash.day); в календарь не пишем
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,              -- YYYY-MM-DD, местный день
    commitment_id INTEGER,
    start TEXT, "end" TEXT,          -- местное ЧЧ:ММ; у «в план, авто» — пусто
    status TEXT DEFAULT 'planned',   -- planned | done | moved (срок перенесли) | dropped (сняли срок)
    source TEXT DEFAULT 'auto',      -- auto — расставил PULSE; user — решение директора, алгоритм его не двигает
    updated TEXT
);
CREATE INDEX IF NOT EXISTS ix_day_plan_date ON day_plan(date, commitment_id);

CREATE TABLE IF NOT EXISTS attention (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER,              -- messages.id
    source TEXT, chat_title TEXT, sender_name TEXT,
    summary TEXT NOT NULL,
    why TEXT,
    draft TEXT,
    priority TEXT DEFAULT 'normal',  -- high | normal | low
    status TEXT DEFAULT 'open',      -- open | done | dismissed | task (сделали задачей)
    reopened_at TEXT,                -- директор вернула закрытый пункт: сам по ответу в чате он больше не закрывается
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    payload TEXT NOT NULL,
    reason TEXT,
    source_ref TEXT,
    batch TEXT,
    status TEXT DEFAULT 'pending',   -- pending | done | rejected | failed
    result TEXT,
    created TEXT, decided_at TEXT
);

CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    title TEXT,
    started_at TEXT,
    duration_sec REAL,
    source_file TEXT,
    status TEXT DEFAULT 'new',       -- new | transcribing | transcribed | processing | processed | failed
    progress REAL DEFAULT 0,
    event_uid TEXT,
    participants TEXT DEFAULT '[]',
    headline TEXT,
    error TEXT,
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS briefs (         -- бриф к встрече из календаря (opsdash.briefs)
    uid TEXT PRIMARY KEY,            -- events.uid (у повторяющихся — своя для каждого раза)
    title TEXT, start TEXT,
    status TEXT,                     -- ready | skipped (тема не ясна) | failed
    topic TEXT,                      -- тема встречи одной строкой
    text TEXT,                       -- бриф в Markdown
    why TEXT,                        -- почему не собран
    fingerprint TEXT,                -- название + описание + время: изменились — бриф устарел
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS digests (        -- дайджесты для раздела «Дайджесты»: что ушло в Telegram и сводки групп
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- morning | evening | weekly | groups
    text TEXT NOT NULL,              -- разметка Telegram HTML
    created TEXT
);

CREATE TABLE IF NOT EXISTS decision_topics (  -- темы решений (opsdash.decisions): «о чём» одной строкой
    name TEXT PRIMARY KEY,           -- тема — поле anthology.project до « / »
    about TEXT,                      -- «KPI на ноябрь для команд: цели, веса метрик, как считаем качество звонков»
    updated TEXT
);

CREATE TABLE IF NOT EXISTS skill_rules (      -- «Ваши правила» к навыку (opsdash.skills): подмешиваются в его запуск
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill TEXT NOT NULL,             -- имя навыка: triage, process-meeting…
    text TEXT NOT NULL,              -- правило обычными словами: «в итогах встреч пиши короче»
    enabled INTEGER DEFAULT 1,
    source TEXT DEFAULT 'manual',    -- manual — написала сама; lesson — урок из её «Нет» (после «Да»)
    proposal_id INTEGER,             -- предложение, из которого правило появилось (урок)
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS style_cards (      -- карточка стиля директора: как пишет (opsdash.style); копия — data/knowledge/Стиль.md
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,              -- карточка в Markdown: её читают черновики ответов и агенты через MCP (style)
    stats TEXT,                      -- JSON: цифры по исходящим, из которых она собрана (style.stats)
    author TEXT,                     -- claude — навык style | auto — собрана кодом из одних цифр
    messages INTEGER,                -- по скольким исходящим сообщениям
    created TEXT
);

CREATE TABLE IF NOT EXISTS claude_runs (      -- каждый запуск Claude: расход для «Настройки → Подключения → Claude» (opsdash.usage)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT,
    model TEXT,                      -- модель, на которую ушло больше всего
    created TEXT,
    duration_s REAL,
    cost_usd REAL,                   -- сколько стоило бы по ценам API (на подписке — расходует её лимит)
    fresh_tokens INTEGER,            -- вход без кэша и запись в кэш
    cached_tokens INTEGER,           -- вход из кэша — в разы дешевле
    output_tokens INTEGER,
    ok INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS agent_runs (       -- запуски фоновых заданий для раздела «Офис» (opsdash.office)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT,                        -- triage, process-meeting, digest, …
    args TEXT DEFAULT '{}',          -- JSON: с чем запущено (встреча, «утренний»)
    started TEXT,
    finished TEXT,
    status TEXT DEFAULT 'running',   -- running | ok | error
    steps TEXT DEFAULT '[]',         -- JSON: что Claude делал по ходу — [{t: «Читает расшифровку…», at}]
    result TEXT,                     -- что вернуло задание или текст ошибки
    title TEXT, text TEXT, link TEXT -- итог по-человечески и куда ведёт — как в уведомлении в углу
);

CREATE TABLE IF NOT EXISTS agent_sessions (   -- опыт агентов: сессии Claude Code в папках «Офиса» (opsdash.agents)
    id TEXT PRIMARY KEY,             -- номер журнала Claude Code (имя файла .jsonl)
    engine TEXT DEFAULT 'claude',    -- claude | codex
    journal TEXT,                    -- путь к журналу; журнал Claude Code удаляет через месяц — запись остаётся
    desktop_id TEXT,                 -- local_… — сессия приложения Claude: открыть её ссылкой
    folder TEXT, room TEXT, cwd TEXT,  -- папка офиса, проект (папка первого уровня), где шла сессия
    title TEXT,
    first_prompt TEXT,               -- первый промт целиком
    prompts TEXT DEFAULT '[]',       -- JSON: что человек дописал потом (первые реплики) — чего не хватило в постановке
    files_read TEXT DEFAULT '[]',    -- JSON: прочитанные файлы, самые нужные первыми
    files_written TEXT DEFAULT '[]', -- JSON: созданные и изменённые
    skills TEXT DEFAULT '[]',        -- JSON: навыки
    agents INTEGER DEFAULT 0,        -- сколько раз поручала субагентам
    n_prompts INTEGER DEFAULT 0,     -- реплик человека
    started TEXT, last TEXT,
    status TEXT,                     -- итог по оценке приложения: completed | review_ready | blocked | …
    summary TEXT,                    -- последний ответ агента
    size INTEGER, mtime REAL,        -- журнал на момент разбора: не изменился — не перечитываем
    indexed_at TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS agent_sessions_fts USING fts5(
    id UNINDEXED, title, prompts, files, room, tokenize='unicode61 remove_diacritics 2', prefix='3 4'
);

CREATE TABLE IF NOT EXISTS task_agents (      -- «Поручить агенту»: промт для агента по задаче (opsdash.agents)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commitment_id INTEGER NOT NULL,
    engine TEXT DEFAULT 'claude',    -- кому поручаем: claude | codex
    folder TEXT,                     -- где работать: папка или проект из «Офиса»
    status TEXT DEFAULT 'new',       -- new | running (собирается) | ready | failed
    prompt TEXT,                     -- промт с правками директора
    brief_path TEXT,                 -- полный текст — data/agent-briefs/…md
    files TEXT DEFAULT '[]',         -- JSON: [{path, why}] — из раздела «Файлы»; галочка = строка есть в промте
    similar TEXT DEFAULT '[]',       -- JSON: номера похожих сессий
    fix TEXT,                        -- «что поправить» к пересборке
    steps TEXT DEFAULT '[]',         -- что делал Claude, пока собирал
    error TEXT,
    created TEXT, updated TEXT,
    launched_at TEXT,                -- когда нажали «Открыть в Claude»
    session_id TEXT, desktop_id TEXT, state TEXT, result_files TEXT DEFAULT '[]'  -- запущенная сессия (следующий этап)
);
CREATE INDEX IF NOT EXISTS ix_task_agents_task ON task_agents(commitment_id);

CREATE TABLE IF NOT EXISTS agent_autoruns (   -- «Автозапуск агента» (opsdash.autorun): задача → бриф → claude -p
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commitment_id INTEGER NOT NULL,
    brief_id INTEGER,                -- task_agents.id: бриф, по которому работает агент
    kind TEXT,                       -- вид задачи (autorun.KINDS)
    folder TEXT,                     -- папка проекта: агент читает в ней
    out_dir TEXT,                    -- подпапка результата: агент пишет только туда
    status TEXT DEFAULT 'brief',     -- brief | queued | running | review | accepted | declined | refine | failed | stopped
    manual INTEGER DEFAULT 0,        -- поставили в очередь вручную (./ops autorun start), а не по доверию
    session_id TEXT,                 -- сессия Claude Code (agent_sessions.id)
    pid INTEGER,
    attempts INTEGER DEFAULT 0,
    summary TEXT,                    -- что агент сказал напоследок
    files TEXT DEFAULT '[]',         -- что появилось в подпапке результата (полные пути)
    steps TEXT DEFAULT '[]',         -- что агент делал по ходу
    error TEXT,
    proposal_id INTEGER,             -- «Принять» (proposals, kind agent.accept)
    created TEXT, started TEXT, finished TEXT, decided TEXT
);
CREATE INDEX IF NOT EXISTS ix_agent_autoruns_task ON agent_autoruns(commitment_id);

CREATE TABLE IF NOT EXISTS notices (          -- уведомления в углу экрана: что PULSE сделал (opsdash.notices)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,                       -- задание, после которого появилось: triage, process-meeting, …
    title TEXT NOT NULL,
    text TEXT,
    link TEXT,
    level TEXT DEFAULT 'info',       -- info | ok | bad
    created TEXT,
    dismissed_at TEXT                -- «Скрыть» / «Скрыть все»
);

CREATE TABLE IF NOT EXISTS ask_chats (        -- разговоры в разделе «Спросить Claude» (opsdash.chat)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    model TEXT,                      -- fable | opus | sonnet | haiku
    effort TEXT,                     -- сколько думать: low … max; пусто — как решит Claude Code
    session_id TEXT,                 -- сессия Claude Code: следующий вопрос продолжает её (--resume)
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS ask_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL,              -- user | assistant
    text TEXT DEFAULT '',
    context TEXT DEFAULT '[]',       -- JSON: что приложено к вопросу — встреча, задача, документ, файл
    steps TEXT DEFAULT '[]',         -- JSON: что Claude делал по ходу ответа («Читает расшифровку…»)
    status TEXT DEFAULT 'done',      -- done | running | failed
    error TEXT,
    created TEXT, updated TEXT
);

CREATE TABLE IF NOT EXISTS files_seen (
    path TEXT PRIMARY KEY,
    size INTEGER,
    mtime REAL,
    meeting_id TEXT,
    seen_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    name TEXT PRIMARY KEY,
    last_run TEXT,
    last_ok TEXT,
    last_error TEXT,
    last_duration REAL,
    running INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    buttons TEXT,                    -- JSON inline_keyboard
    urgent INTEGER DEFAULT 0,
    created TEXT,
    sent_at TEXT,
    tg_message_id INTEGER,
    error TEXT,
    sending_at TEXT,                 -- захвачено отправителем (защита от двойной отправки)
    dead INTEGER DEFAULT 0           -- не отправится никогда (ошибка Telegram или устарело)
);

CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS team_ops (        -- журнал операций напарника (opsdash.pair): свои и чужие
    op TEXT PRIMARY KEY,             -- номер операции (ULID): порядок применения и «последняя правка побеждает»
    obj TEXT NOT NULL,               -- task | project | log | item | wait | hold | handoff | suggest | meeting | …
    uid TEXT,                        -- общий номер объекта
    author TEXT NOT NULL,            -- ключ PULSE автора
    at TEXT,
    data TEXT DEFAULT '{}',          -- поля и новые значения
    mine INTEGER DEFAULT 0,          -- 1 — своя операция
    state TEXT,                      -- свои: pending | sent; чужие: applied | waiting (ждёт объект) | rejected
    note TEXT,                       -- почему отклонена или чего ждёт
    created TEXT
);
CREATE INDEX IF NOT EXISTS ix_team_ops_state ON team_ops(mine, state);
CREATE INDEX IF NOT EXISTS ix_team_ops_uid ON team_ops(obj, uid);

CREATE TABLE IF NOT EXISTS team_state (      -- последнее общее состояние объекта: что уже ушло или пришло
    obj TEXT NOT NULL,
    uid TEXT NOT NULL,
    data TEXT DEFAULT '{}',
    versions TEXT DEFAULT '{}',      -- поле → номер операции, которая его поставила
    owner TEXT,                      -- ключ PULSE владельца
    PRIMARY KEY (obj, uid)
);

CREATE TABLE IF NOT EXISTS team_files (       -- файлы общей задачи в общей папке: откуда взяты (только этот компьютер)
    task_uid TEXT NOT NULL,          -- общий номер задачи
    rel TEXT NOT NULL,               -- путь внутри папки задачи
    source TEXT,                     -- исходник на этом компьютере; пусто — выбран в браузере
    sha TEXT,                        -- какую версию залили последней
    updated TEXT,
    PRIMARY KEY (task_uid, rel)
);

CREATE TABLE IF NOT EXISTS team_peers (      -- PULSE напарника в журнале: профиль и докуда прочитан
    key TEXT PRIMARY KEY,
    name TEXT,
    version TEXT,
    cursor TEXT DEFAULT '{}',        -- папка: файл → байт; узел: номер последней операции
    last_seen TEXT
);

CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    level TEXT,
    job TEXT,
    message TEXT
);
"""

_init_lock = threading.Lock()
_initialized: set[str] = set()

# колонки, добавленные после первой версии: (таблица, колонка, определение[, что заполнить у старых строк])
MIGRATIONS = [
    ("outbox", "sending_at", "TEXT"),
    ("outbox", "dead", "INTEGER DEFAULT 0"),
    ("chats", "username", "TEXT"),
    ("commitments", "title", "TEXT"),
    ("commitments", "parent_id", "INTEGER"),
    # задачи, которые были до появления отметки «новая», — уже просмотрены
    ("commitments", "seen_at", "TEXT", "UPDATE commitments SET seen_at=COALESCE(created, updated, '')"),
    ("commitments", "reminded_at", "TEXT"),
    ("attention", "reopened_at", "TEXT"),
    ("commitments", "in_work_at", "TEXT"),
    ("commitments", "estimate_min", "INTEGER"),  # «Реальность дня» (opsdash.day)
    ("commitments", "estimate_by", "TEXT"),
    ("commitments", "due_hint", "TEXT"),
    ("commitments", "due_hint_why", "TEXT"),
    ("events", "transp", "TEXT"),
    ("commitments", "agent_hint", "TEXT"),  # «можно поручить агенту»: что агент может сделать (opsdash.agents)
    ("commitments", "archived_at", "TEXT"),
    ("messages", "topic", "TEXT"),
    ("commitments", "event_uid", "TEXT"),   # встреча календаря, посвящённая задаче (opsdash.task_meetings)
    ("commitments", "event_info", "TEXT"),  # её название и время на момент связи — JSON
    ("ask_chats", "effort", "TEXT"),
    ("commitments", "duplicate_of", "INTEGER"),
    ("commitments", "project_id", "INTEGER"),
    ("kaiten_cards", "blockers", "TEXT"),
    ("commitments", "no_due_at", "TEXT"),
    ("commitments", "remind_paused_until", "TEXT"),  # «Не напоминать 3 дня» и «Больше не напоминать» на Сводке
    ("commitments", "remind_off_due", "TEXT"),
    # «Мяч снова у вас»: коллега сделал свою часть — директор отвечает, что осталось ей (records.ball_back)
    ("commitments", "ball_back_at", "TEXT"),
    # «Нет» с причиной (MOD-3): не задача / уже есть / не тому / не сейчас / другое — и пояснение словами
    ("proposals", "reject_reason", "TEXT"),
    ("proposals", "reject_note", "TEXT"),
    # решения (MEM-3, opsdash.decisions): статус, метрика «было → стало», следующий шаг; задача исполняет решение
    ("anthology", "stage", "TEXT"),          # discussing (ждёт решения) | decided; пусто — принято
    ("anthology", "stage_at", "TEXT"),
    ("anthology", "metric", "TEXT"),         # что меняем: «средний чек апсейла ОРК»
    ("anthology", "before_value", "TEXT"),   # было: «12 тыс.»
    ("anthology", "after_value", "TEXT"),    # стало / цель: «15 тыс.»
    ("anthology", "waiting_for", "TEXT"),    # чего ждём: «согласования собственника до 15.11»
    ("commitments", "decision_id", "INTEGER"),
    # цепочка решений по теме (2.0.21): решение ссылается на прежнее, которое меняет, уточняет, продолжает или отменяет
    # стадии 2.0.20 «ждёт» и «внедрено» — это «принято» (со следующим шагом в «чего ждём»)
    ("anthology", "prev_id", "INTEGER",
     "UPDATE anthology SET stage='decided' WHERE stage IN ('implemented', 'waiting')"),
    ("anthology", "relation", "TEXT"),       # changes | refines | follows | cancels
    # вопрос (2–4 слова: «Розница: веса тимлида») и что по нему решено после этого решения — коротко (2.0.22)
    ("anthology", "question", "TEXT"),
    ("anthology", "answer", "TEXT"),
    # приоритет задачи (opsdash.priorities): важность — оценка Claude; уровень, который директор поставила сама
    ("commitments", "importance", "TEXT"),        # high | normal | low; пусто — не оценена (считаем обычной)
    ("commitments", "importance_why", "TEXT"),    # почему: «обещано собственнику», «сказали „горит“»
    ("commitments", "priority_user", "TEXT"),     # urgent | high | normal | low; пусто — по расчёту («Авто»)
    ("commitments", "priority_user_at", "TEXT"),
    # «без движения» (opsdash.quiet): «Не трогать неделю» — до этой даты задача не отмечается
    ("commitments", "quiet_until", "TEXT"),
    # проект, из которого директор убрала задачу (2.0.35): Claude её туда больше не кладёт (records.set_project)
    ("commitments", "project_off", "INTEGER"),
    # срок, похоже, сдвинулся (records.suggest_due): откуда подсказка due_hint — log (в ходе назвали новую дату),
    # wait (ждёт событие позже срока); пусто — проверка окон (day.check_due). due_hint_no — дата, которую директор
    # отклонил («Оставить прежний срок»): её больше не предлагать
    # уже стоящие «ждёт событие» позже срока — сразу с подсказкой нового срока (как records.add_wait)
    ("commitments", "due_hint_from", "TEXT",
     "UPDATE commitments SET due_hint_from='wait', due_hint=(SELECT MAX(l.until) FROM task_links l WHERE "
     "l.task_id=commitments.id AND l.waits_for IS NULL AND l.done_at IS NULL AND l.until > commitments.due), "
     "due_hint_why=(SELECT 'ждёт: ' || l.event || ' — к ' || substr(l.until, 9, 2) || '.' || substr(l.until, 6, 2) "
     "FROM task_links l WHERE l.task_id=commitments.id AND l.waits_for IS NULL AND l.done_at IS NULL "
     "AND l.until > commitments.due ORDER BY l.until DESC LIMIT 1) "
     "WHERE status='open' AND direction IN ('mine', 'to_me') AND due IS NOT NULL AND EXISTS(SELECT 1 FROM task_links l "
     "WHERE l.task_id=commitments.id AND l.waits_for IS NULL AND l.done_at IS NULL AND l.until > commitments.due)"),
    ("commitments", "due_hint_no", "TEXT"),
    # «Память» (2.0.46): личная встреча не даёт фактов и не находится ни поиском, ни через MCP; чат «не запоминать»
    # не уходит в «Память дня»
    ("meetings", "private", "INTEGER DEFAULT 0"),
    ("chats", "memory_off", "INTEGER DEFAULT 0"),
    # качество навыков (2.0.56, opsdash.skills.quality): какое задание сделало предложение, на какой модели и по какой
    # версии навыка (хеш SKILL.md и включённых правил). Старые предложения — по пачке: «triage:…», «meeting:…»
    ("proposals", "job", "TEXT",
     "UPDATE proposals SET job = CASE substr(batch, 1, instr(batch, ':') - 1) WHEN 'triage' THEN 'triage' "
     "WHEN 'meeting' THEN 'process-meeting' WHEN 'projects' THEN 'projects' WHEN 'lessons' THEN 'lessons' "
     "WHEN 'digest' THEN 'digest' WHEN 'ask' THEN 'ask' WHEN 'chat' THEN 'chat' END WHERE instr(batch, ':') > 0"),
    ("proposals", "model", "TEXT"),
    ("proposals", "skill_ver", "TEXT"),
    # выполнено без директора — по настройке автономии «auto»: в долю принятых не входит. Старые — по времени:
    # решено в те же секунды, что создано, — нажать «Да» так быстро человек не успевает
    ("proposals", "auto", "INTEGER DEFAULT 0",
     "UPDATE proposals SET auto=1 WHERE status IN ('done', 'failed') AND decided_at IS NOT NULL "
     "AND (julianday(decided_at) - julianday(created)) * 86400 < 3"),
    # автономия (2.0.79, opsdash.autonomy): какое действие из «Настройки → Автономия» стоит за предложением — по нему
    # PULSE считает, сколько таких предложений вы принимаете, и предлагает доверить действие. Старые — по типу;
    # карточка Kaiten — «на вас», если исполнитель не указан или это вы (kaiten_me), иначе «на коллег»
    ("proposals", "akey", "TEXT",
     "UPDATE proposals SET akey = CASE kind "
     "WHEN 'kaiten.create_card' THEN CASE WHEN json_extract(payload, '$.responsible_id') IS NULL "
     "OR json_extract(payload, '$.responsible_id') = json_extract((SELECT value FROM state WHERE key='kaiten_me'), '$.id') "
     "THEN 'kaiten_create_for_me' ELSE 'kaiten_create_for_others' END "
     "WHEN 'kaiten.comment' THEN 'kaiten_comment' WHEN 'kaiten.update' THEN 'kaiten_update' "
     "WHEN 'kaiten.block' THEN 'kaiten_update' WHEN 'calendar.create' THEN 'calendar' WHEN 'calendar.cancel' THEN 'calendar' "
     "WHEN 'task.done' THEN 'task_done' WHEN 'attention.done' THEN 'attention_done' "
     "WHEN 'task.meeting' THEN 'task_meeting' WHEN 'task.wait' THEN 'task_wait' WHEN 'task.merge' THEN 'task_merge' "
     "WHEN 'task.log' THEN 'task_log' WHEN 'project.create' THEN 'project_create' WHEN 'people.org' THEN 'people_org' "
     "WHEN 'memory.fact' THEN 'memory_agents' WHEN 'memory.merge' THEN 'memory_merge' END"),
    # напарник (PAIR-0, opsdash.team): «Я» и напарник в «Людях»; у задачи общий номер и абсолютные роли — кто делает
    # и для кого (ссылки на «Людей»). direction остаётся: из ролей его потом посчитает каждый PULSE со своей стороны
    ("people", "team_role", "TEXT"),            # me — владелец этого PULSE | partner — напарник; пусто — не в команде
    ("commitments", "team_uid", "TEXT"),        # общий номер (ULID): создаётся без сервера, одинаков у обоих PULSE
    ("commitments", "doer_id", "INTEGER"),      # кто делает: people.id; пусто — человека нет в «Людях»
    ("commitments", "for_id", "INTEGER"),       # для кого
    # напарник (PAIR-1…5, opsdash.pair): общие объекты получают общий номер, задачи — владельца и держателя
    ("people", "team_key", "TEXT"),             # ключ PULSE этого человека в журнале операций (у «Я» и напарника)
    ("commitments", "shared_at", "TEXT"),       # задачей поделились кнопкой (задачи общих проектов общие и так)
    ("commitments", "team_owner", "TEXT"),      # ключ PULSE владельца общей задачи: статус и срок меняет только он
    ("commitments", "held_by", "TEXT"),         # ключ того, у кого задача в работе (агент занял); пусто — свободна
    ("commitments", "held_since", "TEXT"),
    ("commitments", "paused_at", "TEXT"),       # поставлена на паузу с блоком «Пауза»: можно подхватить
    ("projects", "team_uid", "TEXT"),
    ("projects", "shared", "INTEGER DEFAULT 0"),  # общий проект: его задачи видит напарник
    ("projects", "folder", "TEXT"),             # папка общего проекта на этом компьютере (метка .pulse-project)
    ("task_log", "team_uid", "TEXT"),
    ("task_log", "team_author", "TEXT"),        # ключ PULSE автора; пусто или свой — запись этого PULSE
    ("task_items", "team_uid", "TEXT"),
    ("task_links", "team_uid", "TEXT"),
    ("meetings", "team_key", "TEXT"),           # ключ общей встречи: UID события календаря без приставки + начало
    ("meetings", "shared", "INTEGER"),          # 1 — общая, 0 — не делиться; пусто — по правилу «общая встреча»
    ("meetings", "team_owner", "TEXT"),         # чья запись основная (ключ PULSE); пусто — своя
    ("skill_rules", "scope", "TEXT DEFAULT 'own'"),  # own — личное правило | shared — общее с напарником
    ("skill_rules", "team_uid", "TEXT"),
    ("skill_rules", "team_author", "TEXT"),
    # структура (2.0.71, opsdash.org): кто кому подчиняется — руководитель из тех же «Людей»; «вне структуры» —
    # внешние люди (консультант, партнёр), дерево их не показывает
    ("people", "manager_id", "INTEGER"),
    ("people", "org_out", "INTEGER DEFAULT 0"),
]


DESIGN_INTRO = "design2_intro"  # окно «У PULSE новый дизайн»: show — показать, seen — уже видели или не нужно
DESIGN3_INTRO = "design3_intro"  # окно «У PULSE новый дизайн, он уже включён» (v3): так же, свой раз


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl, *backfill in MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            for sql in backfill:
                conn.execute(sql)
    # общий номер задачи (PAIR-0): старым задачам — по времени создания, чтобы номера шли в том же порядке. Без номера
    # бывают и задачи, которые завёл PULSE прежней версии, пока новый код уже лежал на диске: им — номер и роли
    fresh = conn.execute("SELECT id, created FROM commitments WHERE team_uid IS NULL").fetchall()
    for r in fresh:
        conn.execute("UPDATE commitments SET team_uid=? WHERE id=?", (new_uid(r[1]), r[0]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_commitments_team_uid ON commitments(team_uid)")
    for table in ("projects", "task_log", "task_items", "task_links", "skill_rules"):
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS ix_{table}_team_uid ON {table}(team_uid)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_meetings_team_key ON meetings(team_key)")
    filled = conn.execute("SELECT 1 FROM state WHERE key='team_roles_filled'").fetchone()
    if fresh or not filled:
        from opsdash import team  # роли считаются по «Людям»: модуль импортирует store, поэтому — здесь

        team.fill(conn, None if not filled else [r[0] for r in fresh])
        if not filled:
            conn.execute("INSERT INTO state(key, value) VALUES('team_roles_filled', 'true')")
    # раздел «Дайджесты» появился 27.10.2026: уже отправленные дайджесты переносим из ленты бота (один раз)
    if not conn.execute("SELECT 1 FROM state WHERE key='digests_backfilled'").fetchone():
        conn.execute("INSERT INTO digests(kind, text, created) SELECT CASE WHEN text LIKE '<b>Итоги дня%' "
                     "THEN 'evening' ELSE 'morning' END, text, created FROM outbox "
                     "WHERE text LIKE '<b>Доброе утро%' OR text LIKE '<b>Итоги дня%' ORDER BY id")
        conn.execute("INSERT INTO state(key, value) VALUES('digests_backfilled', 'true')")
    # до 26.10.2026 для личных чатов Telegram сохранялись ссылки t.me/<человек>/<id> — такие не открываются
    conn.execute("UPDATE messages SET link=NULL WHERE source='telegram' AND chat_id NOT LIKE '-%' AND link IS NOT NULL")
    # окно «У PULSE новый дизайн» — только тем, кто пользовался старым. Решаем один раз, при первом запуске версии
    # с новым дизайном: PULSE уже работал (есть журнал, сообщения или встречи) — покажем; новой установке — незачем
    if not conn.execute(f"SELECT 1 FROM state WHERE key='{DESIGN_INTRO}'").fetchone():
        used = conn.execute("SELECT EXISTS(SELECT 1 FROM log) OR EXISTS(SELECT 1 FROM messages) "
                            "OR EXISTS(SELECT 1 FROM meetings)").fetchone()[0]
        conn.execute("INSERT INTO state(key, value) VALUES(?, ?)", (DESIGN_INTRO, json.dumps("show" if used else "seen")))
    # окно нового дизайна (v3) — тоже только тем, кто пользовался PULSE до него; новой установке — незачем
    if not conn.execute(f"SELECT 1 FROM state WHERE key='{DESIGN3_INTRO}'").fetchone():
        used = conn.execute("SELECT EXISTS(SELECT 1 FROM log) OR EXISTS(SELECT 1 FROM messages) "
                            "OR EXISTS(SELECT 1 FROM meetings)").fetchone()[0]
        conn.execute("INSERT INTO state(key, value) VALUES(?, ?)", (DESIGN3_INTRO, json.dumps("show" if used else "seen")))


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_ULID_ABC = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: без I, L, O, U


def new_uid(at: str | datetime | None = None) -> str:
    """Общий номер объекта (ULID, 26 знаков): 48 бит времени в миллисекундах и 80 случайных. Создаётся без сервера,
    два PULSE не получат одинаковый, сортировка по строке — по времени. at — время создания (ISO или datetime);
    пусто или не разобралось — сейчас."""
    when = at
    if isinstance(at, str):
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            when = None
    if not isinstance(when, datetime):
        when = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    value = (int(when.timestamp() * 1000) & (2 ** 48 - 1)) << 80 | int.from_bytes(os.urandom(10), "big")
    return "".join(_ULID_ABC[(value >> shift) & 31] for shift in range(125, -1, -5))


def to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.tz())
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_local(value: str | None) -> datetime | None:
    """Как parse_ts, но время без пояса считается местным (так пишут люди и Claude)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=config.tz())
    return dt


def local(value: str | datetime | None, fmt: str = "%d.%m %H:%M") -> str:
    dt = parse_ts(value) if isinstance(value, str) else value
    if not dt:
        return ""
    return dt.astimezone(config.tz()).strftime(fmt)


@lru_cache(maxsize=512)
def _like_regex(pattern: str, escape: str | None) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    return re.compile("".join(out), re.IGNORECASE | re.DOTALL)


def _like(pattern, value, escape=None):
    """LIKE без учёта регистра для кириллицы (встроенный в SQLite понимает только латиницу)."""
    if pattern is None or value is None:
        return None
    return _like_regex(str(pattern), escape).fullmatch(str(value)) is not None


def connect() -> sqlite3.Connection:
    path = str(config.DB_FILE)
    config.DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function("like", 2, _like, deterministic=True)
    conn.create_function("like", 3, _like, deterministic=True)
    conn.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s, deterministic=True)
    conn.execute("PRAGMA foreign_keys=ON")
    if path not in _initialized:
        with _init_lock:
            if path not in _initialized:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                _migrate(conn)
                conn.commit()
                _initialized.add(path)
    if _query_only:
        conn.execute("PRAGMA query_only=ON")
    return conn


_query_only = False


def read_only() -> None:
    """Этот процесс базу только читает (MCP-сервер PULSE для сессий Claude Code, opsdash.mcp_server): любая запись
    в нём падает на уровне SQLite. Схему и миграции первое подключение ещё делает — до этой строки в connect()."""
    global _query_only
    _query_only = True


_guard = None  # в процессе расшифровки — замок от PULSE: на паузу её ставят только вне обращения к базе


def set_guard(lock) -> None:
    global _guard
    _guard = lock


@contextmanager
def db():
    with _guard or nullcontext():  # замороженный посреди записи процесс держал бы базу запертой для всего PULSE
        conn = connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


_local = threading.local()
# постоянные соединения процесса по потокам: close_all закрывает их все, в том числе чужих потоков. Соединение
# закончившегося потока закрывается при следующей регистрации — иначе у долгоживущего PULSE копились бы открытые файлы
_open: dict = {}
_open_lock = threading.Lock()
_generation = 0


def _register(conn: sqlite3.Connection) -> None:
    me = threading.current_thread()
    with _open_lock:
        stale = [_open.pop(t) for t in [t for t in _open if t is not me and not t.is_alive()]]
        _open[me] = conn
    for c in stale:
        with suppress(Exception):
            c.close()


def close_all() -> None:
    """Закрыть постоянные соединения всех потоков; каждый поток при следующем запросе откроет новое. Нужно перед тем,
    как удалить или подменить файл базы: на Windows открытый файл не удалить (тесты чистят папку данных между собой,
    2.0.64). Только когда потоки не заняты запросом: соединение, закрытое посреди запроса, этот запрос уронит."""
    global _generation
    with _open_lock:
        conns = list(_open.values())
        _open.clear()
        _generation += 1
    for c in conns:
        with suppress(Exception):
            c.close()


@contextmanager
def _quick():
    """Соединение для одного простого запроса (rows, row, scalar, execute) — своё у каждого потока и переживает запрос.
    Новое соединение на каждый запрос стоило ~0,5 мс: SQLite заново читает схему базы (больше 80 таблиц и индексов
    поиска), а закрытие последнего соединения сбрасывает журнал WAL. На странице «Задач» таких запросов ~350 — до
    двух третей времени отрисовки (2.0.62). Как и раньше, каждый вызов — своя транзакция (фиксируется сразу) и своё
    соединение, отдельное от блока `with db()`, внутри которого его могли вызвать. Соединение открывается заново,
    если сменились процесс, файл базы (подменили или пересоздали) или режим «только чтение»."""
    with _guard or nullcontext():  # замороженный посреди записи процесс держал бы базу запертой для всего PULSE
        path = str(config.DB_FILE)
        try:
            st = os.stat(path)
            ident = (st.st_dev, st.st_ino)
        except OSError:
            ident = None
        key = (os.getpid(), path, ident, _query_only, _generation)
        conn = getattr(_local, "conn", None)
        if conn is None or _local.key != key or path not in _initialized:
            if conn is not None:
                with suppress(Exception):
                    conn.close()
            conn = _local.conn = None
            conn = connect()
            try:  # файл мог появиться только что (первое подключение создаёт базу) — запоминаем его как есть сейчас
                st = os.stat(path)
                key = (os.getpid(), path, (st.st_dev, st.st_ino), _query_only, _generation)
            except OSError:
                pass
            _local.conn, _local.key = conn, key
            _register(conn)
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 — соединение сломано: в следующий раз откроем новое
                _local.conn = None
                with _open_lock:
                    if _open.get(threading.current_thread()) is conn:
                        _open.pop(threading.current_thread())
                with suppress(Exception):
                    conn.close()
            raise


def rows(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with _quick() as conn:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def row(sql: str, params: Iterable[Any] = ()) -> dict | None:
    with _quick() as conn:
        cur = conn.execute(sql, tuple(params))
        try:
            r = cur.fetchone()
        finally:
            cur.close()  # недочитанный запрос не держит снимок базы между вызовами
        return dict(r) if r else None


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    """Выполнить запрос; вернуть lastrowid (для INSERT) или число изменённых строк."""
    with _quick() as conn:
        cur = conn.execute(sql, tuple(params))
        return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount


def scalar(sql: str, params: Iterable[Any] = ()) -> Any:
    with _quick() as conn:
        cur = conn.execute(sql, tuple(params))
        try:
            r = cur.fetchone()
        finally:
            cur.close()
        return r[0] if r else None


# --- state (чекпоинты сборщиков) -------------------------------------------

def get_state(key: str, default: Any = None) -> Any:
    r = row("SELECT value FROM state WHERE key=?", (key,))
    if not r:
        return default
    try:
        return json.loads(r["value"])
    except (TypeError, ValueError):
        return r["value"]


def set_state(key: str, value: Any) -> None:
    execute(
        "INSERT INTO state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


# --- журнал ----------------------------------------------------------------

def log(job: str, message: str, level: str = "info") -> None:
    execute("INSERT INTO log(ts, level, job, message) VALUES(?,?,?,?)", (utcnow(), level, job, message[:4000]))
    execute("DELETE FROM log WHERE id < (SELECT MAX(id) - 5000 FROM log)")


# --- сообщения -------------------------------------------------------------

def upsert_chat(source: str, chat_id: str, title: str | None, kind: str | None, enabled: int | None = None,
                username: str | None = None, last_ts: str | None = None) -> None:
    """last_ts — время последнего сообщения в чате (из списка диалогов): по нему чаты в настройках
    сортируются «свежие сверху», даже те, что PULSE не читает."""
    existing = row("SELECT enabled FROM chats WHERE source=? AND chat_id=?", (source, chat_id))
    if existing:
        execute(
            "UPDATE chats SET title=COALESCE(?, title), kind=COALESCE(?, kind), username=COALESCE(?, username), "
            "last_ts=CASE WHEN ? > COALESCE(last_ts, '') THEN ? ELSE last_ts END WHERE source=? AND chat_id=?",
            (title, kind, username, last_ts, last_ts, source, chat_id),
        )
        if enabled is not None:
            execute("UPDATE chats SET enabled=? WHERE source=? AND chat_id=?", (enabled, source, chat_id))
    else:
        execute(
            "INSERT INTO chats(source, chat_id, title, kind, enabled, username, last_ts) VALUES(?,?,?,?,?,?,?)",
            (source, chat_id, title, kind, enabled or 0, username, last_ts),
        )


def add_message(msg: dict) -> bool:
    """Сохранить сообщение. True — если оно новое."""
    with db() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO messages
               (source, chat_id, chat_title, topic, msg_id, sender_id, sender_name, is_outgoing, text, ts, reply_to, link)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                msg["source"], str(msg["chat_id"]), msg.get("chat_title"), msg.get("topic"), str(msg["msg_id"]),
                msg.get("sender_id"), msg.get("sender_name"), int(bool(msg.get("is_outgoing"))),
                msg.get("text") or "", msg["ts"], msg.get("reply_to"), msg.get("link"),
            ),
        )
        new = cur.rowcount > 0
        if new:
            conn.execute(
                "UPDATE chats SET last_ts=? WHERE source=? AND chat_id=? AND (last_ts IS NULL OR last_ts < ?)",
                (msg["ts"], msg["source"], str(msg["chat_id"]), msg["ts"]),
            )
        return new


def json_col(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value: Any, default: Any = None) -> Any:
    if not value:
        return default
    if not isinstance(value, (str, bytes)):
        return value  # уже разобрано
    try:
        return json.loads(value)
    except ValueError:
        return default
