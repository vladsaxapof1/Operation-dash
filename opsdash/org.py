"""Структура компании («Люди → Структура»): кто кому подчиняется.

У человека в «Людях» один руководитель (people.manager_id) или пометка «вне структуры» (people.org_out: внешний
консультант, партнёр, подрядчик). Верх дерева — те, у кого нет руководителя, но есть подчинённые; человек без
руководителя и без подчинённых — «ещё не в структуре».

Связи предлагает Claude (навык org, предложение people.org): директор принимает по одному или все разом. Сам
директор ставит связь перетаскиванием плитки или полем «Руководитель» в карточке человека: тогда ждущие предложения
по этому человеку снимаются. Круг (А под Б, Б под А) не сохраняется.
"""

from __future__ import annotations

from opsdash import store

KIND = "people.org"


class OrgError(ValueError):
    pass


def _people() -> dict[int, dict]:
    return {p["id"]: p for p in store.rows("SELECT id, name, role, manager_id, org_out FROM people ORDER BY name")}


def chain(pid: int, people: dict[int, dict] | None = None) -> list[int]:
    """Руководители человека снизу вверх: [руководитель, его руководитель, …]. Круг из старых данных обрывается."""
    people = people if people is not None else _people()
    out, seen, cur = [], {pid}, (people.get(pid) or {}).get("manager_id")
    while cur and cur in people and cur not in seen:
        out.append(cur)
        seen.add(cur)
        cur = people[cur].get("manager_id")
    return out


def would_cycle(pid: int, manager_id: int, people: dict[int, dict] | None = None) -> bool:
    """Станет ли круг, если поставить manager_id руководителем pid: pid уже выше manager_id по цепочке."""
    return manager_id == pid or pid in chain(manager_id, people)


def reports(pid: int) -> list[dict]:
    return store.rows("SELECT id, name, role FROM people WHERE manager_id=? ORDER BY name", (pid,))


def _reject_pending(pid: int, note: str) -> int:
    from opsdash import proposals

    n = 0
    for p in pending():
        if p["payload"].get("person_id") == pid:
            proposals.reject(p["id"], note=note)
            n += 1
    return n


def set_manager(pid: int, manager_id: int | None, *, by: str = "director") -> dict:
    """Поставить руководителя (None — убрать). by='director' — директор сам: ждущие предложения по человеку
    снимаются, его решение главнее. by='proposal' — директор сказал «Да» на предложение Claude."""
    people = _people()
    if pid not in people:
        raise OrgError(f"нет человека [{pid}] в «Людях»")
    if manager_id is not None:
        if manager_id not in people:
            raise OrgError(f"нет человека [{manager_id}] в «Людях»")
        if would_cycle(pid, manager_id, people):
            raise OrgError(f"{people[manager_id]['name']} и так в подчинении у {people[pid]['name']}: получится круг")
    store.execute("UPDATE people SET manager_id=?, org_out=0, updated=? WHERE id=?", (manager_id, store.utcnow(), pid))
    if by == "director":
        _reject_pending(pid, "вы поставили руководителя сами")
    return {"person_id": pid, "manager_id": manager_id}


def set_outside(pid: int, outside: bool = True, *, by: str = "director") -> dict:
    """Вне структуры: внешний человек — дерево его не показывает. Его подчинённые переходят к его руководителю."""
    p = store.row("SELECT id, manager_id FROM people WHERE id=?", (pid,))
    if not p:
        raise OrgError(f"нет человека [{pid}] в «Людях»")
    if outside:
        store.execute("UPDATE people SET manager_id=? WHERE manager_id=?", (p["manager_id"], pid))
        store.execute("UPDATE people SET manager_id=NULL, org_out=1, updated=? WHERE id=?", (store.utcnow(), pid))
    else:
        store.execute("UPDATE people SET org_out=0, updated=? WHERE id=?", (store.utcnow(), pid))
    if by == "director":
        _reject_pending(pid, "вы отметили сами")
    return {"person_id": pid, "outside": outside}


def on_delete(pid: int) -> None:
    """Человека удалили из «Людей»: его подчинённые переходят к его руководителю, предложения о нём снимаются."""
    p = store.row("SELECT manager_id FROM people WHERE id=?", (pid,))
    store.execute("UPDATE people SET manager_id=? WHERE manager_id=?", ((p or {}).get("manager_id"), pid))
    _reject_pending(pid, "человека удалили из «Людей»")
    from opsdash import proposals

    for pr in pending():  # предложения поставить удалённого руководителем
        if pr["payload"].get("manager_id") == pid:
            proposals.reject(pr["id"], note="человека удалили из «Людей»")


def pending() -> list[dict]:
    from opsdash import proposals

    return [p for p in proposals.list_proposals("pending", limit=500) if p["kind"] == KIND]


def unplaced(people: dict[int, dict] | None = None) -> list[dict]:
    """Ещё не в структуре: без руководителя, без подчинённых и не «вне структуры»."""
    people = people if people is not None else _people()
    bosses = {p["manager_id"] for p in people.values() if p["manager_id"]}
    return [p for p in people.values() if not p["manager_id"] and not p["org_out"] and p["id"] not in bosses]


def tree(people: list[dict] | None = None) -> dict:
    """Дерево для экрана «Структура». Связи — подтверждённые и, пунктиром, предложенные Claude: человек без
    руководителя с предложением стоит под предложенным руководителем (node.proposal), предложение сменить
    руководителя — пометкой у плитки на нынешнем месте. Предложение, которое замкнуло бы круг вместе
    с другими предложениями, остаётся пометкой у плитки человека в «ещё не в структуре».

    people — уже собранные записи «Людей» (с загрузкой и задачами для плиток); пусто — из базы."""
    rows = people if people is not None else store.rows("SELECT * FROM people ORDER BY name")
    by_id = {p["id"]: p for p in rows}
    props = {}
    for pr in pending():
        pid = pr["payload"].get("person_id")
        if pid in by_id and pid not in props:
            props[pid] = pr
    parent: dict[int, int] = {}
    for p in rows:
        if p.get("manager_id") in by_id and not p.get("org_out"):
            parent[p["id"]] = p["manager_id"]

    def up(pid: int) -> set[int]:
        seen, cur = set(), parent.get(pid)
        while cur and cur not in seen:
            seen.add(cur)
            cur = parent.get(cur)
        return seen

    suggested: dict[int, int] = {}  # человек → руководитель по предложению (пока не подтверждено)
    for pid, pr in sorted(props.items()):
        pl = pr["payload"]
        mid = pl.get("manager_id")
        if pid in parent or pl.get("outside") or mid not in by_id or by_id[mid].get("org_out"):
            continue
        if mid == pid or pid in up(mid):
            continue
        parent[pid] = mid
        suggested[pid] = mid

    kids: dict[int, list[int]] = {}
    for pid, mid in parent.items():
        kids.setdefault(mid, []).append(pid)

    def node(pid: int, depth: int, seen: frozenset) -> dict:
        p = by_id[pid]
        children = [node(k, depth + 1, seen | {pid}) for k in sorted(kids.get(pid, []),
                    key=lambda k: (-len(kids.get(k, [])), by_id[k]["name"])) if k not in seen]
        pr = props.get(pid)
        return {"p": p, "kids": children, "depth": depth, "size": sum(1 + c["size"] for c in children),
                "suggested": pid in suggested, "proposal": pr,
                "change": pr if pr and pid not in suggested else None}

    roots = [pid for pid in by_id if pid not in parent and kids.get(pid) and not by_id[pid].get("org_out")]
    roots.sort(key=lambda r: (-len(kids.get(r, [])), by_id[r]["name"]))
    placed = set(parent) | set(roots)
    loose = [by_id[pid] for pid in by_id if pid not in placed and not by_id[pid].get("org_out")]
    outside = [p for p in rows if p.get("org_out")]
    for p in loose + outside:
        p["org_proposal"] = props.get(p["id"])
    return {"roots": [node(r, 0, frozenset()) for r in roots], "loose": loose, "outside": outside,
            "pending": list(props.values()), "suggested": len(suggested), "placed": len(placed),
            "by_id": by_id}


def text() -> str:
    """Структура текстом — для ./ops org и для Claude: отступы по уровням, у каждого роль и номер."""
    t = tree()
    lines: list[str] = []

    def walk(n: dict) -> None:
        p = n["p"]
        mark = " (предложено Claude, ждёт «Да»)" if n["suggested"] else ""
        if n["change"]:
            mid = n["change"]["payload"].get("manager_id")
            other = t["by_id"].get(mid)
            mark = f" (Claude предлагает: руководитель — {other['name']})" if other else " (Claude предлагает: вне структуры)"
        lines.append("  " * n["depth"] + f"[{p['id']}] {p['name']}" + (f" · {p['role']}" if p.get("role") else "") + mark)
        for k in n["kids"]:
            walk(k)

    for r in t["roots"]:
        walk(r)
    if not t["roots"]:
        lines.append("Связей пока нет.")
    if t["loose"]:
        lines.append("")
        lines.append("Ещё не в структуре:")
        for p in t["loose"]:
            pr = p.get("org_proposal")
            lines.append(f"  [{p['id']}] {p['name']}" + (f" · {p['role']}" if p.get("role") else "")
                         + (f" (ждёт «Да»: {pr['title']})" if pr else ""))
    if t["outside"]:
        lines.append("")
        lines.append("Вне структуры: " + ", ".join(f"[{p['id']}] {p['name']}" for p in t["outside"]))
    return "\n".join(lines)


SEEN_KEY = "org_seen"  # кого Claude уже видел при прошлой сборке структуры: новых людей считаем от этого списка
ORG_PILE = 3  # новых людей вне структуры, после которых структура собирается сама (после первой сборки кнопкой)


def remember_seen() -> None:
    store.set_state(SEEN_KEY, sorted(p["id"] for p in store.rows("SELECT id FROM people")))


def pile() -> int:
    """Сколько людей появилось после прошлой сборки и всё ещё не в структуре. До первой сборки — 0: первую делает
    директор кнопкой."""
    seen = store.get_state(SEEN_KEY)
    if seen is None:
        return 0
    return sum(1 for p in unplaced() if p["id"] not in set(seen))
