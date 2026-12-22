"""Точка входа Windows-сборки (см. scripts/build_windows.py).

Voice2Text.exe --self-test отчёт.txt — проверить, что в сборку попало всё
нужное: загрузить каждый движок и записать результат в файл.
"""
import multiprocessing
import sys


def self_test(report_path):
    import importlib
    import traceback

    def imports(*names):
        return lambda: [importlib.import_module(name) for name in names]

    def silero_vad():
        import numpy as np
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        get_speech_timestamps(np.zeros(16000, dtype=np.float32), VadOptions())

    def gigaam_features():
        import torch
        from gigaam.preprocess import FeatureExtractor

        FeatureExtractor(16000, 64)(torch.zeros(1, 16000), torch.tensor([16000]))

    def selection():
        import comtypes.client

        from voice2text.winapi import uia_library

        comtypes.client.GetModule(uia_library())

    checks = {
        "whisper": imports("faster_whisper", "ctranslate2", "av", "tokenizers", "huggingface_hub"),
        "whisper: поиск речи": silero_vad,
        "gigaam": imports("gigaam", "torchaudio", "soundfile", "sentencepiece", "hydra"),
        "gigaam: признаки звука": gigaam_features,
        "parakeet": imports("onnx_asr", "onnxruntime"),
        "gemini": imports("google.genai"),
        "google_stt": imports("google.cloud.speech", "google.oauth2.service_account"),
        "deepgram": imports("websockets.sync.client"),
        "микрофон": imports("sounddevice", "pycaw.utils"),
        "выделенный текст": selection,
    }
    failed = 0
    with open(report_path, "w", encoding="utf-8") as report:
        for name, check in checks.items():
            try:
                check()
                report.write(f"OK      {name}\n")
            except Exception:
                failed += 1
                report.write(f"ОШИБКА  {name}\n{traceback.format_exc()}\n")
            report.flush()
    return 1 if failed else 0


def run():
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        from voice2text.winapi import ensure_output_streams

        ensure_output_streams()
        return self_test(sys.argv[2])

    from voice2text.app import main

    return main()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(run())
