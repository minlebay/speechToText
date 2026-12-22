"""Запись с микрофона в Windows через PortAudio (WASAPI)."""
import io
import logging
import threading
import wave

from voice2text.winapi import microphones_state

log = logging.getLogger(__name__)


class WindowsRecorder:
    """Тот же интерфейс, что у recorder.Recorder, но звук копится в памяти."""

    SAMPLE_RATE = 48000
    SAMPLE_WIDTH = 2

    def __init__(self, channels=1, device=None):
        self.channels = channels
        self.device = device  # имя микрофона или None (системный по умолчанию)
        self._stream = None
        self._pcm = bytearray()
        self._lock = threading.Lock()
        self._devices_state = None

    def set_device(self, device):
        self.device = device
        log.info("Устройство записи: %s", device or "системное по умолчанию")

    def _refresh_devices(self, sd):
        """PortAudio запоминает список устройств при запуске. Перечитываем
        его, только если он изменился: это занимает заметное время."""
        state = microphones_state()
        if self._devices_state is not None and state != self._devices_state:
            sd._terminate()
            sd._initialize()
        self._devices_state = state

    def _candidates(self, sd):
        """[(номер устройства, доп. настройки)] в порядке предпочтения."""
        result = []
        for api in sd.query_hostapis():
            if api["name"] != "Windows WASAPI":
                continue
            index = api["default_input_device"]
            if self.device:
                index = next(
                    (i for i in api["devices"]
                     if sd.query_devices(i)["max_input_channels"] > 0
                     and sd.query_devices(i)["name"] == self.device),
                    index,
                )
            if index >= 0:
                # auto_convert: микрофон может работать на другой частоте, а
                # WASAPI без этого флага отказывается её пересчитывать.
                result.append((index, sd.WasapiSettings(auto_convert=True)))
        result.append((None, None))  # устройство по умолчанию через MME
        return result

    def _on_audio(self, indata, _frames, _time, status):
        if status:
            log.debug("Запись: %s", status)
        with self._lock:
            self._pcm += bytes(indata)

    def start(self):
        import sounddevice as sd

        self._refresh_devices(sd)
        with self._lock:
            self._pcm = bytearray()
        error = None
        for index, settings in self._candidates(sd):
            stream = None
            try:
                stream = sd.RawInputStream(
                    samplerate=self.SAMPLE_RATE, channels=self.channels, dtype="int16",
                    device=index, extra_settings=settings, callback=self._on_audio,
                )
                stream.start()
            except Exception as e:
                log.warning("Не удалось открыть микрофон %s: %s", index, e)
                error = e
                if stream is not None:
                    stream.close()
                continue
            self._stream = stream
            log.info("Начало записи: устройство %s", index if index is not None else "по умолчанию")
            return
        raise RuntimeError(
            "Не удалось начать запись. Проверьте, что микрофон подключён и доступ к нему разрешён: "
            f"Параметры → Конфиденциальность → Микрофон ({error})"
        )

    def stop(self):
        if self._stream is None:
            return b""
        stream, self._stream = self._stream, None
        try:
            stream.stop()
        except Exception as e:
            log.warning("Ошибка остановки записи: %s", e)
        finally:
            stream.close()
        data = self._wav()
        with self._lock:
            size, self._pcm = len(self._pcm), bytearray()
        if not data:
            log.warning("Нет записанных данных")
            return b""
        log.info("Записано %d байт (%.1f сек)", size, size / (self.SAMPLE_RATE * self.channels * self.SAMPLE_WIDTH))
        return data

    def _wav(self):
        with self._lock:
            pcm = bytes(self._pcm)
        if not pcm:
            return b""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(self.SAMPLE_WIDTH)
            wf.setframerate(self.SAMPLE_RATE)
            wf.writeframes(pcm)
        return buf.getvalue()

    def read_level_window(self, num_bytes=9600):
        with self._lock:
            return bytes(self._pcm[-num_bytes:])

    def read_pcm(self, offset=0):
        with self._lock:
            return bytes(self._pcm[offset:])

    def read_partial_wav(self):
        return self._wav()
