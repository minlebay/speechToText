import numpy as np

from voice2text.transcriber import _parakeet_chunks

RATE = 16000


def _speech_with_pauses(seconds, pause_every=7.0, seed=0):
    rng = np.random.default_rng(seed)
    audio = (rng.standard_normal(int(seconds * RATE)) * 3000).astype(np.int16)
    for t in np.arange(pause_every, seconds, pause_every):
        start = int(t * RATE)
        audio[start:start + RATE // 2] = 0
    return audio


def test_short_audio_is_one_chunk():
    audio = _speech_with_pauses(25)
    chunks = _parakeet_chunks(audio, RATE)
    assert len(chunks) == 1
    assert len(chunks[0]) == len(audio)


def test_long_audio_is_cut_in_pauses_within_limits():
    audio = _speech_with_pauses(130)
    chunks = _parakeet_chunks(audio, RATE)
    assert sum(len(c) for c in chunks) == len(audio)
    for chunk in chunks[:-1]:
        assert 20 * RATE <= len(chunk) <= 30 * RATE
        # Граница приходится на паузу: конец куска — тишина.
        assert not chunk[-RATE // 20:].any()
    assert len(chunks[-1]) <= 30 * RATE


def test_earlier_chunks_do_not_change_as_recording_grows():
    audio = _speech_with_pauses(130)
    partial = _parakeet_chunks(audio[: 95 * RATE], RATE)
    final = _parakeet_chunks(audio, RATE)
    for a, b in zip(partial[:-1], final):
        assert np.array_equal(a, b)
