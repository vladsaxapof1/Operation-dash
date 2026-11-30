"""Напарник, PAIR-0: «Я» и напарник в «Людях», общий номер задачи и абсолютные роли (opsdash.team)."""

import re
import sqlite3

import pytest

from opsdash import config, records, store, team


def _task(cid: int) -> dict:
    return store.row("SELECT * FROM commitments WHERE id=?", (cid,))


def test_new_task_gets_uid_sorted_by_time():
    a = records.add_commitment(direction="mine", what="Собрать отчёт")
    b = records.add_commitment(direction="mine", what="Собрать прогноз")
    ua, ub = _task(a)["team_uid"], _task(b)["team_uid"]
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", ua)
    assert ua != ub
    assert store.new_uid("2026-01-01T00:00:00+00:00") < store.new_uid("2026-06-01T00:00:00+00:00"), \
        "номер сортируется по времени создания"


def test_roles_follow_me_and_people():
    records.upsert_person("Пётр Иванов", aliases=["Петя"])
    mine = records.add_commitment(direction="mine", whom="Петя", what="Прислать отчёт Пете")
    owed = records.add_commitment(direction="to_me", who="Пётр", what="Прислать прогноз")
    other = records.add_commitment(direction="other", who="Пётр Иванов", whom="Олег", what="Схемы склада")
    pid = records.find_person("Пётр Иванов")["id"]
    # «Я» не отмечен: своя сторона роли пустая, сторона коллеги — уже есть
    assert (_task(mine)["doer_id"], _task(mine)["for_id"]) == (None, pid)
    assert (_task(owed)["doer_id"], _task(owed)["for_id"]) == (pid, None)
    assert (_task(other)["doer_id"], _task(other)["for_id"]) == (pid, None), "Олега нет в «Людях»"

    me = team.set_role("Анна", "me")
    assert me["team_role"] == "me" and me["tasks_changed"] == 2
    assert (_task(mine)["doer_id"], _task(mine)["for_id"]) == (me["id"], pid)
    assert (_task(owed)["doer_id"], _task(owed)["for_id"]) == (pid, me["id"])

    records.upsert_person("Олег")  # человек появился в «Людях» — роль у задачи появилась сама
    assert _task(other)["for_id"] == records.find_person("Олег")["id"]


def test_one_record_two_sides():
    """TEAM-5, «готово, когда»: одна запись — «мне должны» у директора и «моя» у сотрудника."""
    me = team.set_role("Анна", "me")["id"]
    artem = team.set_role("Олег Петров", "partner")["id"]
    cid = records.add_commitment(direction="to_me", who="Олег Петров", what="Прислать выгрузку")
    t = _task(cid)
    assert team.direction_of(t["doer_id"], t["for_id"], me) == "to_me"
    assert team.direction_of(t["doer_id"], t["for_id"], artem) == "mine"
    assert team.direction_of(t["doer_id"], t["for_id"], 999) == "other"
    assert team.status()["open_with_partner"] == 1


def test_ambiguous_name_gives_no_role():
    records.upsert_person("Олег Иванов", aliases=["Олег"])
    records.upsert_person("Олег Петров", aliases=["Олег"])
    cid = records.add_commitment(direction="to_me", who="Олег", what="Прислать данные")
    assert _task(cid)["doer_id"] is None, "два Олега: лучше пусто, чем чужой"
    with pytest.raises(ValueError):
        team.set_role("Олег", "partner")
    records.update_commitment(cid, who="Олег Петров")
    assert _task(cid)["doer_id"] == records.find_person("Олег Петров")["id"]


def test_one_me_and_one_partner():
    a = team.set_role("Анна", "me")["id"]
    b = team.set_role("Анна Ветрова", "me")["id"]
    assert a != b
    assert store.scalar("SELECT COUNT(*) FROM people WHERE team_role='me'") == 1
    assert team.status()["me"]["id"] == b
    team.set_role("Анна Ветрова", None)
    assert team.status()["me"] is None


def test_edit_and_role_line():
    team.set_role("Анна", "me")
    records.upsert_person("Олег Смирнов")
    cid = records.add_commitment(direction="mine", whom="Олег Смирнов", what="Сделать таблицу")
    assert team.role_line(_task(cid)) == "Роли: делает вы · для Олег Смирнов"
    records.edit_commitment(cid, title="Таблица", what="Сделать таблицу", direction="to_me", who="Олег Смирнов",
                            whom=None, due=None)
    assert team.role_line(_task(cid)) == "Роли: делает Олег Смирнов · для вы"
    records.update_commitment(cid, who="Ник")
    assert team.role_line(_task(cid)) == "Роли: делает Ник (нет в «Людях») · для вы"


def test_task_from_old_pulse_gets_uid_and_roles_on_restart():
    """Задачу завёл PULSE прежней версии (без номера и ролей) — при следующем запуске она их получает."""
    records.upsert_person("Пётр")
    store.execute("INSERT INTO commitments(direction, who, what, status, created) "
                  "VALUES('to_me', 'Пётр', 'Отчёт', 'open', '2026-11-27T10:00:00+00:00')")
    store.close_all()
    store._initialized.clear()
    t = store.row("SELECT team_uid, doer_id FROM commitments")
    assert t["team_uid"] and t["doer_id"] == records.find_person("Пётр")["id"]


def test_migration_fills_old_database():
    """База до PAIR-0: у старых задач появляются номер по времени создания и роли."""
    store.close_all()
    store._initialized.clear()
    config.DB_FILE.unlink(missing_ok=True)
    conn = sqlite3.connect(config.DB_FILE)
    conn.executescript(
        "CREATE TABLE people (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, role TEXT, "
        "aliases TEXT DEFAULT '[]', telegram TEXT, ymessenger TEXT, email TEXT, kaiten_user_id INTEGER, notes TEXT, "
        "updated TEXT);"
        "CREATE TABLE commitments (id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT NOT NULL, who TEXT, whom TEXT, "
        "what TEXT NOT NULL, due TEXT, status TEXT DEFAULT 'open', created TEXT, updated TEXT);"
        "INSERT INTO people(name, aliases) VALUES('Пётр', '[]');"
        "INSERT INTO commitments(direction, who, what, created) VALUES('to_me', 'Пётр', 'Отчёт', '2026-10-01T10:00:00+00:00');"
        "INSERT INTO commitments(direction, who, what, created) VALUES('to_me', 'Пётр', 'Прогноз', '2026-11-01T10:00:00+00:00');")
    conn.commit()
    conn.close()
    rows = store.rows("SELECT id, team_uid, doer_id FROM commitments ORDER BY id")
    assert all(r["team_uid"] for r in rows) and rows[0]["team_uid"] < rows[1]["team_uid"]
    assert {r["doer_id"] for r in rows} == {store.scalar("SELECT id FROM people WHERE name='Пётр'")}
