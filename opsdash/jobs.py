"""Фоновые задания и расписание.

Пять очередей, каждая со своим потоком:
- light — сбор сообщений, Kaiten, календаря, поиск новых записей;
- heavy — плановые запуски Claude (разбор встреч и сообщений, дайджесты, брифы);
- transcribe — расшифровка встреч: часовая запись или расшифровка на паузе не задерживают дайджесты;
- interactive — вопросы директора из Telegram (не ждут часовую расшифровку);
- chat — ответы в разделе «Спросить Claude» и промты для агентов: подробный разбор на полчаса не задерживает бота.
"""

from __future__ import annotations

import queue
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from opsdash import bot, brain, config, notices, office, overview, recordings, records, store, worklog

_queues: dict[str, queue.Queue] = {}
_pending: set[str] = set()
_running: set[str] = set()  # из _pending — те, что выполняются прямо сейчас
_dropped: set[str] = set()  # из _pending — убранные из очереди (unqueue): поток их пропустит
_again: dict[str, tuple] = {}  # задание попросило запустить себя ещё раз (submit(again=True)): встанет, когда закончит
_pending_lock = threading.Lock()


# --- задания ------------------------------------------------------------------

def collect_source(name: str) -> str:
    from opsdash import sources

    result = sources.collector(name)()
    if config.SOURCES[name]["kind"] == "calendar":  # появились встречи — не посвящена ли какая-то открытой задаче
        from opsdash import day, task_meetings

        task_meetings.suggest()
        try:  # встреча сдвинулась или добавилась — уведомление, если поменялся вердикт дня
            day.watch()
        except Exception as e:  # noqa: BLE001 — сбор календаря не должен падать из-за сигнала
            store.log("day", f"сигналы дня: {e}", "warning")
    return result


def job_docs_index(**_) -> str:
    from opsdash import docs

    return docs.index()


def job_agents_index(**_) -> str:
    from opsdash import agents

    return agents.index()


def job_memory_index(**_) -> str:
    """«Память»: приёмник от MCP и агентов, новые сообщения и встречи — в индекс «Вспомнить» (opsdash.recall)."""
    from opsdash import memory, recall

    absorbed = memory.absorb_inbox()
    res = recall.refresh()
    parts = [f"+{res.get('added', 0)} / −{res.get('removed', 0)} фрагментов"] if res.get("added") or res.get("removed") \
        else ["без изменений"]
    if absorbed:
        parts.append("из приёмника: " + ", ".join(f"{k} — {v}" for k, v in absorbed.items()))
    if memory.links_stale():  # новые факты или векторы — связи для карты (без ИИ, доли секунды)
        links = memory.build_links()
        parts.append("связей: " + (", ".join(f"{memory.LINK_KINDS[k]} — {n}" for k, n in links.items()) or "нет"))
    from opsdash import embed

    if in_daemon() and embed.enabled() and embed.ready() and embed.missing():
        submit("memory-embed")  # векторы новых фактов и фрагментов — отдельным заданием, порциями
    return " · ".join(parts)


def job_memory_embed(**_) -> str:
    """Векторы для поиска и связей по смыслу — порцией (embed.FILL_PER_RUN), остальное — следующим заданием."""
    from opsdash import embed, memory

    n = embed.fill()
    embed.drop_orphans()
    if n and embed.missing():
        submit("memory-embed", again=True)
    elif n:
        memory.build_links()
    return f"векторов: +{n}" if n else "векторы на месте"


def job_memory_model(**_) -> str:
    """Скачать модель эмбеддингов (Настройки → Память → «Скачать модель»), затем досчитать векторы."""
    from opsdash import embed

    store.set_state("embed_error", None)
    try:
        res = embed.download()
    except Exception as e:
        store.set_state("embed_error", str(e)[:300])
        raise
    submit("memory-embed")
    return res


def job_memory_day(day: str | None = None, **_) -> str:
    """«Память дня»: факты из рабочей переписки за день — навык memory, один файл и один import."""
    from opsdash import memory

    settings = config.load_settings()
    day = day or config.now(settings).date().isoformat()
    n = len(memory.day_messages(day))
    if not n:
        return "сообщений за день нет — фактов не будет"
    before = store.scalar("SELECT COUNT(*) FROM facts") or 0
    prompt = (f"«Память дня» за {day} ({n} сообщений) строго по навыку memory (.claude/skills/memory/SKILL.md), "
              f"раздел «Память дня»: ./ops memory day --date {day}. Это фоновый запуск.")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="memory-day", timeout_min=20)
    return f"новых фактов: {(store.scalar('SELECT COUNT(*) FROM facts') or 0) - before} из {n} сообщений"


def job_memory_backfill(**_) -> str:
    """Разовое наполнение памяти из готовых разборов встреч: по 10 за запуск, пока не пройдены все или не нажали
    «Остановить» (memory_backfill = stopped)."""
    from opsdash import memory

    st = memory.backfill_state()
    if st["state"] == "stopped":
        return "остановлено"
    if not st["todo"]:
        store.set_state("memory_backfill", "done")
        return "все разборы пройдены"
    store.set_state("memory_backfill", "running")
    settings = config.load_settings()
    before, facts0 = st["done"], store.scalar("SELECT COUNT(*) FROM facts") or 0
    prompt = ("Разовое наполнение памяти строго по навыку memory (.claude/skills/memory/SKILL.md), раздел «Разовое "
              "наполнение»: ./ops memory backfill --next 10. Это фоновый запуск.")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="memory-backfill", timeout_min=30)
    st = memory.backfill_state()
    store.set_state("memory_backfill_at", store.utcnow())
    facts = (store.scalar("SELECT COUNT(*) FROM facts") or 0) - facts0
    if st["done"] <= before:
        store.set_state("memory_backfill", "stopped")
        return f"разборы не отмечены пройденными — наполнение остановлено (фактов: +{facts})"
    if st["todo"] and (store.get_state("memory_backfill") or "") != "stopped":
        submit("memory-backfill", "heavy", again=True)
    else:
        store.set_state("memory_backfill", "done" if not st["todo"] else "stopped")
    return f"разборов {st['done']} из {st['total']}, фактов +{facts}"


def job_memory_leads(**_) -> str:
    """Выжимки страниц знаний: где набралось 10 новых фактов, не чаще раза в день, до 20 самых живых."""
    from opsdash import memory

    todo = memory.leads_due()
    if not todo:
        return "выжимки не нужны"
    settings = config.load_settings()
    prompt = ("Выжимки страниц знаний строго по навыку memory (.claude/skills/memory/SKILL.md), раздел «Выжимки "
              "страниц»: ./ops memory leads. Это фоновый запуск.")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="memory-leads", timeout_min=20)
    return f"выжимок: {len(todo) - len(memory.leads_due())} из {len(todo)}"


def job_agent_brief(brief_id: int, **_) -> str:
    from opsdash import agents

    return agents.build(brief_id)


def job_task_log(task_id: int, **_) -> str:
    """«Собрать с Claude» в окне задачи: что по ней было в переписке, на встречах и в Kaiten — в ход задачи."""
    c = store.row("SELECT * FROM commitments WHERE id=?", (task_id,))
    if not c:
        return "задачи уже нет"
    settings = config.load_settings()
    count = lambda: store.scalar("SELECT COUNT(*) FROM task_log WHERE task_id=? AND kind!='event'", (task_id,)) or 0  # noqa: E731
    before = count()
    prompt = (f"Собери ход задачи [{task_id}] «{records.headline(c)}» строго по навыку task-log "
              "(.claude/skills/task-log/SKILL.md). Это фоновый запуск по кнопке «Собрать с Claude»: директор увидит "
              "результат в окне задачи, писать директору через ./ops notify не нужно.")
    brain.run(prompt, model=settings["claude"]["model_triage"], job="task-log", timeout_min=15)
    added = count() - before
    return f"записей в ходе: +{added}" if added > 0 else "нового по задаче не нашлось"


def job_agents_watch(**_) -> str:
    from opsdash import agents

    return agents.check()


def job_recordings(**_) -> str:
    settings = config.load_settings()
    created = []
    for path in recordings.scan(settings):
        created.append(recordings.create_meeting(path))
    for m in store.rows("SELECT id, status FROM meetings WHERE status IN ('new','paused','cancelled')"):
        args = {"meeting_id": m["id"]}
        # запись убрали, пока встреча ждала очереди (стояла на паузе, отменена), — убираем и встречу;
        # идущую расшифровку остановит она сама
        if not running("transcribe", args) and (gone := recordings.source_gone(m["id"])):
            recordings.drop_meeting(m["id"], gone)
        elif m["status"] == "new":
            submit("transcribe", kind="transcribe", args=args)
    return f"новых записей: {len(created)}"


def job_transcribe(meeting_id: str, **_) -> str:
    from opsdash import transcribe

    settings = config.load_settings()
    m = records.get_meeting(meeting_id)
    if m and m["status"] in ("paused", "cancelled"):  # поставили на паузу или отменили, пока ждала очереди
        return "на паузе" if m["status"] == "paused" else "отменена"
    if gone := recordings.source_gone(meeting_id):
        recordings.drop_meeting(meeting_id, gone)
        return gone
    try:
        # в своём процессе: расшифровка держит GIL, и PULSE переставал отвечать;
        # запись удалили или подменили посреди расшифровки — останавливаем, а не считаем впустую час
        meta = transcribe.run_in_child(recordings.transcribe_meeting, meeting_id, settings,
                                       cancel=lambda: recordings.source_gone(meeting_id), tag=meeting_id)
    except transcribe.Interrupted:
        # встреча остаётся «расшифровывается» — при запуске PULSE вернёт её в очередь
        return "прервано остановкой PULSE — продолжится при следующем запуске"
    except transcribe.Cancelled as e:
        if gone := recordings.source_gone(meeting_id):  # запись убрали из папки или встречу удалили
            recordings.drop_meeting(meeting_id, gone)
            return f"остановлено: {gone}"
        return f"остановлено: {e}"  # отменили кнопкой — статус встречи уже вернули
    except Exception as e:
        records.update_meeting(meeting_id, status="failed", error=str(e)[:1000])
        bot.notify(f"❌ Не получилось расшифровать запись <b>{bot.e(meeting_id)}</b>: {bot.e(e)}")
        raise
    submit("memory-index")  # расшифровка находится в «Вспомнить» сразу, не дожидаясь разбора
    from opsdash import pair_meetings

    here = pair_meetings.after_transcribe(meeting_id)  # общая встреча: разбирает тот, кто взялся первым
    if settings["recordings"].get("auto_process", True) and here:
        submit("process-meeting", kind="heavy", args={"meeting_id": meeting_id})
    return meta["title"] + (f": {meta['duration_min']} мин" if meta.get("duration_min") else "")


def job_process_meeting(meeting_id: str, rebuild: bool = False, **_) -> str:
    from opsdash import pair_meetings

    settings = config.load_settings()
    if not records.get_meeting(meeting_id):  # встречу удалили, пока разбор ждал очереди
        return "встречи больше нет"
    if not rebuild and not pair_meetings.should_process(meeting_id):
        return "общую встречу разбирает напарник: разбор придёт от него"
    records.update_meeting(meeting_id, status="processing", error="")
    prompt = (
        f"Разбери встречу `{meeting_id}` (папка data/meetings/{meeting_id}/). "
        "Действуй строго по навыку process-meeting (.claude/skills/process-meeting/SKILL.md). "
        "Это фоновый запуск: директор не видит этот чат, связь с ней — только через ./ops notify."
    )
    log_from = worklog.last_id()
    try:
        brain.run(prompt, model=settings["claude"]["model_meetings"], job="process-meeting")
    except Exception as e:
        records.update_meeting(meeting_id, status="failed", error=str(e)[:1000])
        bot.notify(f"❌ Встреча <b>{bot.e(meeting_id)}</b> расшифрована, но разбор не удался: {bot.e(str(e)[:300])}\n"
                   "Расшифровка лежит в папке встречи, разбор можно перезапустить в админке.")
        raise
    m = records.get_meeting(meeting_id)
    if m and m["status"] != "processed":
        if (records.meeting_dir(meeting_id) / "summary.md").exists():
            records.update_meeting(meeting_id, status="processed")
        else:
            records.update_meeting(meeting_id, status="failed", error="Claude не создал summary.md")
            raise RuntimeError("Claude не создал summary.md")
    m = records.get_meeting(meeting_id) or {}
    worklog.announce(log_from, "process-meeting", f"— встреча «{m.get('title') or meeting_id}»")
    submit("memory-index")  # разбор — в индекс «Вспомнить»; личная встреча из него уйдёт
    try:
        pair_meetings.after_process(meeting_id, rebuild=rebuild)  # общая встреча — разбор напарнику
    except Exception as e:  # noqa: BLE001 — разбор готов; напарнику уйдёт при следующем обмене
        store.log("team-sync", f"встреча {meeting_id}: разбор не отправлен: {e}", "warning")
    return "готово"


MESSAGE_SOURCES = config.sources_of("messages")


def collect_messages_now(settings: dict, timeout: float = 180) -> None:
    """Забрать свежие сообщения и дождаться сбора. Для кнопки «Разобрать новые сейчас»: без этого
    Claude видит только собранное по расписанию — после включения компьютера сбор мог ещё не пройти."""
    if not in_daemon():  # из командной строки — сбор идёт в PULSE, второй клиент Telegram ему помешает
        return
    names = {f"collect:{src}" for src in MESSAGE_SOURCES if settings[src].get("enabled")}
    for name in names:
        submit(name)
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _pending_lock:
            if not names & _pending:
                return
        time.sleep(1)


def job_triage(force: bool = False, **_) -> str:
    settings = config.load_settings()
    if force:
        collect_messages_now(settings)
    pending = store.scalar("SELECT COUNT(*) FROM messages WHERE processed=0") or 0
    if not pending:
        return "новых сообщений нет"
    if not force and not in_work_hours(settings):
        return "вне рабочего времени — разберу позже"
    prompt = (
        f"Разбери новые сообщения ({pending} шт.) строго по навыку triage (.claude/skills/triage/SKILL.md). "
        "Это фоновый запуск: директор не видит этот чат, связь с ней — только через ./ops notify."
    )
    before = _triage_counts()
    log_from = worklog.last_id()
    brain.run(prompt, model=settings["claude"]["model_triage"], job="triage")
    worklog.announce(log_from, "triage")  # «Обновил ход задачи …» в углу экрана
    left = store.scalar("SELECT COUNT(*) FROM messages WHERE processed=0") or 0
    after = _triage_counts()
    found = [f"{title}: +{after[k] - before[k]}" for k, title in (("attention", "нужен ответ"), ("commitments", "задач"),
                                                                  ("log", "ход задач"),
                                                                  ("proposals", "на подтверждение")) if after[k] > before[k]]
    return f"разобрано {pending - left} из {pending}" + "".join(f" · {f}" for f in found)


def _triage_counts() -> dict:
    """Сколько всего пунктов «Нужен ответ», задач и предложений — чтобы сказать, что принёс разбор."""
    return {"attention": store.scalar("SELECT COUNT(*) FROM attention") or 0,
            "commitments": store.scalar("SELECT COUNT(*) FROM commitments") or 0,
            "log": store.scalar("SELECT COUNT(*) FROM task_log WHERE kind != 'event' AND author = 'claude'") or 0,
            "proposals": store.scalar("SELECT COUNT(*) FROM proposals") or 0}


def job_digest(when: str | None = None, **_) -> str:
    settings = config.load_settings()
    when = when or ("утренний" if config.now(settings).hour < 14 else "вечерний")
    prompt = (
        f"Подготовь {when} дайджест для директора строго по навыку digest (.claude/skills/digest/SKILL.md) "
        "и отправь его через ./ops notify. Это фоновый запуск."
    )
    try:
        brain.run(prompt, model=settings["claude"]["model_digest"], job="digest", timeout_min=15)
        return f"{when} дайджест отправлен"
    except Exception as e:  # noqa: BLE001 — без ИИ всё равно пришлём сводку
        from opsdash import digests

        text = overview.today_text()
        digests.save(digests.daily_kind(settings), text)
        bot.notify(text)
        store.log("digest", f"Claude недоступен, отправлена простая сводка: {e}", "warning")
        return "отправлена простая сводка (Claude недоступен)"


def job_weekly(day: str | None = None, **_) -> str:
    """Итоги недели — в Telegram и в раздел «Дайджесты». day — день той недели, за которую итоги
    (если компьютер был выключен в пятницу вечером, итоги придут при следующем запуске — за ту же неделю)."""
    settings = config.load_settings()
    prompt = (
        f"Подготовь итоги недели{' (неделя, в которую входит ' + day + ')' if day else ''} строго по навыку weekly "
        f"(.claude/skills/weekly/SKILL.md){' — данные: ./ops week --date ' + day if day else ''}. "
        "Это фоновый запуск: директор узнаёт итог только через ./ops notify."
    )
    brain.run(prompt, model=settings["claude"]["model_digest"], job="weekly", timeout_min=20)
    return "итоги недели готовы"


def job_groups(**_) -> str:
    """Сводка рабочих групп Telegram за сутки — в раздел «Дайджесты» (в Telegram — если включено в настройках)."""
    from opsdash import digests

    settings = config.load_settings()
    chats = digests.group_messages(24)
    if not chats:
        return "в рабочих группах за сутки тихо"
    n = sum(len(c["messages"]) for c in chats)
    prompt = (
        f"Сделай сводку рабочих групп Telegram за сутки ({len(chats)} групп, {n} сообщений) строго по навыку "
        "groups-digest (.claude/skills/groups-digest/SKILL.md). Это фоновый запуск."
    )
    brain.run(prompt, model=settings["claude"]["model_digest"], job="groups", timeout_min=15)
    return f"групп: {len(chats)}, сообщений: {n}"


def job_briefs(uid: str | None = None, **_) -> str:
    """Брифы к встречам на ближайшие сутки-полтора (или к одной — по кнопке «Собрать бриф»)."""
    from opsdash import briefs

    settings = config.load_settings()
    if uid:
        e = store.row("SELECT * FROM events WHERE uid=?", (uid,))
        if not e:
            return "встречи уже нет в календаре"
        briefs.forget(uid)
        items = [dict(e)]
    else:
        items = briefs.pending(settings)
    if not items:
        return "новых встреч для брифа нет"
    listing = "\n".join(f"- {e['uid']} · {store.local(e['start'], '%d.%m %H:%M')} · {e['title'] or 'без названия'}"
                         for e in items)
    prompt = (
        f"Подготовь брифы к встречам строго по навыку meeting-brief (.claude/skills/meeting-brief/SKILL.md):\n{listing}\n"
        + ("Бриф к этой встрече запросил директор — собери его, даже если тема не очевидна. " if uid else "")
        + "Это фоновый запуск: директор не видит этот чат."
    )
    try:
        brain.run(prompt, model=settings["claude"].get("model_briefs") or "sonnet", job="briefs", timeout_min=20)
    finally:
        for e in items:  # не записал ни бриф, ни причину — помечаем, чтобы не запускать по кругу
            if not briefs.get(e["uid"]):
                briefs.fail(e["uid"], "бриф не собрался — нажмите «Собрать бриф», чтобы попробовать ещё раз")
    ready = sum(1 for e in items if (briefs.get(e["uid"]) or {}).get("status") == "ready")
    return f"брифов готово: {ready} из {len(items)}"


def job_followup(meeting_id: str, **_) -> str:
    """Текст итогов встречи для участников (followup.md) — по кнопке «Подготовить с Claude» на странице встречи."""
    settings = config.load_settings()
    if not records.get_meeting(meeting_id):
        return "встречи больше нет"
    prompt = (
        f"Подготовь текст итогов встречи `{meeting_id}` для участников по шагу «Текст для участников» навыка "
        "process-meeting (.claude/skills/process-meeting/SKILL.md): прочитай data/meetings/"
        f"{meeting_id}/summary.md и задачи встречи, запиши data/meetings/{meeting_id}/followup.md. "
        "Больше ничего не меняй и директору не пиши. Это фоновый запуск."
    )
    brain.run(prompt, model=settings["claude"]["model_digest"], job="followup", timeout_min=10)
    if not (records.meeting_dir(meeting_id) / "followup.md").exists():
        raise RuntimeError("Claude не создал followup.md")
    return "текст итогов готов"


def job_anthology(**_) -> str:
    settings = config.load_settings()
    prompt = (
        "Сделай недельный обзор для базы знаний строго по навыку anthology (.claude/skills/anthology/SKILL.md): "
        "предложи решения, уроки и удачи недели. Это фоновый запуск: директор узнаёт итог только через ./ops notify."
    )
    brain.run(prompt, model=settings["claude"]["model_digest"], job="anthology", timeout_min=20)
    return "обзор недели для базы знаний готов"


def job_lessons(**_) -> str:
    """Уроки из «Нет» (MOD-3): повторяющиеся отказы → предложения правил для навыков (навык lessons)."""
    from opsdash import skills

    if not skills.rejected(14):
        return "отклонённых за две недели нет — уроков нет"
    before = store.scalar("SELECT COUNT(*) FROM proposals WHERE kind='skill.rule'") or 0
    settings = config.load_settings()
    prompt = ("Найди уроки в отклонённых предложениях строго по навыку lessons (.claude/skills/lessons/SKILL.md). "
              "Это фоновый запуск: директор видит итог только через ./ops notify и предложения на «Да».")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="lessons", timeout_min=15)
    n = (store.scalar("SELECT COUNT(*) FROM proposals WHERE kind='skill.rule'") or 0) - before
    return f"предложено правил: {n}" if n else "повторов в отказах нет — правил не предлагаю"


def job_decisions(**_) -> str:
    """Решения по темам (MEM-3): темы без синонимов и «о чём», вопросы и что по ним решено, цепочки «меняет / уточняет /
    продолжает / отменяет», следующий шаг у открытых вопросов — навык decisions."""
    from opsdash import decisions

    def state() -> tuple[int, int]:
        rows = decisions.items(current=False)
        return sum(bool(r["prev"]) for r in rows), sum(bool((r.get("question") or "").strip()) for r in rows)

    links0, named0 = state()
    settings = config.load_settings()
    prompt = ("Обнови решения строго по навыку decisions (.claude/skills/decisions/SKILL.md): наведи порядок в темах, "
              "собери цепочки, сформулируй вопросы, что по ним решено и о чём каждая тема, найди следующий шаг у "
              "открытых вопросов. Это фоновый запуск.")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="decisions", timeout_min=40)
    links1, named1 = state()
    return f"связей в цепочках: было {links0}, стало {links1}; решений с вопросом: было {named0}, стало {named1}"


def job_style(**_) -> str:
    """Карточка стиля директора (opsdash.style): цифры по исходящим — кодом, текст карточки — навык style.
    Без нового в переписке Claude не зовём; не сохранил карточку — прежняя остаётся, задание отмечается ошибкой."""
    from opsdash import style

    st = style.stats()
    if st["messages"] < style.MIN_MESSAGES:
        return f"исходящих за полгода {st['messages']} — мало для карточки стиля (нужно {style.MIN_MESSAGES})"
    if not style.card():  # пока Claude пишет — карточка из одних цифр уже работает
        style.save_card(style.auto_card(st), author="auto", stats_=st)
    ds = st.get("drafts") or {}
    tail = (f" · черновики без правок или с мелкими правками: {round(ds['share'] * 100)}% из {ds['answered']}"
            if ds.get("share") is not None else "")
    if not style.stale():
        return "нового в переписке мало — карточка прежняя" + tail
    before = store.scalar("SELECT MAX(id) FROM style_cards") or 0
    settings = config.load_settings()
    prompt = ("Обнови карточку стиля директора строго по навыку style (.claude/skills/style/SKILL.md). Это фоновый "
              "запуск: директору ничего не пиши, итог — в карточке.")
    brain.run(prompt, model=settings["claude"]["model_digest"], job="style", timeout_min=20)
    if not store.scalar("SELECT 1 FROM style_cards WHERE id > ? AND author='claude'", (before,)):
        if (style.card() or {}).get("author") == "auto":  # свежие цифры — лучше прежних
            style.save_card(style.auto_card(st), author="auto", stats_=st)
        raise RuntimeError("Claude не сохранил карточку стиля (./ops style save) — действует прежняя")
    return f"карточка стиля обновлена по {st['messages']} сообщениям" + tail


def job_company_context(**_) -> str:
    settings = config.load_settings()
    prompt = (
        "Обнови раздел «О компании» сводки контекста строго по навыку company-context "
        "(.claude/skills/company-context/SKILL.md). Это фоновый запуск."
    )
    brain.run(prompt, model=settings["claude"]["model_digest"], job="company-context", timeout_min=20)
    return "раздел «О компании» обновлён"


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def job_projects(**_) -> str:
    settings = config.load_settings()
    prompt = (
        "Собери проекты строго по навыку projects (.claude/skills/projects/SKILL.md): какие задачи объединены одним "
        "результатом, что чего ждёт, где дубли. Это фоновый запуск: директор узнаёт итог только через ./ops notify."
    )
    # задачи, которые Claude сам положит в уже созданные проекты (без предложения), — чтобы итог их называл:
    # иначе «новых предложений нет» читается как «ничего не сделал»
    before = {r["id"]: r["project_id"] for r in store.rows("SELECT id, project_id FROM commitments WHERE status='open'")}
    brain.run(prompt, model=settings["claude"]["model_digest"], job="projects", timeout_min=20)
    moved = sum(1 for r in store.rows("SELECT id, project_id FROM commitments WHERE status='open' AND project_id IS NOT NULL")
                if r["id"] in before and before[r["id"]] != r["project_id"])
    n = store.scalar("SELECT COUNT(*) FROM proposals WHERE status='pending' AND batch LIKE 'projects:%'") or 0
    parts = ([f"на подтверждение: {n}"] if n else []) + (
        [f"в проекты добавлено {moved} {_plural(moved, 'задача', 'задачи', 'задач')}"] if moved else [])
    return " · ".join(parts) if parts else "проекты собраны, новых предложений нет"


def job_org(**_) -> str:
    """Структура (opsdash.org): Claude по ролям, переписке и встречам предлагает, кто кому подчиняется."""
    from opsdash import org

    settings = config.load_settings()
    prompt = (
        "Собери структуру компании строго по навыку org (.claude/skills/org/SKILL.md): кто кому подчиняется, кто вне "
        "структуры. Это фоновый запуск: директор видит предложения в «Люди → Структура» и узнаёт итог через ./ops notify."
    )
    before = {p["id"] for p in store.rows("SELECT id FROM proposals WHERE kind=?", (org.KIND,))}
    brain.run(prompt, model=settings["claude"]["model_digest"], job="org", timeout_min=20)
    org.remember_seen()
    waiting = org.pending()
    n = sum(1 for p in waiting if p["id"] not in before)
    asked = {p["payload"].get("person_id") for p in waiting}
    left = sum(1 for p in org.unplaced() if p["id"] not in asked)  # без места и без предложения
    return (f"предложено связей: {n}" if n else "новых связей нет") + (f" · ещё не в структуре: {left}" if left else "")


PROJECTS_PILE = 5  # новых задач вне проектов, после которых проекты собираются, не дожидаясь понедельника
PROJECTS_GAP = 20 * 60  # минут: такая сборка — не чаще раза в день
BACKFILL_RETRY = 30  # минут: наполнение памяти «идёт», а задания нет (перезапуск, сбой Claude) — продолжить через столько


def projects_pile() -> int:
    """Сколько ваших задач и «мне должны» появилось после прошлой сборки проектов и всё ещё ни в каком проекте
    (подзадачи не считаем — они идут в проект основной задачи сами)."""
    last = store.row("SELECT last_run FROM jobs WHERE name='projects'")
    if not last or not last["last_run"]:
        return 0  # ещё ни разу не собирали — первую сборку делает понедельник или кнопка
    return store.scalar(
        "SELECT COUNT(*) FROM commitments WHERE status='open' AND archived_at IS NULL AND project_id IS NULL "
        "AND parent_id IS NULL AND direction IN ('mine', 'to_me') AND created > ?", (last["last_run"],)) or 0


def job_stale(**_) -> str:
    settings = config.load_settings()
    if not settings["kaiten"].get("enabled") or not settings["notifications"].get("stale_pings", True):
        return "выключено"
    chat = bot.owner_chat(settings)
    if not chat or not config.get_secret("TELEGRAM_BOT_TOKEN"):
        return "бот не настроен"
    n = bot.send_stale(bot.get_bot(), chat)
    return f"напоминаний: {n}"


def job_autonomy(**_) -> str:
    """Автономия: действия, которые вы почти всегда подтверждаете, — предложить доверить PULSE (без ИИ)."""
    from opsdash import autonomy

    made = autonomy.suggest()
    return f"предложено доверить: {', '.join(autonomy.TITLES[p['payload']['key']] for p in made)}" if made \
        else "доверить пока нечего"


def job_ask(text: str, chat_id: str, reply_to: int | None = None, **_) -> str:
    settings = config.load_settings()
    sess = store.get_state("ask_session") or {}
    resume = None
    if sess.get("id") and sess.get("at") and time.time() - float(sess["at"]) < 30 * 60:
        resume = sess["id"]
    n = int(store.get_state("ask_counter", 0) or 0) + 1
    store.set_state("ask_counter", n)
    batch = f"ask:{n}"
    prompt = (
        f"Директор пишет тебе в Telegram (с телефона): «{text}»\n\n"
        f"Действуй по навыку ask (.claude/skills/ask/SKILL.md). Если создаёшь предложения "
        f"(./ops propose ...), указывай --batch {batch}. Твой последний ответ целиком уйдёт директору в Telegram — "
        "пиши коротко, простым текстом, без Markdown-таблиц."
    )
    b = bot.get_bot()
    try:
        res = brain.run(prompt, model=settings["claude"]["model_ask"], resume=resume, job="ask", timeout_min=10)
    except Exception as e:
        if resume:  # старая сессия могла пропасть — пробуем с чистого листа
            store.set_state("ask_session", None)
            res = brain.run(prompt, model=settings["claude"]["model_ask"], job="ask", timeout_min=10)
        else:
            b.send(chat_id, f"Не получилось ответить: {bot.e(str(e)[:500])}", reply_to=reply_to)
            raise
    store.set_state("ask_session", {"id": res.get("session_id"), "at": time.time()})
    answer = res["text"] or "Готово."
    items = [p for p in store.rows("SELECT id FROM proposals WHERE batch=? AND status='pending'", (batch,))]
    if items:
        from opsdash import proposals

        pending = proposals.list_proposals("pending", batch=batch)
        b.send(chat_id, bot.e(answer) + "\n\n" + bot.proposals_block(pending),
               bot.proposal_buttons(pending, batch), reply_to=reply_to)
    else:
        b.send(chat_id, bot.e(answer), reply_to=reply_to)
    return "ответ отправлен"


def job_chat(message_id: int, **_) -> str:
    from opsdash import chat

    return chat.run(message_id)


def job_voice(path: str, chat_id: str, reply_to: int | None = None, caption: str = "", **_) -> str:
    from pathlib import Path

    from opsdash import transcribe

    text = transcribe.transcribe_short(Path(path))
    b = bot.get_bot()
    if not text:
        b.send(chat_id, "Слов в голосовом не разобрать 🤷", reply_to=reply_to)
        return "пусто"
    b.send(chat_id, f"🎙 <i>{bot.e(text)}</i>", reply_to=reply_to)
    return job_ask(f"{caption}\n{text}".strip(), chat_id, reply_to)


def job_team_sync(**_) -> str:
    """Напарник: обмен журналом операций (opsdash.pair) — раз в минуту, пока совместная работа включена."""
    from opsdash import pair

    r = pair.sync()
    if r.get("skipped"):
        return r["skipped"]
    return f"отправлено {r['sent']}, получено {r['applied']}" + (f", ждут {r['waiting']}" if r.get("waiting") else "")


def job_housekeeping(**_) -> str:
    from opsdash import transcribe

    transcribe.release_if_idle()
    try:  # модель эмбеддингов «Памяти» — тоже: 0,7–1 ГБ, если ей 10 минут не пользовались
        from opsdash import embed

        embed.release_if_idle()
    except Exception:  # noqa: BLE001
        pass
    try:  # голос голосового режима (opsdash.tts) — около 300 МБ памяти, если 10 минут не говорили
        from opsdash import tts

        tts.release_if_idle()
    except Exception:  # noqa: BLE001
        pass
    try:
        bot.flush_outbox()
    except Exception:  # noqa: BLE001
        pass
    store.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND created < ?", (overview.since(24 * 30),))
    office.prune()
    from opsdash import day

    try:  # «Реальность дня»: новая задача на сегодня при перегрузе, изменился вердикт — уведомление в углу
        day.watch()
    except Exception as e:  # noqa: BLE001 — обслуживание не должно падать из-за сигнала
        store.log("day", f"сигналы дня: {e}", "warning")
    from opsdash import doctor

    try:  # «Здоровье»: источник замолчал или падает дольше часа — раз в день по источнику (угол экрана и Telegram)
        doctor.watch()
    except Exception as e:  # noqa: BLE001
        store.log("doctor", f"проверка здоровья: {e}", "warning")
    return "готово"


def job_update_check(**_) -> str:
    from opsdash import updates

    res = updates.check()
    return f'последняя версия {res["latest"]["sha"][:7]}' + (" — доступно обновление" if res["available"] else " — уже стоит")


def job_update(**_) -> str:
    """Поставить новую версию и перезапустить PULSE (кнопка «Обновить» в настройках)."""
    from opsdash import updates

    result = updates.apply()
    store.log("update", f"обновлено: {result}; перезапуск")
    updates.restart(in_daemon=in_daemon())
    return result


def job_restart(**_) -> str:
    """Перезапустить PULSE с уже скачанной версией: файлы обновили мимо кнопки «Обновить» (updates.stale)."""
    from opsdash import updates

    later = updates.libraries_busy()
    if not later:
        updates.sync_libraries(config.APP_DIR)
    store.log("update", "перезапуск с новой версией файлов" + (" (библиотеки — при перезапуске)" if later else ""))
    updates.restart(in_daemon=in_daemon())
    return "перезапуск"


def job_estimates(**_) -> str:
    """Разовая доразметка оценок времени у старых задач директора (opsdash.day)."""
    from opsdash import day

    return day.job_estimates()


def job_importance(**_) -> str:
    """Важность у задач без оценки — из неё и срока считается приоритет (opsdash.priorities, навык priorities)."""
    from opsdash import priorities

    return priorities.job_importance()


def job_autorun(**_) -> str:
    """«Автозапуск агента» (opsdash.autorun): дочитать брифы, отдать агенту задачи доверенных видов, запустить
    следующего из очереди, спросить «Запускать такие сам?»."""
    from opsdash import autorun

    return autorun.tick()


def job_autorun_run(run_id: int, **_) -> str:
    """Агент делает задачу по брифу (claude -p в папке проекта) — в своей очереди agent, по одному."""
    from opsdash import autorun

    return autorun.run(int(run_id))


def _first_finds() -> str:
    """«Первые находки» после мастера первого запуска (opsdash.welcome)."""
    from opsdash import welcome

    return welcome.job_first_finds()


REGISTRY = {
    **{f"collect:{src}": (lambda src: lambda **kw: collect_source(src))(src) for src in config.SOURCES},
    "recordings": job_recordings,
    "docs-index": job_docs_index,
    "agents-index": job_agents_index,
    "agents-watch": job_agents_watch,
    "memory-index": job_memory_index,
    "memory-day": job_memory_day,
    "memory-backfill": job_memory_backfill,
    "memory-leads": job_memory_leads,
    "memory-embed": job_memory_embed,
    "memory-model": job_memory_model,
    "transcribe": job_transcribe,
    "process-meeting": job_process_meeting,
    "triage": job_triage,
    "digest": job_digest,
    "anthology": job_anthology,
    "weekly": job_weekly,
    "groups": job_groups,
    "briefs": job_briefs,
    "followup": job_followup,
    "company-context": job_company_context,
    "projects": job_projects,
    "org": job_org,
    "stale": job_stale,
    "autonomy": job_autonomy,
    "ask": job_ask,
    "voice": job_voice,
    "chat": job_chat,
    "agent-brief": job_agent_brief,
    "autorun": job_autorun,
    "autorun-run": job_autorun_run,
    "task-log": job_task_log,
    "housekeeping": job_housekeeping,
    "update-check": job_update_check,
    "update": job_update,
    "restart": job_restart,
    "estimates": job_estimates,
    "importance": job_importance,
    "first-finds": lambda **kw: _first_finds(),
    "lessons": job_lessons,
    "decisions": job_decisions,
    "style": job_style,
    "team-sync": job_team_sync,
}

TITLES = {
    **{f"collect:{src}": f"Сбор: {s['title']}" for src, s in config.SOURCES.items()},
    "collect:mail": "Сбор: почта",
    "collect:calendar": "Сбор: календарь",
    "recordings": "Поиск новых записей",
    "team-sync": "Напарник: обмен",
    "docs-index": "Индекс документов",
    "agents-index": "Опыт агентов: индекс сессий",
    "agents-watch": "Поручения агентам: сессии и готовность",
    "memory-index": "Память: индекс «Вспомнить»",
    "memory-day": "Память дня: факты из переписки (Claude)",
    "memory-backfill": "Память: наполнение из разборов встреч (Claude)",
    "memory-leads": "Память: выжимки страниц (Claude)",
    "memory-embed": "Память: векторы для поиска по смыслу",
    "memory-model": "Память: скачать модель для поиска по смыслу",
    "transcribe": "Расшифровка встречи",
    "process-meeting": "Разбор встречи (Claude)",
    "triage": "Разбор сообщений (Claude)",
    "digest": "Дайджест (Claude)",
    "anthology": "База знаний: обзор недели (Claude)",
    "weekly": "Итоги недели (Claude)",
    "groups": "Сводка рабочих групп Telegram (Claude)",
    "briefs": "Брифы к встречам (Claude)",
    "followup": "Текст итогов встречи (Claude)",
    "company-context": "Сводка «О компании» для Claude",
    "projects": "Сборка проектов (Claude)",
    "org": "Сборка структуры (Claude)",
    "stale": "Напоминания: Kaiten без движения",
    "autonomy": "Автономия: что можно доверить PULSE",
    "ask": "Вопрос из Telegram (Claude)",
    "voice": "Голосовое из Telegram",
    "chat": "Спросить PULSE",
    "agent-brief": "Промт для агента (Claude)",
    "autorun": "Автозапуск агента: очередь",
    "autorun-run": "Агент делает задачу (Claude Code)",
    "task-log": "Ход задачи (Claude)",
    "housekeeping": "Обслуживание",
    "update-check": "Проверка обновлений PULSE",
    "update": "Обновление PULSE",
    "restart": "Перезапуск PULSE",
    "estimates": "Оценки времени у задач (Claude)",
    "importance": "Важность задач (Claude)",
    "first-finds": "Первые находки: разбор переписки за 5 дней (Claude)",
    "lessons": "Уроки из ваших «Нет» (Claude)",
    "decisions": "Решения: цепочки по темам (Claude)",
    "style": "Карточка вашего стиля ответов (Claude)",
}


def run_job(name: str, args: dict | None = None) -> str:
    fn = REGISTRY[name]
    started = time.time()
    store.execute(
        "INSERT INTO jobs(name, last_run, running) VALUES(?,?,1) "
        "ON CONFLICT(name) DO UPDATE SET last_run=excluded.last_run, running=1",
        (name, store.utcnow()),
    )
    run = office.start_run(name, args)  # раздел «Офис»: шаги Claude по ходу и итог
    try:
        result = fn(**(args or {}))
        store.execute(
            "UPDATE jobs SET last_ok=?, last_error=NULL, last_duration=?, running=0 WHERE name=?",
            (store.utcnow(), round(time.time() - started, 1), name),
        )
        store.log(name, f"ок: {result}")
        office.finish_run(run, name, args, result, None)
        notices.from_job(name, args, result, None)  # уведомление в углу экрана: что сделано
        return result
    except Exception as e:
        store.execute(
            "UPDATE jobs SET last_error=?, last_duration=?, running=0 WHERE name=?",
            (str(e)[:1000], round(time.time() - started, 1), name),
        )
        store.log(name, f"ошибка: {e}\n{traceback.format_exc()[-1500:]}", "error")
        office.finish_run(run, name, args, None, str(e))
        notices.from_job(name, args, None, str(e))
        raise


def _key(name: str, args: dict | None) -> str:
    return name + ("|" + repr(sorted((args or {}).items())) if args else "")


def in_daemon() -> bool:
    """Работают ли очереди PULSE (а не разовый запуск из командной строки или тестов)."""
    return bool(_queues)


def submit(name: str, kind: str = "light", args: dict | None = None, again: bool = False) -> bool:
    """Поставить задание в очередь PULSE. Без PULSE (из командной строки) — выполнить сразу.

    Задание, которое уже стоит или идёт, второй раз не ставится. again=True — для задания, которое работает порциями и
    ставит само себя: пока оно идёт, просьба запоминается, и в очередь оно встанет, как только закончит."""
    if name not in REGISTRY:
        raise KeyError(name)
    if not _queues:
        threading.Thread(target=_safe_run, args=(name, args), daemon=False).start()
        return True
    key = _key(name, args)
    with _pending_lock:
        if key in _pending:
            if key in _dropped:  # убрали из очереди и снова попросили — задание в ней ещё стоит, пусть выполнится
                _dropped.discard(key)
                return True
            if again and key in _running:
                _again[key] = (name, kind, args)
                return True
            return False
        _pending.add(key)
    _queues[kind].put((name, args, key))
    return True


def _safe_run(name: str, args: dict | None) -> None:
    try:
        run_job(name, args)
    except Exception:  # noqa: BLE001 — уже записано в журнал
        pass


def _worker(kind: str, stop: threading.Event) -> None:
    q = _queues[kind]
    while not stop.is_set():
        try:
            name, args, key = q.get(timeout=1)
        except queue.Empty:
            continue
        with _pending_lock:
            if key in _dropped:
                _dropped.discard(key)
                _pending.discard(key)
                continue
            _running.add(key)
        try:
            _safe_run(name, args)
        finally:
            with _pending_lock:
                _pending.discard(key)
                _running.discard(key)
                nxt = _again.pop(key, None)
            if nxt:  # следующая порция: задание просило запустить себя ещё раз
                submit(*nxt)


def queued() -> list[str]:
    with _pending_lock:
        return sorted(_pending - _dropped)


def unqueue(name: str, args: dict | None = None) -> bool:
    """Убрать из очереди задание, которое ещё ждёт (выполняющееся не трогаем). True — убрали."""
    key = _key(name, args)
    with _pending_lock:
        if key in _pending and key not in _running:
            _dropped.add(key)
            return True
    return False


def pending(name: str, args: dict | None = None) -> bool:
    """Ждёт ли задание в очередях PULSE или уже выполняется."""
    with _pending_lock:
        key = _key(name, args)
        return key in _pending and key not in _dropped


def running(name: str, args: dict | None = None) -> bool:
    """Выполняется ли задание в очередях PULSE прямо сейчас (а не просто ждёт)."""
    with _pending_lock:
        return _key(name, args) in _running


# --- расписание -----------------------------------------------------------------

def in_work_hours(settings: dict, at: datetime | None = None) -> bool:
    at = at or config.now(settings)
    wh = settings["owner"].get("work_hours") or {}
    days = wh.get("days") or [1, 2, 3, 4, 5]
    t = at.strftime("%H:%M")
    return at.isoweekday() in days and config.hhmm(wh.get("start"), "00:00") <= t < config.hhmm(wh.get("end"), "23:59")


def _due(name: str, minutes: float) -> bool:
    j = store.row("SELECT last_run FROM jobs WHERE name=?", (name,))
    last = store.parse_ts(j["last_run"]) if j else None
    return not last or datetime.now(timezone.utc) - last >= timedelta(minutes=minutes)


def _daily(key: str, at: str, settings: dict, workdays_only: bool = True) -> bool:
    """Ежедневное задание: пора, если время прошло и сегодня ещё не запускали.
    Если ноутбук был выключен утром — запустится при включении (но не позже чем через 4 часа)."""
    now = config.now(settings)
    if workdays_only and now.isoweekday() not in (settings["owner"].get("work_hours") or {}).get("days", [1, 2, 3, 4, 5]):
        return False
    try:
        hh, mm = (int(x) for x in config.hhmm(at).split(":"))
    except (ValueError, AttributeError):
        return False
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if not (target <= now < target + timedelta(hours=4)):
        return False
    stamp = f"daily:{key}:{now.date().isoformat()}"
    if store.get_state(stamp):
        return False
    store.set_state(stamp, True)
    return True


def _weekly(key: str, weekday: int, at: str, settings: dict) -> str | None:
    """Еженедельное задание (weekday: 1 — понедельник … 7 — воскресенье). Если в назначенный момент компьютер был
    выключен — запускается при первом включении после него. Возвращает дату назначенного дня (за какую неделю),
    None — не пора. Недели до того, как задание появилось, не догоняем."""
    now = config.now(settings)
    try:
        hh, mm = (int(x) for x in config.hhmm(at).split(":"))
        weekday = int(weekday)
    except (ValueError, AttributeError, TypeError):
        return None
    target = (now - timedelta(days=(now.isoweekday() - weekday) % 7)).replace(hour=hh, minute=mm, second=0,
                                                                              microsecond=0)
    if target > now:
        target -= timedelta(days=7)
    since = store.get_state(f"weekly:{key}:since")
    if not since:
        store.set_state(f"weekly:{key}:since", now.isoformat())
        since = now.isoformat()
    if target < datetime.fromisoformat(since):
        return None
    stamp = f"weekly:{key}:{target.date().isoformat()}"
    if store.get_state(stamp):
        return None
    store.set_state(stamp, True)
    return target.date().isoformat()


TRIAGE_GAP = 10  # минут
_style_checked = [0.0]  # когда последний раз проверяли, хватает ли исходящих для первой карточки стиля
IMPORTANCE_GAP = 120  # минут: оценка важности новых задач (opsdash.priorities)
AUTONOMY_GAP = 6 * 60  # минут: не пора ли предложить доверить действие (opsdash.autonomy)


def tick(settings: dict | None = None) -> list[str]:
    """Один проход планировщика: что пора запустить."""
    settings = settings or config.load_settings()
    sch = settings["schedule"]
    started = []

    def go(name: str, kind: str = "light", args: dict | None = None):
        if submit(name, kind, args):
            started.append(name)

    # встреча через N минут — карточка поверх всех окон (meeting_alert). Здесь, а не заданием в очереди: очередь
    # бывает занята сбором или разбором, а карточка опоздать не должна. Только в работающем PULSE, не из CLI и тестов
    if in_daemon():
        from opsdash import meeting_alert

        meeting_alert.run(settings)

    for src in config.SOURCES:
        if settings[src].get("enabled") and _due(f"collect:{src}", config.source_minutes(src, settings)):
            go(f"collect:{src}")
    if _due("recordings", 1):
        go("recordings")
    off = config.archived_jobs(settings)  # задания архивных разделов (Документы, База знаний) не запускаем
    if settings["knowledge"].get("folders") and "docs-index" not in off and _due("docs-index", sch.get("docs_minutes") or 30):
        go("docs-index")
    if _due("housekeeping", 5):
        go("housekeeping")
    if settings["team"].get("enabled") and _due("team-sync", 1):
        go("team-sync")
    if _due("memory-index", 5):  # новые сообщения и встречи — в «Вспомнить»; без новых — миллисекунды
        go("memory-index")
    if settings["office"].get("folders") and _due("agents-index", 60):  # опыт агентов — до того, как Claude Code удалит журналы
        go("agents-index")
    if _due("agents-watch", 1):  # поручение открыли в Claude — найти сессию, следить, не готова ли
        from opsdash import agents

        if agents.watching():
            go("agents-watch")
    # «Автозапуск агента»: включён — очередь раз в 2 минуты; выключен — раз в полчаса, только «Запускать такие сам?»
    # и поручения, которые директор отдал агенту сам (./ops autorun start, кнопка в окне задачи)
    from opsdash import autorun

    if _due("autorun", 2 if autorun.enabled(settings) or autorun.busy() else 30):
        go("autorun")
    # раз в сутки (и при первом запуске) — не вышла ли новая версия PULSE; ставит её директор кнопкой
    if settings["updates"].get("auto_check") and settings["updates"].get("repo") and _due("update-check", 24 * 60):
        go("update-check")
    # разбор сообщений: по таймеру — или сразу, как накопилось triage_batch новых (налетело много чатов разом);
    # между запусками по накоплению — не меньше TRIAGE_GAP минут, чтобы не разбирать по кругу
    unread = store.scalar("SELECT COUNT(*) FROM messages WHERE processed=0") or 0
    batch = int(sch.get("triage_batch") or 0)
    if unread and in_work_hours(settings) and (
            _due("triage", sch["triage_minutes"]) or (batch and unread >= batch and _due("triage", TRIAGE_GAP))):
        go("triage", "heavy")
    if sch.get("digest_morning") and _daily("digest_morning", sch["digest_morning"], settings):
        go("digest", "heavy", {"when": "утренний"})
    if sch.get("digest_evening") and _daily("digest_evening", sch["digest_evening"], settings):
        go("digest", "heavy", {"when": "вечерний"})
    if sch.get("stale_check") and settings["kaiten"].get("enabled") and _daily("stale", sch["stale_check"], settings):
        go("stale")
    if sch.get("weekly_time") and (day := _weekly("summary", sch.get("weekly_day") or 5, sch["weekly_time"], settings)):
        go("weekly", "heavy", {"day": day})
    if sch.get("groups_digest") and settings["telegram"].get("enabled") and _daily("groups", sch["groups_digest"], settings):
        go("groups", "heavy")
    if settings["briefs"].get("enabled") and in_work_hours(settings) and _due("briefs", sch.get("briefs_minutes") or 60):
        from opsdash import briefs

        if briefs.pending(settings, limit=1):
            go("briefs", "heavy")
    # автономия: что вы почти всегда подтверждаете — предложить доверить PULSE. Подсчёт без ИИ, в рабочее время
    if in_work_hours(settings) and _due("autonomy", AUTONOMY_GAP):
        go("autonomy")
    if (sch.get("anthology_weekly") and "anthology" not in off and config.now(settings).weekday() == 4  # пятница
            and _daily("anthology", sch["anthology_weekly"], settings)):
        go("anthology", "heavy")
    if (sch.get("context_weekly") and "company-context" not in off
            and config.now(settings).weekday() == 0  # понедельник, до утреннего дайджеста
            and _daily("company-context", sch["context_weekly"], settings)):
        go("company-context", "heavy")
    if (sch.get("lessons_weekly") and config.now(settings).weekday() == 4  # пятница: уроки из «Нет» за две недели
            and _daily("lessons", sch["lessons_weekly"], settings)):
        go("lessons", "heavy")
    if (sch.get("decisions_weekly") and config.now(settings).weekday() == 0  # понедельник: решения ↔ задачи
            and _daily("decisions", sch["decisions_weekly"], settings)):
        go("decisions", "heavy")
    # вопросы и «о чём» тем появились в 2.0.22 (цепочки — в 2.0.21): у накопленных решений их нет — один раз в рабочее
    # время помощник формулирует их и связывает решения сам, не дожидаясь понедельника
    if not store.get_state("decisions_questions") and in_work_hours(settings):
        if store.scalar("SELECT 1 FROM anthology WHERE kind='decision' AND status='accepted' LIMIT 1"):
            store.set_state("decisions_questions", config.now(settings).date().isoformat())
            go("decisions", "heavy")
    # карточка стиля (opsdash.style): по пятницам вечером, если в переписке набралось новое; первая — не дожидаясь
    # пятницы, один раз в рабочее время, когда исходящих хватает
    if (sch.get("style_weekly") and config.now(settings).weekday() == 4
            and _daily("style", sch["style_weekly"], settings)):
        go("style", "heavy")
    elif not store.get_state("style_first") and in_work_hours(settings) and time.time() - _style_checked[0] > 600:
        from opsdash import style

        _style_checked[0] = time.time()  # подсчёт исходящих — не чаще раза в 10 минут, пока их мало
        if style.enough():
            store.set_state("style_first", config.now(settings).date().isoformat())
            if not style.card():
                go("style", "heavy")
    if (sch.get("projects_weekly") and config.now(settings).weekday() == 0  # понедельник: проекты к началу недели
            and _daily("projects", sch["projects_weekly"], settings)):
        go("projects", "heavy")
    # и между понедельниками: набралось PROJECTS_PILE новых задач вне проектов — собрать ещё раз, в рабочее время
    # и не чаще раза в день (новые задачи встреч и переписки ложатся в проекты, а не ждут неделю)
    elif (sch.get("projects_weekly") and config.now(settings).weekday() != 0 and in_work_hours(settings)
          and _due("projects", PROJECTS_GAP) and projects_pile() >= PROJECTS_PILE):
        go("projects", "heavy")
    # структура: после первой сборки кнопкой — сама, когда в «Людях» появилось ORG_PILE новых людей вне структуры,
    # в рабочее время и не чаще раза в день
    from opsdash import org

    if in_work_hours(settings) and _due("org", 24 * 60) and store.get_state(org.SEEN_KEY) is not None \
            and org.pile() >= org.ORG_PILE:
        go("org", "heavy")
    # «Память»: факты из переписки за день — до вечернего дайджеста; разовое наполнение из разборов — один раз после
    # обновления, в рабочее время; выжимки страниц — раз в день, если набралось новое
    mem = settings.get("memory") or {}
    if mem.get("enabled", True):
        if mem.get("day", True) and mem.get("day_time") and _daily("memory-day", mem["day_time"], settings):
            go("memory-day", "heavy")
        backfill = store.get_state("memory_backfill")
        if not backfill and in_work_hours(settings) and _due("memory-backfill", 60):
            from opsdash import memory

            if memory.backfill_state()["todo"]:
                store.set_state("memory_backfill", "running")
                go("memory-backfill", "heavy")
            else:
                store.set_state("memory_backfill", "done")
        elif backfill == "running" and not pending("memory-backfill") and _due("memory-backfill", BACKFILL_RETRY):
            go("memory-backfill", "heavy")  # цепочку порций оборвал перезапуск PULSE или сбой Claude — продолжаем
        if in_work_hours(settings) and _due("memory-leads", 24 * 60):
            from opsdash import memory

            if memory.leads_due():
                go("memory-leads", "heavy")
    # «Реальность дня»: один раз оценить время у открытых задач директора, появившихся до оценок (opsdash.day)
    from opsdash import day

    if not store.get_state(day.BACKFILL) and in_work_hours(settings) and _due("estimates", 6 * 60):
        if day.unestimated(limit=1):
            go("estimates", "heavy")
        else:
            store.set_state(day.BACKFILL, config.now(settings).date().isoformat())
    # приоритет: важность у задач, где её ещё нет (появились до приоритетов, добавлены вручную или навык при записи
    # не увидел ничего особенного) — лёгкая модель пачкой, в рабочее время, не чаще раза в IMPORTANCE_GAP минут
    from opsdash import priorities

    if in_work_hours(settings) and _due("importance", IMPORTANCE_GAP) and priorities.unassessed(limit=1):
        go("importance", "heavy")
    return started


def start_workers(stop: threading.Event) -> list[threading.Thread]:
    for kind in ("light", "heavy", "transcribe", "interactive", "chat", "agent"):
        _queues[kind] = queue.Queue()
    # задания, прерванные выключением компьютера, — продолжаем (поставленные на паузу ждут «Продолжить»)
    store.execute("UPDATE jobs SET running=0")
    store.set_state("daemon_started", store.utcnow())  # «Здоровье»: сигнал «источник замолчал» — не раньше этого срока
    office.interrupted()
    store.execute("UPDATE ask_messages SET status='failed', error='Прервано перезапуском PULSE — спросите ещё раз' "
                  "WHERE status='running'")
    from opsdash import agents

    agents.interrupted()
    from opsdash import autorun

    autorun.interrupted()
    for m in store.rows("SELECT id, status FROM meetings WHERE status IN ('transcribing','processing')"):
        records.update_meeting(m["id"], status="new" if m["status"] == "transcribing" else "transcribed")
        if m["status"] == "processing":
            submit("process-meeting", "heavy", {"meeting_id": m["id"]})
    threads = []
    for kind in ("light", "heavy", "transcribe", "interactive", "chat", "agent"):  # agent — «Автозапуск агента»
        t = threading.Thread(target=_worker, args=(kind, stop), daemon=True, name=f"worker-{kind}")
        t.start()
        threads.append(t)

    def scheduler():
        while not stop.is_set():
            try:
                tick()
            except Exception as e:  # noqa: BLE001
                store.log("scheduler", f"ошибка планировщика: {e}", "error")
            stop.wait(20)

    t = threading.Thread(target=scheduler, daemon=True, name="scheduler")
    t.start()
    threads.append(t)
    return threads
