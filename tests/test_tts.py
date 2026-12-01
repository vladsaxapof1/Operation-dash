"""Голосовой режим «Спросить» (opsdash/tts.py): текст для озвучки, модуль по кнопке, голосовой вопрос в чате."""

import os
import sys

import pytest
from fastapi.testclient import TestClient

from opsdash import chat, config, store, transcribe, tts
from tests.test_chat import FAKE, _done  # noqa: F401 — поддельный Claude Code


@pytest.fixture
def client():
    from opsdash.web.app import app

    return TestClient(app, base_url="http://localhost:8765")


@pytest.fixture
def models(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe, "models_dir", lambda: tmp_path / "models")
    tts.release()
    return tmp_path / "models"


# --- текст для озвучки -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("n, words", [
    (0, "ноль"), (1, "один"), (11, "одиннадцать"), (21, "двадцать один"), (101, "сто один"),
    (1000, "одна тысяча"), (2500, "две тысячи пятьсот"), (21000, "двадцать одна тысяча"),
    (1234567, "один миллион двести тридцать четыре тысячи пятьсот шестьдесят семь"),
])
def test_number_words(n, words):
    assert tts.number_words(n) == words


def test_speakable_reads_numbers_dates_and_times():
    text = tts.speakable("Встреча в 11:30, в 9:05 и в 10:00, срок 05.12, выручка 1,2 млн, 15%, карточка #4512 [546].")
    assert "одиннадцать тридцать" in text and "девять ноль пять" in text and "десять часов" in text
    assert "пятого декабря" in text and "один и два миллионов" in text and "пятнадцать процентов" in text
    assert not any(ch.isdigit() for ch in text)
    assert "четыре тысячи" not in text and "пятьсот сорок шесть" not in text  # внутренние номера не читаем


def test_speakable_strips_markup_and_reads_latin():
    text = tts.speakable("## Итог\n- **KPI** розницы — в [Kaiten](http://x.y)\n| a | b |\n|---|---|\n| Twenty | 3 |")
    assert "кей пи ай" in text and "кайтен" in text and "твенти" in text
    for junk in ("#", "*", "|", "http", "["):
        assert junk not in text
    assert "плюс" in tts.speakable("2+2")  # «+» Silero принял бы за ударение


def test_chunks_fit_silero():
    parts = tts.chunks("Раз два три. " * 200)
    assert len(parts) > 1 and all(len(p) <= tts.MAX_CHARS for p in parts)
    assert tts.chunks("12345") == []  # без русских букв Silero нечего читать


def test_opts_only_known_values(settings_with):
    settings_with(voice_mode={"voice": "robot", "rate": "fast", "pitch": "x-high"})
    assert tts.opts() == {"voice": "eugene", "rate": "fast", "pitch": "x-high"}


def test_ssml_only_for_changed_prosody():
    assert tts._ssml("Привет", "medium", "medium") is None
    ssml = tts._ssml("Привет & <пока>", "fast", "low")
    assert ssml.startswith('<speak><prosody rate="fast" pitch="low">') and ssml.endswith("</prosody></speak>")
    assert "<пока>" not in ssml and "&" not in ssml


# --- модуль по кнопке --------------------------------------------------------------------------------------------

class _Res:
    def __init__(self, code=0, out=""):
        self.returncode, self.stdout, self.stderr = code, out, ""


def test_install_downloads_checks_and_marks(models, monkeypatch):
    monkeypatch.setattr(tts, "has_torch", lambda: True)
    calls = []

    def download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"model")
        calls.append(url)

    def run(cmd, **kw):
        calls.append(cmd[-2])
        return _Res(0, "SELFTEST OK 1.0 s")

    assert tts.status()["state"] == "absent"
    tts.install(run=run, download=download)
    assert calls == [tts.MODEL_URL, "selftest"]  # PyTorch уже есть — ставить его не нужно
    assert tts.ready() and tts.status()["state"] == "ready"
    assert not (models / "tts.new").exists()
    tts.remove()
    assert not tts.ready() and not (models / "tts").exists()


def test_install_without_torch_puts_it_into_module(models, monkeypatch):
    monkeypatch.setattr(tts, "has_torch", lambda: False)
    from opsdash import updates

    monkeypatch.setattr(updates, "find_uv", lambda: "/usr/bin/uv")
    cmds = []

    def run(cmd, **kw):
        cmds.append(cmd)
        return _Res(0, "SELFTEST OK")

    tts.install(run=run, download=lambda url, dest: dest.write_bytes(b"model"))
    uv = cmds[0]
    assert uv[:4] == ["/usr/bin/uv", "pip", "install", "--target"] and uv[-1] == "torch"
    assert tts.TORCH_INDEX in uv  # сборка только для процессора
    assert tts.download_mb() == tts.MODEL_MB + tts.TORCH_MB


def test_failed_check_keeps_module_off(models, monkeypatch):
    monkeypatch.setattr(tts, "has_torch", lambda: True)
    with pytest.raises(tts.InstallError, match="проверка озвучки не прошла"):
        tts.install(run=lambda cmd, **kw: _Res(1, "RuntimeError: boom"),
                    download=lambda url, dest: dest.write_bytes(b"model"))
    assert not tts.ready() and not (models / "tts").exists()


def test_interrupted_install_is_reported(models):
    store.set_state(tts.STATE, {"status": "installing", "at": store.utcnow()})
    st = tts.status()
    assert st["state"] == "failed" and st["why"] == tts.INTERRUPTED


# --- голосовой вопрос --------------------------------------------------------------------------------------------

@pytest.fixture
def fake_claude(tmp_path, settings_with):
    if os.name == "nt":
        pytest.skip("поддельный claude — скрипт с #!, Windows его не запускает")
    path = tmp_path / "claude"
    path.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
    path.chmod(0o755)
    settings_with(claude={"path": str(path)})

    def calls():
        import json

        f = tmp_path / "calls.jsonl"
        return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    return calls


def test_voice_turn_asks_for_speech(fake_claude, client, monkeypatch, settings_with):
    monkeypatch.setattr(chat, "_snapshot", lambda: "Срез на сейчас: день\n\n")
    settings_with(voice_mode={"model": "haiku"})
    res = client.post("/api/ask/voice/turn", data={"text": "что у меня сегодня"})
    assert res.status_code == 200
    cid, answer = res.json()["chat_id"], res.json()["message_id"]
    _done(answer)
    prompt = fake_claude()[-1]["prompt"]
    assert "ответ прочитает голос" in prompt and "Срез на сейчас: день" in prompt
    assert chat.get(cid)["model"] == "haiku"  # новый голосовой разговор — с моделью из настроек
    q = chat.messages(cid)[0]
    assert q["context"][0]["label"] == "голосом"
    # тот же разговор голосом дальше: модель, выбранную для чата, не трогаем
    store.execute("UPDATE ask_chats SET model='opus' WHERE id=?", (cid,))
    res = client.post("/api/ask/voice/turn", data={"text": "а завтра", "chat_id": cid})
    _done(res.json()["message_id"])
    assert res.json()["chat_id"] == cid and chat.get(cid)["model"] == "opus"
    page = client.get(f"/ask/{cid}").text
    assert "голосом" in page and "контекст: голосом" not in page


def test_typed_question_has_no_voice_prompt(fake_claude):
    cid, answer = chat.ask(None, "что у меня сегодня", [])
    _done(answer)
    assert "ответ прочитает голос" not in fake_claude()[-1]["prompt"]


def test_voice_button_always_and_setup_until_ready(client, models, monkeypatch):
    page = client.get("/ask").text
    assert 'data-voice-ready="0"' in page and "data-voice-setup" in page  # не установлен — окно с установкой
    assert client.post("/api/ask/speak", data={"text": "привет"}).status_code == 409
    assert client.get("/api/ask/voice/status").json()["state"] == "absent"
    (models / "tts").mkdir(parents=True)
    (models / "tts" / tts.MODEL_FILE).write_bytes(b"model")
    (models / "tts" / tts.MARK).write_text('{"spec": "%s"}' % tts.SPEC, encoding="utf-8")
    page = client.get("/ask").text
    assert 'data-voice-ready="1"' in page and "data-voice-mode" in page
    monkeypatch.setattr(tts, "synth", lambda text, settings=None, **kw: b"RIFFwav")
    res = client.post("/api/ask/speak", data={"text": "привет"})
    assert res.status_code == 200 and res.content == b"RIFFwav" and res.headers["content-type"] == "audio/wav"
    assert client.post("/api/ask/voice/install").json()["state"] == "ready"  # уже стоит — второй раз не ставим


def test_install_from_ask_and_progress(client, models, monkeypatch):
    started = []
    monkeypatch.setattr(tts, "start_install", lambda: started.append(1) or True)
    client.post("/api/ask/voice/install")
    assert started == [1]
    monkeypatch.setattr(tts, "installing", lambda: True)
    tts._step("torch")
    assert tts.progress()["percent"] is None and "PyTorch" in tts.progress()["label"]
    tts._step("model", 74_000_000, 148_000_000)
    assert tts.progress() == {"stage": "model", "label": "Скачиваю голос: 74 из 148 МБ", "percent": 50}
    tts._step("check")
    st = client.get("/api/ask/voice/status").json()
    assert st["progress"]["stage"] == "check" and st["progress"]["percent"] == 100


def test_settings_card_and_save(client, models):
    page = client.get("/settings?tab=claude").text
    assert "Голосовой режим" in page and "/settings/voice-mode" in page
    res = client.post("/settings/voice-mode/save", data={"voice": "xenia", "rate": "slow", "pitch": "nope", "model": "haiku"},
                      headers={"referer": "http://localhost:8765/settings?tab=claude"}, follow_redirects=False)
    assert res.status_code == 303
    assert config.load_settings()["voice_mode"] == {"voice": "xenia", "rate": "slow", "pitch": "medium", "model": "haiku"}
    assert "Голосовой режим" not in client.get("/welcome?step=assistant").text  # в мастере первого запуска — нет
