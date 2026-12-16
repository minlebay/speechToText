"""Локальные модели распознавания (Whisper, GigaAM, Parakeet): проверка и скачивание.

Модуль не импортирует torch/faster-whisper, поэтому его можно звать из окна
настроек, даже если тяжёлые зависимости ещё не установлены.
"""

import hashlib
import logging
import os
import threading
import urllib.request

log = logging.getLogger(__name__)

LOCAL_ENGINES = ("whisper", "gigaam", "parakeet")

# --- GigaAM ---

# Тот же CDN и каталог кэша, что у пакета gigaam (gigaam/__init__.py),
# поэтому gigaam.load_model потом найдёт файлы и не будет качать их заново.
GIGAAM_URL_DIR = "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM"
GIGAAM_CACHE_DIR = os.path.expanduser("~/.cache/gigaam")
# vad.ckpt нужен для записей длиннее 30 с.
_GIGAAM_FILES = {
    "v4_rnnt": (
        "v4_rnnt.ckpt",
        "v4_rnnt_e2e_tokenizer.model",
        "v4_rnnt_raw_tokenizer.model",
        "vad.ckpt",
    ),
    "v4_ctc": ("v4_ctc.ckpt", "vad.ckpt"),
}
# MD5 из gigaam._MODEL_HASHES — проверяем веса после скачивания.
_GIGAAM_MD5 = {
    "v4_rnnt.ckpt": "af1027b4fa8b306c7aa1974e4b740fe0",
    "v4_ctc.ckpt": "7f81bb7c82588bf3f6956e9ca6ce9451",
    "vad.ckpt": "de4f63d34555b07278c7e3022e2b4b7f",
}

# --- Parakeet (NVIDIA Parakeet TDT 0.6B v3, ONNX-экспорт для onnx-asr) ---

PARAKEET_MODEL = "tdt-0.6b-v3"
_PARAKEET_REPO = "istupakov/parakeet-tdt-0.6b-v3-onnx"
# Ревизия зафиксирована: экспорт от 16.12.2026 с onnx-asr 0.13 выдаёт мусор
# вместо текста, а этот (август 2025) распознаёт нормально.
_PARAKEET_REVISION = "8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce"
PARAKEET_DIR = os.path.expanduser(f"~/.cache/voice2text/parakeet-{PARAKEET_MODEL}")
# int8-веса: ~0,67 ГБ вместо ~2,5 ГБ, на CPU быстрее при той же точности.
_PARAKEET_SHA256 = {
    "config.json": "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466",
    "vocab.txt": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
    "decoder_joint-model.int8.onnx": "eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70",
    "encoder-model.int8.onnx": "6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09",
}

# --- Whisper (faster-whisper, кэш Hugging Face) ---

_WHISPER_REPOS = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
}
# Те же файлы, что берёт faster_whisper.utils.download_model.
_WHISPER_PATTERNS = [
    "config.json",
    "preprocessor_config.json",
    "model.bin",
    "tokenizer.json",
    "vocabulary.*",
]

MODEL_SIZES = {
    ("whisper", "tiny"): "~75 МБ",
    ("whisper", "base"): "~145 МБ",
    ("whisper", "small"): "~485 МБ",
    ("whisper", "medium"): "~1,5 ГБ",
    ("whisper", "large-v3"): "~3 ГБ",
    ("gigaam", "v4_rnnt"): "~470 МБ",
    ("gigaam", "v4_ctc"): "~460 МБ",
    ("parakeet", PARAKEET_MODEL): "~670 МБ",
}

_CHUNK = 256 * 1024


class DownloadCancelled(Exception):
    pass


def _gigaam_missing(model):
    files = _GIGAAM_FILES.get(model)
    if files is None:
        raise ValueError(f"Неизвестная модель GigaAM: {model}")
    return [f for f in files if not os.path.isfile(os.path.join(GIGAAM_CACHE_DIR, f))]


def _whisper_cached(model):
    repo = _WHISPER_REPOS.get(model)
    if repo is None:
        return False
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False
    path = try_to_load_from_cache(repo, "model.bin")
    return isinstance(path, str) and os.path.isfile(path)


def _parakeet_missing(model):
    if model != PARAKEET_MODEL:
        raise ValueError(f"Неизвестная модель Parakeet: {model}")
    return [f for f in _PARAKEET_SHA256 if not os.path.isfile(os.path.join(PARAKEET_DIR, f))]


def is_downloaded(engine, model):
    if engine == "parakeet":
        return not _parakeet_missing(model)
    if engine == "gigaam":
        return not _gigaam_missing(model)
    if engine == "whisper":
        return _whisper_cached(model)
    return True


def _md5(path):
    return _file_hash(path, hashlib.md5())


def _file_hash(path, h):
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_files(urls, dest_dir, check, progress, cancel):
    """Качает {имя: url} в dest_dir через .part-файлы; check(имя, путь) бросает
    ошибку, если файл битый. Прогресс — общий по байтам всех файлов."""
    os.makedirs(dest_dir, exist_ok=True)
    sizes = {}
    for name, url in urls.items():
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as resp:
            sizes[name] = int(resp.headers.get("Content-Length") or 0)
    total = sum(sizes.values())
    done = 0
    progress(done, total)

    for name, url in urls.items():
        final_path = os.path.join(dest_dir, name)
        part_path = final_path + ".part"
        log.info("Скачивание %s", url)
        try:
            with urllib.request.urlopen(url, timeout=60) as resp, open(part_path, "wb") as out:
                while True:
                    if cancel.is_set():
                        raise DownloadCancelled()
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    progress(done, total)
            check(name, part_path)
            os.replace(part_path, final_path)
        except BaseException:
            if os.path.exists(part_path):
                os.remove(part_path)
            raise


def _download_gigaam(model, progress, cancel):
    urls = {name: f"{GIGAAM_URL_DIR}/{name}" for name in _gigaam_missing(model)}

    def check(name, path):
        expected = _GIGAAM_MD5.get(name)
        if expected and _md5(path) != expected:
            raise RuntimeError(f"контрольная сумма {name} не совпала, попробуйте ещё раз")

    _download_files(urls, GIGAAM_CACHE_DIR, check, progress, cancel)


def _download_parakeet(model, progress, cancel):
    base = f"https://huggingface.co/{_PARAKEET_REPO}/resolve/{_PARAKEET_REVISION}"
    urls = {name: f"{base}/{name}" for name in _parakeet_missing(model)}

    def check(name, path):
        if _file_hash(path, hashlib.sha256()) != _PARAKEET_SHA256[name]:
            raise RuntimeError(f"контрольная сумма {name} не совпала, попробуйте ещё раз")

    _download_files(urls, PARAKEET_DIR, check, progress, cancel)


def _download_whisper(model, progress, cancel):
    repo = _WHISPER_REPOS.get(model)
    if repo is None:
        raise ValueError(f"Неизвестная модель Whisper: {model}")
    from huggingface_hub import snapshot_download

    # Hugging Face не отдаёт общий прогресс по байтам — показываем «идёт».
    progress(0, 0)
    if cancel.is_set():
        raise DownloadCancelled()
    snapshot_download(repo, allow_patterns=_WHISPER_PATTERNS)


def download(engine, model, progress=None, cancel=None):
    """Скачивает модель в кэш. progress(done, total) — байты; total=0 — неизвестно.

    Бросает DownloadCancelled, если выставлен cancel."""
    progress = progress or (lambda done, total: None)
    cancel = cancel or threading.Event()
    log.info("Скачивание модели %s/%s", engine, model)
    if engine == "gigaam":
        _download_gigaam(model, progress, cancel)
    elif engine == "parakeet":
        _download_parakeet(model, progress, cancel)
    elif engine == "whisper":
        _download_whisper(model, progress, cancel)
    else:
        raise ValueError(f"Движок {engine} не использует локальные модели")
    log.info("Модель %s/%s скачана", engine, model)
