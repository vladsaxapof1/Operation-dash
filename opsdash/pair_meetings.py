"""Напарник, PAIR-4: общие встречи (docs/07-совместная-работа.md).

Ключ общей встречи — UID события календаря без приставки источника и начало события в UTC: у всех приглашённых он
одинаковый. Запись без события получает свой ключ rec:<ключ PULSE>:<id встречи>; такую напарник связывает со своей
по времени, участникам и общим фразам расшифровок.

Две операции:
- meeting_copy — «у меня есть запись этой встречи»: длительность, покрытие слота календаря, сколько спикеров
  подписано, сколько слов, берусь ли разбирать. Расшифровка уходит в хранилище обмена meetings/<ключ>/<автор>/.
- meeting — разбор готов: заголовок, участники, кто разбирал, чья запись основная. Разбор, расшифровка основной
  записи и метаданные — в хранилище обмена.

Кто разбирает: тот, чья операция meeting_copy с «берусь разбирать» раньше. Второй PULSE свою запись хранит как
запасную и process-meeting не запускает. Основная запись — с лучшим покрытием; при разнице меньше 10% — где больше
слов. Если запись напарника покрывает встречу на 15% больше той, по которой разобрали, в карточке встречи кнопка
«Пересобрать разбор по записи напарника» — пересобирает тот, кто нажал, на своей подписке.

Что уходит: только встречи, которые общие (`is_shared`). Личная встреча (meetings.private) не уходит никогда; если
напарник пометил встречу личной, она перестаёт быть общей и здесь. Правило «общая встреча» работает, только когда
человек подтвердил в настройках, что расшифровки можно отдавать напарнику (team.meetings_ok).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from opsdash import config, pair, store, team

SHARED_FILES = ("transcript.md", "transcript.json", "summary.md", "meta.json", "speakers.json")
COPY_FILES = ("transcript.md", "transcript.json", "meta.json")
SAME_COVERAGE = 0.10   # разница покрытия меньше — основную выбирают по числу слов
REBUILD_GAIN = 0.15    # запись напарника на столько полнее — предложить пересобрать разбор
DONE = ("transcribed", "processing", "processed")


# --- ключ и пометка «общая» ----------------------------------------------------------------------------------------

def key_for(m: dict) -> str | None:
    """Ключ общей встречи: событие календаря без приставки источника + начало в UTC."""
    ev = (m.get("event_uid") or "").strip()
    if ev:
        ev = re.sub(r"^[a-z]+:", "", ev)
        uid, _, start = ev.partition("#")
        if start:
            try:
                start = datetime.fromisoformat(start).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
            except ValueError:
                pass
        return f"{uid}#{start}" if start else uid
    if pair.my_key():
        return f"rec:{pair.my_key()}:{m['id']}"
    return None


def _partner_present(m: dict) -> bool:
    p = pair.partner()
    if not p:
        return False
    people = team._people()
    for name in store.loads(m.get("participants"), []) or []:
        if team.resolve(name, people) == p["id"]:  # «Олег», когда Олегов двое, — не напарник наверняка
            return True
    email = (store.scalar("SELECT email FROM people WHERE id=?", (p["id"],)) or "").lower()
    if email and m.get("event_uid"):
        att = store.scalar("SELECT attendees FROM events WHERE uid=?", (m["event_uid"],)) or ""
        return email in att.lower()
    return False


def _in_shared_project(m: dict) -> bool:
    return bool(store.scalar(
        "SELECT 1 FROM commitments c JOIN projects p ON p.id=c.project_id WHERE p.shared=1 AND "
        "c.source_type='meeting' AND c.source_ref=? LIMIT 1", (m["id"],)))


def is_shared(m: dict) -> bool:
    if m.get("private"):
        return False
    if m.get("shared") is not None:
        return bool(m["shared"])
    s = pair.settings()
    if m.get("team_owner") and m["team_owner"] != pair.my_key():
        return True  # пришла от напарника
    if not (s.get("meetings_rule") and s.get("meetings_ok")):
        return False
    since = s.get("meetings_since") or ""
    if since and (m.get("started_at") or "")[:10] < since:
        return False  # раньше границы — только кнопкой «Сделать общей» на встрече
    return _partner_present(m) or _in_shared_project(m)


def set_shared(meeting_id: str, value: bool | None) -> None:
    """Переключатель на встрече: True — общая, False — не делиться, None — по правилу."""
    store.execute("UPDATE meetings SET shared=? WHERE id=?", (None if value is None else int(bool(value)), meeting_id))
    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if m and value is False and m.get("team_key"):
        pair.emit("meeting", m["team_key"], {"withdrawn": True})


# --- оценка записи -------------------------------------------------------------------------------------------------

def _dir(meeting_id: str) -> Path:
    return config.MEETINGS_DIR / meeting_id


def _meta(meeting_id: str) -> dict:
    try:
        return json.loads((_dir(meeting_id) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def score(m: dict) -> dict:
    """Покрытие слота календаря, доля подписанных спикеров, число слов."""
    words = 0
    try:
        for u in json.loads((_dir(m["id"]) / "transcript.json").read_text(encoding="utf-8")):
            words += len((u.get("text") or "").split())
    except (OSError, ValueError):
        try:
            words = len((_dir(m["id"]) / "transcript.md").read_text(encoding="utf-8").split())
        except OSError:
            pass
    meta = _meta(m["id"])
    speakers = meta.get("speakers") or []
    named = [s for s in speakers if (meta.get("speaker_names") or {}).get(s)]
    coverage = None
    ev = store.row("SELECT start, \"end\" FROM events WHERE uid=?", (m.get("event_uid") or "",)) \
        if m.get("event_uid") else None
    dur = float(m.get("duration_sec") or 0)
    if ev:
        try:
            slot = (datetime.fromisoformat(ev["end"]) - datetime.fromisoformat(ev["start"])).total_seconds()
            coverage = round(min(1.0, dur / slot), 3) if slot > 0 else None
        except (TypeError, ValueError):
            coverage = None
    return {"duration": round(dur), "coverage": coverage, "named": round(len(named) / len(speakers), 2) if speakers
            else 0, "words": words}


def better(a: dict, b: dict) -> bool:
    """Запись a лучше b: больше покрытие (или длительность без события); почти равные — больше слов."""
    ca = a.get("coverage") if a.get("coverage") is not None else None
    cb = b.get("coverage") if b.get("coverage") is not None else None
    if ca is not None and cb is not None:
        if abs(ca - cb) >= SAME_COVERAGE:
            return ca > cb
    else:
        da, db = a.get("duration") or 0, b.get("duration") or 0
        if max(da, db) and abs(da - db) / max(da, db) >= SAME_COVERAGE:
            return da > db
    return (a.get("words") or 0) > (b.get("words") or 0)


def gain(a: dict, b: dict) -> float:
    """На сколько a полнее b: по покрытию, без события — по длительности."""
    if a.get("coverage") is not None and b.get("coverage") is not None:
        return a["coverage"] - b["coverage"]
    da, db = a.get("duration") or 0, b.get("duration") or 0
    return (da - db) / db if db else 0.0


# --- копии и разбор ------------------------------------------------------------------------------------------------

def copies(team_key: str) -> list[dict]:
    """Записи встречи у обоих: [{author, score, processing, op}], по порядку операций."""
    last: dict[str, dict] = {}
    for r in store.rows("SELECT op, author, data FROM team_ops WHERE obj='meeting_copy' AND uid=? "
                        "AND state IN ('applied', 'sent', 'pending') ORDER BY op", (team_key,)):
        d = store.loads(r["data"], {}) or {}
        was = last.get(r["author"], {})
        last[r["author"]] = {"author": r["author"], "op": r["op"], "score": d.get("score") or {},
                             "processing": bool(d.get("processing")) or was.get("processing", False),
                             "name": pair.peer_name(r["author"])}  # оценка — последняя, «берусь» — любая
    return list(last.values())


def processor(team_key: str) -> str | None:
    """Кто разбирает: самая ранняя операция «берусь разбирать»."""
    for r in store.rows("SELECT author, data FROM team_ops WHERE obj='meeting_copy' AND uid=? "
                        "AND state IN ('applied', 'sent', 'pending') ORDER BY op", (team_key,)):
        if (store.loads(r["data"], {}) or {}).get("processing"):
            return r["author"]
    return None


def _ensure_key(m: dict) -> str | None:
    if m.get("team_key"):
        return m["team_key"]
    k = key_for(m)
    if k:
        store.execute("UPDATE meetings SET team_key=? WHERE id=?", (k, m["id"]))
    return k


def _upload(m: dict, key: str, names: tuple[str, ...]) -> list[str]:
    t = pair.transport()
    sent = []
    for name in names:
        p = _dir(m["id"]) / name
        if not p.exists():
            continue
        data = p.read_bytes()
        if name == "meta.json":  # путь к записи на диске напарнику не нужен
            meta = json.loads(data.decode("utf-8"))
            meta.pop("source_file", None)
            data = json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")
        t.put_blob(f"meetings/{_safe(key)}/{pair.my_key()}/{name}", data)
        sent.append(name)
    return sent


def _safe(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]  # ключ встречи с «@», «#» и «:» — не имя папки


def after_transcribe(meeting_id: str) -> bool:
    """Расшифровка готова. Общая встреча — сообщить о своей записи, отправить расшифровку и, если никто ещё не
    взялся, взяться разбирать. Вернуть True, если разбирать здесь."""
    if not pair.enabled():
        return True
    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if not m or not is_shared(m):
        return True
    key = _ensure_key(m)
    try:
        pair.sync()  # сначала забрать чужое: вдруг напарник уже взялся
    except Exception as e:  # noqa: BLE001 — без связи разбираем сами
        store.log("team-sync", f"встреча {meeting_id}: обмен перед разбором не удался: {e}", "warning")
    first = processor(key)
    take = first in (None, pair.my_key())
    _upload(m, key, COPY_FILES)
    pair.emit("meeting_copy", key, {"meeting": meeting_id, "score": score(m), "processing": take},
              update_state=False)
    if not take:
        store.execute("UPDATE meetings SET status='transcribed', error=? WHERE id=?",
                      (f"Разбирает {pair.peer_name(first)}: разбор придёт от напарника", meeting_id))
    try:
        pair.sync()
    except Exception as e:  # noqa: BLE001
        store.log("team-sync", f"встреча {meeting_id}: не отправлено сразу: {e}", "warning")
    return take


def should_process(meeting_id: str) -> bool:
    """Перед разбором: если встречу разбирает напарник — не разбирать."""
    if not pair.enabled():
        return True
    m = store.row("SELECT team_key FROM meetings WHERE id=?", (meeting_id,))
    if not m or not m["team_key"]:
        return True
    first = processor(m["team_key"])
    return first in (None, pair.my_key())


def after_process(meeting_id: str, rebuild: bool = False) -> None:
    """Разбор готов здесь: общая встреча — разбор и основную расшифровку напарнику. rebuild — пересобрали по
    другой записи: напарник заменит свой разбор этим."""
    if not pair.enabled():
        return
    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if not m or not is_shared(m):
        return
    key = _ensure_key(m)
    files = _upload(m, key, SHARED_FILES)
    summary = (_dir(meeting_id) / "summary.md")
    digest = hashlib.sha1(summary.read_bytes()).hexdigest() if summary.exists() else None
    pair.emit("meeting", key, {
        "meeting": meeting_id, "title": m["title"], "started_at": m["started_at"], "duration_sec": m["duration_sec"],
        "participants": store.loads(m["participants"], []), "headline": m.get("headline"),
        "processor": pair.my_key(), "primary": m.get("team_owner") or pair.my_key(), "files": files,
        "summary": digest, "withdrawn": False, "rebuild": bool(rebuild)})


def _before_publish() -> None:
    """Общие встречи, о которых напарник ещё не знает: отправить. Снятые с общих — отозвать."""
    if not pair.enabled():
        return
    me = pair.my_key()
    for m in store.rows("SELECT * FROM meetings WHERE status IN ('transcribed', 'processing', 'processed') "
                        "ORDER BY started_at DESC LIMIT 200"):
        shared = is_shared(m)
        key = m.get("team_key") or (key_for(m) if shared else None)
        if not key:
            continue
        st = pair._state("meeting", key)
        if not shared:
            if st and not st["data"].get("withdrawn") and (st.get("owner") == me or m.get("private")):
                pair.emit("meeting", key, {"withdrawn": True})
            continue
        _ensure_key(m)
        has_copy = store.scalar("SELECT 1 FROM team_ops WHERE obj='meeting_copy' AND uid=? AND author=?", (key, me))
        if not has_copy and not (m.get("team_owner") and m["team_owner"] != me and not m.get("source_file")):
            _upload(m, key, COPY_FILES)
            pair.emit("meeting_copy", key, {"meeting": m["id"], "score": score(m), "processing":
                                            m["status"] == "processed" and processor(key) in (None, me)},
                      update_state=False)
        if m["status"] == "processed" and processor(key) == me and (not st or st["data"].get("withdrawn")
                                                                     or st["data"].get("processor") != me):
            after_process(m["id"])


# --- применение операций напарника ---------------------------------------------------------------------------------

def _local_by_key(key: str) -> dict | None:
    return store.row("SELECT * FROM meetings WHERE team_key=?", (key,))


def _shingles(text: str, n: int = 6) -> set[str]:
    words = re.findall(r"\w+", (text or "").lower())
    return {" ".join(words[i:i + n]) for i in range(0, max(0, len(words) - n + 1))}


def same_recording(local_text: str, peer_text: str) -> bool:
    return len(_shingles(local_text) & _shingles(peer_text)) >= 10


def _match_without_event(key: str, d: dict, author: str) -> dict | None:
    """Своя запись без события календаря, похожая на запись напарника: время, участники, общие фразы."""
    try:
        start = datetime.fromisoformat(d.get("started_at") or "")
    except ValueError:
        return None
    dur = float(d.get("duration_sec") or (d.get("score") or {}).get("duration") or 0)
    if not dur:
        return None
    for m in store.rows("SELECT * FROM meetings WHERE team_key IS NULL OR team_key LIKE 'rec:%'"):
        try:
            ms = datetime.fromisoformat(m["started_at"])
        except (TypeError, ValueError):
            continue
        md = float(m["duration_sec"] or 0)
        overlap = (min(ms.timestamp() + md, start.timestamp() + dur) - max(ms.timestamp(), start.timestamp()))
        if md <= 0 or overlap / min(md, dur) < 0.7:
            continue
        peer_people = set(d.get("participants") or [])
        if peer_people and not peer_people & set(store.loads(m["participants"], []) or []):
            continue
        peer = pair.transport().get_blob(f"meetings/{_safe(key)}/{author}/transcript.md")
        local = _dir(m["id"]) / "transcript.md"
        if peer and local.exists() and same_recording(local.read_text(encoding="utf-8"), peer.decode("utf-8")):
            store.execute("UPDATE meetings SET team_key=? WHERE id=?", (key, m["id"]))
            return store.row("SELECT * FROM meetings WHERE id=?", (m["id"],))
        from opsdash import notices

        notices.add("team", "Похоже, у напарника запись той же встречи",
                    f"«{m['title']}»: время и участники совпадают. Объединить?",
                    f"/meetings/{m['id']}?team_link={key}", "info", merge_hours=24)
    return None


def link(meeting_id: str, key: str) -> None:
    """Кнопка «Объединить»: своя встреча — та же, что у напарника."""
    store.execute("UPDATE meetings SET team_key=? WHERE id=?", (key, meeting_id))


def _apply_copy(op: dict, st: dict | None) -> str:
    _changed_keys.add(op["uid"])
    return "applied"


def _write_files(meeting_id: str, key: str, author: str, files: list[str], *, keep_own: bool) -> None:
    t = pair.transport()
    d = _dir(meeting_id)
    d.mkdir(parents=True, exist_ok=True)
    for name in files:
        data = t.get_blob(f"meetings/{_safe(key)}/{author}/{name}")
        if data is None:
            continue
        target = d / name
        if keep_own and target.exists() and name.startswith("transcript"):
            alt = d / name.replace("transcript", f"transcript.{pair.my_key()}", 1)
            if not alt.exists():
                target.replace(alt)  # своя запись остаётся запасной, поиск её не индексирует
        target.write_bytes(data)


def _apply_meeting(op: dict, st: dict | None) -> str:
    d = {**((st or {}).get("data") or {}), **(op.get("data") or {})}
    key, author = op["uid"], op["author"]
    m = _local_by_key(key)
    if d.get("withdrawn"):
        if m and m.get("team_owner") == author and not m.get("source_file"):
            import shutil

            shutil.rmtree(_dir(m["id"]), ignore_errors=True)  # встреча пришла только от напарника — убираем
            store.execute("DELETE FROM meetings WHERE id=?", (m["id"],))
        elif m:
            store.execute("UPDATE meetings SET shared=0 WHERE id=?", (m["id"],))
        pair._commit_state(op, st, op.get("data") or {})
        return "applied"
    if m is None and key.startswith("rec:"):
        m = _match_without_event(key, d, author)
    me = pair.my_key()
    if m is None:
        mid = d.get("meeting") or key
        if store.scalar("SELECT 1 FROM meetings WHERE id=?", (mid,)):
            mid = f"{mid}-{author[:12]}"
        store.execute(
            "INSERT INTO meetings(id, title, started_at, duration_sec, status, participants, headline, team_key, "
            "team_owner, shared, created, updated) VALUES(?,?,?,?, 'processed', ?,?,?,?,1,?,?)",
            (mid, d.get("title"), d.get("started_at"), d.get("duration_sec"), store.json_col(d.get("participants") or []),
             d.get("headline"), key, d.get("primary") or author, store.utcnow(), store.utcnow()))
        _write_files(mid, key, author, d.get("files") or [], keep_own=False)
    elif m.get("status") != "processed" or (m.get("team_owner") and m["team_owner"] != me) or d.get("rebuild"):
        # своя запись есть, разбора нет (разбирал напарник) — берём его разбор; основная — его, своя — запасная
        primary = d.get("primary") or author
        files = d.get("files") or []
        if primary == me:
            files = [f for f in files if not f.startswith("transcript")]
        summary = _dir(m["id"]) / "summary.md"
        if d.get("rebuild") and summary.exists():
            summary.replace(_dir(m["id"]) / "summary.prev.md")  # прежний разбор — рядом, для сверки
        _write_files(m["id"], key, author, files, keep_own=True)
        store.execute("UPDATE meetings SET status='processed', error=NULL, headline=COALESCE(?, headline), "
                      "team_owner=? WHERE id=?", (d.get("headline"), None if primary == me else primary, m["id"]))
    else:
        # разобрали оба (одновременно): свой разбор остаётся, разбор напарника — рядом, для сверки
        data = pair.transport().get_blob(f"meetings/{_safe(key)}/{author}/summary.md")
        if data:
            (_dir(m["id"]) / f"summary.{author}.md").write_bytes(data)
    pair._commit_state(op, st, op.get("data") or {})
    _changed_keys.add(key)
    return "applied"


_changed_keys: set[str] = set()


def rebuild_offer(meeting_id: str) -> dict | None:
    """Запись напарника заметно полнее той, по которой разобрали: {author, name, gain}. Иначе None."""
    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if not m or not m.get("team_key"):
        return None
    me = pair.my_key()
    primary = m.get("team_owner") or me
    cs = {c["author"]: c for c in copies(m["team_key"])}
    base = cs.get(primary, {}).get("score") or (score(m) if primary == me else None)
    if not base:
        return None
    best = None
    for author, c in cs.items():
        if author == primary:
            continue
        g = gain(c["score"], base)
        if g >= REBUILD_GAIN and (best is None or g > best["gain"]):
            best = {"author": author, "name": c["name"], "gain": round(g, 2)}
    return best


def rebuild(meeting_id: str, author: str) -> None:
    """«Пересобрать разбор по записи напарника»: его расшифровка становится основной, разбор — заново, здесь."""
    from opsdash import jobs

    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if not m or not m.get("team_key"):
        raise pair.PairError("встреча не общая")
    _write_files(meeting_id, m["team_key"], author, ["transcript.md", "transcript.json"], keep_own=True)
    store.execute("UPDATE meetings SET team_owner=?, status='transcribed' WHERE id=?", (author, meeting_id))
    pair.emit("meeting_copy", m["team_key"], {"meeting": meeting_id, "score": score(m), "processing": True,
                                              "rebuild": True}, update_state=False)
    jobs.submit("process-meeting", kind="heavy", args={"meeting_id": meeting_id, "rebuild": True})


def switch_transcript(meeting_id: str, author: str) -> None:
    """Переключатель расшифровки в карточке встречи: какую запись считать основной (и индексировать)."""
    m = store.row("SELECT * FROM meetings WHERE id=?", (meeting_id,))
    if not m or not m.get("team_key"):
        raise pair.PairError("встреча не общая")
    me = pair.my_key()
    current = m.get("team_owner") or me
    if author == current:
        return
    d = _dir(meeting_id)
    for name in ("transcript.md", "transcript.json"):
        cur = d / name
        stash = d / name.replace("transcript", f"transcript.{current}", 1)
        want = d / name.replace("transcript", f"transcript.{author}", 1)
        if cur.exists() and not stash.exists():
            cur.replace(stash)
        if want.exists():
            want.replace(cur)
        elif author != me:
            data = pair.transport().get_blob(f"meetings/{_safe(m['team_key'])}/{author}/{name}")
            if data:
                cur.write_bytes(data)
    store.execute("UPDATE meetings SET team_owner=? WHERE id=?", (None if author == me else author, meeting_id))
    from opsdash import jobs

    jobs.submit("memory-index")


def _after_pull() -> None:
    if _changed_keys:
        from opsdash import jobs

        _changed_keys.clear()
        jobs.submit("memory-index")


pair.APPLIERS["meeting_copy"] = _apply_copy
pair.APPLIERS["meeting"] = _apply_meeting
pair.STATELESS.add("meeting_copy")
pair.HOOKS["before_publish"].append(_before_publish)
pair.HOOKS["after_pull"].append(_after_pull)
