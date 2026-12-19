import hashlib
import io
import os
import sys
import tempfile
import types
import wave

import numpy as np

from voice2text import transcriber
from voice2text.transcriber import _gigaam_chunks

RATE = 16000


def _speech_with_pauses(seconds, pause_every=3.0, seed=0):
    rng = np.random.default_rng(seed)
    audio = (rng.standard_normal(int(seconds * RATE)) * 3000).astype(np.int16)
    for t in np.arange(pause_every, seconds, pause_every):
        start = int(t * RATE)
        audio[start:start + RATE // 4] = 0
    return audio


def test_short_audio_is_one_chunk():
    audio = _speech_with_pauses(8)
    chunks = _gigaam_chunks(audio, RATE)
    assert len(chunks) == 1
    assert len(chunks[0]) == len(audio)


def test_long_audio_is_cut_in_pauses_within_limits():
    audio = _speech_with_pauses(25)
    chunks = _gigaam_chunks(audio, RATE)
    assert sum(len(c) for c in chunks) == len(audio)
    for chunk in chunks[:-1]:
        assert 4 * RATE <= len(chunk) <= 8 * RATE
        assert not chunk[-RATE // 20:].any()
    assert len(chunks[-1]) <= 8 * RATE


def test_earlier_chunks_do_not_change_as_recording_grows():
    audio = _speech_with_pauses(25)
    partial = _gigaam_chunks(audio[:15 * RATE], RATE)
    final = _gigaam_chunks(audio, RATE)
    for a, b in zip(partial[:-1], final):
        assert np.array_equal(a, b)


def test_very_long_audio_keeps_tail_and_stable_prefix():
    audio = _speech_with_pauses(64.1)
    partial_audio = audio[: int(60.5 * RATE)]
    partial = _gigaam_chunks(partial_audio, RATE)
    final = _gigaam_chunks(audio, RATE)

    assert np.array_equal(np.concatenate(final), audio)
    for chunk in final[:-1]:
        assert 4 * RATE <= len(chunk) <= 8 * RATE
        assert not chunk[-RATE // 20:].any()
    assert len(final[-1]) <= 8 * RATE
    assert np.array_equal(final[-1][-RATE // 2:], audio[-RATE // 2:])

    # Всё, что уже было распознано до остановки, не меняется при дописывании хвоста.
    for a, b in zip(partial[:-1], final):
        assert np.array_equal(a, b)


def test_long_recording_final_reuses_finished_chunks(monkeypatch):
    audio = _speech_with_pauses(64.1)
    partial_audio = audio[: int(60.5 * RATE)]
    cache = {}
    transcribed = []

    def fake_cached_text(model, model_name, samples, sample_rate, cancel=None):
        samples = np.ascontiguousarray(samples)
        key = (
            model_name,
            int(sample_rate),
            str(samples.dtype),
            hashlib.sha1(samples.tobytes()).hexdigest(),
        )
        text = cache.get(key)
        if text is not None:
            return text, True
        text = f"<{len(samples)}>"
        cache[key] = text
        transcribed.append(len(samples))
        return text, False

    monkeypatch.setattr(transcriber, "_gigaam_cached_text", fake_cached_text)

    transcriber._gigaam_chunked_text(object(), "v4_rnnt", partial_audio, RATE)
    transcribed.clear()

    final_chunks = _gigaam_chunks(audio, RATE)
    text = transcriber._gigaam_chunked_text(object(), "v4_rnnt", audio, RATE)

    # Итог пересчитывает только незавершённый хвостовой кусок (и его
    # дорезанную часть), а не всю длинную запись.
    assert 1 <= len(transcribed) <= 2
    assert len(final_chunks[-1]) in transcribed
    assert sum(transcribed) < 12 * RATE
    assert text == " ".join(f"<{len(chunk)}>" for chunk in final_chunks)


def test_gigaam_uses_stable_chunks_for_over_30s(monkeypatch):
    audio = _speech_with_pauses(35)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(audio.tobytes())

    called = {}

    def fake_chunked_text(model, model_name, samples, sample_rate, cancel=None):
        called["samples"] = len(samples)
        called["rate"] = sample_rate
        return "распознано"

    monkeypatch.setattr(transcriber, "gigaam_available", lambda: True)
    monkeypatch.setattr(transcriber, "_get_gigaam_model", lambda model_name: object())
    monkeypatch.setattr(transcriber, "_gigaam_chunked_text", fake_chunked_text)

    assert transcriber.transcribe_gigaam(buf.getvalue(), model_name="v4_rnnt") == "распознано"
    assert called == {"samples": len(audio), "rate": RATE}


def test_gigaam_short_audio_also_goes_through_vad_chunks(monkeypatch):
    audio = _speech_with_pauses(3)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(audio.tobytes())

    called = {}

    def fake_chunked_text(model, model_name, samples, sample_rate, cancel=None):
        called["samples"] = len(samples)
        called["rate"] = sample_rate
        return ""

    monkeypatch.setattr(transcriber, "gigaam_available", lambda: True)
    monkeypatch.setattr(transcriber, "_get_gigaam_model", lambda model_name: object())
    monkeypatch.setattr(transcriber, "_gigaam_chunked_text", fake_chunked_text)

    assert transcriber.transcribe_gigaam(buf.getvalue(), model_name="v4_rnnt") == ""
    assert called == {"samples": len(audio), "rate": RATE}


def test_gigaam_trimmed_skips_silence(monkeypatch):
    transcriber._gigaam_segment_cache.clear()
    transcribed = []

    class FakeModel:
        def transcribe(self, path):
            transcribed.append(path)
            return types.SimpleNamespace(text="Okay.")

    monkeypatch.setattr(transcriber, "_gigaam_vad_trim", lambda model, path: None)

    text, cached = transcriber._gigaam_cached_text(
        FakeModel(), "v4_rnnt", np.zeros(RATE, dtype=np.int16), RATE
    )
    assert text == ""
    assert cached is False
    assert transcribed == []


def test_gigaam_trimmed_uses_vad_result(monkeypatch):
    transcriber._gigaam_segment_cache.clear()
    writes = []

    class FakeTrimmed:
        def numpy(self):
            return np.zeros(1600, dtype=np.float32)

    class FakeModel:
        def transcribe(self, path):
            return types.SimpleNamespace(text="привет")

    fake_gigaam = types.ModuleType("gigaam")
    fake_preprocess = types.ModuleType("gigaam.preprocess")
    fake_preprocess.SAMPLE_RATE = 16000
    fake_soundfile = types.SimpleNamespace(
        write=lambda path, data, rate, subtype=None, format=None: writes.append(rate)
    )
    monkeypatch.setitem(sys.modules, "gigaam", fake_gigaam)
    monkeypatch.setitem(sys.modules, "gigaam.preprocess", fake_preprocess)
    monkeypatch.setitem(sys.modules, "soundfile", fake_soundfile)
    monkeypatch.setattr(
        transcriber, "_gigaam_vad_trim", lambda model, path: FakeTrimmed()
    )

    fd, path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        text, cached = transcriber._gigaam_cached_text(
            FakeModel(), "v4_rnnt", np.ones(RATE * 3, dtype=np.int16), RATE * 3
        )
    finally:
        os.unlink(path)
    assert text == "привет"
    assert cached is False
    assert writes == [RATE * 3, 16000]
