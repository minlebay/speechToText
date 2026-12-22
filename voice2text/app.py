import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

from PyQt5.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QIcon, QPalette
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from voice2text import __version__
from voice2text.codegen import (
    CODE_PROVIDERS,
    PROVIDER_KEY_SECRETS,
    PROVIDER_LABELS,
    PROVIDER_MODELS,
    default_model,
    generate_code_from_audio,
    generate_code_from_text,
)
from voice2text.config import (
    get_api_key,
    get_deepgram_api_key,
    get_google_service_account,
    load_config,
    save_config,
    setup_logging,
)
from voice2text.desktop import KeySender, get_selected_text, is_wayland, set_clipboard
from voice2text.hotkeys import KGlobalAccelHotkeys, WindowsHotkeys, hotkey_to_qt
from voice2text.icons import make_tray_icon
from voice2text.models import (
    LOCAL_ENGINES,
    MODEL_SIZES,
    PARAKEET_MODEL,
    DownloadCancelled,
)
from voice2text.models import download as download_model
from voice2text.models import is_downloaded as model_is_downloaded
from voice2text.overlay import OverlayWindow, compute_level
from voice2text.secrets import (
    ANTHROPIC_API_KEY,
    DEEPGRAM_API_KEY,
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    GOOGLE_SERVICE_ACCOUNT,
    OPENAI_API_KEY,
    delete_secret,
    get_secret,
    has_secret,
    set_secret,
)
from voice2text.winapi import IS_WINDOWS, is_microphone_muted, list_microphones, prepare_process

log = logging.getLogger(__name__)
from voice2text.recorder import SAMPLE_RATE, create_recorder
from voice2text.updater import (
    check_for_update,
    download_update,
    install_update,
    updates_cache_dir,
)


def _shorten(text, limit=180):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _format_size(size):
    size = max(0, int(size or 0))
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


def _list_audio_sources():
    """Микрофоны: [(описание, имя для настройки audio_device)]."""
    if IS_WINDOWS:
        return [(name, name) for name in list_microphones()]
    return _list_pulse_sources()


def _list_pulse_sources():
    """Returns [(description, pactl_source_name)] excluding monitor sources."""
    # Try JSON format (PulseAudio 15+ / PipeWire)
    try:
        r = subprocess.run(
            ["pactl", "--format=json", "list", "sources"],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            return [
                (s.get("description", s["name"]), s["name"])
                for s in json.loads(r.stdout)
                if not s.get("name", "").endswith(".monitor")
            ]
    except Exception:
        pass
    # Fallback: text parsing
    try:
        r = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            result, name, desc = [], None, None
            for line in r.stdout.splitlines():
                line = line.strip()
                if line.startswith("Name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.startswith("Description:"):
                    desc = line.split(":", 1)[1].strip()
                    if name and not name.endswith(".monitor"):
                        result.append((desc, name))
                    name = desc = None
            return result
    except Exception:
        pass
    return []
from voice2text.deepgram_stream import DeepgramStream, is_flux
from voice2text.transcriber import (
    GIGAAM_MODELS,
    TranscriptionCancelled,
    gigaam_available,
    parakeet_available,
    preload_model,
    transcribe,
    unload_gigaam_model,
    unload_parakeet_model,
    unload_whisper_model,
)


def _is_source_muted(source_name=None):
    if IS_WINDOWS:
        return is_microphone_muted(source_name)
    target = source_name or "@DEFAULT_SOURCE@"
    try:
        r = subprocess.run(
            ["pactl", "get-source-mute", target],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            return "yes" in r.stdout.lower()
    except Exception:
        pass
    return False


_OVERLAY_POSITIONS = [
    ("center", "По центру экрана"),
    ("top_left", "Верхний левый угол"),
    ("top_center", "По центру сверху"),
    ("top_right", "Верхний правый угол"),
    ("middle_left", "По центру слева"),
    ("middle_right", "По центру справа"),
    ("bottom_left", "Нижний левый угол"),
    ("bottom_center", "По центру снизу"),
    ("bottom_right", "Нижний правый угол"),
]

_OVERLAY_THEMES = [
    ("dark", "Тёмная"),
    ("light", "Светлая"),
]

_OVERLAY_SHAPES = [
    ("circle", "Круг"),
    ("capsule", "Капсула"),
    ("capsule_glass", "Капсула (полупрозрачная)" if IS_WINDOWS else "Капсула (стекло KWin)"),
]

_TRAY_MONO_VARIANTS = [
    ("auto", "Авто (по цвету панели)"),
    ("light", "Светлая (для тёмных панелей)"),
    ("dark", "Тёмная (для светлых панелей)"),
]

_DEEPGRAM_LANGUAGE_MODES = {
    "flux-general-en": [
        ("en", "Только английский (модель только английская)"),
    ],
    "flux-general-multi": [
        ("auto", "Автоопределение"),
        ("ru", "Только русский"),
        ("en", "Только английский"),
        ("de", "Только немецкий"),
        ("es", "Только испанский"),
        ("fr", "Только французский"),
        ("hi", "Только хинди"),
        ("pt", "Только португальский"),
        ("ja", "Только японский"),
        ("it", "Только итальянский"),
        ("nl", "Только нидерландский"),
    ],
    "nova-3": [
        ("auto", "Автоопределение"),
        ("ru", "Только русский"),
        ("en", "Только английский"),
        ("sr", "Только сербский"),
        ("de", "Только немецкий"),
    ],
}


FINAL_TEXT_HOLD_MS = 800  # сколько показывать итоговый текст в оверлее после вставки
UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000  # периодическая проверка обновлений


def _backend_api_key(backend):
    if backend == "gemini":
        return get_api_key()
    if backend == "deepgram":
        return get_deepgram_api_key()
    return ""


def _code_api_key(provider):
    name = PROVIDER_KEY_SECRETS.get(provider)
    return get_secret(name) if name else ""


class SignalBridge(QObject):
    toggle_recording = pyqtSignal()
    toggle_code_recording = pyqtSignal()
    transcription_ready = pyqtSignal(str)
    partial_transcription_ready = pyqtSignal(str)
    error = pyqtSignal(str)


class UpdateBridge(QObject):
    check_finished = pyqtSignal(object)
    check_failed = pyqtSignal(str)
    download_progress = pyqtSignal(int, int)
    installing = pyqtSignal()
    installed = pyqtSignal()
    failed = pyqtSignal(str)


class DeviceMonitor(QObject):
    device_connected = pyqtSignal(str)
    device_disconnected = pyqtSignal(str)
    mute_changed = pyqtSignal(bool)

    def __init__(self, parent=None, device=None):
        super().__init__(parent)
        self._running = False
        self._device_lock = threading.Lock()
        self._device = device

    def start(self):
        self._running = True
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def stop(self):
        self._running = False

    def set_device(self, device):
        with self._device_lock:
            self._device = device

    def _current_device(self):
        with self._device_lock:
            return self._device

    @staticmethod
    def _input_device_names():
        return {name for _, name in _list_audio_sources()}

    def _run(self):
        prev = self._input_device_names()
        prev_mute = _is_source_muted(self._current_device())
        self.mute_changed.emit(prev_mute)
        while self._running:
            time.sleep(2)
            curr = self._input_device_names()
            for name in curr - prev:
                self.device_connected.emit(name)
            for name in prev - curr:
                self.device_disconnected.emit(name)
            prev = curr

            curr_mute = _is_source_muted(self._current_device())
            if curr_mute != prev_mute:
                self.mute_changed.emit(curr_mute)
                prev_mute = curr_mute



class ModelDownloadBridge(QObject):
    progress = pyqtSignal(str, str, object, object)  # движок, модель, байт скачано, всего (0 — неизвестно)
    finished = pyqtSignal(str, str, str)  # движок, модель, ошибка ("" — успех)


class ModelDownloader:
    """Одна фоновая загрузка локальной модели за раз. Живёт дольше окна
    настроек: если окно закрыть, загрузка продолжится и будет видна
    при следующем открытии."""

    def __init__(self):
        self.bridge = ModelDownloadBridge()
        self.active = None  # (движок, модель)
        self.last_progress = (0, 0)
        self._cancel = None

    def start(self, engine, model):
        if self.active is not None:
            return False
        self.active = (engine, model)
        self.last_progress = (0, 0)
        self._cancel = threading.Event()
        cancel = self._cancel
        last_percent = [-1]

        def on_progress(done, total):
            percent = int(done * 100 / total) if total else -1
            if percent != last_percent[0] or done == 0:
                last_percent[0] = percent
                self.last_progress = (done, total)
                self.bridge.progress.emit(engine, model, done, total)

        def worker():
            error = ""
            try:
                download_model(engine, model, progress=on_progress, cancel=cancel)
            except DownloadCancelled:
                error = "Скачивание отменено"
            except Exception as e:
                log.error("Не удалось скачать модель %s/%s: %s", engine, model, e)
                error = f"Не удалось скачать: {e}"
            self.active = None
            self.bridge.finished.emit(engine, model, error)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def cancel(self):
        if self._cancel is not None:
            self._cancel.set()


_model_downloader = None


def model_downloader():
    global _model_downloader
    if _model_downloader is None:
        _model_downloader = ModelDownloader()
    return _model_downloader


def _format_mb(n):
    return f"{n / (1024 * 1024):.0f} МБ"


class SettingsDialog(QDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Voice2Text — Настройки")
        self.config = dict(config)

        layout = QVBoxLayout(self)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        def add_page(title):
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidget(page)
            self.tabs.addTab(scroll, title)
            return page_layout

        main_page = add_page("Распознавание")
        look_page = add_page("Внешний вид")
        keys_page = add_page("API-ключи")

        # --- Запись и вывод ---
        control_group = QGroupBox("Запись и вывод")
        control_form = QFormLayout(control_group)

        self.hotkey_edit = QLineEdit(config["hotkey"])
        control_form.addRow("Горячая клавиша:", self.hotkey_edit)

        self.code_hotkey_edit = QLineEdit(config.get("code_hotkey", "<ctrl>+<alt>+c"))
        control_form.addRow("Горячая клавиша (режим кода):", self.code_hotkey_edit)

        self.output_combo = QComboBox()
        self.output_combo.addItems(["paste", "clipboard"])
        self.output_combo.setCurrentText(config["output_mode"])
        control_form.addRow("Режим вывода:", self.output_combo)

        self.hide_notifications_checkbox = QCheckBox(
            "Не показывать уведомления Windows" if IS_WINDOWS else "Не показывать уведомления KDE"
        )
        self.hide_notifications_checkbox.setToolTip(
            "Скрывает всплывающие уведомления о начале записи и готовом тексте.\n"
            "Предупреждения и ошибки всё равно показываются."
        )
        self.hide_notifications_checkbox.setChecked(config.get("hide_notifications", False))
        control_form.addRow(self.hide_notifications_checkbox)

        self.device_combo = QComboBox()
        self.device_combo.addItem("По умолчанию (системное)", None)
        for desc, name in _list_audio_sources():
            self.device_combo.addItem(desc, name)
        current_device = config.get("audio_device")
        if current_device:
            idx = self.device_combo.findData(current_device)
            self.device_combo.setCurrentIndex(idx if idx >= 0 else 0)
        control_form.addRow("Устройство записи:", self.device_combo)

        main_page.addWidget(control_group)

        # --- Распознавание ---
        speech_group = QGroupBox("Распознавание")
        speech_form = QFormLayout(speech_group)
        self._speech_form = speech_form

        self.backend_combo = QComboBox()
        self.backend_combo.addItems(["whisper", "gigaam", "parakeet", "gemini", "google_stt", "deepgram"])
        self.backend_combo.setCurrentText(config.get("backend", "whisper"))
        speech_form.addRow("Движок:", self.backend_combo)

        self.language_edit = QLineEdit(config["language"])
        self.language_edit.setToolTip(
            "Основной язык для Whisper, Gemini и Google STT.\n"
            "Deepgram это поле не использует — там язык выбирается в настройке «Язык Deepgram».\n"
            "GigaAM распознаёт только русский и это поле тоже не использует.\n"
            "Parakeet определяет язык сам (25 европейских, включая русский)."
        )
        speech_form.addRow("Язык:", self.language_edit)

        self.whisper_model_combo = QComboBox()
        self.whisper_model_combo.addItems(["tiny", "base", "small", "medium", "large-v3"])
        self.whisper_model_combo.setCurrentText(config.get("whisper_model", "base"))
        speech_form.addRow("Whisper модель:", self.whisper_model_combo)

        self.gigaam_model_combo = QComboBox()
        self.gigaam_model_combo.addItems(list(GIGAAM_MODELS))
        self.gigaam_model_combo.setToolTip(
            "GigaAM от Сбера — локально, офлайн, только русский язык.\n"
            "v4_rnnt — точнее, с пунктуацией и заглавными буквами.\n"
            "v4_ctc — чуть быстрее, тоже с пунктуацией.\n"
            "При первом запуске модель (~0,5 ГБ) скачивается в ~/.cache/gigaam."
        )
        self.gigaam_model_combo.setCurrentText(config.get("gigaam_model", "v4_rnnt"))
        speech_form.addRow("GigaAM модель:", self.gigaam_model_combo)

        self.parakeet_model_label = QLabel(f"Parakeet {PARAKEET_MODEL.upper()} (int8)")
        self.parakeet_model_label.setToolTip(
            "NVIDIA Parakeet TDT 0.6B v3 — локально, офлайн, через ONNX Runtime.\n"
            "Многоязычная: 25 европейских языков, включая русский и английский;\n"
            "язык определяет сама, с пунктуацией и заглавными буквами.\n"
            "Модель (~0,67 ГБ) скачивается в ~/.cache/voice2text."
        )
        speech_form.addRow("Parakeet модель:", self.parakeet_model_label)

        # Статус и скачивание локальной модели (Whisper / GigaAM / Parakeet).
        self.model_row = QWidget()
        model_row_layout = QHBoxLayout(self.model_row)
        model_row_layout.setContentsMargins(0, 0, 0, 0)
        self.model_status_label = QLabel()
        self.model_progress = QProgressBar()
        self.model_progress.setVisible(False)
        self.model_download_button = QPushButton("Скачать")
        self.model_download_button.setToolTip(
            "Скачать модель заранее, чтобы первое распознавание не ждало загрузки."
        )
        self.model_download_button.clicked.connect(self._on_model_download_clicked)
        model_row_layout.addWidget(self.model_status_label, 1)
        model_row_layout.addWidget(self.model_progress, 1)
        model_row_layout.addWidget(self.model_download_button)
        speech_form.addRow("Локальная модель:", self.model_row)

        self._downloader = model_downloader()
        self._downloader.bridge.progress.connect(self._on_model_download_progress)
        self._downloader.bridge.finished.connect(self._on_model_download_finished)
        self.whisper_model_combo.currentTextChanged.connect(self._refresh_model_status)
        self.gigaam_model_combo.currentTextChanged.connect(self._refresh_model_status)

        self.gemini_model_combo = QComboBox()
        self.gemini_model_combo.addItems([
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-2.0-flash-lite",
            "gemini-1.5-flash",
            "gemini-1.5-pro",
        ])
        self.gemini_model_combo.setCurrentText(config.get("gemini_model", "gemini-3.8-flash"))
        speech_form.addRow("Gemini модель:", self.gemini_model_combo)

        self.deepgram_model_combo = QComboBox()
        self.deepgram_model_combo.addItems([
            "flux-general-multi",
            "flux-general-en",
            "nova-3",
        ])
        self.deepgram_model_combo.setToolTip(
            "flux-general-multi — потоковое распознавание во время записи, итог сразу после остановки.\n"
            "flux-general-en — то же, но строго английский язык.\n"
            "nova-3 — запись целиком отправляется после остановки."
        )
        self.deepgram_model_combo.setCurrentText(config.get("deepgram_model", "flux-general-multi"))
        speech_form.addRow("Deepgram модель:", self.deepgram_model_combo)

        self.deepgram_language_combo = QComboBox()
        self.deepgram_language_combo.setToolTip(
            "Список зависит от выбранной модели.\n"
            "«Только …» — язык фиксируется, другие языки не распознаются.\n"
            "«Автоопределение» — Deepgram сам определяет язык по речи."
        )
        speech_form.addRow("Язык Deepgram:", self.deepgram_language_combo)
        self._deepgram_language_mode = config.get("deepgram_language_mode", "auto")
        self.deepgram_model_combo.currentTextChanged.connect(self._update_deepgram_languages)
        self._update_deepgram_languages()

        self.sanitize_checkbox = QCheckBox("Очищать текст от слов-паразитов")
        self.sanitize_checkbox.setChecked(config.get("sanitize_fillers", False))
        speech_form.addRow(self.sanitize_checkbox)

        main_page.addWidget(speech_group)

        # Показываем только настройки выбранного движка.
        self._model_rows = {
            "whisper": (self.whisper_model_combo,),
            "gigaam": (self.gigaam_model_combo,),
            "parakeet": (self.parakeet_model_label,),
            "gemini": (self.gemini_model_combo,),
            "deepgram": (self.deepgram_model_combo, self.deepgram_language_combo),
        }
        self.backend_combo.currentTextChanged.connect(self._update_backend_fields)
        self._update_backend_fields(self.backend_combo.currentText())

        # --- Режим кода ---
        code_group = QGroupBox("Режим кода")
        code_form = QFormLayout(code_group)

        self.code_provider_combo = QComboBox()
        for provider in CODE_PROVIDERS:
            self.code_provider_combo.addItem(PROVIDER_LABELS.get(provider, provider), provider)
        current_provider = config.get("code_provider", "gemini")
        provider_idx = self.code_provider_combo.findData(current_provider)
        self.code_provider_combo.setCurrentIndex(provider_idx if provider_idx >= 0 else 0)
        self.code_provider_combo.setToolTip(
            "Gemini обрабатывает аудио напрямую, остальные провайдеры получают "
            "уже распознанный текст инструкции."
        )
        code_form.addRow("AI-провайдер:", self.code_provider_combo)

        self.code_model_combo = QComboBox()
        self.code_model_combo.setEditable(True)
        self.code_model_combo.setInsertPolicy(QComboBox.NoInsert)
        self.code_model_combo.setToolTip(
            "Список подсказывает популярные модели; можно ввести любое имя вручную."
        )
        code_form.addRow("Модель:", self.code_model_combo)

        self.code_key_status = QLabel()
        code_form.addRow("API-ключ:", self.code_key_status)

        code_hint = QLabel(
            "Gemini получает аудио напрямую. Для OpenAI, Anthropic и DeepSeek "
            "инструкция сначала распознаётся текущим движком, затем текст уходит "
            "выбранной модели."
        )
        code_hint.setWordWrap(True)
        code_form.addRow(code_hint)

        self._code_models = {current_provider: config.get("code_model", "")}
        self._current_code_provider = current_provider
        self._populate_code_models(current_provider, config.get("code_model", ""))
        self._update_code_key_status(current_provider)
        self.code_provider_combo.currentIndexChanged.connect(self._on_code_provider_changed)

        main_page.addWidget(code_group)

        # --- Оверлей ---
        overlay_group = QGroupBox("Оверлей")
        overlay_form = QFormLayout(overlay_group)

        self.overlay_checkbox = QCheckBox("Показывать оверлей во время записи")
        self.overlay_checkbox.setChecked(config.get("show_overlay", False))
        overlay_form.addRow(self.overlay_checkbox)

        self.realtime_checkbox = QCheckBox("Показывать распознанный текст в реальном времени")
        self.realtime_checkbox.setChecked(config.get("realtime_transcription", False))
        overlay_form.addRow(self.realtime_checkbox)

        self.overlay_position_combo = QComboBox()
        for value, label in _OVERLAY_POSITIONS:
            self.overlay_position_combo.addItem(label, value)
        current_position = config.get("overlay_position", "center")
        idx = self.overlay_position_combo.findData(current_position)
        self.overlay_position_combo.setCurrentIndex(idx if idx >= 0 else 0)
        overlay_form.addRow("Положение:", self.overlay_position_combo)

        self.overlay_theme_combo = QComboBox()
        for value, label in _OVERLAY_THEMES:
            self.overlay_theme_combo.addItem(label, value)
        current_theme = config.get("overlay_theme", "dark")
        idx = self.overlay_theme_combo.findData(current_theme)
        self.overlay_theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        overlay_form.addRow("Тема:", self.overlay_theme_combo)

        self.overlay_shape_combo = QComboBox()
        for value, label in _OVERLAY_SHAPES:
            self.overlay_shape_combo.addItem(label, value)
        current_shape = config.get("overlay_shape", "circle")
        idx = self.overlay_shape_combo.findData(current_shape)
        self.overlay_shape_combo.setCurrentIndex(idx if idx >= 0 else 0)
        overlay_form.addRow("Форма:", self.overlay_shape_combo)

        glass_opacity_row = QHBoxLayout()
        self.glass_opacity_slider = QSlider(Qt.Horizontal)
        self.glass_opacity_slider.setRange(0, 100)
        self.glass_opacity_slider.setValue(config.get("overlay_glass_opacity", 30))
        self.glass_opacity_label = QLabel(f"{self.glass_opacity_slider.value()}%")
        self.glass_opacity_label.setMinimumWidth(36)
        self.glass_opacity_slider.valueChanged.connect(
            lambda v: self.glass_opacity_label.setText(f"{v}%")
        )
        glass_opacity_row.addWidget(self.glass_opacity_slider)
        glass_opacity_row.addWidget(self.glass_opacity_label)
        overlay_form.addRow("Прозрачность стекла:", glass_opacity_row)

        self.overlay_checkbox.toggled.connect(self._update_realtime_availability)
        self.overlay_checkbox.toggled.connect(self.overlay_position_combo.setEnabled)
        self.overlay_checkbox.toggled.connect(self.overlay_theme_combo.setEnabled)
        self.overlay_checkbox.toggled.connect(self.overlay_shape_combo.setEnabled)
        self.overlay_checkbox.toggled.connect(self.glass_opacity_slider.setEnabled)
        self.overlay_position_combo.setEnabled(self.overlay_checkbox.isChecked())
        self.overlay_theme_combo.setEnabled(self.overlay_checkbox.isChecked())
        self.overlay_shape_combo.setEnabled(self.overlay_checkbox.isChecked())
        self.glass_opacity_slider.setEnabled(self.overlay_checkbox.isChecked())
        self._update_realtime_availability(self.overlay_checkbox.isChecked())

        look_page.addWidget(overlay_group)

        # --- Иконка в трее ---
        tray_group = QGroupBox("Иконка в трее")
        tray_form = QFormLayout(tray_group)

        self.tray_mono_checkbox = QCheckBox("Монохромная иконка")
        self.tray_mono_checkbox.setChecked(config.get("tray_icon_monochrome", False))
        tray_form.addRow(self.tray_mono_checkbox)

        self.tray_mono_variant_combo = QComboBox()
        for value, label in _TRAY_MONO_VARIANTS:
            self.tray_mono_variant_combo.addItem(label, value)
        current_mono_variant = config.get("tray_icon_mono_variant", "light")
        idx = self.tray_mono_variant_combo.findData(current_mono_variant)
        self.tray_mono_variant_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.tray_mono_variant_combo.setEnabled(self.tray_mono_checkbox.isChecked())
        self.tray_mono_checkbox.toggled.connect(self.tray_mono_variant_combo.setEnabled)
        tray_form.addRow("Цвет иконки:", self.tray_mono_variant_combo)

        look_page.addWidget(tray_group)
        keys_page.addWidget(self._build_secrets_group())

        for page in (main_page, look_page, keys_page):
            page.addStretch(1)

        buttons = QHBoxLayout()
        version_label = QLabel(f"v{__version__}")
        version_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        buttons.addWidget(version_label)
        buttons.addStretch(1)
        save_btn = QPushButton("Сохранить")
        cancel_btn = QPushButton("Отмена")
        save_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(save_btn)
        buttons.addWidget(cancel_btn)
        layout.addLayout(buttons)

        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            max_height = int(available.height() * 0.85)
            self.setMaximumHeight(max_height)
            hint = self.sizeHint()
            self.resize(
                min(max(hint.width(), 600), int(available.width() * 0.9)),
                min(hint.height(), max_height),
            )

    def _build_secrets_group(self):
        group = QGroupBox("API-ключи")
        layout = QVBoxLayout(group)

        storage = (
            "Ключи хранятся в профиле Windows, зашифрованные для вашей учётной записи, "
            if IS_WINDOWS
            else "Ключи хранятся в KDE Wallet (или Secret Service, если KWallet недоступен) "
        )
        note = QLabel(
            storage
            + "и никогда не записываются в config.json или переменные окружения. "
            "Сохранённые значения не показываются: пустое поле означает «оставить как было»."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        self._secret_statuses = {}
        self._secret_edits = {}
        form = QFormLayout()
        form.addRow(*self._secret_row(
            GEMINI_API_KEY, "Gemini API ключ:", "Вставьте новый ключ, чтобы сохранить",
        ))
        form.addRow(*self._secret_row(
            OPENAI_API_KEY, "OpenAI API ключ:", "Вставьте новый ключ, чтобы сохранить",
        ))
        form.addRow(*self._secret_row(
            ANTHROPIC_API_KEY, "Anthropic API ключ:", "Вставьте новый ключ, чтобы сохранить",
        ))
        form.addRow(*self._secret_row(
            DEEPSEEK_API_KEY, "DeepSeek API ключ:", "Вставьте новый ключ, чтобы сохранить",
        ))
        form.addRow(*self._secret_row(
            DEEPGRAM_API_KEY, "Deepgram API ключ:", "Вставьте новый ключ, чтобы сохранить",
        ))
        form.addRow(*self._secret_row(
            GOOGLE_SERVICE_ACCOUNT, "Google сервисный аккаунт:", "Путь к JSON-файлу сервисного аккаунта",
            secret=False, browse=True,
        ))
        layout.addLayout(form)
        return group

    def _secret_row(self, name, label, placeholder, secret=True, browse=False):
        row = QWidget()
        vertical = QVBoxLayout(row)
        vertical.setContentsMargins(0, 0, 0, 0)
        vertical.setSpacing(2)

        horizontal = QHBoxLayout()
        horizontal.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit()
        edit.setPlaceholderText(placeholder)
        if secret:
            edit.setEchoMode(QLineEdit.Password)
        horizontal.addWidget(edit, 1)

        if browse:
            browse_btn = QPushButton("Файл…")
            browse_btn.clicked.connect(lambda: self._choose_service_account(edit))
            horizontal.addWidget(browse_btn)

        status = QLabel()
        delete_btn = QPushButton("Удалить")
        delete_btn.clicked.connect(lambda: self._delete_secret(name, edit, status))
        horizontal.addWidget(delete_btn)

        vertical.addLayout(horizontal)
        vertical.addWidget(status)
        self._refresh_secret_status(name, status)
        self._secret_statuses[name] = status
        self._secret_edits[name] = edit
        return label, row

    def _refresh_secret_status(self, name, status):
        status.setText("Сохранён" if has_secret(name) else "Не задан")

    def _choose_service_account(self, edit):
        path, _ = QFileDialog.getOpenFileName(
            self, "JSON сервисного аккаунта Google", "", "JSON (*.json);;Все файлы (*)",
        )
        if path:
            edit.setText(path)

    def _delete_secret(self, name, edit, status):
        answer = QMessageBox.question(
            self,
            "Voice2Text",
            "Удалить сохранённый ключ из хранилища секретов?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            delete_secret(name)
        except Exception as e:
            QMessageBox.critical(self, "Voice2Text", f"Не удалось удалить ключ: {e}")
            return
        edit.clear()
        status.setText("Не задан")

    def _save_secrets(self):
        for name, edit in self._secret_edits.items():
            if name == GOOGLE_SERVICE_ACCOUNT:
                continue
            value = edit.text().strip()
            if value:
                set_secret(name, value)
                edit.clear()
                self._secret_statuses[name].setText("Сохранён")

        google_edit = self._secret_edits[GOOGLE_SERVICE_ACCOUNT]
        path = google_edit.text().strip()
        if path:
            with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
                raw = f.read()
            try:
                json.loads(raw)
            except json.JSONDecodeError as e:
                raise ValueError(f"файл не похож на JSON сервисного аккаунта: {e}") from e
            set_secret(GOOGLE_SERVICE_ACCOUNT, raw)
            google_edit.clear()
            self._secret_statuses[GOOGLE_SERVICE_ACCOUNT].setText("Сохранён")

    def accept(self):
        try:
            self._save_secrets()
        except Exception as e:
            QMessageBox.critical(
                self, "Voice2Text", f"Не удалось сохранить ключ в хранилище секретов:\n{e}",
            )
            return
        super().accept()

    def _update_deepgram_languages(self, *_):
        previous = self.deepgram_language_combo.currentData() or self._deepgram_language_mode
        model = self.deepgram_model_combo.currentText()
        modes = _DEEPGRAM_LANGUAGE_MODES.get(model, _DEEPGRAM_LANGUAGE_MODES["nova-3"])
        self.deepgram_language_combo.blockSignals(True)
        self.deepgram_language_combo.clear()
        for value, label in modes:
            self.deepgram_language_combo.addItem(label, value)
        idx = self.deepgram_language_combo.findData(previous)
        if idx < 0:
            idx = self.deepgram_language_combo.findData("auto")
        self.deepgram_language_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.deepgram_language_combo.blockSignals(False)
        self._deepgram_language_mode = self.deepgram_language_combo.currentData()

    @staticmethod
    def _set_form_row_visible(form, field, visible):
        field.setVisible(visible)
        label = form.labelForField(field)
        if label is not None:
            label.setVisible(visible)

    def _update_backend_fields(self, backend):
        for name, fields in self._model_rows.items():
            for field in fields:
                self._set_form_row_visible(self._speech_form, field, name == backend)
        self._set_form_row_visible(
            self._speech_form, self.language_edit, backend not in ("deepgram", "gigaam", "parakeet")
        )
        self._set_form_row_visible(self._speech_form, self.sanitize_checkbox, backend == "gemini")
        self._set_form_row_visible(self._speech_form, self.model_row, backend in LOCAL_ENGINES)
        self._refresh_model_status()

    def _selected_local_model(self):
        backend = self.backend_combo.currentText()
        if backend == "whisper":
            return backend, self.whisper_model_combo.currentText()
        if backend == "gigaam":
            return backend, self.gigaam_model_combo.currentText()
        if backend == "parakeet":
            return backend, PARAKEET_MODEL
        return None

    def _refresh_model_status(self, *_):
        selected = self._selected_local_model()
        if selected is None:
            return
        active = self._downloader.active
        if active == selected:
            done, total = self._downloader.last_progress
            self._show_model_progress(done, total)
            self.model_download_button.setText("Отменить")
            self.model_download_button.setEnabled(True)
            # Загрузку Whisper (через Hugging Face) прервать на ходу нельзя.
            self.model_download_button.setVisible(selected[0] != "whisper")
            return
        self.model_progress.setVisible(False)
        self.model_status_label.setVisible(True)
        self.model_download_button.setText("Скачать")
        try:
            downloaded = model_is_downloaded(*selected)
        except Exception as e:
            log.warning("Не удалось проверить модель %s/%s: %s", *selected, e)
            downloaded = False
        if downloaded:
            self.model_status_label.setText("Скачана")
            self.model_download_button.setVisible(False)
            return
        size = MODEL_SIZES.get(selected)
        self.model_status_label.setText(f"Не скачана ({size})" if size else "Не скачана")
        self.model_download_button.setVisible(True)
        if active is not None:
            self.model_download_button.setEnabled(False)
            self.model_download_button.setToolTip(
                f"Сейчас скачивается {active[0]} {active[1]} — дождитесь окончания."
            )
        else:
            self.model_download_button.setEnabled(True)
            self.model_download_button.setToolTip(
                "Скачать модель заранее, чтобы первое распознавание не ждало загрузки."
            )

    def _show_model_progress(self, done, total):
        self.model_status_label.setVisible(False)
        self.model_progress.setVisible(True)
        if total:
            self.model_progress.setRange(0, 1000)
            self.model_progress.setValue(int(done * 1000 / total))
            self.model_progress.setFormat(f"{_format_mb(done)} из {_format_mb(total)}")
        else:
            self.model_progress.setRange(0, 0)  # «идёт», объём неизвестен
            self.model_progress.setFormat("Скачивание…")

    def _on_model_download_clicked(self):
        selected = self._selected_local_model()
        if selected is None:
            return
        if self._downloader.active == selected:
            self._downloader.cancel()
            self.model_download_button.setEnabled(False)
            return
        if self._downloader.start(*selected):
            self._refresh_model_status()

    def _on_model_download_progress(self, engine, model, done, total):
        if self._selected_local_model() == (engine, model):
            self._show_model_progress(done, total)

    def _on_model_download_finished(self, engine, model, error):
        self._refresh_model_status()
        if error and self._selected_local_model() == (engine, model):
            self.model_status_label.setText(error)
            self.model_status_label.setToolTip(error)

    def done(self, result):
        # Загрузка может пережить окно — отцепляемся от её сигналов.
        try:
            self._downloader.bridge.progress.disconnect(self._on_model_download_progress)
            self._downloader.bridge.finished.disconnect(self._on_model_download_finished)
        except TypeError:
            pass
        super().done(result)

    def _update_realtime_availability(self, overlay_enabled):
        self.realtime_checkbox.setEnabled(overlay_enabled)

    def _populate_code_models(self, provider, model):
        self.code_model_combo.blockSignals(True)
        self.code_model_combo.clear()
        self.code_model_combo.addItems(PROVIDER_MODELS.get(provider, []))
        self.code_model_combo.setCurrentText(model or default_model(provider))
        self.code_model_combo.blockSignals(False)

    def _on_code_provider_changed(self):
        provider = self.code_provider_combo.currentData() or "gemini"
        previous = self._current_code_provider
        if previous:
            self._code_models[previous] = self.code_model_combo.currentText().strip()
        model = self._code_models.get(provider) or default_model(provider)
        self._populate_code_models(provider, model)
        self._current_code_provider = provider
        self._update_code_key_status(provider)

    def _update_code_key_status(self, provider):
        name = PROVIDER_KEY_SECRETS.get(provider)
        if not name:
            self.code_key_status.setText("—")
            return
        self.code_key_status.setText(
            "Сохранён" if has_secret(name) else "Не задан — вкладка «API-ключи»"
        )

    def get_config(self):
        return {
            "hotkey": self.hotkey_edit.text(),
            "code_hotkey": self.code_hotkey_edit.text(),
            "code_provider": self.code_provider_combo.currentData() or "gemini",
            "code_model": (
                self.code_model_combo.currentText().strip()
                or default_model(self.code_provider_combo.currentData() or "gemini")
            ),
            "output_mode": self.output_combo.currentText(),
            "language": self.language_edit.text(),
            "backend": self.backend_combo.currentText(),
            "whisper_model": self.whisper_model_combo.currentText(),
            "gigaam_model": self.gigaam_model_combo.currentText(),
            "gemini_model": self.gemini_model_combo.currentText(),
            "deepgram_model": self.deepgram_model_combo.currentText(),
            "deepgram_language_mode": self.deepgram_language_combo.currentData(),
            "audio_device": self.device_combo.currentData(),
            "sanitize_fillers": self.sanitize_checkbox.isChecked(),
            "show_overlay": self.overlay_checkbox.isChecked(),
            "realtime_transcription": self.overlay_checkbox.isChecked() and self.realtime_checkbox.isChecked(),
            "hide_notifications": self.hide_notifications_checkbox.isChecked(),
            "overlay_position": self.overlay_position_combo.currentData(),
            "overlay_theme": self.overlay_theme_combo.currentData(),
            "overlay_shape": self.overlay_shape_combo.currentData(),
            "overlay_glass_opacity": self.glass_opacity_slider.value(),
            "tray_icon_monochrome": self.tray_mono_checkbox.isChecked(),
            "tray_icon_mono_variant": self.tray_mono_variant_combo.currentData(),
        }


class App:
    def __init__(self, qt_app):
        self.qt_app = qt_app
        self.config = load_config()
        self.state = "idle"
        log.info("Инициализация приложения, конфиг: %s", self.config)
        self.recorder = create_recorder(device=self.config.get("audio_device"))
        self.signals = SignalBridge()
        self._mic_muted = False
        self._code_mode = False
        self._code_selection = ""
        self._google_credentials = None
        self.device_monitor = DeviceMonitor(device=self.config.get("audio_device"))
        self.keys = KeySender()
        self._kglobalaccel = None
        self._windows_hotkeys = None
        if IS_WINDOWS:
            self._windows_hotkeys = WindowsHotkeys()
            self._windows_hotkeys.activated.connect(self._on_global_shortcut)
        if is_wayland():
            if KGlobalAccelHotkeys.is_available():
                self._kglobalaccel = KGlobalAccelHotkeys()
                self._kglobalaccel.activated.connect(self._on_global_shortcut)
            else:
                log.warning("Wayland без KGlobalAccel: хоткеи pynput сработают только в X11-окнах")
        self.tray = QSystemTrayIcon(self._tray_icon("idle"))
        self.tray.setToolTip("Voice2Text — Готов")
        self.qt_app.paletteChanged.connect(self._on_palette_changed)

        self.overlay = OverlayWindow()
        self.overlay.set_position(self.config.get("overlay_position", "center"))
        self.overlay.set_theme(self.config.get("overlay_theme", "dark"))
        self.overlay.set_shape(self.config.get("overlay_shape", "circle"))
        self.overlay.set_glass_opacity(self.config.get("overlay_glass_opacity", 30))
        self._partial_in_progress = False
        self._partial_cancel = None
        self._record_start_time = None
        self._dg_stream = None
        self._level_timer = QTimer()
        self._level_timer.setInterval(80)
        self._level_timer.timeout.connect(self._update_level)
        self._live_timer = QTimer()
        self._live_timer.setInterval(2500)
        self._live_timer.timeout.connect(self._trigger_partial_transcription)

        self._update_state = "idle"
        self._available_release = None
        self._silent_update_check = False
        self._update_info_generation = 0
        self._update_bridge = UpdateBridge()
        self._update_bridge.check_finished.connect(self._on_update_check_finished)
        self._update_bridge.check_failed.connect(self._on_update_check_failed)
        self._update_bridge.download_progress.connect(self._on_update_download_progress)
        self._update_bridge.installing.connect(self._on_update_installing)
        self._update_bridge.installed.connect(self._on_update_installed)
        self._update_bridge.failed.connect(self._on_update_failed)

        self.menu = QMenu()
        self.update_check_action = self.menu.addAction("Проверить обновление")
        self.update_check_action.triggered.connect(self._check_updates_manually)
        self.update_info_action = self.menu.addAction("")
        self.update_info_action.setVisible(False)
        self.update_info_action.triggered.connect(self._on_update_info_triggered)

        self._update_progress_action = QWidgetAction(self.menu)
        progress_widget = QWidget()
        progress_layout = QVBoxLayout(progress_widget)
        progress_layout.setContentsMargins(10, 4, 10, 6)
        progress_layout.setSpacing(3)
        self._update_progress_label = QLabel("Скачивание обновления…")
        self._update_progress_bar = QProgressBar()
        self._update_progress_bar.setTextVisible(False)
        self._update_progress_bar.setFixedHeight(10)
        progress_layout.addWidget(self._update_progress_label)
        progress_layout.addWidget(self._update_progress_bar)
        for widget in (
            progress_widget,
            self._update_progress_label,
            self._update_progress_bar,
        ):
            widget.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._update_progress_action.setDefaultWidget(progress_widget)
        self._update_progress_action.setVisible(False)
        self.menu.addAction(self._update_progress_action)
        self.menu.addSeparator()

        settings_action = self.menu.addAction("Настройки")
        settings_action.triggered.connect(self._open_settings)
        self.version_action = self.menu.addAction(f"Версия {__version__}")
        self.version_action.setEnabled(False)
        quit_action = self.menu.addAction("Выход")
        quit_action.triggered.connect(QApplication.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.show()

        self.signals.toggle_recording.connect(lambda: self._on_toggle(code_mode=False))
        self.signals.toggle_code_recording.connect(lambda: self._on_toggle(code_mode=True))
        self.signals.transcription_ready.connect(self._on_transcription)
        self.signals.partial_transcription_ready.connect(self._on_partial_transcription)
        self.signals.error.connect(self._on_error)
        self.device_monitor.device_connected.connect(self._on_device_connected)
        self.device_monitor.device_disconnected.connect(self._on_device_disconnected)
        self.device_monitor.mute_changed.connect(self._on_mute_changed)
        self.device_monitor.start()

        self._start_hotkey_listener()
        self.qt_app.aboutToQuit.connect(self._stop_hotkey_listener)
        if self.keys.error:
            self.tray.showMessage("Voice2Text", self.keys.error, QSystemTrayIcon.Warning, 5000)
        self._preload_local_model()
        QTimer.singleShot(2000, lambda: self._start_update_check(silent=True))
        self._update_check_timer = QTimer()
        self._update_check_timer.setInterval(UPDATE_CHECK_INTERVAL_MS)
        self._update_check_timer.timeout.connect(self._periodic_update_check)
        self._update_check_timer.start()

    def _preload_local_model(self):
        """Локальную модель (Whisper/GigaAM/Parakeet) грузим сразу, а не на первой диктовке."""
        preload_model(
            self.config.get("backend", "whisper"),
            whisper_model=self.config.get("whisper_model", "base"),
            gigaam_model=self.config.get("gigaam_model", "v4_rnnt"),
        )

    def _tray_icon(self, state):
        variant = self.config.get("tray_icon_mono_variant", "auto")
        if variant == "auto":
            variant = self._detect_panel_variant()
        return make_tray_icon(
            state,
            monochrome=self.config.get("tray_icon_monochrome", False),
            mono_variant=variant,
            muted=self._mic_muted,
        )

    def _detect_panel_variant(self):
        """Определяет, светлая или тёмная сейчас цветовая схема (Plasma/GTK
        применяют её и к палитре Qt-приложений), чтобы выбрать контрастный
        цвет для монохромной иконки — светлый силуэт для тёмных панелей,
        тёмный для светлых."""
        color = self.qt_app.palette().color(QPalette.Window)
        luminance = 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()
        return "dark" if luminance > 140 else "light"

    def _on_palette_changed(self, _palette):
        self.tray.setIcon(self._tray_icon(self.state))

    def _on_mute_changed(self, muted):
        self._mic_muted = muted
        self.tray.setIcon(self._tray_icon(self.state))
        tooltip_suffix = " (микрофон заглушен)" if muted else ""
        self.tray.setToolTip(self.tray.toolTip().split(" (микрофон")[0] + tooltip_suffix)

    def _validate_hotkey(self, hotkey, default, config_key):
        if self._windows_hotkeys is not None:
            error = None if WindowsHotkeys.is_valid(hotkey) else "не разбирается как сочетание Windows"
        elif self._kglobalaccel is not None:
            error = None if hotkey_to_qt(hotkey) is not None else "не разбирается как сочетание Qt"
        else:
            from pynput.keyboard import GlobalHotKeys

            try:
                GlobalHotKeys({hotkey: lambda: None})
                error = None
            except (ValueError, KeyError) as e:
                error = e
        if error is None:
            return hotkey
        log.error("Неверная горячая клавиша '%s': %s, откат на %s", hotkey, error, default)
        self.tray.showMessage(
            "Voice2Text",
            f"Неверная горячая клавиша \"{hotkey}\", используется {default}",
            QSystemTrayIcon.Warning,
            5000,
        )
        self.config[config_key] = default
        save_config(self.config)
        return default

    def _start_hotkey_listener(self):
        hotkey = self._validate_hotkey(self.config["hotkey"], "<ctrl>+<alt>+h", "hotkey")
        code_hotkey = self._validate_hotkey(
            self.config.get("code_hotkey", "<ctrl>+<alt>+c"), "<ctrl>+<alt>+c", "code_hotkey"
        )
        log.info("Регистрация горячих клавиш: %s (запись), %s (код)", hotkey, code_hotkey)
        if self._windows_hotkeys is not None:
            hotkeys = {"toggle_recording": hotkey, "toggle_code_recording": code_hotkey}
            for action in self._windows_hotkeys.register(hotkeys):
                log.error("Windows не приняла сочетание %s для %s", hotkeys[action], action)
                self.tray.showMessage(
                    "Voice2Text",
                    f"Сочетание \"{hotkeys[action]}\" занято другой программой — выберите другое в настройках",
                    QSystemTrayIcon.Warning,
                    5000,
                )
            return
        if self._kglobalaccel is not None:
            for action, key, label in (
                ("toggle_recording", hotkey, "Начать/остановить запись"),
                ("toggle_code_recording", code_hotkey, "Запись в режиме кода"),
            ):
                if not self._kglobalaccel.register(action, label, hotkey_to_qt(key)):
                    log.error("KDE не принял сочетание %s для %s", key, action)
                    self.tray.showMessage(
                        "Voice2Text",
                        f"Сочетание \"{key}\" занято другим приложением KDE — выберите другое в настройках",
                        QSystemTrayIcon.Warning,
                        5000,
                    )
            return

        from pynput.keyboard import GlobalHotKeys

        self._hotkey_listener = GlobalHotKeys({
            hotkey: lambda: self.signals.toggle_recording.emit(),
            code_hotkey: lambda: self.signals.toggle_code_recording.emit(),
        })
        self._hotkey_listener.daemon = True
        self._hotkey_listener.start()

    def _stop_hotkey_listener(self):
        if self._windows_hotkeys is not None:
            self._windows_hotkeys.release()
        elif self._kglobalaccel is not None:
            self._kglobalaccel.release()
        elif hasattr(self, "_hotkey_listener"):
            self._hotkey_listener.stop()

    def _on_global_shortcut(self, action):
        if action == "toggle_recording":
            self.signals.toggle_recording.emit()
        elif action == "toggle_code_recording":
            self.signals.toggle_code_recording.emit()

    def _code_provider(self):
        provider = self.config.get("code_provider", "gemini")
        if provider not in CODE_PROVIDERS:
            log.warning("Неизвестный AI-провайдер режима кода %s, использую Gemini", provider)
            return "gemini"
        return provider

    def _backend_problem(self, backend):
        if backend == "gemini" and not get_api_key():
            return "API-ключ Gemini не задан. Добавьте его в Настройки → API-ключи."
        if backend == "gigaam" and not gigaam_available():
            return (
                "GigaAM не установлен. Переустановите пакет voice2text "
                "или выполните scripts/install_gigaam.sh."
            )
        if backend == "parakeet" and not parakeet_available():
            return "onnx-asr не установлен. Переустановите пакет voice2text."
        if backend == "parakeet" and not model_is_downloaded("parakeet", PARAKEET_MODEL):
            return "Модель Parakeet не скачана. Скачайте её в Настройках (~0,67 ГБ)."
        if backend == "deepgram" and not get_deepgram_api_key():
            return "API-ключ Deepgram не задан. Добавьте его в Настройки → API-ключи."
        if backend == "google_stt" and not get_google_service_account():
            return (
                "JSON сервисного аккаунта Google не задан. "
                "Добавьте его в Настройки → API-ключи."
            )
        return None

    def _show_warning(self, message):
        self.tray.showMessage("Voice2Text", message, QSystemTrayIcon.Warning, 3000)

    def _on_toggle(self, code_mode=False):
        log.debug("Хоткей нажат, текущее состояние: %s, code_mode=%s", self.state, code_mode)
        if self.state == "idle":
            backend = self.config.get("backend", "whisper")
            provider = self._code_provider() if code_mode else None
            self._google_credentials = None

            if code_mode:
                if not _code_api_key(provider):
                    self._show_warning(
                        f"API-ключ {PROVIDER_LABELS.get(provider, provider)} не задан. "
                        "Добавьте его в Настройки → API-ключи."
                    )
                    return
                if provider != "gemini":
                    problem = self._backend_problem(backend)
                    if problem:
                        self._show_warning(problem)
                        return
            else:
                problem = self._backend_problem(backend)
                if problem:
                    self._show_warning(problem)
                    return

            if backend == "google_stt" and (not code_mode or provider != "gemini"):
                self._google_credentials = get_google_service_account()

            try:
                self.recorder.start()
            except RuntimeError as e:
                log.error("Ошибка начала записи: %s", e)
                self.tray.showMessage("Voice2Text — Ошибка", str(e), QSystemTrayIcon.Critical, 5000)
                return
            self.state = "recording"
            self._code_mode = code_mode
            self._code_selection = get_selected_text() if code_mode else ""
            self.tray.setIcon(self._tray_icon("recording"))
            status = "Запись кода..." if code_mode else "Запись..."
            self.tray.setToolTip(f"Voice2Text — {status}")
            if not self.config.get("hide_notifications", False):
                self.tray.showMessage("Voice2Text", status, QSystemTrayIcon.Information, 1500)

            self._record_start_time = time.time()
            realtime = self.config.get("show_overlay") and self.config.get("realtime_transcription", False)
            deepgram = not code_mode and self.config.get("backend") == "deepgram"
            # Flux стримит всегда (итог готов сразу после остановки), Nova — только ради живого текста
            if deepgram and (realtime or is_flux(self.config.get("deepgram_model", "flux-general-multi"))):
                self._start_deepgram_stream()
            if self.config.get("show_overlay"):
                self.overlay.set_text_enabled(self.config.get("realtime_transcription", False))
                self.overlay.show_recording()
                self._level_timer.start()
                if realtime and not deepgram:
                    self._live_timer.start()
        elif self.state == "recording":
            self._level_timer.stop()
            self._live_timer.stop()
            # Живой текст уже не нужен: не даём ему доигрывать и задерживать итог.
            if self._partial_cancel is not None:
                self._partial_cancel.set()
            audio_data = self.recorder.stop()
            dg_stream, self._dg_stream = self._dg_stream, None
            self.state = "transcribing"
            self.tray.setIcon(self._tray_icon("transcribing"))
            self.tray.setToolTip("Voice2Text — Обработка...")
            if self.config.get("show_overlay"):
                self.overlay.show_transcribing()

            if self._code_mode:
                provider = self._code_provider()
                model = self.config.get("code_model") or default_model(provider)
                api_key = _code_api_key(provider)
                context_code = self._code_selection
                log.info("Режим кода: провайдер=%s, модель=%s", provider, model)

                if provider == "gemini":
                    def worker():
                        try:
                            text = generate_code_from_audio(
                                audio_data, api_key=api_key, model=model,
                                context_code=context_code,
                            )
                            self.signals.transcription_ready.emit(text)
                        except Exception as e:
                            self.signals.error.emit(str(e))
                else:
                    # Инструкция кода может быть на русском с английскими терминами,
                    # поэтому для промежуточной транскрипции используем автоопределение.
                    language = "auto"
                    backend = self.config.get("backend", "whisper")
                    stt_api_key = _backend_api_key(backend)
                    whisper_model = self.config.get("whisper_model", "base")
                    gemini_model = self.config.get("gemini_model", "gemini-3.8-flash")
                    deepgram_model = self.config.get("deepgram_model", "flux-general-multi")
                    deepgram_language_mode = "auto"
                    google_credentials = self._google_credentials

                    def worker():
                        try:
                            instruction = transcribe(
                                audio_data, language=language, backend=backend,
                                api_key=stt_api_key, whisper_model=whisper_model,
                                gemini_model=gemini_model, sanitize_fillers=False,
                                deepgram_model=deepgram_model,
                                deepgram_language_mode=deepgram_language_mode,
                                google_credentials=google_credentials,
                                gigaam_model=self.config.get("gigaam_model", "v4_rnnt"),
                            )
                            log.info(
                                "Инструкция режима кода распознана: %d символов",
                                len(instruction),
                            )
                            text = generate_code_from_text(
                                instruction, provider=provider, api_key=api_key,
                                model=model, context_code=context_code,
                            )
                            self.signals.transcription_ready.emit(text)
                        except Exception as e:
                            self.signals.error.emit(str(e))
            else:
                language = self.config["language"]
                backend = self.config.get("backend", "whisper")
                api_key = _backend_api_key(backend)
                whisper_model = self.config.get("whisper_model", "base")
                gemini_model = self.config.get("gemini_model", "gemini-3.8-flash")
                deepgram_model = self.config.get("deepgram_model", "flux-general-multi")
                deepgram_language_mode = self.config.get("deepgram_language_mode", "auto")
                sanitize_fillers = backend == "gemini" and self.config.get("sanitize_fillers", False)

                def worker():
                    try:
                        if dg_stream is not None:
                            text = dg_stream.finish(audio_data[44:])
                            if text is not None:
                                self.signals.transcription_ready.emit(text)
                                return
                            log.warning("Deepgram стрим не удался, повтор обычным запросом")
                        text = transcribe(audio_data, language=language, backend=backend,
                                          api_key=api_key, whisper_model=whisper_model,
                                          gemini_model=gemini_model, sanitize_fillers=sanitize_fillers,
                                          deepgram_model=deepgram_model,
                                          deepgram_language_mode=deepgram_language_mode,
                                          google_credentials=self._google_credentials,
                                          gigaam_model=self.config.get("gigaam_model", "v4_rnnt"))
                        self.signals.transcription_ready.emit(text)
                    except Exception as e:
                        self.signals.error.emit(str(e))

            t = threading.Thread(target=worker, daemon=True)
            t.start()

    def _on_transcription(self, text):
        log.info("Транскрипция получена: %d символов", len(text))
        set_clipboard(text)

        if self.config["output_mode"] == "paste":
            if self._code_mode and self._code_selection.strip():
                log.debug("Снятие выделения (без удаления) и переход на новую строку перед вставкой кода")
                self.keys.send("Right")
                self.keys.send("Return")
            log.debug("Вставка через Ctrl+V")
            self.keys.send("ctrl+v")

        preview = text[:50] + ("..." if len(text) > 50 else "")
        if not self.config.get("hide_notifications", False):
            self.tray.showMessage("Voice2Text", preview, QSystemTrayIcon.Information, 3000)
        self.state = "idle"
        self.tray.setIcon(self._tray_icon("idle"))
        self.tray.setToolTip("Voice2Text — Готов")
        if self.overlay.has_text():
            # Последние слова стрим присылает уже после остановки — показываем
            # итог целиком и даём его увидеть, прежде чем спрятать оверлей.
            self.overlay.set_partial_text(text)
            QTimer.singleShot(FINAL_TEXT_HOLD_MS, self._hide_overlay_if_idle)
        else:
            self.overlay.hide_overlay()

    def _hide_overlay_if_idle(self):
        if self.state == "idle":
            self.overlay.hide_overlay()

    def _on_error(self, msg):
        log.error("Ошибка: %s", msg)
        self.tray.showMessage("Voice2Text — Ошибка", msg, QSystemTrayIcon.Critical, 5000)
        self.state = "idle"
        self.tray.setIcon(self._tray_icon("idle"))
        self.tray.setToolTip("Voice2Text — Готов")
        self._level_timer.stop()
        self._live_timer.stop()
        if self._partial_cancel is not None:
            self._partial_cancel.set()
        if self._dg_stream is not None:
            self._dg_stream.cancel()
            self._dg_stream = None
        self.overlay.hide_overlay()

    def _update_level(self):
        pcm = self.recorder.read_level_window()
        self.overlay.set_level(compute_level(pcm))
        if self._record_start_time is not None:
            self.overlay.set_elapsed(time.time() - self._record_start_time)

    def _start_deepgram_stream(self):
        self._dg_stream = DeepgramStream(
            api_key=get_deepgram_api_key(),
            read_pcm=self.recorder.read_pcm,
            on_text=self.signals.partial_transcription_ready.emit,
            model=self.config.get("deepgram_model", "flux-general-multi"),
            language=self.config["language"],
            language_mode=self.config.get("deepgram_language_mode", "auto"),
            sample_rate=SAMPLE_RATE,
            channels=self.recorder.channels,
        )
        self._dg_stream.start()

    def _trigger_partial_transcription(self):
        if self._partial_in_progress or self.state != "recording":
            return
        wav_bytes = self.recorder.read_partial_wav()
        if len(wav_bytes) <= 44:
            return
        self._partial_in_progress = True
        cancel = threading.Event()
        self._partial_cancel = cancel

        language = self.config["language"]
        backend = self.config.get("backend", "whisper")
        api_key = _backend_api_key(backend)
        whisper_model = self.config.get("whisper_model", "base")
        gemini_model = self.config.get("gemini_model", "gemini-3.8-flash")
        deepgram_model = self.config.get("deepgram_model", "flux-general-multi")
        deepgram_language_mode = self.config.get("deepgram_language_mode", "auto")
        google_credentials = get_google_service_account() if backend == "google_stt" else None

        def worker():
            try:
                # Запись уже остановлена — живой текст не нужен, а локальной
                # модели он только задержал бы итоговое распознавание.
                if self.state != "recording":
                    return
                text = transcribe(wav_bytes, language=language, backend=backend,
                                  api_key=api_key, whisper_model=whisper_model,
                                  gemini_model=gemini_model, sanitize_fillers=False,
                                  deepgram_model=deepgram_model,
                                  deepgram_language_mode=deepgram_language_mode,
                                  google_credentials=google_credentials,
                                  gigaam_model=self.config.get("gigaam_model", "v4_rnnt"),
                                  cancel=cancel)
                if not cancel.is_set():
                    self.signals.partial_transcription_ready.emit(text)
            except TranscriptionCancelled:
                log.debug("Частичная транскрипция отменена")
            except Exception as e:
                log.debug("Частичная транскрипция не удалась: %s", e)
            finally:
                if self._partial_cancel is cancel:
                    self._partial_cancel = None
                self._partial_in_progress = False

        threading.Thread(target=worker, daemon=True).start()

    def _on_partial_transcription(self, text):
        if self.state in ("recording", "transcribing"):
            self.overlay.set_partial_text(text)

    def _on_device_connected(self, name):
        preferred = self.config.get("audio_device")
        if preferred and name == preferred:
            self.recorder.set_device(name)
            log.info("Предпочитаемое устройство подключено: %s", name)
            self.tray.showMessage("Voice2Text", f"Микрофон подключён: {name}", QSystemTrayIcon.Information, 3000)

    def _on_device_disconnected(self, name):
        preferred = self.config.get("audio_device")
        if preferred and name == preferred:
            self.recorder.set_device(None)
            log.info("Предпочитаемое устройство отключено: %s, переключение на системное", name)
            self.tray.showMessage(
                "Voice2Text", f"Микрофон отключён: {name}. Используется системное устройство.",
                QSystemTrayIcon.Warning, 4000,
            )

    def _notify_update_info(self, title, message, msec=3000):
        if self.config.get("hide_notifications", False):
            return
        self.tray.showMessage(title, message, QSystemTrayIcon.Information, msec)

    def _set_update_info(self, text, enabled=False, timeout_ms=None):
        self._update_info_generation += 1
        generation = self._update_info_generation
        if not text:
            self.update_info_action.setVisible(False)
            return
        self.update_info_action.setText(text)
        self.update_info_action.setEnabled(enabled)
        self.update_info_action.setVisible(True)
        if timeout_ms:
            def clear():
                if self._update_info_generation == generation:
                    self.update_info_action.setVisible(False)

            QTimer.singleShot(timeout_ms, clear)

    def _show_available_update(self):
        release = self._available_release
        if release is None:
            return
        self._update_state = "available"
        self._set_update_info(
            f"Доступно обновление {release.version} — " + ("открыть страницу" if IS_WINDOWS else "установить"),
            enabled=True,
        )

    def _check_updates_manually(self):
        self._start_update_check(silent=False)

    def _periodic_update_check(self):
        # Пока обновление уже найдено и ждёт установки, не дёргаем GitHub
        # повторно — info-пункт в меню остаётся доступным для установки.
        if self._update_state == "idle":
            self._start_update_check(silent=True)

    def _start_update_check(self, silent=False):
        if self._update_state not in ("idle", "available"):
            return
        self._update_state = "checking"
        self._silent_update_check = silent
        self.update_check_action.setEnabled(False)
        if not silent:
            self._set_update_info("Проверка обновлений…")

        def worker():
            try:
                release = check_for_update(__version__)
            except Exception as e:
                log.warning("Проверка обновлений не удалась: %s", e)
                self._update_bridge.check_failed.emit(str(e))
            else:
                self._update_bridge.check_finished.emit(release)

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_finished(self, release):
        silent = self._silent_update_check
        self._silent_update_check = False
        self.update_check_action.setEnabled(True)
        if release is None:
            self._available_release = None
            self._update_state = "idle"
            if silent:
                self._set_update_info("")
            else:
                self._set_update_info(
                    f"Установлена последняя версия ({__version__})",
                    timeout_ms=8000,
                )
                self._notify_update_info(
                    "Voice2Text",
                    f"Установлена последняя версия ({__version__})",
                )
            return

        self._available_release = release
        self._show_available_update()
        self._notify_update_info(
            "Voice2Text",
            f"Доступно обновление {release.version}. "
            "Правый клик по значку → " + ("открыть страницу загрузки." if IS_WINDOWS else "установить."),
            6000,
        )

    def _on_update_check_failed(self, message):
        silent = self._silent_update_check
        self._silent_update_check = False
        self.update_check_action.setEnabled(True)
        if self._available_release is not None:
            self._show_available_update()
            return
        self._update_state = "idle"
        if silent:
            self._set_update_info("")
            return
        short = _shorten(message)
        self._set_update_info(
            f"Не удалось проверить обновления: {short}",
            timeout_ms=12000,
        )
        self.tray.showMessage(
            "Voice2Text — Обновление",
            f"Не удалось проверить обновления: {_shorten(message, 200)}",
            QSystemTrayIcon.Warning,
            6000,
        )

    def _on_update_info_triggered(self):
        if self._update_state != "available" or self._available_release is None:
            return
        release = self._available_release
        if IS_WINDOWS:
            # Сборку для Windows ставят вручную: распаковкой архива.
            QDesktopServices.openUrl(QUrl(release.html_url))
            return
        if not release.asset_url:
            self._show_update_error(f"В релизе {release.version} нет .deb-пакета")
            return
        if not shutil.which("pkexec"):
            self._show_update_error(
                "Не найден pkexec (polkit) — установить обновление нельзя"
            )
            return

        self._update_state = "downloading"
        self.update_check_action.setEnabled(False)
        self._set_update_info(f"Скачивание обновления {release.version}…")
        self._update_progress_label.setText("0%")
        self._update_progress_bar.setRange(0, 0)
        self._update_progress_action.setVisible(True)
        self.menu.update()

        def worker():
            try:
                path = download_update(
                    release,
                    updates_cache_dir(),
                    progress=lambda downloaded, total: (
                        self._update_bridge.download_progress.emit(downloaded, total)
                    ),
                )
                self._update_bridge.installing.emit()
                install_update(path)
                try:
                    os.unlink(path)
                except OSError:
                    pass
                self._update_bridge.installed.emit()
            except Exception as e:
                log.error("Ошибка обновления: %s", e)
                self._update_bridge.failed.emit(str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_download_progress(self, downloaded, total):
        if self._update_state != "downloading":
            return
        if total > 0:
            percent = min(100, int(downloaded * 100 / total))
            self._update_progress_bar.setRange(0, 100)
            self._update_progress_bar.setValue(percent)
            self._update_progress_label.setText(
                f"{percent}% • {_format_size(downloaded)} из {_format_size(total)}"
            )
        else:
            self._update_progress_bar.setRange(0, 0)
            self._update_progress_label.setText(_format_size(downloaded))

    def _on_update_installing(self):
        release = self._available_release
        version = release.version if release is not None else ""
        self._update_state = "installing"
        self._update_progress_action.setVisible(False)
        self._set_update_info(
            f"Установка обновления {version}… подтвердите пароль",
            enabled=False,
        )
        self.menu.update()

    def _show_update_error(self, message):
        log.error("Ошибка обновления: %s", message)
        self._update_progress_action.setVisible(False)
        if self._available_release is not None:
            self._show_available_update()
        else:
            self._update_state = "idle"
            self._set_update_info(
                f"Ошибка обновления: {_shorten(message)}",
                timeout_ms=15000,
            )
        self.update_check_action.setEnabled(True)
        self.menu.update()
        self.tray.showMessage(
            "Voice2Text — Обновление",
            _shorten(message, 200),
            QSystemTrayIcon.Warning,
            8000,
        )

    def _on_update_failed(self, message):
        self._show_update_error(message)

    def _on_update_installed(self):
        release = self._available_release
        version = release.version if release is not None else ""
        self._update_state = "restarting"
        self.update_check_action.setEnabled(False)
        self._update_progress_action.setVisible(False)
        self._set_update_info(
            f"Обновление {version} установлено — перезапуск…",
            enabled=False,
        )
        self.menu.update()
        log.info("Обновление установлено, перезапуск приложения")
        self._notify_update_info(
            "Voice2Text",
            "Обновление установлено. Перезапуск…",
        )
        QTimer.singleShot(500, self._restart_application)

    def _restart_application(self):
        try:
            launcher = shutil.which("voice2text")
            if launcher:
                command = [
                    "/bin/sh",
                    "-c",
                    'sleep 0.5; exec "$1"',
                    "sh",
                    launcher,
                ]
                cwd = None
            else:
                root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                command = [
                    "/bin/sh",
                    "-c",
                    'sleep 0.5; exec "$1" -m voice2text',
                    "sh",
                    sys.executable,
                ]
                cwd = root
            subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception as e:
            log.error("Не удалось перезапустить Voice2Text: %s", e)
            self._update_state = "idle"
            self._available_release = None
            self.update_check_action.setEnabled(True)
            self._set_update_info(
                "Обновление установлено — запустите Voice2Text вручную",
                timeout_ms=15000,
            )
            self.tray.showMessage(
                "Voice2Text — Обновление",
                f"Обновление установлено, но перезапуск не удался: {e}",
                QSystemTrayIcon.Warning,
                8000,
            )
            return
        if self.state == "recording":
            try:
                self.recorder.stop()
            except Exception:
                pass
        self._level_timer.stop()
        self._live_timer.stop()
        self.overlay.hide_overlay()
        self.qt_app.quit()

    def _open_settings(self):
        dialog = SettingsDialog(self.config)
        if dialog.exec_() == QDialog.Accepted:
            new_config = dialog.get_config()
            old_hotkey = self.config["hotkey"]
            old_code_hotkey = self.config.get("code_hotkey", "<ctrl>+<alt>+c")
            old_device = self.config.get("audio_device")
            old_backend = self.config.get("backend", "whisper")
            old_gigaam_model = self.config.get("gigaam_model", "v4_rnnt")
            old_whisper_model = self.config.get("whisper_model", "base")
            self.config = new_config
            save_config(new_config)
            if old_backend == "whisper" and new_config.get("backend") != "whisper":
                unload_whisper_model()
            if old_backend == "gigaam" and (
                new_config.get("backend") != "gigaam"
                or new_config.get("gigaam_model") != old_gigaam_model
            ):
                unload_gigaam_model()
            if old_backend == "parakeet" and new_config.get("backend") != "parakeet":
                unload_parakeet_model()
            if (
                new_config.get("backend") != old_backend
                or new_config.get("gigaam_model") != old_gigaam_model
                or new_config.get("whisper_model") != old_whisper_model
            ):
                self._preload_local_model()
            if new_config["hotkey"] != old_hotkey or new_config.get("code_hotkey") != old_code_hotkey:
                self._stop_hotkey_listener()
                self._start_hotkey_listener()
            if new_config.get("audio_device") != old_device:
                self.recorder.set_device(new_config.get("audio_device"))
                self.device_monitor.set_device(new_config.get("audio_device"))
            self.overlay.set_position(new_config.get("overlay_position", "center"))
            self.overlay.set_theme(new_config.get("overlay_theme", "dark"))
            self.overlay.set_shape(new_config.get("overlay_shape", "circle"))
            self.overlay.set_glass_opacity(new_config.get("overlay_glass_opacity", 30))
            self.tray.setIcon(self._tray_icon(self.state))


def main():
    if IS_WINDOWS:
        if not prepare_process():
            return 0
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    else:
        import ctypes
        try:
            ctypes.CDLL("libc.so.6").prctl(15, b"voice2text", 0, 0, 0)
        except Exception:
            pass

    setup_logging()
    log.info("Запуск Voice2Text")

    if is_wayland():
        # Окна приложения — X11-клиенты через XWayland: у Wayland-окна Qt5
        # нельзя задать позицию, «поверх всех» и отказ от фокуса, а без них
        # оверлей встаёт куда решит KWin и может увести фокус из окна, куда
        # затем вставляется текст. Нативный блюр KWin тоже работает только
        # через X11-свойство окна (см. overlay.set_kwin_blur_region).
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
        log.info("Wayland-сессия: Qt через %s", os.environ["QT_QPA_PLATFORM"])

    app = QApplication(["voice2text"])

    if not QSystemTrayIcon.isSystemTrayAvailable():
        log.error("Системный трей недоступен")
        return 1

    app.setQuitOnLastWindowClosed(False)
    voice_app = App(app)  # noqa: F841
    return app.exec_()
