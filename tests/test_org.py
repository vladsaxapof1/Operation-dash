"""Структура (opsdash.org): кто кому подчиняется. Связи предлагает Claude (people.org), директор принимает по одной
или все разом; сам переносит плитку. Круг не сохраняется; удалённый руководитель отдаёт команду своему."""

import pytest
from fastapi.testclient import TestClient

from opsdash import cli, config, org, proposals, records, store


@pytest.fixture
def client():
    from opsdash.web.app import app

    return TestClient(app, base_url="http://localhost:8765")


def _company() -> dict:
    ids = {}
    for name, role in [("Олег Соколов", "Генеральный директор"), ("Мария Кузнецова", "Коммерческий директор"),
                       ("Пётр Иванов", "Руководитель продаж"), ("Анна Смирнова", "Менеджер по продажам"),
                       ("Иван Петров", "Менеджер по продажам"), ("Дмитрий Орлов", "Внешний консультант")]:
        ids[name.split()[0]] = records.upsert_person(name, role=role)
    return ids


def test_manager_chain_and_cycle():
    p = _company()
    org.set_manager(p["Мария"], p["Олег"])
    org.set_manager(p["Пётр"], p["Мария"])
    assert org.chain(p["Пётр"]) == [p["Мария"], p["Олег"]]
    with pytest.raises(org.OrgError, match="круг"):
        org.set_manager(p["Олег"], p["Пётр"])
    with pytest.raises(org.OrgError, match="круг"):
        org.set_manager(p["Олег"], p["Олег"])
    t = org.tree()
    assert [r["p"]["name"] for r in t["roots"]] == ["Олег Соколов"]
    assert t["roots"][0]["size"] == 2
    assert {x["name"] for x in t["loose"]} == {"Анна Смирнова", "Иван Петров", "Дмитрий Орлов"}


def test_proposals_overlay_accept_and_no_repeat():
    p = _company()
    org.set_manager(p["Мария"], p["Олег"])
    a = proposals.propose_org(person_id=p["Пётр"], manager_id=p["Мария"], reason="ставит ему задачи на планёрке",
                              source_ref="meeting:m1")
    b = proposals.propose_org(person_id=p["Анна"], manager_id=p["Пётр"], reason="по роли")
    c = proposals.propose_org(person_id=p["Дмитрий"], outside=True, reason="внешний консультант")
    assert a["status"] == b["status"] == "pending"
    assert a["batch"].startswith("org:")
    with pytest.raises(proposals.ProposalError, match="уже ждёт"):
        proposals.propose_org(person_id=p["Анна"], manager_id=p["Мария"], reason="по роли")
    with pytest.raises(proposals.ProposalError, match="reason"):
        proposals.propose_org(person_id=p["Иван"], manager_id=p["Пётр"], reason="")

    # дерево показывает предложенные связи пунктиром: Пётр под Марией, Анна под Петром
    t = org.tree()
    maria = t["roots"][0]["kids"][0]
    assert maria["p"]["name"] == "Мария Кузнецова" and not maria["suggested"]
    petr = maria["kids"][0]
    assert petr["suggested"] and petr["kids"][0]["suggested"]
    assert t["suggested"] == 2
    assert [x["name"] for x in t["outside"]] == []
    assert any(x["name"] == "Дмитрий Орлов" and x["org_proposal"] for x in t["loose"])
    assert "предложено Claude" in org.text()

    # «Нет» по связи — второй раз её не предложить
    proposals.reject(b["id"])
    with pytest.raises(proposals.ProposalError, match="«Нет»"):
        proposals.propose_org(person_id=p["Анна"], manager_id=p["Пётр"], reason="по роли")

    assert proposals.approve(a["id"])["status"] == "done"
    assert proposals.approve(c["id"])["status"] == "done"
    assert store.scalar("SELECT manager_id FROM people WHERE id=?", (p["Пётр"],)) == p["Мария"]
    assert store.scalar("SELECT org_out FROM people WHERE id=?", (p["Дмитрий"],)) == 1
    with pytest.raises(proposals.ProposalError, match="уже в подчинении"):
        proposals.propose_org(person_id=p["Пётр"], manager_id=p["Мария"], reason="ещё раз")


def test_director_move_drops_pending_and_delete_reparents():
    p = _company()
    org.set_manager(p["Мария"], p["Олег"])
    org.set_manager(p["Пётр"], p["Мария"])
    pr = proposals.propose_org(person_id=p["Анна"], manager_id=p["Мария"], reason="по роли")
    org.set_manager(p["Анна"], p["Пётр"])  # директор сам — предложение отпадает, «Нет» не считается
    pr = proposals.get(pr["id"])
    assert pr["status"] == "rejected" and pr["result"] == {"note": "вы поставили руководителя сами"}
    records.delete_person(p["Пётр"])  # команда уходит к его руководителю
    assert store.scalar("SELECT manager_id FROM people WHERE id=?", (p["Анна"],)) == p["Мария"]


def test_feed_groups_org_proposals_and_bot_skips_them():
    from opsdash.web.app import needs_from_you

    p = _company()
    for who in ("Мария", "Пётр"):
        proposals.propose_org(person_id=p[who], manager_id=p["Олег"], reason="по роли")
    feed = needs_from_you()
    rows = [i for i in feed["items"] if i["kind"] == "confirm"]
    assert len(rows) == 1 and len(rows[0]["org"]) == 2
    assert feed["counts"]["confirm"] == 1


def test_people_org_page_move_and_accept_all(client):
    config.update_settings("web", {"design": "v3"})
    p = _company()
    org.set_manager(p["Мария"], p["Олег"])
    proposals.propose_org(person_id=p["Пётр"], manager_id=p["Мария"], reason="ставит задачи")
    proposals.propose_org(person_id=p["Анна"], manager_id=p["Пётр"], reason="по роли")
    r = client.get("/people?view=org")
    assert r.status_code == 200
    html = r.text
    assert "Claude предлагает 2 связи" in html and "oc-t sug" in html and "Ещё не в структуре" in html
    assert 'action="/proposals/' in html and 'data-org-accept=' in html  # ✓ — форма, работает и без скрипта
    # выбор руководителя с поиском: список людей на странице, кнопка у каждой плитки, поле в карточке
    assert 'id="people-data"' in html and "data-org-pick" in html and "data-person-pick" in html
    assert "data-org-edit" not in html  # переносят без отдельного режима «Редактировать»
    assert "data-org-fold-all" in html  # «Свернуть всё» — до первого лица и его прямых подчинённых
    assert r.cookies.get("people_view") == "org"

    # круг через перенос — ошибка, без изменений
    res = client.post("/people/org/move", data={"person": p["Олег"], "manager": p["Мария"]}).json()
    assert not res["ok"] and "круг" in res["error"]
    res = client.post("/people/org/move", data={"person": p["Иван"], "manager": p["Мария"]}).json()
    assert res["ok"]
    res = client.post("/people/org/move", data={"person": p["Дмитрий"], "place": "outside"}).json()
    assert res["ok"] and store.scalar("SELECT org_out FROM people WHERE id=?", (p["Дмитрий"],)) == 1

    res = client.post("/people/org/accept", data={"all": 1}).json()
    assert res["ok"] and len(res["done"]) == 2
    assert store.scalar("SELECT manager_id FROM people WHERE id=?", (p["Анна"],)) == p["Пётр"]
    assert not org.pending()

    # ✓ на плитке — обычная форма: без скрипта она принимает связь через общий адрес предложений
    html = client.get("/people?view=org").text
    assert 'action="/proposals/' not in html  # предложений не осталось — форм ✓ нет

    # форма карточки: поле «Руководитель»
    client.post("/people", data={"pid": p["Иван"], "name": "Иван Петров", "manager": str(p["Пётр"])})
    assert store.scalar("SELECT manager_id FROM people WHERE id=?", (p["Иван"],)) == p["Пётр"]
    html = client.get("/people?view=org").text
    assert "Структуры пока нет" not in html and "Вне структуры" in html


def test_cli_org(capsys):
    p = _company()
    cli.main(["org", "set", "Мария Кузнецова", "--manager", str(p["Олег"])])
    cli.main(["propose", "org", "--person", str(p["Пётр"]), "--manager", "Мария Кузнецова", "--reason", "по роли"])
    cli.main(["org", "show"])
    out = capsys.readouterr().out
    assert "[%d] Олег Соколов" % p["Олег"] in out
    assert "  [%d] Мария Кузнецова" % p["Мария"] in out
    assert "предложено Claude" in out
