"""Напарник, PAIR-5: общие «Ваши правила» навыков PULSE (docs/07-совместная-работа.md).

Правило навыка бывает личным (scope=own, по умолчанию) и общим (scope=shared). Общее уходит напарнику операцией
rule; у него оно появляется предложением «Включить правило» и начинает действовать только после его «Да».
Правку текста автором напарник получает сам (правило он уже принял); если автор перестал делиться правилом,
у напарника оно выключается.

Навыки харнеса (папка проекта и её .claude/) сюда не входят: их держат в общем плагине Claude Code в git
(docs/07-совместная-работа.md).
"""

from __future__ import annotations

from opsdash import pair, store


def share(rule_id: int, on: bool = True) -> dict:
    r = store.row("SELECT * FROM skill_rules WHERE id=?", (rule_id,))
    if not r:
        raise pair.PairError(f"Нет правила [{rule_id}]")
    if r.get("team_author") and r["team_author"] != pair.my_key():
        raise pair.PairError("Это правило напарника: делиться им или нет, решает он")
    store.execute("UPDATE skill_rules SET scope=?, team_uid=COALESCE(team_uid, ?), updated=? WHERE id=?",
                  ("shared" if on else "own", store.new_uid(r.get("created")), store.utcnow(), rule_id))
    return store.row("SELECT * FROM skill_rules WHERE id=?", (rule_id,))


def _payload(r: dict) -> dict:
    return {"skill": r["skill"], "text": r["text"], "enabled": bool(r["enabled"]),
            "withdrawn": r.get("scope") != "shared"}


def _before_publish() -> None:
    me = pair.my_key()
    for r in store.rows("SELECT * FROM skill_rules WHERE team_uid IS NOT NULL AND (team_author IS NULL OR "
                        "team_author=?)", (me,)):
        st, diff = pair._changed("rule", r["team_uid"], _payload(r))
        if st is None and r.get("scope") != "shared":
            continue  # ни разу не делились
        if diff:
            pair.emit("rule", r["team_uid"], diff)


def _apply_rule(op: dict, st: dict | None) -> str:
    from opsdash import proposals, skills

    d = {**((st or {}).get("data") or {}), **(op.get("data") or {})}
    local = store.row("SELECT * FROM skill_rules WHERE team_uid=?", (op["uid"],))
    if local:
        if d.get("withdrawn"):
            skills.set_rule(local["id"], enabled=False)
        elif d.get("text") and d["text"] != local["text"]:
            skills.set_rule(local["id"], text_=d["text"])
    elif not d.get("withdrawn") and d.get("enabled", True):
        if not skills.get(d.get("skill") or ""):
            return "waiting"  # навыка нет в этой версии PULSE — появится после обновления
        title = f"Правило {pair.peer_name(op['author'])} для «{skills.get(d['skill'])['title']}»: {d['text']}"
        proposals.propose_team_rule(skill=d["skill"], text=d["text"], title=title, author=op["author"],
                                    rule_uid=op["uid"])
    pair._commit_state(op, st, op.get("data") or {})
    return "applied"


def accept(payload: dict) -> int:
    """«Да» на правило напарника: включить у себя (общее, автор — напарник)."""
    from opsdash import skills

    rid = skills.add_rule(payload["skill"], payload["text"], source="team")
    store.execute("UPDATE skill_rules SET scope='shared', team_uid=?, team_author=? WHERE id=?",
                  (payload["rule_uid"], payload["author"], rid))
    return rid


pair.APPLIERS["rule"] = _apply_rule
pair.HOOKS["before_publish"].append(_before_publish)
