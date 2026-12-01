"""Голосовой режим «Спросить»: озвучка ответа Claude на этом компьютере (Silero TTS).

Модуль по кнопке в «Настройки → Подключения → Claude → Голосовой режим»: модель Silero v5 (148 МБ) скачивается в
папку моделей, а если в PULSE нет PyTorch (Windows, Mac на Intel) — и он, в models/tts/pkgs (uv sync при обновлении
PULSE её не трогает). После установки модуль проверяется в отдельном процессе (python -m opsdash.tts selftest):
озвучить короткую фразу. Не прошла проверку — модуль не включается, причина видна в настройках.

Думает тот же Claude из «Спросить» (opsdash.chat, вопрос с пометкой {"type": "voice"}), Silero только читает готовый
текст. Цифры, латиницу и разметку Silero не читает (молча пропускает), поэтому текст сначала приводится к
произносимому виду (speakable): Claude и так пишет для озвучки числа словами, а это — страховка.

Модели Silero v5 для русского распространяются под CC BY-NC-SA 4.0 (некоммерческое использование).
"""

from __future__ import annotations

import array
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from opsdash import config, store, transcribe

MODEL_URL = "https://models.silero.ai/models/tts/ru/v5_6_ru.pt"
MODEL_FILE = "v5_6_ru.pt"
MODEL_MB = 148
TORCH = "torch"
TORCH_MB = 250   # PyTorch для процессора: колесо под Windows около 200 МБ, с зависимостями
TORCH_INDEX = "https://download.pytorch.org/whl/cpu"  # сборка только для процессора: без библиотек CUDA на гигабайты
SR = 24000       # частота звука для браузера: речи хватает, а фраза весит вдвое меньше, чем на 48 кГц
MARK = "pulse-module.json"  # пишется последним, после проверки: есть файл — модуль проверен
STATE = "tts_module"        # как прошла последняя установка: installing | ready | failed | removed
SPEC = "silero v5_6_ru"     # сменили модель в коде — старая установка не включается, в настройках «Обновить модуль»
IDLE_SEC = 600
MAX_CHARS = 700  # Silero не берёт слишком длинный текст за раз: режем по предложениям

VOICES = {"eugene": "Евгений", "xenia": "Ксения", "aidar": "Айдар", "baya": "Бая", "kseniya": "Ксения (вторая)"}
RATES = {"x-slow": "очень медленно", "slow": "медленно", "medium": "обычно", "fast": "быстро", "x-fast": "очень быстро"}
PITCHES = {"x-low": "очень низко", "low": "ниже", "medium": "обычно", "high": "выше", "x-high": "очень высоко"}
SAMPLE = "Сегодня у вас три встречи. Первая в одиннадцать тридцать, по складу."

INTERRUPTED = "установка прервалась: PULSE перезапустился. Нажмите «Установить» ещё раз"


class InstallError(Exception):
    pass


def folder() -> Path:
    return transcribe.models_dir() / "tts"


def model_path(base: Path | None = None) -> Path:
    return (base or folder()) / MODEL_FILE


def pkgs(base: Path | None = None) -> Path:
    """Сюда ставится PyTorch, если его нет в самом PULSE."""
    return (base or folder()) / "pkgs"


def _mark(base: Path | None = None) -> dict:
    try:
        return json.loads(((base or folder()) / MARK).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ready() -> bool:
    return _mark().get("spec") == SPEC and model_path().is_file()


def opts(settings: dict | None = None) -> dict:
    """Голос, темп и высота из настроек — только из известных значений."""
    s = (settings or config.load_settings()).get("voice_mode") or {}
    return {"voice": s.get("voice") if s.get("voice") in VOICES else "eugene",
            "rate": s.get("rate") if s.get("rate") in RATES else "medium",
            "pitch": s.get("pitch") if s.get("pitch") in PITCHES else "medium"}


# --- PyTorch ----------------------------------------------------------------------------------------------------

def _use_pkgs(base: Path | None = None) -> None:
    """Папку модуля — в конец пути поиска: свои пакеты PULSE (numpy, jinja2) остаются главнее."""
    p = pkgs(base)
    if p.is_dir() and str(p) not in sys.path:
        sys.path.append(str(p))


def has_torch() -> bool:
    """Есть ли PyTorch в самом PULSE (на Mac с Apple Silicon он приходит вместе с mlx-whisper)."""
    return importlib.util.find_spec("torch") is not None


def download_mb() -> int:
    return MODEL_MB + (0 if has_torch() else TORCH_MB)


# --- состояние и установка --------------------------------------------------------------------------------------

_lock = threading.Lock()
_thread: threading.Thread | None = None
# ход установки для окна в «Спросить»: stage — torch | model | check, done/total — скачано байт голоса
_progress: dict = {}


def _step(stage: str, done: int = 0, total: int = 0) -> None:
    _progress.clear()
    _progress.update(stage=stage, done=done, total=total)


def progress() -> dict:
    """Что сейчас делает установка — для полосы прогресса: stage, label, percent (None — неизвестно сколько)."""
    if not installing():
        return {}
    p = dict(_progress) or {"stage": "model", "done": 0, "total": 0}
    mb = lambda b: round(b / 1e6)  # noqa: E731
    if p["stage"] == "torch":
        return {"stage": "torch", "label": f"Скачиваю PyTorch для голоса, около {TORCH_MB} МБ", "percent": None}
    if p["stage"] == "check":
        return {"stage": "check", "label": "Проверяю озвучку", "percent": 100}
    total = p.get("total") or MODEL_MB * 1_000_000
    return {"stage": "model", "label": f"Скачиваю голос: {mb(p.get('done', 0))} из {mb(total)} МБ",
            "percent": min(99, int(p.get("done", 0) * 100 / total))}


def installing() -> bool:
    return _thread is not None and _thread.is_alive()


def status() -> dict:
    """Для настроек: state — absent | installing | ready | failed | outdated."""
    st = store.get_state(STATE) or {}
    if installing():
        return {"state": "installing", "at": st.get("at")}
    if ready():
        return {"state": "ready", "at": _mark().get("at")}
    if st.get("status") == "failed":
        return {"state": "failed", "why": st.get("why"), "at": st.get("at")}
    if st.get("status") == "installing":  # поток установки был в прошлом запуске PULSE
        return {"state": "failed", "why": INTERRUPTED, "at": st.get("at")}
    if _mark():
        return {"state": "outdated"}
    return {"state": "absent"}


def offer() -> dict:
    mb = download_mb()
    return {**status(), "size": f"{mb} МБ", "progress": progress()}


def start_install() -> bool:
    """Поставить модуль в фоне. False — уже ставится."""
    global _thread
    with _lock:
        if installing():
            return False
        store.set_state(STATE, {"status": "installing", "at": store.utcnow()})
        _step("torch" if not has_torch() else "model")
        _thread = threading.Thread(target=_install_logged, daemon=True, name="tts-install")
        _thread.start()
        return True


def _install_logged() -> None:
    try:
        install()
    except Exception as e:  # noqa: BLE001 — причину показываем в настройках
        why = str(e) or type(e).__name__
        store.set_state(STATE, {"status": "failed", "why": why, "at": store.utcnow()})
        store.log("tts", f"голосовой режим не установился: {why}", "warning")
        return
    store.set_state(STATE, {"status": "ready", "at": store.utcnow()})
    store.log("tts", "голосовой режим установлен и проверен")


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=0x08000000 if os.name == "nt" else 0, **kw)


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    errors = [ln for ln in lines if re.search(r"error|exception|fail", ln, re.IGNORECASE)]
    return (errors or lines or [text or ""])[-1]


def _download(url: str, dest: Path) -> None:
    """Как transcribe._download, но с ходом: сколько скачано из скольких (окно установки в «Спросить»)."""
    import httpx

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        done = 0
        _step("model", 0, total)
        with open(part, "wb") as f:
            for chunk in resp.iter_bytes(1 << 20):
                f.write(chunk)
                done += len(chunk)
                _step("model", done, total)
    part.replace(dest)


def install(run=_run, download=_download) -> None:
    """Скачать модель (и PyTorch, если его нет) во временную папку, проверить и только потом поставить на место."""
    base = folder()
    tmp = base.with_name(base.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        if not has_torch():
            from opsdash import updates

            uv = updates.find_uv()
            if not uv:
                raise InstallError("не найден uv: запустите установку PULSE (INSTALL) заново")
            _step("torch")
            cmd = [uv, "pip", "install", "--target", str(pkgs(tmp)), "--python", sys.executable, "--no-cache",
                   "--index-url", TORCH_INDEX, "--extra-index-url", "https://pypi.org/simple", TORCH]
            # cwd — папка моделей: чтобы uv не взял настройки проекта PULSE из pyproject.toml
            res = run(cmd, cwd=str(base.parent), timeout=3600, env={**os.environ, "UV_HTTP_TIMEOUT": "600"})
            if res.returncode:
                raise InstallError("PyTorch не скачался: " + _last_line(res.stderr or res.stdout)[:300])
        _step("model")
        old = model_path(base)
        if old.is_file() and old.stat().st_size > 100_000_000:  # модель уже скачана прошлой установкой
            shutil.copy2(old, model_path(tmp))
        else:
            try:
                download(MODEL_URL, model_path(tmp))
            except Exception as e:  # noqa: BLE001
                raise InstallError(f"модель голоса не скачалась: {e}") from e
        _step("check")
        test = run([sys.executable, "-m", "opsdash.tts", "selftest", str(tmp)], cwd=str(config.APP_DIR), timeout=600)
        out = (test.stdout or "") + "\n" + (test.stderr or "")
        if test.returncode or "SELFTEST OK" not in out:
            raise InstallError("проверка озвучки не прошла: " + _last_line(out)[:300])
        (tmp / MARK).write_text(json.dumps({"spec": SPEC, "at": store.utcnow()}), encoding="utf-8")
        release()
        _replace(tmp, base)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _replace(new: Path, base: Path) -> None:
    old = base.with_name(base.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if base.exists():
        base.rename(old)
    new.rename(base)
    shutil.rmtree(old, ignore_errors=True)


def remove() -> None:
    """Удалить модуль: кнопка голосового режима в «Спросить» пропадёт."""
    if installing():
        raise InstallError("модуль сейчас устанавливается")
    release()
    shutil.rmtree(folder(), ignore_errors=True)
    store.set_state(STATE, {"status": "removed", "at": store.utcnow()})


# --- модель -----------------------------------------------------------------------------------------------------

_model = None
_used = 0.0
_model_lock = threading.Lock()


def _load(base: Path | None = None):
    global _model
    if _model is None:
        _use_pkgs(base)
        import torch

        torch.set_num_threads(min(4, os.cpu_count() or 2))
        model = torch.package.PackageImporter(str(model_path(base))).load_pickle("tts_models", "model")
        model.to(torch.device("cpu"))
        _model = model
    return _model


def warm() -> None:
    """Нажали «Голосом» — загрузить модель, пока человек говорит первую фразу (около секунды)."""
    if not ready():
        return
    global _used
    with _model_lock:
        _load()
        _used = time.time()


def release() -> None:
    global _model
    with _model_lock:
        _model = None


def release_if_idle(idle_seconds: int = IDLE_SEC) -> None:
    global _model
    with _model_lock:
        if _model is not None and time.time() - _used > idle_seconds:
            _model = None


def _wav(samples: list[float]) -> bytes:
    pcm = array.array("h", (int(max(-1.0, min(1.0, s)) * 32767) for s in samples))
    if sys.byteorder == "big":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _ssml(text: str, rate: str, pitch: str) -> str | None:
    """Темп и высота — разметкой SSML; обычные — без неё (простой текст Silero читает надёжнее)."""
    if rate == "medium" and pitch == "medium":
        return None
    body = text.replace("&", " и ").replace("<", " ").replace(">", " ")
    attrs = " ".join(f'{k}="{v}"' for k, v in (("rate", rate), ("pitch", pitch)) if v != "medium")
    return f"<speak><prosody {attrs}>{body}</prosody></speak>"


def synth(text: str, settings: dict | None = None, *, voice: str | None = None, rate: str | None = None,
          pitch: str | None = None, base: Path | None = None) -> bytes:
    """Текст → WAV (моно, 24 кГц). Пустой после приведения к произносимому виду — пустая строка байт."""
    global _used
    o = opts(settings)
    voice = voice if voice in VOICES else o["voice"]
    rate = rate if rate in RATES else o["rate"]
    pitch = pitch if pitch in PITCHES else o["pitch"]
    samples: list[float] = []
    with _model_lock:
        model = _load(base)
        for part in chunks(speakable(text)):
            ssml = _ssml(part, rate, pitch)
            audio = model.apply_tts(ssml_text=ssml, speaker=voice, sample_rate=SR) if ssml \
                else model.apply_tts(text=part, speaker=voice, sample_rate=SR)
            samples.extend(audio.tolist())  # без numpy: на старом PyTorch (Mac на Intel) .numpy() может не работать
            samples.extend([0.0] * int(SR * 0.12))
        _used = time.time()
    return _wav(samples) if samples else b""


def chunks(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Режем по предложениям, чтобы кусок влез в Silero."""
    text = text.strip()
    if not text:
        return []
    out, cur = [], ""
    for sent in re.split(r"(?<=[.!?…])\s+", text):
        while len(sent) > limit:  # одно очень длинное предложение — по запятым, а дальше как есть
            cut = sent.rfind(",", 0, limit)
            cut = cut if cut > limit // 3 else limit
            out.append(sent[:cut + 1].strip())
            sent = sent[cut + 1:].strip()
        if cur and len(cur) + 1 + len(sent) > limit:
            out.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        out.append(cur)
    return [c for c in out if re.search(r"[а-яёА-ЯЁ]", c)]


# --- текст для озвучки ------------------------------------------------------------------------------------------

_ONES = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_ONES_F = ["ноль", "одна", "две"] + _ONES[3:]
_TEENS = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
          "семнадцать", "восемнадцать", "девятнадцать"]
_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто"]
_HUNDREDS = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот"]
_SCALES = [(10 ** 9, ("миллиард", "миллиарда", "миллиардов"), False), (10 ** 6, ("миллион", "миллиона", "миллионов"), False),
           (1000, ("тысяча", "тысячи", "тысяч"), True)]
_DAYS = ["", "первого", "второго", "третьего", "четвёртого", "пятого", "шестого", "седьмого", "восьмого", "девятого",
         "десятого", "одиннадцатого", "двенадцатого", "тринадцатого", "четырнадцатого", "пятнадцатого",
         "шестнадцатого", "семнадцатого", "восемнадцатого", "девятнадцатого", "двадцатого"]
_DAYS += ["двадцать " + d for d in _DAYS[1:10]] + ["тридцатого", "тридцать первого"]
_MONTHS = ["", "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
           "ноября", "декабря"]
_LATIN = {"a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и", "j": "дж",
          "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т", "u": "у",
          "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з"}
_LETTERS = {"a": "эй", "b": "би", "c": "си", "d": "ди", "e": "и", "f": "эф", "g": "джи", "h": "эйч", "i": "ай",
            "j": "джей", "k": "кей", "l": "эл", "m": "эм", "n": "эн", "o": "оу", "p": "пи", "q": "кью", "r": "ар",
            "s": "эс", "t": "ти", "u": "ю", "v": "ви", "w": "дабл ю", "x": "экс", "y": "уай", "z": "зед"}


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _triple(n: int, feminine: bool = False) -> list[str]:
    words = []
    if n >= 100:
        words.append(_HUNDREDS[n // 100])
        n %= 100
    if 10 <= n <= 19:
        words.append(_TEENS[n - 10])
    else:
        if n >= 20:
            words.append(_TENS[n // 10])
            n %= 10
        if n:
            words.append((_ONES_F if feminine else _ONES)[n])
    return words


def number_words(n: int, feminine: bool = False) -> str:
    """Целое число словами: 1250 → «одна тысяча двести пятьдесят»."""
    if n < 0:
        return "минус " + number_words(-n, feminine)
    if n == 0:
        return "ноль"
    words = []
    for size, forms, fem in _SCALES:
        if n >= size:
            head = n // size
            words += _triple(head, fem) if head < 1000 else [number_words(head)]
            words.append(plural(head, *forms))
            n %= size
    words += _triple(n, feminine)
    return " ".join(words)


def _time(m: re.Match) -> str:
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return m.group(0)
    if mi == 0:
        return f"{number_words(h)} {plural(h, 'час', 'часа', 'часов')}"
    return f"{number_words(h)} {'ноль ' + _ONES[mi] if mi < 10 else number_words(mi)}"


def _date(m: re.Match) -> str:
    d, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return m.group(0)
    year = m.group(3)
    tail = ""
    if year:
        y = int(year) + (2000 if len(year) == 2 else 0)
        tail = f" {number_words(y)} года"
    return f"{_DAYS[d]} {_MONTHS[mo]}{tail}"


_PAIRS = [("sh", "ш"), ("ch", "ч"), ("th", "т"), ("ph", "ф"), ("ck", "к"), ("oo", "у"), ("ee", "и"), ("qu", "кв")]
_ABBR = [(r"\bмлрд\b\.?", "миллиардов"), (r"\bмлн\b\.?", "миллионов"), (r"\bтыс\b\.?", "тысяч"),
         (r"\bруб\b\.?", "рублей"), (r"\bт\.\s?е\.", "то есть"), (r"\bт\.\s?к\.", "так как"),
         (r"\bи т\.\s?д\.", "и так далее"), (r"\bчел\b\.?", "человек"), (r"\bмин\b\.?", "минут")]


def _latin(m: re.Match) -> str:
    word = m.group(0)
    if word.isupper() and len(word) <= 5:  # KPI, MCP, CRM — по буквам
        return " ".join(_LETTERS[c] for c in word.lower())
    w = word.lower()
    for pair, ru in _PAIRS:
        w = w.replace(pair, ru)
    w = re.sub(r"(^|[aeiou])y([aeuo])", lambda m: m.group(1) + {"a": "я", "e": "е", "u": "ю", "o": "ё"}[m.group(2)], w)
    w = re.sub(r"(?<=[aeiou])[iy]", "й", w)  # Kaiten → кайтен; в конце после согласной — «и» (Twenty → твенти)
    return "".join({"y": "и"}.get(c, _LATIN.get(c, c)) for c in w)


def speakable(text: str) -> str:
    """Ответ из чата → то, что Silero прочтёт вслух: без разметки, ссылок и цифр, латиница — русскими буквами."""
    t = text or ""
    t = re.sub(r"```.*?```", " ", t, flags=re.DOTALL)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)          # [текст](ссылка) → текст
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", " ", t, flags=re.MULTILINE)  # строка-разделитель таблицы
    t = t.replace("|", ", ")
    t = re.sub(r"^\s*(#+|[-*•]|\d+[.)])\s+", "", t, flags=re.MULTILINE)   # заголовки и пункты списков
    t = re.sub(r"[*_`~]+", "", t)
    t = re.sub(r"\s*(\[\d+\]|#\d+)", "", t)                       # [12], #4512 — внутренние номера не читаем
    t = re.sub(r"\s[—–-]\s|[→←·•]", ", ", t)
    t = t.replace("+", " плюс ").replace("%", " процентов").replace("№", " номер ").replace("&", " и ")
    t = re.sub(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", _time, t)
    t = re.sub(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?(?![\d.])", _date, t)
    t = re.sub(r"(\d)[  ](?=\d{3}(?!\d))", r"\1", t)               # 1 200 000 → 1200000
    t = re.sub(r"(\d+)[.,](\d+)", lambda m: f"{number_words(int(m.group(1)))} и {number_words(int(m.group(2)))}", t)
    t = re.sub(r"\d+", lambda m: number_words(int(m.group(0))), t)
    for short, full in _ABBR:
        t = re.sub(short, full, t)
    t = re.sub(r"[A-Za-z]+", _latin, t)
    t = re.sub(r"\s*\n+\s*", ". ", t)
    t = re.sub(r"\s+([,.!?…])", r"\1", t)
    t = re.sub(r"([,.!?…])(?:\s*,)+", r"\1", t)
    t = re.sub(r",\s*([.!?…])", r"\1", t)
    return re.sub(r"\s{2,}", " ", t).strip(" ,")


# --- проверка (отдельный процесс) -------------------------------------------------------------------------------

def selftest(base: Path) -> str:
    start = time.time()
    data = synth("Голосовой режим работает.", {}, voice="eugene", rate="medium", pitch="medium", base=base)
    if len(data) < SR:  # меньше половины секунды звука — что-то не так
        raise InstallError("модель вернула пустой звук")
    return f"SELFTEST OK {time.time() - start:.1f} s"


if __name__ == "__main__":  # python -m opsdash.tts selftest <папка модуля>
    if sys.argv[1:2] == ["selftest"] and len(sys.argv) == 3:
        print(selftest(Path(sys.argv[2])), flush=True)
    else:
        sys.exit("usage: python -m opsdash.tts selftest <folder>")
