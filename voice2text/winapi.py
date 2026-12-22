"""Всё, что в Windows делается иначе, чем в Linux: каталоги, буфер ввода,
выделенный текст, горячие клавиши, микрофоны и защищённое хранилище.

Модуль безопасно импортировать в любой системе: к WinAPI он обращается только
внутри функций, а вызывать их можно лишь при IS_WINDOWS.
"""
import ctypes
import logging
import os
import sys
import threading
from ctypes import POINTER, Structure, Union, byref, c_int32, c_size_t, c_uint16, c_uint32, c_void_p, sizeof

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"


def app_data_dir():
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(base, "Voice2Text")


# --- Запуск ---


def ensure_output_streams():
    """В оконной сборке потоков вывода нет, а tqdm (загрузка моделей) пишет в stderr."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def prepare_process():
    """Настройки процесса до создания QApplication. False — приложение уже
    запущено: второй экземпляр только отобрал бы у первого горячие клавиши."""
    ensure_output_streams()
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Voice2Text")
    except OSError as e:
        log.debug("AppUserModelID не задан: %s", e)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = c_void_p
    kernel32.CreateMutexW.argtypes = [c_void_p, c_int32, ctypes.c_wchar_p]
    # Дескриптор нарочно не закрываем: мьютекс живёт, пока жив процесс.
    kernel32.CreateMutexW(None, False, "Local\\Voice2Text-single-instance")
    error_already_exists = 183
    return ctypes.get_last_error() != error_already_exists


# --- Клавиши ---

_VK_SHIFT, _VK_CONTROL, _VK_MENU, _VK_LWIN, _VK_RWIN = 0x10, 0x11, 0x12, 0x5B, 0x5C
_VK_RIGHT = 0x27
_SEND_KEYS = {"ctrl": _VK_CONTROL, "shift": _VK_SHIFT, "v": 0x56, "Right": _VK_RIGHT, "Return": 0x0D}
_KEYEVENTF_EXTENDEDKEY, _KEYEVENTF_KEYUP = 0x1, 0x2


class _KeybdInput(Structure):
    _fields_ = [("wVk", c_uint16), ("wScan", c_uint16), ("dwFlags", c_uint32),
                ("time", c_uint32), ("dwExtraInfo", c_size_t)]


class _MouseInput(Structure):  # самый большой член объединения — задаёт размер INPUT
    _fields_ = [("dx", c_int32), ("dy", c_int32), ("mouseData", c_uint32),
                ("dwFlags", c_uint32), ("time", c_uint32), ("dwExtraInfo", c_size_t)]


class _InputUnion(Union):
    _fields_ = [("ki", _KeybdInput), ("mi", _MouseInput)]


class _Input(Structure):
    _fields_ = [("type", c_uint32), ("u", _InputUnion)]


def _key_input(vk, up=False):
    flags = _KEYEVENTF_KEYUP if up else 0
    if vk in (_VK_RIGHT, _VK_LWIN, _VK_RWIN):
        flags |= _KEYEVENTF_EXTENDEDKEY
    scan = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
    return _Input(type=1, u=_InputUnion(ki=_KeybdInput(vk, scan, flags, 0, 0)))


def send_keys(combo):
    """Нажимает сочетание в нотации xdotool ("ctrl+v") в активном окне."""
    user32 = ctypes.windll.user32
    keys = [_SEND_KEYS[name] for name in combo.split("+")]
    # Модификаторы, которые пользователь ещё держит после горячей клавиши,
    # превратили бы Ctrl+V в Ctrl+Alt+V. Отпускаем их после нажатия первой
    # клавиши: одиночное отпускание Alt открыло бы меню окна.
    held = [vk for vk in (_VK_SHIFT, _VK_CONTROL, _VK_MENU, _VK_LWIN, _VK_RWIN)
            if vk not in keys and user32.GetAsyncKeyState(vk) & 0x8000]
    events = [_key_input(keys[0])]
    events += [_key_input(vk, up=True) for vk in held]
    events += [_key_input(vk) for vk in keys[1:]]
    events += [_key_input(vk, up=True) for vk in reversed(keys)]
    array = (_Input * len(events))(*events)
    sent = user32.SendInput(len(events), array, sizeof(_Input))
    if sent != len(events):
        log.error("Windows не приняла нажатие %s (%d из %d событий)", combo, sent, len(events))


# --- Выделенный текст ---

_UIA_TEXT_PATTERN = 10014


def uia_library():
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "UIAutomationCore.dll")


def _read_selection():
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:
        uia = comtypes.client.GetModule(uia_library())
        automation = comtypes.client.CreateObject(
            "{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=uia.IUIAutomation
        )
        element = automation.GetFocusedElement()
        pattern = element.GetCurrentPattern(_UIA_TEXT_PATTERN) if element else None
        if not pattern:
            return ""
        ranges = pattern.QueryInterface(uia.IUIAutomationTextPattern).GetSelection()
        return "\n".join(ranges.GetElement(i).GetText(-1) for i in range(ranges.Length))
    finally:
        # Ссылки на COM-объекты обнуляем до CoUninitialize, иначе их
        # освобождение произойдёт в уже закрытом апартаменте.
        element = pattern = ranges = automation = None  # noqa: F841
        comtypes.CoUninitialize()


def get_selected_text(timeout=1.0):
    """Выделенный текст активного окна через UI Automation. PRIMARY-буфера в
    Windows нет, а имитировать Ctrl+C нельзя: в терминале это прерывание."""
    result = [""]

    def worker():
        try:
            result[0] = _read_selection() or ""
        except Exception as e:
            log.warning("Не удалось прочитать выделение: %s", e)

    # В отдельном потоке: зависшее чужое окно не должно задержать запись.
    t = threading.Thread(target=worker, daemon=True, name="uia-selection")
    t.start()
    t.join(timeout)
    return result[0]


# --- Горячие клавиши ---

_MODIFIERS = {
    "alt": 0x1, "alt_l": 0x1, "alt_r": 0x1,
    "ctrl": 0x2, "ctrl_l": 0x2, "ctrl_r": 0x2,
    "shift": 0x4, "shift_l": 0x4, "shift_r": 0x4,
    "cmd": 0x8, "cmd_l": 0x8, "cmd_r": 0x8,
}
_MOD_NOREPEAT = 0x4000
_NAMED_KEYS = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "pause": 0x13, "caps_lock": 0x14,
    "esc": 0x1B, "space": 0x20, "page_up": 0x21, "page_down": 0x22, "end": 0x23,
    "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "print_screen": 0x2C, "insert": 0x2D, "delete": 0x2E, "num_lock": 0x90, "scroll_lock": 0x91,
    **{f"f{n}": 0x6F + n for n in range(1, 25)},
}
_CHAR_KEYS = {
    ";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF,
    "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}


def parse_hotkey(hotkey):
    """'<ctrl>+<alt>+s' → (модификаторы, код клавиши) для RegisterHotKey.
    None, если строку не разобрать."""
    modifiers, key = 0, None
    for token in hotkey.lower().split("+"):
        token = token.strip()
        if token.startswith("<") and token.endswith(">"):
            name = token[1:-1]
            if name in _MODIFIERS:
                modifiers |= _MODIFIERS[name]
                continue
            vk = _NAMED_KEYS.get(name)
        elif len(token) == 1 and token.isascii() and token.isalnum():
            vk = ord(token.upper())
        else:
            vk = _CHAR_KEYS.get(token)
        if vk is None or key is not None:
            return None
        key = vk
    return None if key is None else (modifiers, key)


class HotkeyThread:
    """Глобальные сочетания через RegisterHotKey. В отличие от pynput
    срабатывают при любой раскладке (сравнивается клавиша, а не буква) и
    не доходят до активного окна.

    WM_HOTKEY приходит тому потоку, который зарегистрировал сочетание,
    поэтому регистрация и цикл сообщений живут в одном отдельном потоке."""

    _WM_HOTKEY, _WM_QUIT = 0x0312, 0x0012

    def __init__(self, hotkeys, callback):
        """hotkeys: {действие: сочетание}; callback(действие) зовётся из потока."""
        self._hotkeys = hotkeys
        self._callback = callback
        self._ready = threading.Event()
        self._thread_id = None
        self.failed = []  # действия, сочетания которых заняты другой программой
        self._thread = threading.Thread(target=self._run, daemon=True, name="hotkeys")
        self._thread.start()
        self._ready.wait(5)

    def _run(self):
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        user32.PeekMessageW(byref(msg), None, 0, 0, 0)  # создаёт очередь сообщений потока
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        registered = {}
        for hotkey_id, (action, hotkey) in enumerate(self._hotkeys.items(), 1):
            modifiers, vk = parse_hotkey(hotkey)
            if user32.RegisterHotKey(None, hotkey_id, modifiers | _MOD_NOREPEAT, vk):
                registered[hotkey_id] = action
            else:
                self.failed.append(action)
        self._ready.set()
        while user32.GetMessageW(byref(msg), None, 0, 0) > 0:
            if msg.message == self._WM_HOTKEY and msg.wParam in registered:
                self._callback(registered[msg.wParam])
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)

    def stop(self):
        if self._thread_id is not None:
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, self._WM_QUIT, 0, 0)
            self._thread.join(2)


# --- Микрофоны ---


def _with_com(func, default):
    import comtypes

    comtypes.CoInitialize()
    try:
        return func()
    except Exception as e:
        log.debug("Не удалось опросить микрофоны: %s", e)
        return default
    finally:
        comtypes.CoUninitialize()


def _microphone(name):
    from pycaw.constants import DEVICE_STATE, EDataFlow
    from pycaw.utils import AudioUtilities

    if not name:
        return AudioUtilities.CreateDevice(AudioUtilities.GetMicrophone())
    for device in AudioUtilities.GetAllDevices(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value):
        if device.FriendlyName == name:
            return device
    return None


def list_microphones():
    """Имена подключённых микрофонов — те же, что PortAudio показывает для WASAPI."""
    def query():
        from pycaw.constants import DEVICE_STATE, EDataFlow
        from pycaw.utils import AudioUtilities

        devices = AudioUtilities.GetAllDevices(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
        return [d.FriendlyName for d in devices if d.FriendlyName]

    return _with_com(query, [])


def microphones_state():
    """Снимок (подключённые микрофоны, микрофон по умолчанию): по его
    изменению видно, что список устройств PortAudio устарел."""
    def query():
        default = _microphone(None)
        return default.id if default is not None else None

    return tuple(list_microphones()), _with_com(query, None)


def is_microphone_muted(name=None):
    def query():
        device = _microphone(name)
        return bool(device.EndpointVolume.GetMute()) if device is not None else False

    return _with_com(query, False)


# --- Защищённое хранилище (DPAPI) ---


class _DataBlob(Structure):
    _fields_ = [("cbData", c_uint32), ("pbData", c_void_p)]


def _dpapi(function, data):
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [c_void_p]
    buffer = ctypes.create_string_buffer(data, len(data))
    source = _DataBlob(len(data), ctypes.cast(buffer, c_void_p))
    result = _DataBlob()
    call = getattr(crypt32, function)
    call.argtypes = [POINTER(_DataBlob), c_void_p, c_void_p, c_void_p, c_void_p, c_uint32, POINTER(_DataBlob)]
    cryptprotect_ui_forbidden = 0x1
    if not call(byref(source), None, None, None, None, cryptprotect_ui_forbidden, byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree(result.pbData)


def protect(data):
    """Шифрует байты ключом учётной записи: расшифровать их сможет только
    тот же пользователь Windows на этом же компьютере."""
    return _dpapi("CryptProtectData", data)


def unprotect(data):
    return _dpapi("CryptUnprotectData", data)
