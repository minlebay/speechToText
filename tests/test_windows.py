import sys

import pytest

from voice2text import updater, winapi


@pytest.mark.parametrize("hotkey, expected", [
    ("<ctrl>+<shift>+h", (0x2 | 0x4, ord("H"))),
    ("<ctrl>+<alt>+c", (0x2 | 0x1, ord("C"))),
    ("<cmd>+<f12>", (0x8, 0x7B)),
    ("<pause>", (0, 0x13)),
    ("<ctrl>+/", (0x2, 0xBF)),
])
def test_parse_hotkey(hotkey, expected):
    assert winapi.parse_hotkey(hotkey) == expected


@pytest.mark.parametrize("hotkey", ["", "<ctrl>", "<ctrl>+ab", "<ctrl>+a+b", "<ctrl>+<nokey>", "<ctrl>+ы"])
def test_parse_hotkey_rejects(hotkey):
    assert winapi.parse_hotkey(hotkey) is None


def test_windows_asset_is_selected_by_name():
    def asset(name):
        return {"name": name, "browser_download_url": f"https://example.com/{name}"}

    deb = asset("voice2text_1.0.40_amd64.deb")
    archive = asset("voice2text_1.0.40_windows_amd64.zip")
    assert updater._select_windows_asset([deb, archive]) == archive
    assert updater._select_windows_asset([deb]) is None
    assert updater._select_deb_asset([archive, deb], "1.0.40") == deb


@pytest.mark.skipif(sys.platform != "win32", reason="только Windows")
def test_secrets_roundtrip(tmp_path, monkeypatch):
    from voice2text import secrets

    monkeypatch.setenv("APPDATA", str(tmp_path))
    value = "ключ-" + "x" * 5000
    secrets.set_secret("gemini_api_key", value)
    stored = (tmp_path / "Voice2Text" / "secrets" / "gemini_api_key.bin").read_bytes()
    assert b"xxxx" not in stored
    assert secrets.get_secret("gemini_api_key") == value
    secrets.delete_secret("gemini_api_key")
    assert secrets.get_secret("gemini_api_key") == ""


@pytest.mark.skipif(sys.platform != "win32", reason="только Windows")
def test_hotkey_thread_receives_hotkey():
    import ctypes
    import threading

    fired = threading.Event()
    actions = []

    def on_hotkey(action):
        actions.append(action)
        fired.set()

    hotkeys = winapi.HotkeyThread({"toggle_recording": "<ctrl>+<alt>+<f11>"}, on_hotkey)
    try:
        assert hotkeys.failed == []
        # Второй раз то же сочетание Windows не отдаёт.
        other = winapi.HotkeyThread({"toggle_recording": "<ctrl>+<alt>+<f11>"}, on_hotkey)
        assert other.failed == ["toggle_recording"]
        other.stop()
        ctypes.windll.user32.PostThreadMessageW(hotkeys._thread_id, hotkeys._WM_HOTKEY, 1, 0)
        assert fired.wait(3)
        assert actions == ["toggle_recording"]
    finally:
        hotkeys.stop()
