import collections
import hashlib
import io
import logging
import os
import tempfile
import threading
import wave

from voice2text.deepgram_stream import language_hints
from voice2text.recorder import SAMPLE_RATE
from voice2text.winapi import IS_WINDOWS

log = logging.getLogger(__name__)


class TranscriptionCancelled(Exception):
    """Живая транскрипция больше не нужна: запись остановлена."""


_whisper_model = None
_whisper_model_name = None
# Модель может загружаться из фонового потока предзагрузки и из диктовки сразу.
_whisper_lock = threading.Lock()


def _get_whisper_model(model_name):
    global _whisper_model, _whisper_model_name
    with _whisper_lock:
        if _whisper_model is None or _whisper_model_name != model_name:
            _unload_whisper_locked()
            from faster_whisper import WhisperModel

            log.info("Загрузка модели faster-whisper '%s'...", model_name)
            _whisper_model = WhisperModel(model_name, device="cpu", compute_type="int8")
            _whisper_model_name = model_name
            log.info("Модель загружена")
        return _whisper_model


def unload_whisper_model():
    with _whisper_lock:
        _unload_whisper_locked()


def _unload_whisper_locked():
    global _whisper_model, _whisper_model_name
    if _whisper_model is not None:
        log.info("Выгрузка модели faster-whisper '%s' из памяти", _whisper_model_name)
        _whisper_model = None
        _whisper_model_name = None
        import gc

        gc.collect()


def transcribe_whisper(audio_wav, language="ru", model_name="base"):
    try:
        import numpy as np

        log.info("Whisper транскрипция (%d байт, язык=%s, модель=%s)", len(audio_wav), language, model_name)

        buf = io.BytesIO(audio_wav)
        with wave.open(buf, "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

        model = _get_whisper_model(model_name)
        whisper_language = None if language in (None, "", "auto") else language
        segments, info = model.transcribe(audio, language=whisper_language, beam_size=5)
        result = " ".join(seg.text.strip() for seg in segments).strip()

        log.info("Транскрипция получена: %d символов", len(result))
        return result
    except Exception as e:
        log.error("Ошибка Whisper транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


# --- GigaAM (Сбер, локально, только русский) ---

GIGAAM_MODELS = ("v4_rnnt", "v4_ctc")
# GigaAM.transcribe принимает до 30 с, дальше — резервный transcribe_longform с VAD.
_GIGAAM_SHORT_LIMIT_SEC = 30.0
# Записи длиннее 8 с режем на куски по самым тихим рамкам. Границы зависят
# только от уже записанного звука, поэтому живой текст и итог переиспользуют
# готовые куски, а после остановки досчитывается только незавершённый
# хвостовой кусок — в том числе для длинных записей (больше 30 с).
_GIGAAM_CHUNK_MAX_SEC = 8.0
_GIGAAM_CHUNK_MIN_SEC = 4.0
_GIGAAM_FRAME_SEC = 0.1
# Запас речи по краям при обрезке тишины по VAD.
_GIGAAM_VAD_PAD_SEC = 0.2

_gigaam_model = None
_gigaam_model_name = None
_gigaam_lock = threading.Lock()
# Живой текст и итог после остановки не должны считаться одновременно:
# вдвоём они делят процессор, и итог ждёт дольше, чем по очереди.
_gigaam_infer_lock = threading.Lock()
_gigaam_vad = None
# Тексты уже распознанных кусков длинной записи (ключ — хеш звука): живой
# текст каждые пару секунд пересчитывает запись целиком, а закончившиеся
# куски не меняются, поэтому итог досчитывает только последний.
_gigaam_segment_cache = collections.OrderedDict()
_GIGAAM_SEGMENT_CACHE_SIZE = 64


def gigaam_available():
    """True, если пакет gigaam и torch установлены в окружении."""
    import importlib.util

    return all(importlib.util.find_spec(m) is not None for m in ("gigaam", "torch"))


def _load_audio_without_ffmpeg(audio_path, sample_rate=16000):
    """Замена gigaam.preprocess.load_audio: та запускает ffmpeg, которого в
    Windows обычно нет, а нам нужно читать только собственные WAV."""
    import soundfile as sf
    import torch
    import torchaudio

    samples, rate = sf.read(audio_path, dtype="float32", always_2d=True)
    audio = torch.from_numpy(samples.mean(axis=1))
    return torchaudio.functional.resample(audio, rate, sample_rate) if rate != sample_rate else audio


def _patch_gigaam_load_audio():
    import gigaam.model
    import gigaam.preprocess
    import gigaam.utils
    import gigaam.vad_utils

    for module in (gigaam, gigaam.model, gigaam.preprocess, gigaam.utils, gigaam.vad_utils):
        module.load_audio = _load_audio_without_ffmpeg


def _get_gigaam_model(model_name):
    global _gigaam_model, _gigaam_model_name
    with _gigaam_lock:
        if _gigaam_model is None or _gigaam_model_name != model_name:
            _unload_gigaam_locked()
            import gigaam

            if IS_WINDOWS:
                _patch_gigaam_load_audio()

            log.info("Загрузка модели GigaAM '%s' (первый раз — скачивание)...", model_name)
            # fp16 на CPU медленнее и не даёт выигрыша — держим веса в fp32.
            _gigaam_model = gigaam.load_model(model_name, device="cpu", fp16_encoder=False)
            _gigaam_model_name = model_name
            log.info("Модель GigaAM загружена")
        return _gigaam_model


def _unload_gigaam_locked():
    global _gigaam_model, _gigaam_model_name, _gigaam_vad
    _gigaam_vad = None
    _gigaam_segment_cache.clear()
    if _gigaam_model is not None:
        log.info("Выгрузка модели GigaAM '%s' из памяти", _gigaam_model_name)
        _gigaam_model = None
        _gigaam_model_name = None
        import gc

        gc.collect()


def unload_gigaam_model():
    with _gigaam_lock:
        _unload_gigaam_locked()


def _gigaam_text(result):
    """Достаёт текст из ответа GigaAM: у двухголовых моделей берём e2e
    (с пунктуацией и регистром), у остальных — единственный результат."""
    if isinstance(result, dict):
        result = result.get("e2e") or result.get("raw") or next(iter(result.values()), None)
    if result is None:
        return ""
    if hasattr(result, "segments"):
        return " ".join(seg.text.strip() for seg in result.segments if seg.text.strip())
    return (result.text or "").strip()


def _write_temp_wav(data):
    fd, path = tempfile.mkstemp(prefix="voice2text-", suffix=".wav")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def _split_chunks(audio, sample_rate, max_sec, min_sec, frame_sec):
    """Режет звук на куски до max_sec по самой тихой рамке между min_sec и
    max_sec. Граница зависит только от звука до неё, поэтому при дописывании
    записи ранние куски не меняются и их текст берётся из кэша."""
    max_len = int(max_sec * sample_rate)
    min_len = int(min_sec * sample_rate)
    frame = int(frame_sec * sample_rate)
    chunks = []
    start = 0
    while len(audio) - start > max_len:
        window = audio[start + min_len:start + max_len]
        n_frames = len(window) // frame
        if n_frames <= 0:
            cut = start + max_len
        else:
            frames = window[: n_frames * frame].reshape(-1, frame)
            quietest = int((frames.astype("float64") ** 2).mean(axis=1).argmin())
            cut = start + min_len + quietest * frame + frame // 2
        chunks.append(audio[start:cut])
        start = cut
    chunks.append(audio[start:])
    return chunks


def _get_gigaam_vad(model):
    global _gigaam_vad
    if _gigaam_vad is None:
        from gigaam.vad_utils import get_vad_model

        _gigaam_vad = get_vad_model(model._device)
    return _gigaam_vad


def _gigaam_vad_trim(model, path):
    """Оставляет только речь с запасом по краям, без ведущей и хвостовой
    тишины: на тишине и шуме GigaAM иначе галлюцинирует вроде «Okay.».
    Возвращает сэмплы 16 кГц или None, если речи нет."""
    from gigaam.preprocess import SAMPLE_RATE as GIGAAM_RATE, load_audio
    from gigaam.vad_utils import speech_timestamps

    audio = load_audio(path)
    vad = _get_gigaam_vad(model)
    probs = vad.speech_probs(audio).numpy()
    duration = audio.numel() / GIGAAM_RATE
    segments = speech_timestamps(probs, vad.step_sec, duration)
    if not segments:
        return None
    start = max(0.0, segments[0][0] - _GIGAAM_VAD_PAD_SEC)
    end = min(duration, segments[-1][1] + _GIGAAM_VAD_PAD_SEC)
    trimmed = audio[int(round(start * GIGAAM_RATE)):int(round(end * GIGAAM_RATE))]
    return trimmed if trimmed.numel() else None


def _gigaam_transcribe_trimmed(model, path):
    """Распознаёт WAV через GigaAM, обрезав тишину по краям по VAD."""
    trimmed = _gigaam_vad_trim(model, path)
    if trimmed is None:
        return ""
    import soundfile as sf
    from gigaam.preprocess import SAMPLE_RATE as GIGAAM_RATE

    sf.write(path, trimmed.numpy(), GIGAAM_RATE, subtype="PCM_16", format="WAV")
    return _gigaam_text(model.transcribe(path))


def _gigaam_cached_text(model, model_name, samples, sample_rate, cancel=None):
    """Распознаёт кусок GigaAM, запоминая результат по содержимому звука."""
    import numpy as np
    import soundfile as sf

    samples = np.ascontiguousarray(samples)
    key = (
        model_name,
        int(sample_rate),
        str(samples.dtype),
        hashlib.sha1(samples.tobytes()).hexdigest(),
    )
    text = _gigaam_segment_cache.get(key)
    if text is not None:
        _gigaam_segment_cache.move_to_end(key)
        return text, True
    if cancel is not None and cancel.is_set():
        raise TranscriptionCancelled

    seg_path = _write_temp_wav(b"")
    try:
        sf.write(seg_path, samples, sample_rate, subtype="PCM_16", format="WAV")
        text = _gigaam_transcribe_trimmed(model, seg_path)
    finally:
        os.unlink(seg_path)
    _gigaam_segment_cache[key] = text
    while len(_gigaam_segment_cache) > _GIGAAM_SEGMENT_CACHE_SIZE:
        _gigaam_segment_cache.popitem(last=False)
    return text, False


def _gigaam_longform_text(model, model_name, path, cancel=None):
    """Как transcribe_longform: режет запись по паузам (VAD) на куски до 30 с,
    но каждый кусок распознаёт отдельно и запоминает его текст."""
    import numpy as np
    from gigaam.preprocess import SAMPLE_RATE as GIGAAM_RATE
    from gigaam.vad_utils import segment_audio_file

    vad = _get_gigaam_vad(model)
    segments, _ = segment_audio_file(
        path, GIGAAM_RATE, device=model._device,
        vad=lambda audio: vad.speech_probs(audio).numpy(),
    )
    texts = []
    reused = 0
    for seg in segments:
        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        samples = np.ascontiguousarray(seg.detach().cpu().numpy(), dtype=np.float32)
        text, cached = _gigaam_cached_text(
            model, model_name, samples, GIGAAM_RATE, cancel=cancel
        )
        reused += int(cached)
        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        if text:
            texts.append(text)
    log.debug("GigaAM: кусков %d, из них готовых %d", len(segments), reused)
    return " ".join(texts)


def _gigaam_chunks(audio, sample_rate=SAMPLE_RATE):
    return _split_chunks(
        audio,
        sample_rate,
        _GIGAAM_CHUNK_MAX_SEC,
        _GIGAAM_CHUNK_MIN_SEC,
        _GIGAAM_FRAME_SEC,
    )


def _gigaam_chunked_text(model, model_name, audio, sample_rate, cancel=None):
    chunks = _gigaam_chunks(audio, sample_rate)
    texts = []
    reused = 0
    for chunk in chunks:
        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        text, cached = _gigaam_cached_text(
            model, model_name, chunk, sample_rate, cancel=cancel
        )
        reused += int(cached)
        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        if text:
            texts.append(text)
    log.debug("GigaAM: кусков %d, из них готовых %d", len(chunks), reused)
    return " ".join(texts)


# --- Parakeet (NVIDIA Parakeet TDT 0.6B v3 через onnx-asr, локально) ---

# Длинную запись режем на куски по самым тихим местам: модель принимает
# не больше ~400 с, а на кусках до 30 с и точнее, и быстрее (внимание
# в энкодере растёт квадратично от длины).
_PARAKEET_CHUNK_MAX_SEC = 30.0
_PARAKEET_CHUNK_MIN_SEC = 20.0
_PARAKEET_FRAME_SEC = 0.1

_parakeet_model = None
_parakeet_lock = threading.Lock()
_parakeet_infer_lock = threading.Lock()
# Как у GigaAM: закончившиеся куски не пересчитываем для живого текста и итога.
_parakeet_chunk_cache = collections.OrderedDict()
_PARAKEET_CHUNK_CACHE_SIZE = 64


def parakeet_available():
    """True, если onnx-asr и onnxruntime установлены в окружении."""
    import importlib.util

    return all(importlib.util.find_spec(m) is not None for m in ("onnx_asr", "onnxruntime"))


def _get_parakeet_model():
    global _parakeet_model
    with _parakeet_lock:
        if _parakeet_model is None:
            import onnx_asr

            from voice2text.models import PARAKEET_DIR

            log.info("Загрузка модели Parakeet из %s...", PARAKEET_DIR)
            _parakeet_model = onnx_asr.load_model(
                "nemo-parakeet-tdt-0.6b-v3", PARAKEET_DIR, quantization="int8"
            )
            log.info("Модель Parakeet загружена")
        return _parakeet_model


def unload_parakeet_model():
    global _parakeet_model
    with _parakeet_lock:
        _parakeet_chunk_cache.clear()
        if _parakeet_model is not None:
            log.info("Выгрузка модели Parakeet из памяти")
            _parakeet_model = None
            import gc

            gc.collect()


def _parakeet_chunks(audio, sample_rate=SAMPLE_RATE):
    """Режет звук на куски до 30 с по самой тихой 0,1-секундной рамке между
    20-й и 30-й секундой куска. Граница зависит только от звука до неё,
    поэтому при дописывании записи ранние куски не меняются."""
    return _split_chunks(
        audio,
        sample_rate,
        _PARAKEET_CHUNK_MAX_SEC,
        _PARAKEET_CHUNK_MIN_SEC,
        _PARAKEET_FRAME_SEC,
    )


def transcribe_parakeet(audio_wav, cancel=None):
    try:
        import numpy as np

        from voice2text.models import PARAKEET_MODEL, is_downloaded

        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        if not parakeet_available():
            raise RuntimeError("onnx-asr не установлен. Переустановите пакет voice2text")
        if not is_downloaded("parakeet", PARAKEET_MODEL):
            raise RuntimeError("Модель Parakeet не скачана. Скачайте её в настройках")

        with wave.open(io.BytesIO(audio_wav), "rb") as wf:
            rate = wf.getframerate()
            audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
        log.info("Parakeet транскрипция (%d байт, %.1f с)", len(audio_wav), len(audio) / float(rate or 1))

        model = _get_parakeet_model()
        texts = []
        reused = 0
        with _parakeet_infer_lock:
            chunks = _parakeet_chunks(audio, rate)
            for chunk in chunks:
                if cancel is not None and cancel.is_set():
                    raise TranscriptionCancelled
                key = hashlib.sha1(chunk.tobytes()).hexdigest()
                text = _parakeet_chunk_cache.get(key)
                if text is None:
                    samples = chunk.astype(np.float32) / 32768.0
                    text = model.recognize(samples, sample_rate=rate).strip() if len(chunk) else ""
                    _parakeet_chunk_cache[key] = text
                    while len(_parakeet_chunk_cache) > _PARAKEET_CHUNK_CACHE_SIZE:
                        _parakeet_chunk_cache.popitem(last=False)
                else:
                    _parakeet_chunk_cache.move_to_end(key)
                    reused += 1
                if cancel is not None and cancel.is_set():
                    raise TranscriptionCancelled
                if text:
                    texts.append(text)
        log.debug("Parakeet: кусков %d, из них готовых %d", len(chunks), reused)

        result = " ".join(texts)
        log.info("Транскрипция получена: %d символов", len(result))
        return result
    except TranscriptionCancelled:
        raise
    except Exception as e:
        log.error("Ошибка Parakeet транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


def preload_model(backend, whisper_model="base", gigaam_model="v4_rnnt"):
    """Загружает локальную модель в фоне, чтобы первая диктовка не ждала.
    Ничего не скачивает: модель должна быть уже загружена на диск."""
    from voice2text.models import is_downloaded

    if backend == "gigaam":
        if not gigaam_available() or not is_downloaded("gigaam", gigaam_model):
            return None
        def load():
            model = _get_gigaam_model(gigaam_model)
            with _gigaam_infer_lock:
                _get_gigaam_vad(model)
    elif backend == "whisper":
        if not is_downloaded("whisper", whisper_model):
            return None
        def load():
            _get_whisper_model(whisper_model)
    elif backend == "parakeet":
        from voice2text.models import PARAKEET_MODEL

        if not parakeet_available() or not is_downloaded("parakeet", PARAKEET_MODEL):
            return None
        def load():
            _get_parakeet_model()
    else:
        return None

    def worker():
        try:
            load()
        except Exception as e:
            log.warning("Предзагрузка модели %s не удалась: %s", backend, e)

    t = threading.Thread(target=worker, daemon=True, name="model-preload")
    t.start()
    return t


def transcribe_gigaam(audio_wav, model_name="v4_rnnt", cancel=None):
    try:
        import numpy as np

        if cancel is not None and cancel.is_set():
            raise TranscriptionCancelled
        if not gigaam_available():
            raise RuntimeError(
                "GigaAM не установлен. Переустановите пакет voice2text "
                "или выполните scripts/install_gigaam.sh"
            )
        with wave.open(io.BytesIO(audio_wav), "rb") as wf:
            rate = wf.getframerate()
            duration = wf.getnframes() / float(rate or 1)
            if wf.getnchannels() == 1 and wf.getsampwidth() == 2:
                audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
            else:
                audio = None
        log.info("GigaAM транскрипция (%d байт, %.1f с, модель=%s)", len(audio_wav), duration, model_name)

        model = _get_gigaam_model(model_name)
        with _gigaam_infer_lock:
            if audio is not None:
                text = _gigaam_chunked_text(
                    model, model_name, audio, rate, cancel=cancel
                )
            else:
                # Резервный путь для нестандартного WAV (не mono s16le):
                # GigaAM читает аудио через ffmpeg только из файла.
                path = _write_temp_wav(audio_wav)
                try:
                    if duration <= _GIGAAM_SHORT_LIMIT_SEC:
                        if cancel is not None and cancel.is_set():
                            raise TranscriptionCancelled
                        text = _gigaam_transcribe_trimmed(model, path)
                        if cancel is not None and cancel.is_set():
                            raise TranscriptionCancelled
                    else:
                        text = _gigaam_longform_text(
                            model, model_name, path, cancel=cancel
                        )
                finally:
                    os.unlink(path)

        log.info("Транскрипция получена: %d символов", len(text))
        return text
    except TranscriptionCancelled:
        raise
    except Exception as e:
        log.error("Ошибка GigaAM транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


def transcribe_gemini(audio_wav, api_key, language="ru", model="gemini-3.8-flash", sanitize_fillers=False):
    try:
        from google import genai
        from google.genai import types

        log.info(
            "Gemini транскрипция (%d байт, язык=%s, модель=%s, очистка=%s)",
            len(audio_wav), language, model, sanitize_fillers,
        )
        client = genai.Client(api_key=api_key)

        if language in (None, "", "auto"):
            language_clause = (
                "The audio may contain one or more languages (for example, Russian "
                "with English technical terms). Preserve each word in its original "
                "language. "
            )
        else:
            language_clause = (
                f"The primary language is {language}, but the speaker may mix in "
                f"other languages (e.g. English technical terms). "
                f"Preserve each word in its original language. "
            )

        if sanitize_fillers:
            prompt = (
                f"Transcribe this audio. "
                f"{language_clause}"
                f"Aggressively clean the transcript of verbal disfluencies in whatever "
                f"language is spoken: remove ALL filler words and hesitation sounds, no "
                f"matter where they occur in the sentence. In Russian this includes 'э', "
                f"'э-э', 'эм', 'ну', 'вот', 'это', 'это самое', 'так сказать', 'собственно', "
                f"'собственно говоря', 'значит', 'короче', 'короче говоря', 'типа', "
                f"'как бы', 'в общем', 'в общем-то', 'в принципе', 'получается', 'как его', "
                f"'ну вот'. In English this includes 'um', 'uh', 'uh huh', 'er', 'like', "
                f"'you know', 'I mean', 'well', 'so', 'right', 'okay so', 'actually', "
                f"'basically', 'kind of', 'sort of', 'just', 'literally' (used as a filler), "
                f"'anyway'. Apply the same aggressive removal to filler words in any other "
                f"language present in the audio. Also remove false starts, stutters, "
                f"immediate word/phrase repetitions, and self-corrections (keep only the "
                f"final corrected version). "
                f"Do not change the meaning, do not add or omit any actual information, "
                f"do not paraphrase or summarize — only strip disfluencies so the result "
                f"reads as clean, fluent speech. "
                f"Output only the transcription text, nothing else."
            )
        else:
            prompt = (
                f"Transcribe this audio exactly as spoken. "
                f"{language_clause}"
                f"Output only the transcription text, nothing else."
            )

        audio_part = types.Part.from_bytes(data=audio_wav, mime_type="audio/wav")

        gen_config = None
        if "2.5" in model or "3.5" in model:
            gen_config = types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            )

        response = client.models.generate_content(
            model=model,
            contents=[prompt, audio_part],
            config=gen_config,
        )

        raw = response.text.strip()
        result = raw.strip("\"'`*_~«»—\n")
        for char in ("`", "*", "_", "~", '"', "'"):
            if result.startswith(char) and result.endswith(char):
                result = result.strip(char)
        log.info("Транскрипция получена: %d символов", len(result))
        return result
    except Exception as e:
        log.error("Ошибка Gemini транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


def transcribe_google_stt(audio_wav, language="ru", credentials_info=None):
    try:
        from google.cloud import speech

        log.info("Google STT транскрипция (%d байт, язык=%s)", len(audio_wav), language)

        if credentials_info:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_info(credentials_info)
            client = speech.SpeechClient(credentials=credentials)
        else:
            client = speech.SpeechClient()

        lang_map = {"ru": "ru-RU", "en": "en-US", "de": "de-DE", "fr": "fr-FR", "es": "es-ES"}
        if language in (None, "", "auto"):
            lang_code = "en-US"
            alternatives = ["ru-RU"]
        else:
            lang_code = lang_map.get(
                language, language if "-" in language else f"{language}-{language.upper()}"
            )
            alternatives = ["en-US"] if lang_code != "en-US" else []

        audio = speech.RecognitionAudio(content=audio_wav)
        config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
            sample_rate_hertz=SAMPLE_RATE,
            language_code=lang_code,
            alternative_language_codes=alternatives,
        )

        response = client.recognize(config=config, audio=audio)
        result = " ".join(r.alternatives[0].transcript for r in response.results).strip()

        log.info("Транскрипция получена: %d символов", len(result))
        return result
    except Exception as e:
        log.error("Ошибка Google STT транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


def transcribe_deepgram(audio_wav, api_key, language="ru", model="nova-3", language_mode="auto"):
    try:
        # Flux работает только в стриминге — для обычного запроса берём Nova-3
        if model.startswith("flux"):
            model = "nova-3"
        import json
        import urllib.error
        import urllib.parse
        import urllib.request

        hints = language_hints(language_mode)
        if model.startswith("nova-3"):
            # Один язык — монолингвальный режим Nova-3, он действительно
            # ограничивает распознавание. multi + hints только смещает выбор.
            language = hints[0] if hints else "multi"
        log.info(
            "Deepgram транскрипция (%d байт, язык=%s, режим=%s, подсказки=%s, модель=%s)",
            len(audio_wav), language, language_mode, hints, model,
        )

        params = [
            ("model", model),
            ("language", language),
            ("smart_format", "true"),
            ("punctuate", "true"),
        ]
        if language == "multi":
            params += [("language_hint", h) for h in hints]
        req = urllib.request.Request(
            f"https://api.deepgram.com/v1/listen?{urllib.parse.urlencode(params)}",
            data=audio_wav,
            headers={"Authorization": f"Token {api_key}", "Content-Type": "audio/wav"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP {e.code}: {detail}") from e

        channels = data.get("results", {}).get("channels", [])
        result = ""
        if channels and channels[0].get("alternatives"):
            result = channels[0]["alternatives"][0].get("transcript", "").strip()

        log.info("Транскрипция получена: %d символов", len(result))
        return result
    except Exception as e:
        log.error("Ошибка Deepgram транскрипции: %s", e)
        raise RuntimeError(f"Ошибка транскрипции: {e}") from e


def transcribe(audio_wav, language="ru", backend="whisper", api_key="", whisper_model="base",
               gemini_model="gemini-3.8-flash", sanitize_fillers=False, deepgram_model="flux-general-multi",
               deepgram_language_mode="auto", google_credentials=None, gigaam_model="v4_rnnt",
               cancel=None):
    if cancel is not None and cancel.is_set():
        raise TranscriptionCancelled
    if backend == "whisper":
        return transcribe_whisper(audio_wav, language, whisper_model)
    elif backend == "gigaam":
        return transcribe_gigaam(audio_wav, gigaam_model, cancel=cancel)
    elif backend == "parakeet":
        return transcribe_parakeet(audio_wav, cancel=cancel)
    elif backend == "google_stt":
        return transcribe_google_stt(audio_wav, language, google_credentials)
    elif backend == "deepgram":
        return transcribe_deepgram(audio_wav, api_key, language, deepgram_model, deepgram_language_mode)
    else:
        return transcribe_gemini(audio_wav, api_key, language, gemini_model, sanitize_fillers)
