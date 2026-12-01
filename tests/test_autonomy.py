"""Автономия (opsdash.autonomy): доля принятых по действиям, предложение «Доверить?», кто закрывал задачи."""

import pytest
from fastapi.testclient import TestClient

from opsdash import autonomy, config, proposals, records, skills, store


@pytest.fixture
def client():
    from opsdash.web.app import app

    return TestClient(app, base_url="http://localhost:8765")


_n = [0]


def task(n: int | None = None) -> int:
    _n[0] += 1
    n = _n[0] if n is None else n
    return records.add_commitment(direction="mine", what=f"Прислать прогноз номер {n}", title=f"Прогноз {n}", force=True)


def done_proposal(answer: str = "yes") -> dict:
    """Предложение закрыть задачу и ответ директора: yes — «Да», no — «Нет», none — ждёт."""
    p = proposals.propose_task_done(commitment_id=task(), reason="Олег прислал прогноз")
    if answer == "yes":
        return proposals.approve(p["id"])
    if answer == "no":
        return proposals.reject(p["id"])
    return p


def test_akey_is_written_with_every_proposal():
    p = done_proposal("none")
    assert store.scalar("SELECT akey FROM proposals WHERE id=?", (p["id"],)) == "task_done"


def test_ready_needs_enough_decisions_and_rate():
    for _ in range(autonomy.MIN_DECIDED - 1):
        done_proposal("yes")
    s = autonomy.stats()["task_done"]
    assert s["yes"] == autonomy.MIN_DECIDED - 1 and not s["ready"]  # «Да» все, но решений мало
    done_proposal("yes")
    s = autonomy.stats()["task_done"]
    assert s["ready"] and s["rate"] == 1.0
    assert s["line"] == f"Вы приняли {autonomy.MIN_DECIDED} из {autonomy.MIN_DECIDED} за 8 недель"
    done_proposal("no")  # 15 из 16 — меньше 95%
    s = autonomy.stats()["task_done"]
    assert s["no"] == 1 and not s["ready"]
    done_proposal("none")  # ждущее и отпавшее само в долю не входят
    p = done_proposal("none")
    proposals.reject(p["id"], note="задачу убрали в архив")
    s = autonomy.stats()["task_done"]
    assert (s["decided"], s["pending"]) == (16, 1)


def test_only_last_decisions_count():
    for _ in range(3):
        done_proposal("no")
    for _ in range(autonomy.LAST_N):
        done_proposal("yes")
    s = autonomy.stats()["task_done"]
    assert (s["yes"], s["decided"], s["ready"]) == (autonomy.LAST_N, autonomy.LAST_N, True)
    assert s["line"] == f"Вы приняли {autonomy.LAST_N} из {autonomy.LAST_N} последних"


def test_suggest_yes_turns_autonomy_on(monkeypatch):
    sent = []
    monkeypatch.setattr(autonomy, "_notify", lambda p, s: sent.append(p["id"]))
    for _ in range(autonomy.MIN_DECIDED):
        done_proposal("yes")
    made = autonomy.suggest()
    assert len(made) == 1 and sent == [made[0]["id"]]
    offer = made[0]
    assert offer["kind"] == "autonomy.on" and offer["title"] == "Пусть PULSE сам закрывает выполненные задачи"
    assert "15 из 15" in offer["reason"] and "ни одного «Нет»" in offer["reason"]
    assert autonomy.suggest() == []  # одно предложение на действие
    assert autonomy.stats()["task_done"]["offer"] == offer["id"]
    # «Доверить?» само себя не выполняет и в долю навыков не входит
    assert not store.scalar("SELECT auto FROM proposals WHERE id=?", (offer["id"],))
    done = proposals.approve(offer["id"])
    assert done["status"] == "done" and "делает это сам" in proposals.result_text(done)
    assert config.load_settings()["autonomy"]["task_done"] == "auto"
    assert store.get_state("autonomy_on:task_done")
    # дальше PULSE закрывает сам — в ходе так и написано, в доле принятых это не «Да»
    cid = task(99)
    p = proposals.propose_task_done(commitment_id=cid, reason="Олег прислал")
    assert p["status"] == "done" and p["auto"] == 1
    assert store.scalar("SELECT status FROM commitments WHERE id=?", (cid,)) == "done"
    assert store.scalar("SELECT text FROM task_log WHERE task_id=? AND text LIKE 'Выполнена%'", (cid,)).startswith(
        "Выполнена. Закрыл PULSE сам (автономия)")
    s = autonomy.stats()["task_done"]
    assert (s["mode"], s["auto"], s["ready"]) == ("auto", 1, False)
    assert s["line"] == "Сделал сам: 1 за 8 недель"
    records.update_commitment(cid, status="open")  # директор вернул задачу
    assert autonomy.stats()["task_done"]["line"] == "Сделал сам: 1 за 8 недель · вы вернули 1"


def test_suggest_no_snoozes_and_stale_offer_drops(monkeypatch):
    monkeypatch.setattr(autonomy, "_notify", lambda p, s: None)
    for _ in range(autonomy.MIN_DECIDED):
        done_proposal("yes")
    offer = autonomy.suggest()[0]
    proposals.reject(offer["id"])
    s = autonomy.stats()["task_done"]
    assert s["ready"] and s["snoozed"] and not s["offer"]
    assert autonomy.suggest() == []  # месяц не спрашиваем
    assert offer["id"] not in [r["id"] for r in skills.rejected(14)]  # не урок навыку
    # ждущее предложение отпадает, если долю уронили «Нет»: это не «Нет» директора, снова можно спросить потом
    store.execute("UPDATE proposals SET decided_at='2000-01-01T00:00:00+00:00' WHERE id=?", (offer["id"],))
    offer2 = autonomy.suggest()[0]
    done_proposal("no")
    assert autonomy.suggest() == []
    p = proposals.get(offer2["id"])
    assert p["status"] == "rejected" and p["result"] == {"note": "доля принятых снизилась"}
    assert not autonomy.stats()["task_done"]["snoozed"]


def test_closures_and_closed_by(monkeypatch):
    yes = done_proposal("yes")["payload"]["commitment_id"]
    self_id = task(1)
    records.update_commitment(self_id, status="done")
    hint = done_proposal("none")  # PULSE подсказал, а закрыли сами — «сами»
    records.update_commitment(hint["payload"]["commitment_id"], status="done")
    config.update_settings("autonomy", {"task_done": "auto"})
    auto = proposals.propose_task_done(commitment_id=task(2), reason="видно по встрече")["payload"]["commitment_id"]
    w = autonomy.closures()["tasks"]
    assert (w["total"], w["self"], w["yes"], w["auto"]) == (4, 2, 1, 1)
    assert autonomy.closed_by([yes, self_id, hint["payload"]["commitment_id"], auto]) == {yes: "yes", auto: "auto"}


def test_pages(client, monkeypatch):
    config.update_settings("web", {"design": "v3"})
    monkeypatch.setattr(autonomy, "_notify", lambda p, s: None)
    for _ in range(autonomy.MIN_DECIDED):
        done_proposal("yes")
    page = client.get("/settings?tab=autonomy").text
    assert "Кто делал работу" in page and "Вы приняли 15 из 15 за 8 недель" in page and "можно доверить" in page
    assert "Сейчас можно доверить: закрывать выполненные." in page and "За 14 дней: 15 задач" in page
    board = client.get("/commitments?view=board&done=1").text
    assert "по подсказке PULSE" in board
    offer = autonomy.suggest()[0]
    home = client.get("/").text
    assert "Пусть PULSE сам закрывает выполненные задачи" in home and "Доверить" in home
    r = client.post(f"/proposals/{offer['id']}/reject", follow_redirects=False)
    assert "why=" not in r.headers["location"]  # причину «Нет» не спрашиваем


def test_cli(capsys):
    from opsdash import cli

    done_proposal("yes")
    cli.main(["autonomy"])
    text = capsys.readouterr().out
    assert "Закрывать выполненные [после «Да»]: Вы приняли 1 из 1 за 8 недель" in text
    assert "Задачи закрыты за 14 дн.: 1 — вы сами 0, по вашему «Да» 1, PULSE сам 0" in text


def test_proposals_without_akey_count_by_kind():
    """Записанные старым PULSE (до перезапуска после обновления) — без akey: действие по типу предложения."""
    done_proposal("yes")
    store.execute("UPDATE proposals SET akey=NULL")
    assert autonomy.stats()["task_done"]["yes"] == 1
