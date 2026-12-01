"""Автономия: доверить PULSE действие, которое директор и так всегда подтверждает.

По каждому действию из «Настройки → Автономия» (config.DEFAULTS["autonomy"]) PULSE считает, как директор отвечает на
его предложения: последние LAST_N решений за WINDOW_DAYS дней (proposals.akey — какое действие стоит за предложением).
Принято не меньше READY_RATE при хотя бы MIN_DECIDED решениях, а действие всё ещё «после подтверждения» — PULSE сам
предлагает его доверить: предложение autonomy.on на Сводке и в боте. «Да» включает «Сам», «Нет» — не спрашивать
SNOOZE_DAYS дней. Писать коллегам от имени директора (telegram.remind) сюда не входит ни в каком режиме.

Исходы — как у качества навыков (skills._outcome): accepted — «Да» (или директор закрыл сам, пока предложение ждало:
PULSE угадал), rejected — «Нет», auto — PULSE сделал сам, dropped — отпало само (в долю не входит).

Кто закрывает задачи (closures): вы сами, по вашему «Да» на подсказку PULSE или PULSE сам — строка в «Задачах → Готово»
и в «Автономии»: видно, какую долю работы PULSE уже берёт на себя.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from opsdash import config, store

WINDOW_DAYS = 56  # окно решений: 8 недель
LAST_N = 30  # в долю — последние решения, не больше: после правки навыка старые «Нет» не держат долю вниз
MIN_DECIDED = 15  # меньше решений — доверять рано, даже если все «Да»
READY_RATE = 0.95
SNOOZE_DAYS = 30  # после «Нет» на «Доверить?» не спрашивать
CLOSURE_DAYS = 14  # «Кто закрывал» — за столько же, сколько показывает колонка «Готово»

# действия «Автономии» по группам: ключ настройки, название, пояснение — страница настроек и тексты предложений
GROUPS = [
    ("Kaiten", [
        ("kaiten_create_for_me", "Создавать карточки на вас", "Когда вы говорите «поставлю себе задачу»"),
        ("kaiten_create_for_others", "Создавать карточки на коллег", "Поручения с понятным исполнителем из встреч и переписки"),
        ("kaiten_comment", "Писать комментарии в карточки", "Ход задачи из переписки в её карточку"),
        ("kaiten_update", "Менять сроки и исполнителей", "Когда на встрече договорились о переносе или передаче"),
    ]),
    ("Календарь", [
        ("calendar", "Создавать и отменять встречи", "Встречи по задачам, о которых вы просили"),
    ]),
    ("Задачи", [
        ("task_done", "Закрывать выполненные", "Задачи PULSE, которые по встречам и переписке выглядят выполненными"),
        ("attention_done", "Убирать «Нужен ответ»", "Когда по вашему сообщению видно, что вы уже ответили"),
        ("task_meeting", "Связывать со встречами", "Встречи в календаре, которые посвящены задаче"),
        ("task_wait", "Отмечать «ждёт»", "Задача ждёт другую задачу или событие, если это не сказано прямо"),
        ("task_merge", "Объединять дубли", "Та же работа, записанная другими словами"),
        ("task_log", "Дописывать в ход задачи", "Переписку, которая относится к задаче по теме, а не по людям"),
        ("project_create", "Собирать в новый проект", "Задачи с общим результатом"),
    ]),
]
KEYS = [k for _, items in GROUPS for k, _, _ in items]
TITLES = {k: t for _, items in GROUPS for k, t, _ in items}

# что PULSE будет делать сам — для предложения «Пусть PULSE сам …» и уведомления в боте
DOING = {
    "kaiten_create_for_me": "создаёт карточки в Kaiten на вас",
    "kaiten_create_for_others": "создаёт карточки в Kaiten на коллег",
    "kaiten_comment": "пишет комментарии в карточки Kaiten",
    "kaiten_update": "меняет сроки и исполнителей в Kaiten",
    "calendar": "создаёт и отменяет встречи в календаре",
    "task_done": "закрывает выполненные задачи",
    "attention_done": "убирает «Нужен ответ», когда вы уже ответили",
    "task_meeting": "связывает задачи со встречами",
    "task_wait": "отмечает, что задача ждёт другую задачу или событие",
    "task_merge": "объединяет задачи-дубли",
    "task_log": "дописывает переписку в ход задачи",
    "project_create": "собирает задачи в новые проекты",
}
# что увидят другие люди, если PULSE будет делать это сам, — в «Подробнее» у предложения
VISIBLE = {
    "kaiten_create_for_others": "Карточки сразу увидят коллеги в Kaiten.",
    "kaiten_comment": "Комментарии сразу увидят участники карточки.",
    "kaiten_update": "Перенос срока или исполнителя сразу увидят в Kaiten.",
    "calendar": "Приглашения сразу уйдут участникам встречи.",
}


# действие по типу предложения — для тех, что записаны без akey (PULSE до 2.0.79 ещё работал, когда база уже
# обновилась): карточка Kaiten — по исполнителю (_key)
KIND_KEYS = {"kaiten.comment": "kaiten_comment", "kaiten.update": "kaiten_update", "kaiten.block": "kaiten_update",
             "calendar.create": "calendar", "calendar.cancel": "calendar", "task.done": "task_done",
             "attention.done": "attention_done", "task.meeting": "task_meeting", "task.wait": "task_wait",
             "task.merge": "task_merge", "task.log": "task_log", "project.create": "project_create"}


def _key(p: dict, me: int | None) -> str | None:
    if p["akey"]:
        return p["akey"]
    if p["kind"] == "kaiten.create_card":
        who = store.loads(p["payload"], {}).get("responsible_id")
        return "kaiten_create_for_me" if not who or who == me else "kaiten_create_for_others"
    return KIND_KEYS.get(p["kind"])


def _pl(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


def _outcome(p: dict) -> str:
    from opsdash import skills

    return skills._outcome(p)


def _undone(autos: list[dict]) -> int:
    """Сколько сделанного PULSE самим директор потом вернул: задачу снова открыли, «Нужен ответ» вернули."""
    n = 0
    for p in autos:
        pl = store.loads(p["payload"], {})
        if p["akey"] == "task_done" and pl.get("commitment_id"):
            n += bool(store.row("SELECT 1 FROM commitments WHERE id=? AND status='open'", (pl["commitment_id"],)))
        elif p["akey"] == "attention_done" and pl.get("attention_id"):
            n += bool(store.row("SELECT 1 FROM attention WHERE id=? AND reopened_at > ?",
                                (pl["attention_id"], p["decided_at"] or p["created"])))
    return n


def stats(settings: dict | None = None) -> dict[str, dict]:
    """По каждому действию «Автономии»: mode (auto | confirm), yes/no/decided/rate — последние решения директора,
    auto — сделано самим PULSE за окно, undone — из них вернули, pending — ждут ответа, ready — пора предложить
    доверить, offer — предложение «Доверить?» уже ждёт ответа, snoozed — после «Нет» не спрашиваем до этой даты,
    line — строка для настроек («Приняли 29 из 29 за 8 недель»)."""
    settings = settings or config.load_settings()
    kinds = [*KIND_KEYS, "kaiten.create_card"]
    rows = store.rows("SELECT id, kind, akey, status, auto, result, payload, created, decided_at FROM proposals "
                      f"WHERE (akey IS NOT NULL OR kind IN ({','.join('?' * len(kinds))})) AND created >= ? ORDER BY id",
                      (*kinds, _since(WINDOW_DAYS)))
    me = (store.get_state("kaiten_me") or {}).get("id")
    by_key: dict[str, list[dict]] = {}
    for p in rows:
        p["akey"] = _key(p, me)
        if not p["akey"]:
            continue
        p["outcome"] = _outcome(p)
        by_key.setdefault(p["akey"], []).append(p)
    offers = {}
    for p in store.rows("SELECT id, status, payload, result, decided_at FROM proposals WHERE kind='autonomy.on' "
                        "AND (status='pending' OR (status='rejected' AND decided_at >= ?)) ORDER BY id",
                        (_since(SNOOZE_DAYS),)):
        key = store.loads(p["payload"], {}).get("key")
        res = store.loads(p["result"], None)
        if key and not (p["status"] == "rejected" and isinstance(res, dict) and res.get("note")):  # отпало само — не «Нет»
            offers.setdefault(key, []).append(p)
    out = {}
    for key in KEYS:
        items = by_key.get(key, [])
        decided = sorted((p for p in items if p["outcome"] in ("accepted", "rejected")),
                         key=lambda p: (p["decided_at"] or p["created"], p["id"]), reverse=True)[:LAST_N]
        yes = sum(p["outcome"] == "accepted" for p in decided)
        autos = [p for p in items if p["outcome"] == "auto"]
        mode = "auto" if settings["autonomy"].get(key) == "auto" else "confirm"
        pending_offer = next((p for p in offers.get(key, []) if p["status"] == "pending"), None)
        refused = [p for p in offers.get(key, []) if p["status"] == "rejected"]
        snoozed = None
        if refused:
            last = store.parse_ts(refused[-1]["decided_at"])
            snoozed = (last + timedelta(days=SNOOZE_DAYS)).astimezone(config.tz(settings)).date() if last else None
        s = {"key": key, "title": TITLES[key], "mode": mode, "yes": yes, "no": len(decided) - yes,
             "decided": len(decided), "rate": round(yes / len(decided), 3) if decided else None,
             "auto": len(autos), "undone": _undone(autos) if autos else 0,
             "pending": sum(p["outcome"] == "pending" for p in items),
             "offer": pending_offer["id"] if pending_offer else None, "snoozed": snoozed,
             "since_on": store.get_state(f"autonomy_on:{key}")}
        s["trusted"] = len(decided) >= MIN_DECIDED and s["rate"] is not None and s["rate"] >= READY_RATE
        s["ready"] = mode == "confirm" and s["trusted"]
        s["line"] = line(s)
        out[key] = s
    return out


def share_text(s: dict) -> str:
    """«29 из 29 за 8 недель» или «29 из 30 последних»: окно в тексте — то, по которому считали."""
    tail = "последних" if s["decided"] >= LAST_N else f"за {WINDOW_DAYS // 7} недель"
    return f"{s['yes']} из {s['decided']} {tail}"


def line(s: dict) -> str:
    """Строка под действием в «Автономии»: как вы отвечали и что PULSE уже сделал сам."""
    parts = []
    if s["mode"] == "auto":
        if s["auto"]:
            parts.append(f"Сделал сам: {s['auto']} за {WINDOW_DAYS // 7} недель")
            if s["undone"]:
                parts.append(f"вы вернули {s['undone']}")
        else:
            parts.append("Сам пока ничего не делал")
    elif s["decided"]:
        parts.append(f"Вы приняли {share_text(s)}")
    else:
        parts.append("Предложений пока не было")
    if s["pending"]:
        parts.append(f"ждут ответа: {s['pending']}")
    return " · ".join(parts)


def reason_text(s: dict) -> str:
    no = "ни одного «Нет»" if not s["no"] else f"«Нет» — {s['no']}"
    return f"Вы приняли {share_text(s)}, {no}"


def suggest(settings: dict | None = None, *, notify: bool = True) -> list[dict]:
    """Действия, которые пора доверить: по каждому — предложение «Пусть PULSE сам …» (одно на действие) и сообщение
    в боте с кнопками. Ждущее предложение, которое стало неактуально (долю принятых уронили «Нет» или «Сам» включили
    вручную), отпадает само. Возвращает новые предложения."""
    from opsdash import proposals

    settings = settings or config.load_settings()
    made = []
    for key, s in stats(settings).items():
        if s["offer"]:
            if not s["ready"]:
                proposals.reject(s["offer"], note="уже включено" if s["mode"] == "auto" else "доля принятых снизилась")
            else:  # цифры в «почему» — свежие
                store.execute("UPDATE proposals SET reason=? WHERE id=? AND status='pending'", (reason_text(s), s["offer"]))
            continue
        if not s["ready"] or s["snoozed"]:
            continue
        p = proposals.propose_autonomy(key=key, reason=reason_text(s), stats=s)
        made.append(p)
        store.log("autonomy", f"предложено доверить: {TITLES[key]} ({share_text(s)})")
        if notify:
            _notify(p, s)
    return made


def _notify(p: dict, s: dict) -> None:
    from opsdash import bot

    if not bot.owner_chat(config.load_settings()) or not config.get_secret("TELEGRAM_BOT_TOKEN"):
        return
    e = bot.e
    title = TITLES[s["key"]]
    text = (f"<b>Можно доверить PULSE: {e(title[:1].lower() + title[1:])}</b>\n"
            f"{e(reason_text(s))}. Нажмите «Доверить», и PULSE будет делать это сам, без вашего «Да». "
            "Выключить можно в Настройках → Автономия, там же видно, сколько он сделал сам.")
    if VISIBLE.get(s["key"]):
        text += f"\n<i>{e(VISIBLE[s['key']])}</i>"
    bot.notify(text, buttons=[[{"text": "✅ Доверить", "callback_data": f"p:a:{p['id']}"},
                               {"text": "✖ Пока нет", "callback_data": f"p:r:{p['id']}"}]])


def turn_on(key: str) -> dict:
    """«Да» на «Доверить?»: действие — в «Сам». Дата включения — для «сделал сам с …»."""
    if key not in KEYS:
        raise ValueError(f"нет такого действия автономии: {key}")
    config.update_settings("autonomy", {key: "auto"})
    store.set_state(f"autonomy_on:{key}", config.now().date().isoformat())
    return {"key": key, "title": TITLES[key]}


# --- кто закрывает задачи ----------------------------------------------------------------------------------------

def closures(days: int = CLOSURE_DAYS) -> dict:
    """Задачи, закрытые за days дней: self — вы сами (в том числе пока ждала подсказка PULSE), yes — по вашему «Да»
    на подсказку PULSE, auto — PULSE сам. Так же — «Нужен ответ»: attention."""
    since = _since(days)
    out = {"days": days}
    done = {r["id"] for r in store.rows("SELECT id FROM commitments WHERE status='done' AND closed_at >= ?", (since,))}
    by_task: dict[int, dict] = {}
    for p in store.rows("SELECT payload, auto, result FROM proposals WHERE kind='task.done' AND status='done' "
                        "AND decided_at >= ?", (_since(days + WINDOW_DAYS),)):
        cid = store.loads(p["payload"], {}).get("commitment_id")
        if cid in done:
            by_task[cid] = p
    out["tasks"] = _split(done, by_task)
    answered = {r["id"] for r in store.rows("SELECT id FROM attention WHERE status='done' AND updated >= ?", (since,))}
    by_att: dict[int, dict] = {}
    for p in store.rows("SELECT payload, auto, result FROM proposals WHERE kind='attention.done' AND status='done' "
                        "AND decided_at >= ?", (_since(days + WINDOW_DAYS),)):
        aid = store.loads(p["payload"], {}).get("attention_id")
        if aid in answered:
            by_att[aid] = p
    out["attention"] = _split(answered, by_att)
    return out


def _split(ids: set, props: dict) -> dict:
    t = {"total": len(ids), "self": 0, "yes": 0, "auto": 0}
    for i in ids:
        p = props.get(i)
        res = store.loads(p["result"], {}) if p else {}
        if not p or (isinstance(res, dict) and res.get("note")):  # «закрыли вручную» — сделали сами
            t["self"] += 1
        elif p["auto"]:
            t["auto"] += 1
        else:
            t["yes"] += 1
    t["pulse"] = t["yes"] + t["auto"]
    t["pct"] = {k: round(t[k] * 100 / t["total"]) if t["total"] else 0 for k in ("self", "yes", "auto")}
    return t


def closed_by(ids: list[int]) -> dict[int, str]:
    """Как закрыта задача: yes — по вашему «Да» на подсказку PULSE, auto — PULSE сам. Закрытые вами — не в ответе."""
    if not ids:
        return {}
    out = {}
    marks = ",".join("?" * len(ids))
    for p in store.rows("SELECT payload, auto, result FROM proposals WHERE kind='task.done' AND status='done' "
                        f"AND CAST(json_extract(payload, '$.commitment_id') AS INTEGER) IN ({marks})", ids):
        res = store.loads(p["result"], {})
        if isinstance(res, dict) and res.get("note"):
            continue
        out[store.loads(p["payload"], {}).get("commitment_id")] = "auto" if p["auto"] else "yes"
    return out
