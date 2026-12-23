"""Собирает Windows-версию Voice2Text: каталог dist/Voice2Text с Voice2Text.exe
и архив dist/voice2text_<версия>_windows_amd64.zip.

Запускать в Windows обычным Python 3.10–3.13 (64 бита):

    py -3.12 scripts\\build_windows.py

Зависимости ставятся в отдельное окружение build\\venv. С ключом --no-venv
используется текущий Python, в котором всё уже установлено.
"""
import argparse
import hashlib
import os
import re
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"

# msvc-runtime: библиотеки Visual C++, которые нужны torch и onnxruntime, —
# чтобы приложение запускалось и там, где их пакет не установлен.
BUILD_PACKAGES = ["pyinstaller>=6.10", "msvc-runtime"]


def version():
    text = (ROOT / "voice2text" / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'__version__\s*=\s*"([^"]+)"', text).group(1)


def gigaam_url():
    """Коммит GigaAM зафиксирован в install_gigaam.sh — берём его оттуда."""
    text = (ROOT / "scripts" / "install_gigaam.sh").read_text(encoding="utf-8")
    ref = re.search(r"GIGAAM_REF=\"([0-9a-f]{40})\"", text).group(1)
    return f"https://github.com/salute-developers/GigaAM/archive/{ref}.zip"


def install_dependencies():
    env_dir = BUILD / "venv"
    python = env_dir / "Scripts" / "python.exe"
    if not python.exists():
        print("Создание окружения", env_dir)
        venv.create(env_dir, with_pip=True)

    def pip(*args):
        subprocess.run([str(python), "-m", "pip", "install", *args], check=True)

    # В Windows torch с PyPI — сразу сборка для процессора, без CUDA.
    pip("-r", str(ROOT / "requirements.txt"), "-r", str(ROOT / "requirements-gigaam.txt"),
        "torch", "torchaudio", *BUILD_PACKAGES)
    pip("--no-deps", f"gigaam @ {gigaam_url()}")
    return python


OLD_VC_RUNTIME_PATTERNS = ("msvcp140*.dll", "vcruntime140*.dll", "concrt140*.dll")


def remove_old_qt_runtime(qt_bin):
    if not qt_bin.is_dir():
        return
    for pattern in OLD_VC_RUNTIME_PATTERNS:
        for path in qt_bin.glob(pattern):
            path.unlink()


def prune_pyqt_runtime(python):
    """Убирает старые DLL VC++ из PyQt5 до анализа PyInstaller: иначе
    PyInstaller импортирует PyQt5 первым, и эти DLL роняют импорт
    onnxruntime и torch во время поиска зависимостей."""
    code = (
        "import importlib.util, pathlib\n"
        "spec = importlib.util.find_spec('PyQt5')\n"
        "if spec and spec.origin:\n"
        "    qt_bin = pathlib.Path(spec.origin).parent / 'Qt5' / 'bin'\n"
        "    for pattern in ('msvcp140*.dll', 'vcruntime140*.dll', 'concrt140*.dll'):\n"
        "        for path in qt_bin.glob(pattern):\n"
        "            path.unlink()\n"
    )
    subprocess.run([str(python), "-c", code], check=True)


def run_pyinstaller(python):
    args = [
        str(python), "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--name", "Voice2Text",
        "--icon", str(ROOT / "packaging" / "windows" / "voice2text.ico"),
        "--paths", str(ROOT),
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "pyinstaller"),
        "--specpath", str(BUILD),
    ]
    # Модули, которые загружаются по имени или читают свои файлы данных.
    for package in ("gigaam", "onnx_asr", "faster_whisper", "hydra", "omegaconf", "pycaw"):
        args += ["--collect-all", package]
    for package in ("ctranslate2", "onnxruntime"):
        args += ["--collect-binaries", package]
    for package in ("google-genai", "google-cloud-speech", "google-api-core", "onnx-asr"):
        args += ["--copy-metadata", package]
    # comtypes на ходу строит обёртку UI Automation — ей нужен генератор кода.
    args += ["--collect-submodules", "comtypes"]
    for module in ("google.genai", "google.cloud.speech", "websockets.sync.client",
                   "pynput.keyboard._win32", "pynput.mouse._win32"):
        args += ["--hidden-import", module]
    for module in ("tkinter", "matplotlib", "IPython", "pytest", "tensorboard"):
        args += ["--exclude-module", module]
    args.append(str(ROOT / "packaging" / "windows" / "launcher.py"))
    subprocess.run(args, check=True, cwd=ROOT)


def remove_old_runtime():
    """PyQt5 везёт с собой библиотеки Visual C++ 2019 года. Загрузившись
    первыми, они роняют onnxruntime и torch, собранные новым компилятором,
    поэтому оставляем только свежие — из msvc-runtime, рядом с Python."""
    internal = DIST / "Voice2Text" / "_internal"
    if not (internal / "MSVCP140.dll").exists():
        sys.exit("В сборку не попал MSVCP140.dll — установите пакет msvc-runtime")
    remove_old_qt_runtime(internal / "PyQt5" / "Qt5" / "bin")


def make_archive():
    app_dir = DIST / "Voice2Text"
    archive = DIST / f"voice2text_{version()}_windows_amd64.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in sorted(app_dir.rglob("*")):
            if path.is_file():
                z.write(path, path.relative_to(DIST))
    with archive.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest() if hasattr(hashlib, "file_digest") \
            else hashlib.sha256(f.read()).hexdigest()
    print(f"Собрано: {app_dir / 'Voice2Text.exe'}\nАрхив:   {archive}\nSHA-256: {digest}")


def main():
    # В консоли Windows кодировка по умолчанию может не поддерживать кириллицу.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    os.environ.setdefault("PYTHONUTF8", "1")

    parser = argparse.ArgumentParser(description="Сборка Voice2Text для Windows")
    parser.add_argument("--no-venv", action="store_true", help="собирать текущим Python")
    parser.add_argument("--no-archive", action="store_true", help="не делать zip")
    options = parser.parse_args()
    if sys.platform != "win32":
        sys.exit("Windows-версию нужно собирать в Windows")
    python = sys.executable if options.no_venv else install_dependencies()
    prune_pyqt_runtime(python)
    run_pyinstaller(python)
    remove_old_runtime()
    if not options.no_archive:
        make_archive()


if __name__ == "__main__":
    main()
