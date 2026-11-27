"""Разметка спикеров на видеокарте NVIDIA (Windows): модуль по кнопке в «Настройки → Записи встреч».

sherpa-onnx с PyPI размечает спикеров только на процессоре: несколько минут на час записи. Сборка с CUDA лежит не на
PyPI, а у k2-fsa (файлы на HuggingFace), и вместе с библиотеками NVIDIA, которые ей нужны (cuDNN 9, cuFFT, cudart;
cuBLAS PULSE уже ставит для расшифровки, дополнение cuda), весит около 1,1 ГБ. Поэтому ставим её только тем, кто нажал
«Установить», и в отдельную папку models/gpu-diarization: uv sync при обновлении PULSE её не трогает, а ставить можно
не закрывая PULSE, ведь файлы новые и никем не открыты.

Обычную сборку и сборку с CUDA в одном процессе не загрузить: обе называются sherpa_onnx. Разметка идёт в процессе
расшифровки (transcribe.run_in_child), и там sherpa_onnx первой загружает diarize, из папки модуля. Сборка с CUDA
умеет считать и на процессоре: если видеокарта не заведётся, разметка продолжится на ней же (transcribe.diarize).

После установки модуль проверяется в отдельном процессе (python -m opsdash.gpu_diar selftest): разметка 20 секунд
звука на видеокарте. Не прошла проверку, модуль не включается, причина видна в настройках.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
from pathlib import Path

from opsdash import config, store, transcribe

# последняя сборка с CUDA 12 под Windows: у 2.0.2 и 2.0.3 сборки с CUDA есть только для Linux
SHERPA_VERSION = "2.0.1"
SHERPA_WHEEL = ("{hf}/csukuangfj2/sherpa-onnx-wheels/resolve/main/cuda/{v}/"
                "sherpa_onnx-{v}+cuda12.cudnn9-cp{py}-cp{py}-win_amd64.whl")
# внутри сборки onnxruntime 1.28 (CUDA 12, cuDNN 9): ему нужно то же, что грузит onnxruntime.preload_dlls на Windows
NVIDIA = ["nvidia-cudnn-cu12==9.28.1.4", "nvidia-cufft-cu12==11.4.1.4", "nvidia-cuda-runtime-cu12==12.9.79"]
# cuBLAS, если его нет в PULSE (дополнение cuda не встало): те же версии, что в uv.lock
CUBLAS = ["nvidia-cublas-cu12==12.9.2.10", "nvidia-cuda-nvrtc-cu12==12.9.86"]
DOWNLOAD_MB = 1100  # sherpa-onnx 202 + cuDNN 696 + cuFFT 200 + cudart 4
CUBLAS_MB = 630
MARK = "pulse-module.json"  # пишется последним, после проверки: есть файл — модуль проверен
STATE = "diar_gpu"           # как прошла последняя установка: installing | ready | failed | removed
# порядок загрузки — как в onnxruntime.preload_dlls: cublas64 зависит от cublasLt64, cudnn64 — от своих частей
_DLLS = [("cuda_runtime", "cudart64_12.dll"), ("cublas", "cublasLt64_12.dll"), ("cublas", "cublas64_12.dll"),
         ("cufft", "cufft64_11.dll"),
         ("cudnn", "cudnn_engines_runtime_compiled64_9.dll"), ("cudnn", "cudnn_engines_precompiled64_9.dll"),
         ("cudnn", "cudnn_heuristic64_9.dll"), ("cudnn", "cudnn_ops64_9.dll"), ("cudnn", "cudnn_adv64_9.dll"),
         ("cudnn", "cudnn_graph64_9.dll"), ("cudnn", "cudnn64_9.dll")]

ABSENT = transcribe.GPU_DIAR_ABSENT
OLD_DRIVER = "драйвер видеокарты NVIDIA не подходит для CUDA 12, обновите его с сайта nvidia.com"
NO_LIBS = "не загрузились библиотеки NVIDIA из модуля"
BUSY = "файлы модуля заняты: идёт расшифровка встречи. Попробуйте после неё"
INTERRUPTED = "установка прервалась: PULSE перезапустился. Нажмите «Установить» ещё раз"


class InstallError(Exception):
    pass


def folder() -> Path:
    """Папка модуля — рядом с моделями (на Windows с кириллицей в пути — в C:\\ProgramData\\Pult\\models:
    библиотеки по не-ASCII путям грузятся плохо)."""
    return transcribe.models_dir() / "gpu-diarization"


def spec() -> str:
    """Что поставлено: поменяли версии в коде — старая установка не включается, в настройках «Обновить модуль»."""
    return " ".join([SHERPA_VERSION, *NVIDIA])


def _mark(base: Path | None = None) -> dict:
    try:
        return json.loads(((base or folder()) / MARK).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ready() -> bool:
    return _mark().get("spec") == spec()


_nvidia: bool | None = None


def nvidia() -> bool:
    """Есть ли видеокарта NVIDIA (Windows). Запоминаем: без nvidia-smi проверка спрашивает PowerShell, это секунды."""
    global _nvidia
    if _nvidia is None:
        from opsdash import updates

        _nvidia = updates.nvidia_present()
    return _nvidia


def _has_cublas() -> bool:
    return any(d.parent.name == "cublas" for d in transcribe.cuda_lib_dirs())


def packages(hf_endpoint: str = "") -> list[str]:
    """Что ставить. Сборку sherpa-onnx берём по прямой ссылке: так работает и зеркало HuggingFace из настроек."""
    py = f"{sys.version_info.major}{sys.version_info.minor}"
    wheel = SHERPA_WHEEL.format(hf=(hf_endpoint or "https://huggingface.co").rstrip("/"), v=SHERPA_VERSION, py=py)
    return [f"sherpa-onnx @ {wheel}", *NVIDIA, *([] if _has_cublas() else CUBLAS)]


def download_mb() -> int:
    return DOWNLOAD_MB + (0 if _has_cublas() else CUBLAS_MB)


# --- загрузка в процессе расшифровки ----------------------------------------------------------------------------

def dll_dirs(base: Path) -> list[Path]:
    """Папки библиотек NVIDIA: из модуля и из PULSE (cuBLAS дополнения cuda)."""
    out: list[Path] = []
    for root in (base / "nvidia", Path(sysconfig.get_paths()["purelib"]) / "nvidia"):
        for pkg in ("cudnn", "cufft", "cuda_runtime", "cublas", "cuda_nvrtc"):
            d = root / pkg / "bin"
            if d.is_dir() and d not in out:
                out.append(d)
    return out


def _preload(dirs: list[Path]) -> None:
    """Windows: папки — в PATH (onnxruntime грузит onnxruntime_providers_cuda.dll, а cuDNN — свои части по имени) и
    сами библиотеки заранее по полному пути: уже загруженную Windows отдаёт по имени, где бы она ни лежала."""
    import ctypes

    os.environ["PATH"] = os.pathsep.join(str(d) for d in dirs) + os.pathsep + os.environ.get("PATH", "")
    for d in dirs:
        try:
            os.add_dll_directory(str(d))
        except OSError:
            pass
    for pkg, name in _DLLS:
        path = next((d / name for d in dirs if d.parent.name == pkg and (d / name).is_file()), None)
        if path is None:
            raise InstallError(f"{NO_LIBS}: нет {name}")
        ctypes.WinDLL(str(path))


def _inside(module, base: Path) -> bool:
    try:
        return Path(module.__file__).resolve().is_relative_to(base.resolve())
    except (TypeError, ValueError, OSError):
        return False


def activate(base: Path | None = None):
    """Загрузить сборку sherpa-onnx с CUDA из папки модуля и вернуть модуль sherpa_onnx. Не вышло — исключение,
    а import sherpa_onnx после него загрузит обычную сборку."""
    base = base or folder()
    loaded = sys.modules.get("sherpa_onnx")
    if loaded is not None:
        if _inside(loaded, base):
            return loaded
        raise InstallError("в этом процессе уже загружена обычная сборка разметки")
    transcribe._use_cuda_libs()
    _preload(dll_dirs(base))
    sys.path.insert(0, str(base))
    try:
        import sherpa_onnx
    except BaseException:
        _forget(base)
        raise
    if not _inside(sherpa_onnx, base):
        _forget(base)
        raise InstallError("в папке модуля нет сборки sherpa-onnx")
    return sherpa_onnx


def _forget(base: Path) -> None:
    while str(base) in sys.path:
        sys.path.remove(str(base))
    for name in [n for n in sys.modules if n == "sherpa_onnx" or n.startswith("sherpa_onnx.")]:
        del sys.modules[name]


def choose(settings: dict):
    """Чем размечать: (модуль sherpa_onnx, "cuda" или "cpu", почему не на видеокарте)."""
    if os.name == "nt":
        device = settings["recordings"].get("device") or "auto"
        if not ready():
            why = ABSENT
        elif device == "cpu":
            why = transcribe.CPU_CHOSEN
        else:
            try:
                return activate(), "cuda", ""
            except Exception as e:  # noqa: BLE001 — модуль не загрузился: размечаем на процессоре
                why = explain(e)
    else:
        why = ""
    import sherpa_onnx

    return sherpa_onnx, "cpu", why


def explain(error) -> str:
    """Почему видеокарта не сработала — простыми словами. error — исключение или вывод проверки."""
    text = str(error).strip()
    if re.search(r"driver version is insufficient|CUDA driver|cudaErrorInsufficientDriver", text, re.IGNORECASE):
        return OLD_DRIVER
    if text.startswith(NO_LIBS):
        return text[:300]
    if re.search(r"LoadLibrary|error 126|cudnn|cublas|cufft|cudart|\.dll", text, re.IGNORECASE):
        return f"{NO_LIBS}: {_last_line(text)[:240]}"
    return f"видеокарта не сработала: {_last_line(text)[:280]}"


def _last_line(text: str) -> str:
    """Самая говорящая строка вывода: последняя с ошибкой, иначе последняя непустая."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if re.search(r"error|exception|fail", ln, re.IGNORECASE)]
    return (errors or lines or [text])[-1]


# --- установка -----------------------------------------------------------------------------------------------

_lock = threading.Lock()
_thread: threading.Thread | None = None


def installing() -> bool:
    return _thread is not None and _thread.is_alive()


def status() -> dict:
    """Для «Записи встреч»: state — absent | installing | ready | failed | outdated."""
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


def offer() -> dict | None:
    """Блок «Разметка на видеокарте» в «Записи встреч»: есть видеокарта NVIDIA или модуль уже стоит."""
    if not (folder().exists() or nvidia()):
        return None
    mb = download_mb()
    return {**status(), "size": f"{mb / 1000:.1f}".replace(".", ",") + " ГБ"}


def start_install(settings: dict) -> bool:
    """Поставить модуль в фоне. False — уже ставится."""
    global _thread
    with _lock:
        if installing():
            return False
        store.set_state(STATE, {"status": "installing", "at": store.utcnow()})
        _thread = threading.Thread(target=_install_logged, args=(settings,), daemon=True, name="gpu-diar-install")
        _thread.start()
        return True


def _install_logged(settings: dict) -> None:
    try:
        install(settings)
    except Exception as e:  # noqa: BLE001 — причину показываем в настройках
        why = str(e) or type(e).__name__
        store.set_state(STATE, {"status": "failed", "why": why, "at": store.utcnow()})
        store.log("transcribe", f"модуль разметки на видеокарте не установился: {why}", "warning")
        return
    store.set_state(STATE, {"status": "ready", "at": store.utcnow()})
    store.log("transcribe", "модуль разметки на видеокарте установлен и проверен")


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=0x08000000 if os.name == "nt" else 0, **kw)


def install(settings: dict, run=_run) -> None:
    """Скачать модуль во временную папку, проверить на видеокарте и только потом поставить на место."""
    from opsdash import updates

    uv = updates.find_uv()
    if not uv:
        raise InstallError("не найден uv: запустите установку PULSE (INSTALL) заново")
    seg, emb = transcribe.diarization_models()  # модели разметки нужны для проверки
    base = folder()
    tmp = base.with_name(base.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        cmd = [uv, "pip", "install", "--target", str(tmp), "--python", sys.executable, "--no-deps", "--no-cache",
               *packages(settings["recordings"].get("hf_endpoint") or "")]
        # cwd — папка моделей: чтобы uv не взял настройки проекта PULSE из pyproject.toml
        res = run(cmd, cwd=str(base.parent), timeout=7200, env={**os.environ, "UV_HTTP_TIMEOUT": "600"})
        if res.returncode:
            raise InstallError("не скачалось: " + _last_line(res.stderr or res.stdout or "")[:300])
        test = run([sys.executable, "-m", "opsdash.gpu_diar", "selftest", str(tmp), str(seg), str(emb)],
                   cwd=str(config.APP_DIR), timeout=900)
        out = (test.stdout or "") + "\n" + (test.stderr or "")
        if "Fallback to cpu" in out:
            raise InstallError(f"{NO_LIBS}: сборка не увидела видеокарту")
        if test.returncode or "SELFTEST OK" not in out:
            raise InstallError("проверка на видеокарте не прошла: " + explain(out))
        (tmp / MARK).write_text(json.dumps({"spec": spec(), "at": store.utcnow()}), encoding="utf-8")
        _replace(tmp, base)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _replace(new: Path, base: Path) -> None:
    old = base.with_name(base.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if base.exists():
        try:
            base.rename(old)  # библиотеки модуля загружены в процессе расшифровки — Windows не даст переименовать
        except OSError as e:
            raise InstallError(BUSY) from e
    new.rename(base)
    shutil.rmtree(old, ignore_errors=True)


def remove() -> None:
    """Удалить модуль: разметка пойдёт на процессоре."""
    if installing():
        raise InstallError("модуль сейчас устанавливается")
    base = folder()
    if base.exists():
        old = base.with_name(base.name + ".old")
        shutil.rmtree(old, ignore_errors=True)
        try:
            base.rename(old)
        except OSError as e:
            raise InstallError(BUSY) from e
        shutil.rmtree(old, ignore_errors=True)
    store.set_state(STATE, {"status": "removed", "at": store.utcnow()})


# --- проверка (отдельный процесс) -------------------------------------------------------------------------------

def selftest(base: Path, seg: Path, emb: Path) -> str:
    """Разметка 20 секунд звука и отпечаток голоса на видеокарте сборкой из base. Ошибка — исключение."""
    import time

    import numpy as np

    sherpa_onnx = activate(base)
    sr = transcribe.SR
    t = np.arange(20 * sr) / sr
    noise = np.random.default_rng(0).standard_normal(t.size)
    audio = (0.1 * np.sin(2 * np.pi * 180 * t) * (1 + np.sin(2 * np.pi * 0.3 * t)) + 0.02 * noise).astype(np.float32)
    start = time.time()
    cfg = transcribe.diar_config(sherpa_onnx, seg, emb, provider="cuda", threads=2)
    sherpa_onnx.OfflineSpeakerDiarization(cfg).process(audio)
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(emb), num_threads=1, provider="cuda"))
    stream = extractor.create_stream()
    stream.accept_waveform(sr, audio[: 3 * sr])
    stream.input_finished()
    extractor.compute(stream)
    return f"SELFTEST OK {time.time() - start:.1f} s"


if __name__ == "__main__":  # python -m opsdash.gpu_diar selftest <папка модуля> <segmentation.onnx> <embedding.onnx>
    if sys.argv[1:2] == ["selftest"] and len(sys.argv) == 5:
        print(selftest(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])), flush=True)
    else:
        sys.exit("usage: python -m opsdash.gpu_diar selftest <folder> <segmentation.onnx> <embedding.onnx>")
