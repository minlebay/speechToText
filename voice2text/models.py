"""Локальные модели распознавания (Whisper, GigaAM): проверка и скачивание.

Модуль не импортирует torch/faster-whisper, поэтому его можно звать из окна
настроек, даже если тяжёлые зависимости ещё не установлены.
"""

import hashlib
import logging
import os
import threading
import urllib.request

log = logging.getLogger(__name__)

LOCAL_ENGINES = ("whisper", "gigaam")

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


def is_downloaded(engine, model):
    if engine == "gigaam":
        return not _gigaam_missing(model)
    if engine == "whisper":
        return _whisper_cached(model)
    return True


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_gigaam(model, progress, cancel):
    missing = _gigaam_missing(model)
    os.makedirs(GIGAAM_CACHE_DIR, exist_ok=True)

    sizes = {}
    for name in missing:
        req = urllib.request.Request(f"{GIGAAM_URL_DIR}/{name}", method="HEAD")
        with urllib.request.urlopen(req, timeout=30) as resp:
            sizes[name] = int(resp.headers.get("Content-Length") or 0)
    total = sum(sizes.values())
    done = 0
    progress(done, total)

    for name in missing:
        final_path = os.path.join(GIGAAM_CACHE_DIR, name)
        part_path = final_path + ".part"
        log.info("Скачивание GigaAM: %s", name)
        try:
            with urllib.request.urlopen(f"{GIGAAM_URL_DIR}/{name}", timeout=60) as resp, \
                    open(part_path, "wb") as out:
                while True:
                    if cancel.is_set():
                        raise DownloadCancelled()
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    progress(done, total)
            expected = _GIGAAM_MD5.get(name)
            if expected and _md5(part_path) != expected:
                raise RuntimeError(f"контрольная сумма {name} не совпала, попробуйте ещё раз")
            os.replace(part_path, final_path)
        except BaseException:
            if os.path.exists(part_path):
                os.remove(part_path)
            raise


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
    elif engine == "whisper":
        _download_whisper(model, progress, cancel)
    else:
        raise ValueError(f"Движок {engine} не использует локальные модели")
    log.info("Модель %s/%s скачана", engine, model)
