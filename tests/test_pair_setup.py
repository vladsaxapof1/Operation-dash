"""Мастер «Совместная работа» (opsdash.pair_setup, /team/setup): код приглашения, папка обмена, что общее, шаги."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from opsdash import config, pair, pair_setup, records, store, team


@pytest.fixture()
def client():
    from opsdash.web.app import app

    return TestClient(app, base_url="http://localhost:8765")


def test_invite_code_roundtrip_and_errors(tmp_path):
    team.set_role("Анна Ветрова", "me")
    team.set_role("Олег Петров", "partner")
    (tmp_path / "обмен").mkdir()
    pair.enable(folder=str(tmp_path / "обмен"))
    code = pair_setup.invite_code()
    assert code.startswith(pair_setup.PREFIX)
    import base64
    import json

    body = code[len(pair_setup.PREFIX):]
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    assert data["from"] == "Анна Ветрова" and data["to"] == "Олег Петров" and data["folder"] == "обмен"
    assert str(tmp_path) not in str(data), "путей на диске в коде нет"
    with pytest.raises(ValueError, match="собственный"):
        pair_setup.read_invite(code)  # свой же код
    with pytest.raises(ValueError):
        pair_setup.read_invite("что-то другое")
    with pytest.raises(ValueError, match="повреждён"):
        pair_setup.read_invite(pair_setup.PREFIX + "%%%")


def test_check_folder(tmp_path):
    assert not pair_setup.check_folder(str(tmp_path / "нет"))["ok"]
    f = tmp_path / "обмен"
    f.mkdir()
    chk = pair_setup.check_folder(str(f))
    assert chk["ok"] and not chk["syncthing"], "без Syncthing — предупреждение, но папка годится"
    (f / ".stfolder").mkdir()
    assert pair_setup.check_folder(str(f))["syncthing"]
    chk = pair_setup.check_folder(str(f), expect_key="anna-1")
    assert not chk["ok"] and chk["peer"] is None, "второму нужна папка с обменом первого"
    (f / "ops" / "anna-1").mkdir(parents=True)
    (f / "ops" / "anna-1" / "profile.json").write_text('{"name": "Анна"}', encoding="utf-8")
    chk = pair_setup.check_folder(str(f), expect_key="anna-1")
    assert chk["ok"] and chk["peer"]["name"] == "Анна"


def test_share_candidates_include_tasks_with_partner_outside_projects():
    team.set_role("Анна Ветрова", "me")
    team.set_role("Олег Петров", "partner")
    pid = store.execute("INSERT INTO projects(title, status, created) VALUES('Склад', 'active', ?)", (store.utcnow(),))
    in_project = records.add_commitment(direction="to_me", who="Олег Петров", what="Схемы склада", project_id=pid)
    loose = records.add_commitment(direction="to_me", who="Олег Петров", what="Прислать выгрузку")
    records.add_commitment(direction="to_me", who="Пётр", what="Чужое")
    cand = pair_setup.share_candidates()
    assert [p["id"] for p in cand["projects"]] == [pid]
    assert {c["id"] for c in cand["tasks"]} == {in_project, loose}, "до общего проекта видны все задачи с напарником"
    r = pair_setup.apply_share([pid], [loose])
    assert r == {"projects": 1, "tasks": 1}
    assert {c["id"] for c in pair_setup.share_candidates()["tasks"]} == {loose}, "задачи общего проекта общие и так"
    assert set(pair.shared_task_ids()) == {in_project, loose}
    pair_setup.apply_share([], [])
    assert pair.shared_task_ids() == [], "снятые галочки — перестать делиться"


def test_wizard_first_role_walkthrough(client, tmp_path):
    folder = tmp_path / "обмен"
    (folder / ".stfolder").mkdir(parents=True)
    page = client.get("/team/setup").text  # старый адрес ведёт на настройки с окном мастера
    assert 'id="team-wz"' in page and "Кто начинает" in page
    r = client.post("/team/setup/role", data={"role": "a"}, follow_redirects=False)
    assert r.headers["location"].endswith("wizard=people")
    client.post("/team/setup/people", data={"me": "Анна Ветрова", "partner": "Олег Петров"})
    assert team.status()["partner"]["name"] == "Олег Петров"
    page = client.get(f"/settings?tab=team&wizard=folder&path={folder}").text
    assert "Syncthing её видит" in page
    assert "syncthing-macos/releases/latest" in page and "SyncthingWindowsSetup/releases/latest" in page, \
        "ссылки на готовые приложения, а не на архив с исходниками"
    client.post("/team/setup/folder", data={"path": str(folder), "action": "save"})
    assert config.load_settings()["team"]["folder"] == str(folder)
    records.add_commitment(direction="to_me", who="Олег Петров", what="Прислать выгрузку")
    assert "Прислать выгрузку" in client.get("/settings?tab=team&wizard=share").text
    client.post("/team/setup/meetings", data={"ok": "1", "since": "2026-11-01"})
    r = client.post("/team/setup/start", follow_redirects=False)
    assert "wizard=invite" in r.headers["location"], r.headers["location"]
    assert pair.enabled() and config.load_settings()["team"]["meetings_since"] == "2026-11-01"
    assert pair_setup.PREFIX in client.get("/settings?tab=team&wizard=invite").text
    assert "Мастер настройки" in client.get("/settings?tab=team").text  # и в классическом дизайне — новым


def test_wizard_second_role_rejects_wrong_folder(client, tmp_path):
    client.post("/team/setup/role", data={"role": "b"})
    r = client.post("/team/setup/code", data={"code": "не код"}, follow_redirects=False)
    assert "wizard=code" in r.headers["location"] and "err=" in r.headers["location"]
    import base64
    import json

    raw = json.dumps({"from": "Анна Ветрова", "key": "anna-1", "to": "Олег Петров", "folder": "обмен",
                      "since": "2026-11-01", "meetings": True}).encode()
    code = pair_setup.PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")
    client.post("/team/setup/code", data={"code": code})
    page = client.get("/settings?tab=team&wizard=people").text
    assert 'value="Олег Петров"' in page and 'value="Анна Ветрова"' in page, "имена из кода подставились"
    empty = tmp_path / "пусто"
    empty.mkdir()
    r = client.post("/team/setup/folder", data={"path": str(empty), "action": "save"}, follow_redirects=False)
    assert "wizard=folder" in r.headers["location"], "без обмена напарника в папке дальше не пускает"
    assert "Обмена напарника в этой папке пока нет" in client.get(r.headers["location"]).text
